"""Очередь ответов (таблица outbox).

Ответ попадает в очередь только с подтверждением Глеба: кнопка «Отправить» в боте
или статус «подтверждено» в листе «Исходящие». Отвечать можно только на сообщение,
которое уже есть в базе: так ответ идёт только в существующий чат.

Отправляет процесс, которому принадлежит источник (`Worker`):
- telegram — сборщик Telegram (там живёт сессия Telethon);
- почтовые ящики — сборщик почты (SMTP).
WhatsApp и LINE отсюда не отправляются.
"""
import asyncio
import logging
from typing import Awaitable, Callable

from . import actions, db

log = logging.getLogger("outbox")

DRAFT, CONFIRMED, SENDING, SENT, ERROR, CANCELLED = "draft", "confirmed", "sending", "sent", "error", "cancelled"
NO_SEND_SOURCES = {"whatsapp", "line"}
NO_REPLY_KINDS = {"промо", "код"}
TG_MAX = 4096
PAUSE_BETWEEN = 3  # секунд между отправками: подряд не шлём


def is_mail_row(row) -> bool:
    meta = db.loads(row["meta"], {}) or {}
    return bool(meta.get("uidvalidity") or meta.get("message_id")) and row["source"] not in NO_SEND_SOURCES


def reply_block(row, mail_names: set[str]) -> str | None:
    """None — на это сообщение можно ответить, иначе причина."""
    src = row["source"]
    if src in NO_SEND_SOURCES:
        return "отправка в WhatsApp и LINE пока не поддерживается"
    if src == "telegram":
        return None
    if src in mail_names and is_mail_row(row):
        return None
    return f"источник {src} не поддерживает ответы"


def resolve_target(conn, chat: str, source: str = ""):
    """Строка messages, на которую отвечать, по колонке «чат» листа «Исходящие».

    Понимает: id строки «Входящих» (tg:123:456, gmail-main:1:2), ключ чата (tg:123,
    gmail-main:адрес), числовой id чата Telegram, адрес почты. Берётся последнее
    входящее сообщение этого чата.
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
    """Новая запись очереди. None, если такая строка листа уже есть."""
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


SendFn = Callable[[dict, dict], Awaitable[str]]  # (запись outbox, строка messages) -> что сделано


class Worker:
    """Забирает подтверждённые ответы своих источников и отправляет по одному."""

    def __init__(self, pipe, sources: set[str], send_fn: SendFn):
        self.pipe, self.conn = pipe, pipe.conn
        self.sources = set(sources) - NO_SEND_SOURCES
        self.send_fn = send_fn

    def _where(self) -> tuple[str, list[str]]:
        return f"source IN ({','.join('?' * len(self.sources))})", sorted(self.sources)

    def recover(self) -> None:
        """«sending» после падения: неизвестно, ушло ли — повторно сами не шлём."""
        where, args = self._where()
        n = self.conn.execute(
            f"UPDATE outbox SET status=?, result=?, updated_at=?, notified=0 WHERE status=? AND {where}",
            (ERROR, "отправка прервана перезапуском службы: проверьте вручную, ушло ли сообщение",
             db.now(), SENDING, *args)).rowcount
        if n:
            log.warning("Прерванных отправок: %d (помечены ошибкой, повтор только вручную)", n)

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
        log.info("Очередь ответов: слежу за %s", ", ".join(sorted(self.sources)))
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
                log.exception("Ошибка в очереди ответов")
                await asyncio.sleep(5)

    async def process(self, o: dict) -> None:
        target = self.conn.execute("SELECT * FROM messages WHERE id=?", (o["target_id"],)).fetchone()
        if target is None:
            set_status(self.conn, o["id"], ERROR, "исходное сообщение не найдено в базе (возможно, удалено чисткой)")
            return
        target = dict(target)
        if not (o["text"] or "").strip():
            set_status(self.conn, o["id"], ERROR, "пустой текст")
            return
        try:
            result = await self.send_fn(o, target)
        except Exception as e:
            log.error("Ответ %s не отправлен: %s: %s", o["id"], type(e).__name__, e)
            set_status(self.conn, o["id"], ERROR, f"{type(e).__name__}: {str(e)[:300]}")
            actions.record("reply_error", outbox_id=o["id"], source=o["source"], chat=target["chat_key"],
                           to=target["sender"], error=f"{type(e).__name__}: {str(e)[:300]}")
            return
        set_status(self.conn, o["id"], SENT, result)
        actions.record("reply_sent", outbox_id=o["id"], source=o["source"], chat=target["chat_key"],
                       to=target["sender"], origin=o["origin"], text=o["text"], result=result)
        log.info("Ответ %s отправлен (%s → %s)", o["id"], o["source"], target["sender"])
        try:
            await self.pipe.mark_chat_answered(target["chat_key"], db.now())
        except Exception as e:
            log.error("Статус «отвечено» не проставился: %s", e)
