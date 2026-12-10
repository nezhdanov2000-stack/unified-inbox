"""Бот уведомлений (Telegram Bot API, long polling): одно сообщение-панель (panel.py).

- Новое входящее: старая панель удаляется, присылается новая. Важность 3–5 со звуком,
  1–2 без звука (disable_notification).
- Важность 5: повтор той же пересылкой панели каждые URGENT_REPEAT_SECONDS (3 мин),
  пока не нажато «👁». Важность 3–4: одно напоминание через NORMAL_REMINDER_SECONDS (1 ч).
- Вечерняя сводка в DIGEST_TIME — тоже пересылка панели с итогом дня наверху.
- «👁 Прочитал» ставит статус «увидено» в БД и в листе «Входящие»; отвеченное
  («отвечено») и прочитанное из панели исчезает.
- Ответы (Telegram и почта): ✍️ / 📝 у строки → предпросмотр в панели → «Отправить».
  Плюс строки листа «Исходящие» со статусом «подтверждено». См. bot_replies.py.
- Служебные предупреждения сборщиков (alerts.py) — строкой «⚠️» наверху панели.

Бот отвечает только владельцу (OWNER_CHAT_ID). Сам бот третьим лицам ничего не шлёт:
подтверждённые ответы отправляют сборщики (очередь outbox).
Запуск: .venv/bin/python -m inbox.notifier
"""
import asyncio
import logging
import signal
import sys
from datetime import datetime, timedelta

import httpx

from . import config, db, exchange, outbox, pending
from .bank import KIND as BANK
from .bot_replies import Replies
from .panel import Panel, group_of, short_name
from .sheets import Sheets, with_retry

log = logging.getLogger("notifier")

SEEN = "увидено"
EXCHANGE_FLUSH_SECONDS = 60       # наши строки «Обмена» и «Контакты» → лист
EXCHANGE_READ_SECONDS = 15 * 60   # строки от Daily Tracker (payment_reminder) ← лист
CLEANUP_KEY = "panel_cleanup_v1"


class Bot:
    def __init__(self):
        if not config.BOT_TOKEN:
            log.error("BOT_TOKEN не задан в .env")
            sys.exit(2)
        self.api = f"https://api.telegram.org/bot{config.BOT_TOKEN}/"
        # токен в URL — не даём httpx писать URL в лог
        logging.getLogger("httpx").setLevel(logging.WARNING)
        self.http = httpx.AsyncClient(timeout=httpx.Timeout(40, connect=10))
        self.conn = db.connect()
        self.sheets: Sheets | None = None
        self.offset = int(db.kv_get(self.conn, "bot_offset", 0))
        self._warned_no_owner = False
        self.replies = Replies(self)
        self.panel = Panel(self)
        self._exchange_new = False

    async def ensure_sheets(self) -> bool:
        if self.sheets is None:
            try:
                self.sheets = await asyncio.to_thread(Sheets)
            except Exception as e:
                log.error("Google Таблица недоступна: %s", e)
                return False
        return True

    # ---------- Bot API ----------
    async def call(self, method: str, **params):
        try:
            r = await self.http.post(self.api + method, json=params)
        except httpx.HTTPError as e:
            raise RuntimeError(f"{method}: сеть: {type(e).__name__}") from None
        try:
            data = r.json()
        except ValueError:
            raise RuntimeError(f"{method}: HTTP {r.status_code}") from None
        if not data.get("ok"):
            raise RuntimeError(f"{method}: {data.get('error_code')} {data.get('description')}")
        return data["result"]

    @property
    def owner(self) -> int:
        return config.OWNER_CHAT_ID or int(db.kv_get(self.conn, "tg_owner_id", 0) or 0)

    # ---------- новое и повторы ----------
    def dispatch(self) -> bool | None:
        """Что пришло и что пора повторить. True — панель со звуком, False — без звука, None — ничего."""
        now = db.now()
        sound = None
        new, rep = [], []
        rows = self.conn.execute(
            """SELECT * FROM notifications WHERE importance>0 AND (
                   state='pending' OR (state='digest' AND sends=0)
                   OR (state='active' AND next_at IS NOT NULL AND next_at<=?))
               ORDER BY importance DESC, id""", (now,)).fetchall()
        for n in rows:
            imp = n["importance"]
            if n["state"] == "digest":  # важность 1–2: в панель без звука
                self.conn.execute("UPDATE notifications SET sends=1, next_at=NULL WHERE id=?", (n["id"],))
                sound = sound or False
                new.append(n)
                continue
            if imp >= 5:
                next_at = now + config.URGENT_REPEAT_SECONDS
            elif n["state"] == "pending":
                next_at = now + config.NORMAL_REMINDER_SECONDS
            else:
                next_at = None  # 3–4: одно напоминание
            (new if n["state"] == "pending" else rep).append(n)
            self.conn.execute(
                "UPDATE notifications SET state='active', sends=sends+1, next_at=? "
                "WHERE id=? AND state IN ('pending','active')", (next_at, n["id"]))
            sound = True
        if sound is None:
            return None
        self.panel.st["flash"] = []  # панель придёт заново: наверху только то, ради чего
        if new:
            self.panel.flash("🔔 Новое: " + ", ".join(self._who(n) for n in new[:4])
                             + (f" и ещё {len(new) - 4}" if len(new) > 4 else ""))
        if rep:
            self.panel.flash("🔁 Не прочитано: " + ", ".join(self._who(n) for n in rep[:4]))
        log.info("Панель: новых %d, повторов %d, звук: %s", len(new), len(rep), sound)
        return sound

    def _who(self, n) -> str:
        ids = db.loads(n["message_ids"], [])
        r = self.conn.execute("SELECT sender FROM messages WHERE id=?", (ids[-1],)).fetchone() if ids else None
        return short_name(r["sender"]) if r else "?"

    # ---------- вечерняя сводка (в панели) ----------
    def _digest_due(self) -> bool:
        hh, mm = (int(x) for x in config.DIGEST_TIME.split(":"))
        now = datetime.now()
        if now < now.replace(hour=hh, minute=mm, second=0, microsecond=0):
            return False
        return db.kv_get(self.conn, "digest_last_date") != now.strftime("%Y-%m-%d")

    def digest_text(self) -> str:
        since = int((datetime.now() - timedelta(days=1)).timestamp())
        c = self.conn
        # банковские уведомления (bank.py) в сводку не входят
        got = c.execute("SELECT COUNT(*) FROM messages WHERE created_at>=? AND IFNULL(kind,'')!=?",
                        (since, BANK)).fetchone()[0]
        answered = c.execute("SELECT COUNT(*) FROM messages WHERE created_at>=? AND status='отвечено' "
                             "AND IFNULL(kind,'')!=?", (since, BANK)).fetchone()[0]
        sent = c.execute("SELECT COUNT(*) FROM outbox WHERE status='sent' AND sent_at>=?", (since,)).fetchone()[0]
        cnt = [0, 0, 0]
        for i in self.panel.items():
            cnt[group_of(i.imp)] += 1
        return (f"🗒 Сводка за день: пришло {got}, отвечено {answered} (отсюда {sent}). "
                f"Ждут: 🔴 {cnt[0]} · 🟡 {cnt[1]} · ⚪ {cnt[2]}")

    def digest(self, force: bool = False) -> bool:
        if not force and not self._digest_due():
            return False
        db.kv_set(self.conn, "digest_last_date", datetime.now().strftime("%Y-%m-%d"))
        if self.panel.st["view"] not in ("reply", "preview"):
            self.panel.go_home()
        self.panel.st["flash"] = [self.digest_text()]
        log.info("Вечерняя сводка в панели")
        return True

    # ---------- «Прочитал» ----------
    async def ack(self, notif_ids: list[int]) -> int:
        n = 0
        with db.tx(self.conn):
            for nid in notif_ids:
                row = self.conn.execute("SELECT * FROM notifications WHERE id=?", (nid,)).fetchone()
                if not row or row["state"] in ("acked", "done", "answered"):
                    continue
                ids = db.loads(row["message_ids"], [])
                self.conn.execute(
                    "UPDATE notifications SET state='acked', acked_at=?, next_at=NULL WHERE id=?", (db.now(), nid))
                if ids:
                    self.conn.execute(
                        f"UPDATE messages SET status=? WHERE id IN ({','.join('?' * len(ids))}) AND status='новое'",
                        [SEEN, *ids])
                n += 1
        if n:
            log.info("Прочитано уведомлений: %d", n)
            asyncio.create_task(self.sync_seen())
        return n

    def sync_answered(self) -> bool:
        """Ответ уже отправлен (pipeline.mark_answered): закрыть уведомления, строка уйдёт из панели."""
        n = self.conn.execute("UPDATE notifications SET state='done', next_at=NULL WHERE state='answered'").rowcount
        if n:
            log.info("Закрыто отвеченных: %d", n)
        return n > 0

    async def sync_seen(self) -> None:
        pending = self.conn.execute(
            "SELECT id, message_ids FROM notifications WHERE state='acked' AND sheet_done=0").fetchall()
        if not pending or not await self.ensure_sheets():
            return
        for n in pending:
            try:
                await asyncio.to_thread(with_retry, self.sheets.set_status, db.loads(n["message_ids"], []), SEEN)
                self.conn.execute("UPDATE notifications SET sheet_done=1 WHERE id=?", (n["id"],))
            except Exception as e:
                log.error("Статус «увидено» не записался в таблицу: %s", e)
                return

    def new_alerts(self) -> bool:
        return self.conn.execute("UPDATE alerts SET shown=1 WHERE shown=0 AND dismissed=0").rowcount > 0

    # ---------- один такт расписания ----------
    async def tick(self) -> None:
        p = self.panel
        async with p.lock:
            sound = self.dispatch()
            changed = self.sync_answered()
            if pending.expire(self.conn):  # предложенные 7 дней без ответа → dropped
                changed = True
            for line in exchange.follow_outbox(self.conn):  # напоминание об оплате ушло → done
                p.flash(line)
                changed = True
            if self._exchange_new:
                self._exchange_new = False
                changed = True
            for line, retry in await self.replies.sync():
                p.flash(line)
                if retry:
                    p.st["retry"] = retry
                changed = True
            for line in await self.replies.poll_sheet():
                p.flash(line)
                changed = True
            if self.digest():
                sound = True
            if self.new_alerts():
                sound = True
            if sound is not None or not p.st.get("msg_id"):
                await p.repost(sound=bool(sound))
            elif changed:
                await p.show()
            else:
                await p.maybe_refresh()
        await self.sync_seen()

    # ---------- входящие апдейты ----------
    async def handle(self, upd: dict) -> None:
        if "callback_query" in upd:
            cq = upd["callback_query"]
            if cq["from"]["id"] != self.owner:
                await self.call("answerCallbackQuery", callback_query_id=cq["id"])
                return
            data = cq.get("data", "")
            if data.startswith("p:"):
                await self.panel.on_callback(data, cq)
            else:  # кнопки со старых уведомлений
                await self.call("answerCallbackQuery", callback_query_id=cq["id"], text="Устарело: всё в панели")
                mid = cq.get("message", {}).get("message_id")
                if mid and mid != self.panel.st.get("msg_id"):
                    await self.panel.drop_message(mid)
            return
        msg = upd.get("message")
        if not msg or msg.get("chat", {}).get("type") != "private":
            return
        uid = msg["from"]["id"]
        text = (msg.get("text") or "").strip()
        if uid != self.owner:
            if text.startswith("/start") and not self.owner:
                await self.call("sendMessage", chat_id=uid,
                                text=f"Ваш id: {uid}. Впишите его в .env как OWNER_CHAT_ID и перезапустите бота.")
            return  # чужим не отвечаем
        # в чате остаётся только панель: сообщения Глеба убираем после того, как прочитали
        try:
            await self.call("deleteMessage", chat_id=self.owner, message_id=msg["message_id"])
        except RuntimeError:
            pass
        p = self.panel
        if text.startswith(("/start", "/panel")):
            async with p.lock:
                p.go_home()
                p.st["flash"] = []
                await p.repost(sound=False)
        elif text.startswith("/digest"):
            async with p.lock:
                self.digest(force=True)
                await p.repost(sound=False)
        elif text.startswith("/status"):
            c = self.conn
            ne = c.execute("SELECT COUNT(*) FROM messages WHERE eval_status='не оценено'").fetchone()[0]
            q = c.execute("SELECT COUNT(*) FROM outbox WHERE status IN (?,?)",
                          (outbox.CONFIRMED, outbox.SENDING)).fetchone()[0]
            async with p.lock:
                p.st["flash"] = [f"ℹ️ Не оценено: {ne} · ответов в очереди на отправку: {q}"]
                await p.show()
        elif text and not text.startswith("/"):
            await p.on_text(text)

    async def poll_loop(self) -> None:
        while True:
            try:
                updates = await self.call("getUpdates", offset=self.offset, timeout=30,
                                          allowed_updates=["message", "callback_query"])
                for u in updates:
                    self.offset = u["update_id"] + 1
                    db.kv_set(self.conn, "bot_offset", self.offset)
                    try:
                        await self.handle(u)
                    except Exception:
                        log.exception("Ошибка обработки апдейта")
            except RuntimeError as e:
                log.warning("getUpdates: %s", e)
                await asyncio.sleep(5)

    # ---------- лист «Обмен» (Daily Tracker) ----------
    @staticmethod
    def _in_thread(fn, *args):
        """Своё соединение SQLite в потоке: соединение бота нельзя отдавать в другой поток."""
        conn = db.connect()
        try:
            return fn(conn, *args)
        finally:
            conn.close()

    async def exchange_once(self, read_dt: bool) -> None:
        if not await self.ensure_sheets():
            return
        if read_dt:
            rows = await asyncio.to_thread(with_retry, exchange.dt_rows, self.sheets)
            taken = exchange.take_dt(self.conn, rows)
            if taken:
                log.info("Обмен: от DT взято %d: %s", len(taken), ", ".join(taken))
        # в лист: «taken» сразу, чтобы DT не ждал черновика
        n = await asyncio.to_thread(self._in_thread, lambda c: with_retry(exchange.flush, c, self.sheets))
        if n:
            log.info("Обмен: записано в лист строк: %d", n)
        for ex in [r for r in exchange.reminders(self.conn) if r["draft"] is None]:
            try:
                await exchange.make_draft(self.conn, ex)
                self._exchange_new = True
                log.info("Обмен: черновик напоминания %s готов", ex["id"])
            except Exception as e:
                log.error("Черновик напоминания %s не получился: %s", ex["id"], e)

    async def exchange_loop(self) -> None:
        last_read = 0.0
        while True:
            try:
                read_dt = db.now() - last_read >= EXCHANGE_READ_SECONDS
                await self.exchange_once(read_dt)
                if read_dt:
                    last_read = db.now()
            except Exception as e:
                log.error("Обмен: %s: %s", type(e).__name__, str(e)[:300])
            await asyncio.sleep(EXCHANGE_FLUSH_SECONDS)

    async def schedule_loop(self) -> None:
        while True:
            try:
                if self.owner:
                    await self.tick()
                elif not self._warned_no_owner:
                    log.warning("Не знаю, кому слать: задайте OWNER_CHAT_ID или запустите сборщик")
                    self._warned_no_owner = True
            except Exception:
                log.exception("Ошибка в цикле уведомлений")
            await asyncio.sleep(5)

    # ---------- переход на панель: убрать старые сообщения ----------
    async def cleanup_old(self) -> None:
        """Один раз: убрать из чата всё, что было до панели (уведомления, сводки, служебное).

        Историю чата Bot API не отдаёт, поэтому удаляются все id до панели пачками
        (deleteMessages пропускает несуществующие). Сообщения старше 48 ч Telegram удалить
        не даёт: у известных (уведомления, предпросмотры) текст заменяется на «—» и убираются кнопки.
        """
        if db.kv_get(self.conn, CLEANUP_KEY) or not self.owner:
            return
        async with self.panel.lock:
            if not self.panel.st.get("msg_id"):
                await self.panel.repost(sound=False)
            top = self.panel.st["msg_id"]
        for start in range(1, top, 100):
            ids = list(range(start, min(start + 100, top)))
            try:
                await self.call("deleteMessages", chat_id=self.owner, message_ids=ids)
            except RuntimeError as e:
                log.warning("deleteMessages %d–%d: %s", ids[0], ids[-1], e)
        tracked = set()
        for n in self.conn.execute("SELECT bot_msg_ids FROM notifications").fetchall():
            tracked.update(db.loads(n["bot_msg_ids"], []))
        tracked.update(r[0] for r in self.conn.execute("SELECT bot_msg_id FROM outbox WHERE bot_msg_id IS NOT NULL"))
        left = 0
        for mid in sorted(m for m in tracked if m < top):
            try:
                await self.call("deleteMessage", chat_id=self.owner, message_id=mid)
                continue
            except RuntimeError:
                pass
            try:  # ещё существует, но удалить нельзя (старше 48 ч)
                await self.call("editMessageText", chat_id=self.owner, message_id=mid, text="—",
                                reply_markup={"inline_keyboard": []})
                left += 1
            except RuntimeError:
                pass  # уже удалено пачкой
        db.kv_set(self.conn, CLEANUP_KEY, db.now())
        log.info("Старые сообщения убраны (id < %d); старше 48 ч, заменены на «—»: %d", top, left)

    async def run(self) -> None:
        me = await self.call("getMe")
        log.info("Бот @%s запущен, владелец: %s", me["username"], self.owner or "не задан")
        await self.cleanup_old()
        if self.owner and self.panel.st.get("msg_id"):
            async with self.panel.lock:  # новая версия бота — сразу перерисовать панель
                await self.panel.show()
        await asyncio.gather(self.poll_loop(), self.schedule_loop(), self.exchange_loop())


def main():
    logging.basicConfig(level=logging.INFO, stream=sys.stdout, format="%(levelname)s %(name)s: %(message)s")
    bot = Bot()
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    task = loop.create_task(bot.run())
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, task.cancel)
    try:
        loop.run_until_complete(task)
    except asyncio.CancelledError:
        pass


if __name__ == "__main__":
    main()
