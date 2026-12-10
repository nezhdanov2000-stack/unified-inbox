"""Reply queue (outbox table).

A reply enters the queue only with Gleb's confirmation: the "Send" button in the bot
or the status "confirmed" in the "Outbox" sheet. Replies are possible only to a message
that is already in the DB: this way a reply goes only to an existing chat.

The process that owns the source sends it (`Worker`):
- telegram: the Telegram collector (the Telethon session lives there);
- mailboxes: the mail collector (SMTP).
WhatsApp and LINE are not sent from here.
"""
import asyncio
import logging
from typing import Awaitable, Callable

from . import actions, db

log = logging.getLogger("outbox")

DRAFT, CONFIRMED, SENDING, SENT, ERROR, CANCELLED = "draft", "confirmed", "sending", "sent", "error", "cancelled"
NO_SEND_SOURCES = {"whatsapp", "line"}
NO_REPLY_KINDS = {"promo", "code"}
TG_MAX = 4096
PAUSE_BETWEEN = 3  # seconds between sends: never send back to back


def is_mail_row(row) -> bool:
    meta = db.loads(row["meta"], {}) or {}
    return bool(meta.get("uidvalidity") or meta.get("message_id")) and row["source"] not in NO_SEND_SOURCES


def reply_block(row, mail_names: set[str]) -> str | None:
    """None if this message can be replied to, otherwise the reason."""
    src = row["source"]
    if src in NO_SEND_SOURCES:
        return "sending to WhatsApp and LINE is not supported yet"
    if src == "telegram":
        return None
    if src in mail_names and is_mail_row(row):
        return None
    return f"source {src} does not support replies"


def resolve_target(conn, chat: str, source: str = ""):
    """The messages row to reply to, by the "chat" column of the "Outbox" sheet.

    Understands: an "Inbox" row id (tg:123:456, gmail-main:1:2), a chat key (tg:123,
    gmail-main:address), a numeric Telegram chat id, an email address. The latest
    incoming message of that chat is used.
    """
    chat = (chat or "").strip()
    source = (source or "").strip()
    if not chat:
        return None
    r = conn.execute("SELECT * FROM messages WHERE id=?", (chat,)).fetchone()
    if r:
        return r
    keys = [chat]
    if chat.lstrip("-").isdigit():
        keys.append(f"tg:{chat}")
    if "@" in chat and ":" not in chat:
        addr = chat.strip("<>").lower()
        if source:
            keys.append(f"{source}:{addr}")
        else:
            keys += [k for (k,) in conn.execute(
                "SELECT DISTINCT chat_key FROM messages WHERE chat_key LIKE ?", (f"%:{addr}",))]
    q = ",".join("?" * len(keys))
    args = list(keys)
    sql = f"SELECT * FROM messages WHERE chat_key IN ({q})"
    if source:
        sql += " AND source=?"
        args.append(source)
    return conn.execute(sql + " ORDER BY ts DESC, msg_id DESC LIMIT 1", args).fetchone()


def create(conn, *, origin: str, target_id: str, source: str, text: str, status: str,
           sheet_id: str | None = None) -> int | None:
    """New queue entry. None if this sheet row is already there."""
    cur = conn.execute(
        """INSERT OR IGNORE INTO outbox(origin, sheet_id, target_id, source, text, status, created_at, updated_at)
           VALUES(?,?,?,?,?,?,?,?)""",
        (origin, sheet_id, target_id, source, text, status, db.now(), db.now()))
    return cur.lastrowid if cur.rowcount else None


def set_status(conn, oid: int, status: str, result: str | None = None, *, only_from: tuple[str, ...] = ()) -> bool:
    sql = "UPDATE outbox SET status=?, result=COALESCE(?, result), updated_at=?, notified=0"
    args: list = [status, result, db.now()]
    if status == SENT:
        sql += ", sent_at=?"
        args.append(db.now())
    sql += " WHERE id=?"
    args.append(oid)
    if only_from:
        sql += f" AND status IN ({','.join('?' * len(only_from))})"
        args += list(only_from)
    return conn.execute(sql, args).rowcount > 0


SendFn = Callable[[dict, dict], Awaitable[str]]  # (outbox entry, messages row) -> what was done


class Worker:
    """Takes confirmed replies for its own sources and sends them one by one."""

    def __init__(self, pipe, sources: set[str], send_fn: SendFn):
        self.pipe, self.conn = pipe, pipe.conn
        self.sources = set(sources) - NO_SEND_SOURCES
        self.send_fn = send_fn

    def _where(self) -> tuple[str, list[str]]:
        return f"source IN ({','.join('?' * len(self.sources))})", sorted(self.sources)

    def recover(self) -> None:
        """\"sending\" after a crash: unknown whether it went out, so we don't resend on our own."""
        where, args = self._where()
        n = self.conn.execute(
            f"UPDATE outbox SET status=?, result=?, updated_at=?, notified=0 WHERE status=? AND {where}",
            (ERROR, "sending was interrupted by a service restart: check by hand whether the message went out",
             db.now(), SENDING, *args)).rowcount
        if n:
            log.warning("Interrupted sends: %d (marked as error, retry by hand only)", n)

    def claim(self):
        where, args = self._where()
        return self.conn.execute(
            f"""UPDATE outbox SET status=?, updated_at=? WHERE id=(
                    SELECT id FROM outbox WHERE status=? AND {where} ORDER BY id LIMIT 1)
                RETURNING *""", (SENDING, db.now(), CONFIRMED, *args)).fetchone()

    async def run(self) -> None:
        if not self.sources:
            return
        self.recover()
        log.info("Reply queue: watching %s", ", ".join(sorted(self.sources)))
        while True:
            try:
                o = self.claim()
                if o is None:
                    await asyncio.sleep(2)
                    continue
                await self.process(dict(o))
                await asyncio.sleep(PAUSE_BETWEEN)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Reply queue error")
                await asyncio.sleep(5)

    async def process(self, o: dict) -> None:
        target = self.conn.execute("SELECT * FROM messages WHERE id=?", (o["target_id"],)).fetchone()
        if target is None:
            set_status(self.conn, o["id"], ERROR, "original message not found in the DB (maybe removed by cleanup)")
            return
        target = dict(target)
        if not (o["text"] or "").strip():
            set_status(self.conn, o["id"], ERROR, "empty text")
            return
        try:
            result = await self.send_fn(o, target)
        except Exception as e:
            log.error("Reply %s not sent: %s: %s", o["id"], type(e).__name__, e)
            set_status(self.conn, o["id"], ERROR, f"{type(e).__name__}: {str(e)[:300]}")
            actions.record("reply_error", outbox_id=o["id"], source=o["source"], chat=target["chat_key"],
                           to=target["sender"], error=f"{type(e).__name__}: {str(e)[:300]}")
            return
        set_status(self.conn, o["id"], SENT, result)
        actions.record("reply_sent", outbox_id=o["id"], source=o["source"], chat=target["chat_key"],
                       to=target["sender"], origin=o["origin"], text=o["text"], result=result)
        log.info("Reply %s sent (%s → %s)", o["id"], o["source"], target["sender"])
        try:
            await self.pipe.mark_chat_answered(target["chat_key"], db.now())
        except Exception as e:
            log.error("Status \"answered\" was not set: %s", e)
