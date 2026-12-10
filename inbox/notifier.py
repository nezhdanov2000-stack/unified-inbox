"""Бот уведомлений (Telegram Bot API, long polling).

- Важность 5: пуш и повтор каждые URGENT_REPEAT_SECONDS (3 мин), пока не нажата «Прочитал».
- Важность 3–4: пуш и одно напоминание через NORMAL_REMINDER_SECONDS (1 ч), если не нажата.
- Важность 1–2: только в дневной сводке в DIGEST_TIME.
- «Прочитал» ставит статус «увидено» в БД и в листе «Входящие».
- Если Глеб уже ответил (статус «отвечено»), повторы прекращаются, кнопка меняется на «✓ Отвечено».
- «✍️ Ответить» (Telegram и почта): текст или черновик → предпросмотр → «Отправить».
  Плюс строки листа «Исходящие» со статусом «подтверждено». См. bot_replies.py.

Бот отвечает только владельцу (OWNER_CHAT_ID). Сам бот третьим лицам ничего не шлёт:
подтверждённые ответы отправляют сборщики (очередь outbox).
Запуск: .venv/bin/python -m inbox.notifier
"""
import asyncio
import json
import logging
import signal
import sys
from datetime import datetime, timedelta

import httpx

from . import config, db, outbox
from .bot_replies import Replies
from .sheets import Sheets, with_retry

log = logging.getLogger("notifier")

SEEN = "увидено"
MAX_LEN = 4000


class Bot:
    MAX_LEN = MAX_LEN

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

    def notif_markup(self, notif_id: int, acked: bool = False) -> dict:
        first = ({"text": "✓ Прочитано", "callback_data": "noop"} if acked
                 else {"text": "✅ Прочитал", "callback_data": f"ack:{notif_id}"})
        rows = [[first]]
        rb = self.replies.reply_button(notif_id)
        if rb:
            rows.append([rb])
        return {"inline_keyboard": rows}

    async def send(self, text: str, notif_id: int | None, markup: dict | None = None) -> int:
        params = {"chat_id": self.owner, "text": text[:MAX_LEN], "disable_web_page_preview": True}
        if markup is not None:
            params["reply_markup"] = markup
        elif notif_id is not None:
            params["reply_markup"] = self.notif_markup(notif_id)
        res = await self.call("sendMessage", **params)
        return res["message_id"]

    # ---------- отправка по расписанию ----------
    async def dispatch(self) -> None:
        if not self.owner:
            if not self._warned_no_owner:
                log.warning("Не знаю, кому слать: задайте OWNER_CHAT_ID или запустите сборщик")
                self._warned_no_owner = True
            return
        due = self.conn.execute(
            "SELECT * FROM notifications WHERE state IN ('pending','active') AND next_at IS NOT NULL AND next_at<=? ORDER BY importance DESC, id",
            (db.now(),),
        ).fetchall()
        for n in due:
            imp, sends = n["importance"], n["sends"]
            if imp >= 5:
                prefix = "" if sends == 0 else f"🔁 Повтор {sends}: всё ещё не прочитано\n\n"
                next_at = db.now() + config.URGENT_REPEAT_SECONDS
                state = "active"
            elif imp >= 3:
                prefix = "" if sends == 0 else "⏰ Напоминание (час назад):\n\n"
                next_at = db.now() + config.NORMAL_REMINDER_SECONDS if sends == 0 else None
                state = "active"
            else:
                continue
            try:
                mid = await self.send(prefix + n["body"], n["id"])
            except RuntimeError as e:
                log.error("Не отправилось уведомление %s: %s", n["id"], e)
                return  # попробуем на следующем круге
            ids = db.loads(n["bot_msg_ids"], []) + [mid]
            # если пока слали, на сообщение ответили (state='answered'), состояние не трогаем:
            # кнопку на только что отправленном уберёт sync_answered
            self.conn.execute(
                """UPDATE notifications SET sends=sends+1, bot_msg_ids=?,
                   state=CASE WHEN state IN ('pending','active') THEN ? ELSE state END,
                   next_at=CASE WHEN state IN ('pending','active') THEN ? ELSE NULL END WHERE id=?""",
                (json.dumps(ids), state, next_at, n["id"]),
            )
            log.info("Уведомление %s (важность %s) отправлено, раз %s", n["id"], imp, sends + 1)

    # ---------- дневная сводка ----------
    def _digest_due(self) -> bool:
        hh, mm = (int(x) for x in config.DIGEST_TIME.split(":"))
        now = datetime.now()
        target = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if now < target:
            return False
        return db.kv_get(self.conn, "digest_last_date") != now.strftime("%Y-%m-%d")

    async def digest(self, force: bool = False) -> None:
        if not self.owner or (not force and not self._digest_due()):
            return
        items = self.conn.execute(
            "SELECT * FROM notifications WHERE state='digest' ORDER BY id").fetchall()
        unread_important = self.conn.execute(
            "SELECT COUNT(*) FROM notifications WHERE state='active' AND importance>=3").fetchone()[0]
        lines = [f"🗒 Сводка за день: {len(items)} маловажных"]
        msg_ids: list[str] = []
        for n in items:
            first = n["body"].split("\n")
            # «⚪ 2 · Telegram · Имя» + описание
            lines.append(f"• {first[0].split(' · ', 2)[-1]}: {first[1] if len(first) > 1 else ''}")
            msg_ids += db.loads(n["message_ids"], [])
        if unread_important:
            lines.append(f"\nВажных без «Прочитал»: {unread_important}")
        if not items and not unread_important:
            lines.append("Ничего нового.")
        notif_id = None
        with db.tx(self.conn):
            if msg_ids:
                cur = self.conn.execute(
                    "INSERT INTO notifications(message_ids, importance, body, state, next_at, created_at) VALUES(?,?,?,?,?,?)",
                    (json.dumps(msg_ids), 0, "\n".join(lines), "active", None, db.now()))
                notif_id = cur.lastrowid
            for n in items:
                self.conn.execute("UPDATE notifications SET state='done' WHERE id=?", (n["id"],))
            db.kv_set(self.conn, "digest_last_date", datetime.now().strftime("%Y-%m-%d"))
        try:
            mid = await self.send("\n".join(lines), notif_id)
            if notif_id:
                self.conn.execute("UPDATE notifications SET bot_msg_ids=? WHERE id=?", (json.dumps([mid]), notif_id))
            log.info("Сводка отправлена: %d пунктов", len(items))
        except RuntimeError as e:
            log.error("Сводка не отправилась: %s", e)
            # вернём пункты, чтобы не потерять
            with db.tx(self.conn):
                for n in items:
                    self.conn.execute("UPDATE notifications SET state='digest' WHERE id=?", (n["id"],))
                if notif_id:
                    self.conn.execute("DELETE FROM notifications WHERE id=?", (notif_id,))
                if not force:
                    retry = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
                    db.kv_set(self.conn, "digest_last_date", retry)

    # ---------- «Прочитал» ----------
    async def ack(self, notif_id: int, cq: dict) -> None:
        n = self.conn.execute("SELECT * FROM notifications WHERE id=?", (notif_id,)).fetchone()
        if not n:
            await self.call("answerCallbackQuery", callback_query_id=cq["id"], text="Не найдено")
            return
        if n["state"] != "acked":
            ids = db.loads(n["message_ids"], [])
            with db.tx(self.conn):
                self.conn.execute(
                    "UPDATE notifications SET state='acked', acked_at=?, next_at=NULL WHERE id=?", (db.now(), notif_id))
                if ids:
                    self.conn.execute(
                        f"UPDATE messages SET status=? WHERE id IN ({','.join('?' * len(ids))}) AND status='новое'",
                        [SEEN, *ids])
            log.info("Прочитано уведомление %s", notif_id)
        await self.call("answerCallbackQuery", callback_query_id=cq["id"], text="Отмечено: увидено")
        markup = self.notif_markup(notif_id, acked=True)
        for mid in db.loads(n["bot_msg_ids"], []):
            try:
                await self.call("editMessageReplyMarkup", chat_id=self.owner, message_id=mid, reply_markup=markup)
            except RuntimeError:
                pass  # старое или уже изменённое сообщение
        await self.sync_seen()

    async def sync_answered(self) -> None:
        """Ответ уже отправлен (pipeline.mark_answered): убрать кнопку, закрыть уведомление."""
        for n in self.conn.execute("SELECT id, bot_msg_ids FROM notifications WHERE state='answered'").fetchall():
            for mid in db.loads(n["bot_msg_ids"], []):
                try:
                    await self.call("editMessageReplyMarkup", chat_id=self.owner, message_id=mid,
                                    reply_markup={"inline_keyboard": [[{"text": "✓ Отвечено", "callback_data": "noop"}]]})
                except RuntimeError:
                    pass  # старое или уже изменённое сообщение
            self.conn.execute("UPDATE notifications SET state='done', next_at=NULL WHERE id=?", (n["id"],))
            log.info("Уведомление %s закрыто: на сообщение ответили", n["id"])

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

    # ---------- входящие апдейты ----------
    async def handle(self, upd: dict) -> None:
        if "callback_query" in upd:
            cq = upd["callback_query"]
            if cq["from"]["id"] != self.owner:
                await self.call("answerCallbackQuery", callback_query_id=cq["id"])
                return
            data = cq.get("data", "")
            if data.startswith("ack:"):
                await self.ack(int(data[4:]), cq)
            elif await self.replies.on_callback(data, cq):
                pass
            else:
                await self.call("answerCallbackQuery", callback_query_id=cq["id"])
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
        if text.startswith("/start"):
            await self.send("Бот единого инбокса на связи. Команды: /digest — сводка сейчас, /status — очередь.\n"
                            "Ответить: кнопка «✍️ Ответить» под уведомлением или реплай на уведомление.", None)
        elif text.startswith("/digest"):
            await self.digest(force=True)
        elif text.startswith("/status"):
            c = self.conn
            ne = c.execute("SELECT COUNT(*) FROM messages WHERE eval_status='не оценено'").fetchone()[0]
            act = c.execute("SELECT COUNT(*) FROM notifications WHERE state='active' AND importance>=3").fetchone()[0]
            dg = c.execute("SELECT COUNT(*) FROM notifications WHERE state='digest'").fetchone()[0]
            q = c.execute("SELECT COUNT(*) FROM outbox WHERE status IN (?,?)",
                          (outbox.CONFIRMED, outbox.SENDING)).fetchone()[0]
            await self.send(f"Не оценено: {ne}\nВажных без «Прочитал»: {act}\nЖдут сводки: {dg}\n"
                            f"Ответов в очереди на отправку: {q}", None)
        elif text and not text.startswith("/"):
            if not await self.replies.on_text(text, msg):
                await self.send("Чтобы ответить, нажмите «✍️ Ответить» под уведомлением "
                                "или ответьте реплаем на само уведомление.", None)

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

    async def schedule_loop(self) -> None:
        while True:
            try:
                await self.sync_answered()
                await self.replies.sync()
                await self.replies.poll_sheet()
                await self.dispatch()
                await self.digest()
                await self.sync_seen()
            except Exception:
                log.exception("Ошибка в цикле уведомлений")
            await asyncio.sleep(5)

    async def run(self) -> None:
        me = await self.call("getMe")
        log.info("Бот @%s запущен, владелец: %s", me["username"], self.owner or "не задан")
        await asyncio.gather(self.poll_loop(), self.schedule_loop())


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
