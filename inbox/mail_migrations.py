"""One-off fixes of emails already stored. Each runs once (flag in kv).

- mail_tz: email times were shifted by the server time zone offset (+7 h): INTERNALDATE
  in local time was treated as UTC. Subtract the offset and update "time" in the sheet.
- mail_otp: in emails with one-time codes, the code is hidden in the DB, in the sheet and
  in bot messages already sent; images of such emails are deleted.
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
            # the shift was the zone offset at the email's time: ts_wrong = ts_true + offset
            conn.execute("UPDATE messages SET ts=? WHERE id=?", (r["ts"] - _local_offset(r["ts"]), r["id"]))
        db.kv_set(conn, "fix:mail_tz", db.now())
    log.info("Email times fixed: %d rows", len(rows))
    await pipe.sync_rows([r["id"] for r in rows], only={"time"})


async def _edit_bot(bot_ids: list[int], body: str, state: str, notif_id: int) -> None:
    owner = config.OWNER_CHAT_ID
    if not (config.BOT_TOKEN and owner and bot_ids):
        return
    if state in ("pending", "active"):
        markup = {"inline_keyboard": [[{"text": "✅ Read", "callback_data": f"ack:{notif_id}"}]]}
    else:
        markup = {"inline_keyboard": [[{"text": "✓ Read", "callback_data": "noop"}]]}
    url = f"https://api.telegram.org/bot{config.BOT_TOKEN}/editMessageText"
    async with httpx.AsyncClient(timeout=20) as http:
        for mid in bot_ids:
            try:
                await http.post(url, json={"chat_id": owner, "message_id": mid, "text": body[:4000],
                                           "disable_web_page_preview": True, "reply_markup": markup})
            except httpx.HTTPError as e:
                log.warning("Could not edit bot message: %s", type(e).__name__)


async def mask_codes(pipe: Pipeline, sources: set[str]) -> None:
    conn = pipe.conn
    if db.kv_get(conn, "fix:mail_otp"):
        return
    q = ",".join("?" * len(sources))
    found = []
    for r in conn.execute(f"SELECT * FROM messages WHERE source IN ({q})", tuple(sources)).fetchall():
        text = r["text"] or ""
        head, _, body = text.partition("\n")
        subject = head.removeprefix("Тема: ").removeprefix("Subject: ")  # old rows have the Russian prefix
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
                """UPDATE messages SET text=?, summary=?, reason=?, draft=?, kind='code', meta=?,
                   media_path=NULL, frames='[]' WHERE id=?""",
                (otp.mask(r["text"]), otp.mask(r["summary"]), otp.mask(r["reason"]), otp.mask(r["draft"]),
                 json.dumps(meta, ensure_ascii=False), r["id"]))
        for n in conn.execute("SELECT * FROM notifications").fetchall():
            if set(db.loads(n["message_ids"], [])) & set(ids):
                body = otp.mask(n["body"])
                conn.execute("UPDATE notifications SET body=? WHERE id=?", (body, n["id"]))
                edits.append((db.loads(n["bot_msg_ids"], []), body, n["state"], n["id"]))
        db.kv_set(conn, "fix:mail_otp", db.now())
    log.info("Codes hidden in %d emails, bot messages to edit: %d", len(ids), sum(len(e[0]) for e in edits))
    if ids:
        await pipe.sync_rows(ids, only={"text", "summary", "reason", "draft", "kind", "media"})
    for e in edits:
        await _edit_bot(*e)


async def run(pipe: Pipeline, sources: set[str]) -> None:
    for fn in (fix_times, mask_codes):
        try:
            await fn(pipe, sources)
        except Exception:
            log.exception("Migration %s failed", fn.__name__)
