"""Разовые исправления уже записанных писем. Каждое выполняется один раз (флаг в kv).

- mail_tz: время писем было сдвинуто на смещение пояса сервера (+7 ч): INTERNALDATE
  в местном времени считался UTC. Вычитаем смещение, обновляем «время» в таблице.
- mail_otp: в письмах с одноразовыми кодами код скрывается в БД, в таблице и
  в уже отправленных сообщениях бота; картинки таких писем удаляются.
"""
import json
import logging
import time

import httpx

from . import config, db, otp
from .pipeline import Pipeline

log = logging.getLogger("mail.migrate")


def _local_offset(ts: int) -> int:
    return time.localtime(ts).tm_gmtoff


async def fix_times(pipe: Pipeline, sources: set[str]) -> None:
    conn = pipe.conn
    if db.kv_get(conn, "fix:mail_tz"):
        return
    q = ",".join("?" * len(sources))
    with db.tx(conn):
        rows = conn.execute(f"SELECT id, ts FROM messages WHERE source IN ({q})", tuple(sources)).fetchall()
        for r in rows:
            # сдвиг был на смещение пояса в момент письма: ts_wrong = ts_true + offset
            conn.execute("UPDATE messages SET ts=? WHERE id=?", (r["ts"] - _local_offset(r["ts"]), r["id"]))
        db.kv_set(conn, "fix:mail_tz", db.now())
    log.info("Время писем исправлено: %d строк", len(rows))
    await pipe.sync_rows([r["id"] for r in rows], only={"time"})


async def _edit_bot(bot_ids: list[int], body: str, state: str, notif_id: int) -> None:
    owner = config.OWNER_CHAT_ID
    if not (config.BOT_TOKEN and owner and bot_ids):
        return
    if state in ("pending", "active"):
        markup = {"inline_keyboard": [[{"text": "✅ Прочитал", "callback_data": f"ack:{notif_id}"}]]}
    else:
        markup = {"inline_keyboard": [[{"text": "✓ Прочитано", "callback_data": "noop"}]]}
    url = f"https://api.telegram.org/bot{config.BOT_TOKEN}/editMessageText"
    async with httpx.AsyncClient(timeout=20) as http:
        for mid in bot_ids:
            try:
                await http.post(url, json={"chat_id": owner, "message_id": mid, "text": body[:4000],
                                           "disable_web_page_preview": True, "reply_markup": markup})
            except httpx.HTTPError as e:
                log.warning("Не отредактировалось сообщение бота: %s", type(e).__name__)


async def mask_codes(pipe: Pipeline, sources: set[str]) -> None:
    conn = pipe.conn
    if db.kv_get(conn, "fix:mail_otp"):
        return
    q = ",".join("?" * len(sources))
    found = []
    for r in conn.execute(f"SELECT * FROM messages WHERE source IN ({q})", tuple(sources)).fetchall():
        text = r["text"] or ""
        head, _, body = text.partition("\n")
        subject = head.removeprefix("Тема: ")
        if otp.is_otp(subject, body.lstrip("\n")):
            found.append(r)
    ids = [r["id"] for r in found]
    edits = []
    with db.tx(conn):
        for r in found:
            meta = db.loads(r["meta"], {}) or {}
            if meta.get("subject"):
                meta["subject"] = otp.mask(meta["subject"])
            for p in [r["media_path"], *db.loads(r["frames"], [])]:
                if p:
                    f = config.ROOT / p if not p.startswith("/") else None
                    if f is not None and f.exists():
                        f.unlink()
            conn.execute(
                """UPDATE messages SET text=?, summary=?, reason=?, draft=?, kind='код', meta=?,
                   media_path=NULL, frames='[]' WHERE id=?""",
                (otp.mask(r["text"]), otp.mask(r["summary"]), otp.mask(r["reason"]), otp.mask(r["draft"]),
                 json.dumps(meta, ensure_ascii=False), r["id"]))
        for n in conn.execute("SELECT * FROM notifications").fetchall():
            if set(db.loads(n["message_ids"], [])) & set(ids):
                body = otp.mask(n["body"])
                conn.execute("UPDATE notifications SET body=? WHERE id=?", (body, n["id"]))
                edits.append((db.loads(n["bot_msg_ids"], []), body, n["state"], n["id"]))
        db.kv_set(conn, "fix:mail_otp", db.now())
    log.info("Коды скрыты в %d письмах, сообщений бота к правке: %d", len(ids), sum(len(e[0]) for e in edits))
    if ids:
        await pipe.sync_rows(ids, only={"text", "summary", "reason", "draft", "kind", "media"})
    for e in edits:
        await _edit_bot(*e)


async def run(pipe: Pipeline, sources: set[str]) -> None:
    for fn in (fix_times, mask_codes):
        try:
            await fn(pipe, sources)
        except Exception:
            log.exception("Миграция %s не удалась", fn.__name__)
