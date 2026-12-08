"""Сборщик Telegram (Telethon, личный аккаунт) + оценщик.

Поток на каждое входящее личное сообщение:
  1. строка в локальной БД и сразу во «Входящие» (оценка: «не оценено»);
  2. запоминается ID последнего обработанного сообщения;
  3. медиа скачивается в data/media/, голос/видео расшифровываются;
  4. debounce по чату → один вызов claude -p на пачку → та же строка обновляется;
  5. для важности 3–5 создаётся уведомление (его шлёт отдельный сервис-бот),
     1–2 попадают в дневную сводку.

Ничего не отправляет и не отмечает прочитанным.
Запуск: .venv/bin/python -m inbox.collector
"""
import asyncio
import json
import logging
import signal
import sys
from datetime import datetime

from telethon import TelegramClient, events
from telethon.tl.types import User

from . import config, db, media
from .evaluator import EvalError, evaluate
from .sheets import TEXT_LIMIT, Sheets, with_retry

log = logging.getLogger("collector")

SOURCE = "telegram"


def msg_key(chat_id: int, msg_id: int) -> str:
    return f"tg:{chat_id}:{msg_id}"


def sender_name(u) -> str:
    if u is None:
        return "?"
    name = " ".join(x for x in (getattr(u, "first_name", None), getattr(u, "last_name", None)) if x)
    if getattr(u, "username", None):
        name = f"{name} (@{u.username})" if name else f"@{u.username}"
    return name or str(getattr(u, "id", "?"))


def lesson_str(lesson) -> str:
    if not lesson:
        return ""
    if isinstance(lesson, str):
        lesson = db.loads(lesson, {})
    parts = [lesson.get("student"), lesson.get("datetime"), lesson.get("note")]
    return " · ".join(p for p in parts if p)


def row_fields(r) -> dict:
    """Строка БД -> поля для листа «Входящие»."""
    text = r["text"] or ""
    if r["media_text"]:
        text = (text + "\n" if text else "") + r["media_text"]
    if len(text) > TEXT_LIMIT:
        text = text[:TEXT_LIMIT] + "…"
    return {
        "id": r["id"],
        "source": r["source"],
        "sender": r["sender"],
        "text": text,
        "time": datetime.fromtimestamp(r["ts"]).strftime("%Y-%m-%d %H:%M:%S"),
        "importance": r["importance"],
        "status": r["status"],
        "reason": r["reason"],
        "summary": r["summary"],
        "media": r["media_path"],
        "lesson": lesson_str(r["lesson"]),
        "draft": r["draft"],
        "eval": r["eval_status"],
    }


class Collector:
    def __init__(self):
        self.conn = db.connect()
        self.client = TelegramClient(str(config.TG_SESSION), config.TG_API_ID, config.TG_API_HASH)
        self.sheets: Sheets | None = None
        self.timers: dict[int, asyncio.Task] = {}
        self.first_seen: dict[int, float] = {}
        self.processing: dict[int, int] = {}  # chat_id -> сколько медиа ещё обрабатывается
        self.chat_locks: dict[int, asyncio.Lock] = {}
        self.claude_sem = asyncio.Semaphore(2)

    # ---------- таблица ----------
    async def _sheets(self) -> Sheets | None:
        if self.sheets is None:
            try:
                self.sheets = await asyncio.to_thread(Sheets)
            except Exception as e:
                log.error("Google Таблица недоступна: %s", e)
                return None
        return self.sheets

    async def sync_rows(self, ids: list[str], only: set[str] | None = None) -> None:
        s = await self._sheets()
        if s is None:
            return
        for mid in ids:
            r = self.conn.execute("SELECT * FROM messages WHERE id=?", (mid,)).fetchone()
            if not r:
                continue
            fields = row_fields(r)
            if r["sheet_synced"] and only:
                fields = {k: v for k, v in fields.items() if k in only or k == "id"}
            elif r["sheet_synced"]:
                fields.pop("status", None)  # статус меняют бот и Глеб
            try:
                await asyncio.to_thread(with_retry, s.upsert_inbox, fields)
                self.conn.execute("UPDATE messages SET sheet_synced=1 WHERE id=?", (mid,))
            except Exception as e:
                log.error("Не записалось в таблицу %s: %s", mid, e)

    # ---------- приём сообщений ----------
    async def on_message(self, msg) -> None:
        if not msg.is_private or msg.out:
            return
        chat_id = msg.chat_id
        if chat_id in config.IGNORE_CHAT_IDS:
            return
        sender = await msg.get_sender()
        if not isinstance(sender, User) or sender.bot or sender.is_self:
            return
        key = msg_key(chat_id, msg.id)
        if self.conn.execute("SELECT 1 FROM messages WHERE id=?", (key,)).fetchone():
            return

        kind, desc = media.classify(msg)
        placeholder = desc
        if kind in ("voice", "video", "video_note", "photo", "image", "document") and not desc:
            placeholder = f"[{kind}, обрабатывается]"
        with db.tx(self.conn):
            self.conn.execute(
                """INSERT INTO messages(id, source, chat_id, msg_id, sender, text, ts, media_kind,
                   media_text, created_at) VALUES(?,?,?,?,?,?,?,?,?,?)""",
                (key, SOURCE, chat_id, msg.id, sender_name(sender), msg.message or "",
                 int(msg.date.timestamp()), kind, placeholder, db.now()),
            )
            last = int(db.kv_get(self.conn, "tg_last_msg_id", 0))
            if msg.id > last:
                db.kv_set(self.conn, "tg_last_msg_id", msg.id)
        log.info("Новое сообщение %s от %s (%s)", key, sender_name(sender), kind or "текст")

        # 1) строка в таблицу — сразу
        await self.sync_rows([key])

        # 2) медиа
        if kind:
            self.processing[chat_id] = self.processing.get(chat_id, 0) + 1
            try:
                res = await media.process(self.client, msg)
                self.conn.execute(
                    "UPDATE messages SET media_path=?, media_text=?, frames=? WHERE id=?",
                    (res["media_path"], res["media_text"], json.dumps(res["frames"]), key),
                )
                await self.sync_rows([key], only={"text", "media"})
            finally:
                self.processing[chat_id] -= 1

        # 3) debounce
        self.schedule(chat_id)

    def schedule(self, chat_id: int, delay: float | None = None) -> None:
        loop = asyncio.get_running_loop()
        first = self.first_seen.setdefault(chat_id, loop.time())
        if delay is None:
            delay = min(config.DEBOUNCE_SECONDS, max(0.0, first + config.DEBOUNCE_MAX_WAIT - loop.time()))
        t = self.timers.get(chat_id)
        if t and not t.done():
            t.cancel()
        self.timers[chat_id] = asyncio.create_task(self._fire(chat_id, delay))

    async def _fire(self, chat_id: int, delay: float) -> None:
        try:
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            return
        if self.processing.get(chat_id):
            self.timers[chat_id] = asyncio.create_task(self._fire(chat_id, 2))
            return
        self.first_seen.pop(chat_id, None)
        await self.evaluate_chat(chat_id)

    # ---------- оценка ----------
    async def context_for(self, chat_id: int, before_id: int) -> list[str]:
        try:
            msgs = await self.client.get_messages(chat_id, limit=8, max_id=before_id)
        except Exception as e:
            log.warning("Нет контекста для %s: %s", chat_id, e)
            return []
        lines = []
        for m in reversed(msgs):
            who = "Глеб" if m.out else "Собеседник"
            body = (m.message or "").strip() or (f"[{media.classify(m)[0] or 'вложение'}]")
            lines.append(f"- [{m.date.astimezone():%d.%m %H:%M}] {who}: {body[:400]}")
        return lines

    async def evaluate_chat(self, chat_id: int) -> None:
        lock = self.chat_locks.setdefault(chat_id, asyncio.Lock())
        async with lock:
            rows = [dict(r) for r in self.conn.execute(
                "SELECT * FROM messages WHERE chat_id=? AND eval_status='не оценено' ORDER BY msg_id LIMIT 20",
                (chat_id,),
            )]
            if not rows:
                return
            ids = [r["id"] for r in rows]
            context = await self.context_for(chat_id, rows[0]["msg_id"])
            try:
                async with self.claude_sem:
                    res = await evaluate(rows[-1]["sender"], rows, context)
            except (EvalError, Exception) as e:
                self.conn.execute(
                    f"UPDATE messages SET eval_attempts=eval_attempts+1 WHERE id IN ({','.join('?' * len(ids))})", ids)
                log.error("Оценка не удалась для чата %s (%d сообщ.): %s", chat_id, len(ids), e)
                return

            with db.tx(self.conn):
                for mid in ids:
                    self.conn.execute(
                        """UPDATE messages SET eval_status='оценено', importance=?, summary=?, reason=?,
                           lesson=?, draft=? WHERE id=?""",
                        (res["importance"], res["summary"], res["reason"],
                         json.dumps(res["lesson"], ensure_ascii=False) if res["lesson"] else None,
                         res["draft"], mid),
                    )
                self.add_notification(rows, res)
            log.info("Оценено %s: важность %s — %s", ids, res["importance"], res["summary"])
            await self.sync_rows(ids, only={"importance", "reason", "summary", "lesson", "draft", "eval"})

    def add_notification(self, rows: list[dict], res: dict) -> None:
        imp = res["importance"]
        icon = {5: "🔴", 4: "🟠", 3: "🟡", 2: "⚪", 1: "⚪"}[imp]
        sender = rows[-1]["sender"]
        texts = []
        for r in rows:
            t = (r["text"] or "").strip()
            if r.get("media_text"):
                t = (t + " " if t else "") + r["media_text"]
            if t:
                texts.append(t)
        quote = "\n".join(texts)
        if len(quote) > 600:
            quote = quote[:600] + "…"
        body = [f"{icon} {imp} · Telegram · {sender}", res["summary"]]
        if quote:
            body += ["", f"«{quote}»"]
        body += ["", f"Почему: {res['reason']}"]
        if res["lesson"]:
            body.append(f"📅 Занятие: {lesson_str(res['lesson'])}")
        if res["draft"]:
            body += ["", f"✍️ Черновик (сам не отправляется):\n{res['draft']}"]
        state = "pending" if imp >= 3 else "digest"
        self.conn.execute(
            "INSERT INTO notifications(message_ids, importance, body, state, next_at, created_at) VALUES(?,?,?,?,?,?)",
            (json.dumps([r["id"] for r in rows]), imp, "\n".join(body), state, db.now(), db.now()),
        )

    # ---------- фоновые циклы ----------
    async def retry_loop(self) -> None:
        while True:
            await asyncio.sleep(config.RETRY_INTERVAL)
            try:
                chats = [r["chat_id"] for r in self.conn.execute(
                    "SELECT DISTINCT chat_id FROM messages WHERE eval_status='не оценено' AND created_at < ?",
                    (db.now() - 60,),
                )]
                for chat_id in chats:
                    t = self.timers.get(chat_id)
                    if (t and not t.done()) or self.processing.get(chat_id):
                        continue
                    log.info("Повторная оценка чата %s", chat_id)
                    await self.evaluate_chat(chat_id)
                unsynced = [r["id"] for r in self.conn.execute(
                    "SELECT id FROM messages WHERE sheet_synced=0 ORDER BY created_at LIMIT 50")]
                if unsynced:
                    log.info("Досылаю в таблицу %d строк", len(unsynced))
                    await self.sync_rows(unsynced)
            except Exception:
                log.exception("Ошибка в цикле повторов")

    async def catch_up(self) -> None:
        """Сообщения, пришедшие пока сервис был выключен. Старее сохранённого ID — не трогаем."""
        last = int(db.kv_get(self.conn, "tg_last_msg_id", 0))
        dialogs = await self.client.get_dialogs(limit=100)
        users = [d for d in dialogs if d.is_user]
        top = max((d.message.id for d in users if d.message), default=0)
        if not last:
            db.kv_set(self.conn, "tg_last_msg_id", top)
            log.info("Первый запуск: старые сообщения пропускаю, отсчёт с ID %s", top)
            return
        n = 0
        for d in users:
            if not d.message or d.message.id <= last:
                continue
            async for m in self.client.iter_messages(d.entity, min_id=last, reverse=True):
                if not m.out:
                    await self.on_message(m)
                    n += 1
        log.info("Догоняю пропущенное: %d сообщ.", n)

    async def run(self) -> None:
        await self.client.connect()
        if not await self.client.is_user_authorized():
            log.error("Сессия Telegram не авторизована. Запустите: .venv/bin/python -m inbox.tg_login")
            sys.exit(2)
        me = await self.client.get_me()
        db.kv_set(self.conn, "tg_owner_id", me.id)
        log.info("Telegram: вошёл как id=%s", me.id)
        await self._sheets()

        @self.client.on(events.NewMessage(incoming=True))
        async def handler(event):
            try:
                await self.on_message(event.message)
            except Exception:
                log.exception("Ошибка обработки сообщения")

        await self.catch_up()
        asyncio.create_task(self.retry_loop())
        # недооценённое с прошлого запуска
        for (chat_id,) in self.conn.execute("SELECT DISTINCT chat_id FROM messages WHERE eval_status='не оценено'"):
            self.schedule(chat_id, delay=5)
        log.info("Сборщик запущен, жду сообщений")
        await self.client.run_until_disconnected()


def setup_logging():
    logging.basicConfig(
        level=logging.INFO, stream=sys.stdout,
        format="%(levelname)s %(name)s: %(message)s",
    )
    logging.getLogger("telethon").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)


def main():
    setup_logging()
    if not config.TG_API_ID or not config.TG_API_HASH:
        log.error("TG_API_ID / TG_API_HASH не заданы в .env")
        sys.exit(2)
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    c = Collector()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, lambda: asyncio.ensure_future(c.client.disconnect()))
    loop.run_until_complete(c.run())


if __name__ == "__main__":
    main()
