"""Replies: logic without UI (the UI is the bot panel, panel.py).

- Reply draft (an outbox record with status draft), text from Gleb or the draft from the sheet,
  preview, confirmation → queue; the collectors send it (outbox.Worker).
- "Outbox" sheet: rows with command "reply" (or empty) and status "confirmed" → queue.
  Column "chat": an "Inbox" row id, a chat key (tg:123, gmail-main:address), a Telegram
  chat id or an email address. Status after that: sending → done / error.
- Sending results go back to the panel as short lines.

The bot sends nothing to third parties.
"""
import asyncio
import logging

from . import actions, db, mail_send, outbox
from .mail_accounts import load_accounts
from .sheets import with_retry

log = logging.getLogger("notifier.replies")

SHEET_POLL = 60
SHEET_DONE, SHEET_ERROR, SHEET_QUEUED = "done", "error", "sending"
SHEET_REPLY_CMDS = {"", "reply"}


class Replies:
    def __init__(self, bot):
        self.bot = bot
        self.conn = bot.conn
        accounts, _ = load_accounts()
        self.mail = {a.name: a for a in accounts}
        self.next_sheet = 0.0

    # ---------- what can be answered ----------
    def target_of_notif(self, notif_id: int):
        n = self.conn.execute("SELECT message_ids, importance FROM notifications WHERE id=?", (notif_id,)).fetchone()
        if not n or not n["importance"]:
            return None
        ids = db.loads(n["message_ids"], [])
        if not ids:
            return None
        return self.conn.execute("SELECT * FROM messages WHERE id=?", (ids[-1],)).fetchone()

    def block(self, row) -> str | None:
        if row is None:
            return "message not found"
        if row["kind"] in outbox.NO_REPLY_KINDS:
            return f"we don't reply to \"{row['kind']}\""
        return outbox.reply_block(row, set(self.mail))

    def replyable(self, notif_id: int) -> bool:
        return self.block(self.target_of_notif(notif_id)) is None

    def can_trash(self, row) -> bool:
        """An email from a configured mailbox: it can be moved to the Trash."""
        return row is not None and row["source"] in self.mail and outbox.is_mail_row(row)

    def row(self, oid):
        r = self.conn.execute("SELECT * FROM outbox WHERE id=?", (oid,)).fetchone()
        return dict(r) if r else None

    def new_draft(self, target) -> int:
        return outbox.create(self.conn, origin="bot", target_id=target["id"], source=target["source"],
                             text="", status=outbox.DRAFT)

    def cancel_if_empty(self, oid) -> None:
        o = self.row(oid) if oid else None
        if o and o["status"] == outbox.DRAFT and not o["text"]:
            outbox.set_status(self.conn, oid, outbox.CANCELLED)

    async def take_draft(self, oid: int) -> str:
        """Draft from the sheet's "draft" column (Gleb may have edited it), otherwise from the DB."""
        o = self.row(oid)
        draft = ""
        if await self.bot.ensure_sheets():
            try:
                draft = await asyncio.to_thread(with_retry, self.bot.sheets.inbox_value, o["target_id"], "draft")
            except Exception as e:
                log.warning("Could not read the draft from the sheet: %s", e)
        if not (draft or "").strip():
            r = self.conn.execute("SELECT draft FROM messages WHERE id=?", (o["target_id"],)).fetchone()
            draft = (r["draft"] if r else "") or ""
        return draft.strip()

    def set_text(self, oid: int, text: str) -> None:
        self.conn.execute("UPDATE outbox SET text=?, preview=NULL, updated_at=? WHERE id=?", (text, db.now(), oid))

    async def build_preview(self, oid: int, budget: int = 3300) -> tuple[str, bool]:
        """(preview text, whether it can be sent). Saves the preview in outbox."""
        o = self.row(oid)
        target = self.conn.execute("SELECT * FROM messages WHERE id=?", (o["target_id"],)).fetchone()
        text = o["text"] or ""
        can_send = bool(text.strip()) and target is not None
        if target is None:
            head = ["⚠️ The original message is already gone from the DB, can't send."]
        elif o["source"] == "telegram":
            head = [f"To: {target['sender']} · Telegram (private chat)"]
            if len(text) > outbox.TG_MAX:
                head.append(f"⚠️ Text is longer than {outbox.TG_MAX} characters: Telegram won't accept it, please shorten.")
                can_send = False
        else:
            acc = self.mail[o["source"]]
            try:
                plan = await asyncio.to_thread(mail_send.plan, acc, dict(target))
                head = mail_send.preview_lines(acc, plan)
                if not acc.smtp_host:
                    can_send = False
            except Exception as e:
                head = [f"⚠️ Could not prepare the email: {type(e).__name__}: {str(e)[:200]}"]
                can_send = False
        body = text
        room = budget - sum(len(h) + 1 for h in head)
        if len(body) > room:
            body = body[:room] + "\n…(only the start is shown, the full text will be sent)"
        preview = "\n".join(["👁 Reply preview", *head, "───────────", body])
        self.conn.execute("UPDATE outbox SET preview=?, updated_at=? WHERE id=?", (preview, db.now(), oid))
        return preview, can_send

    def confirm(self, oid: int) -> bool:
        o = self.row(oid)
        if not o or not (o["text"] or "").strip() or not o["preview"]:
            return False
        ok = outbox.set_status(self.conn, oid, outbox.CONFIRMED, only_from=(outbox.DRAFT,))
        if ok:
            log.info("Reply %s confirmed (%s)", oid, o["source"])
            actions.record("reply_confirmed", outbox_id=oid, source=o["source"], target=o["target_id"],
                           to=self.who(o["target_id"]), text=o["text"])
        return ok

    def cancel(self, oid: int) -> bool:
        return outbox.set_status(self.conn, oid, outbox.CANCELLED, only_from=(outbox.DRAFT,))

    def retry(self, oid: int) -> bool:
        o = self.row(oid)
        if not o or o["origin"] != "bot":
            return False
        ok = outbox.set_status(self.conn, oid, outbox.DRAFT, only_from=(outbox.ERROR,))
        self.conn.execute("UPDATE outbox SET notified=1 WHERE id=?", (oid,))
        return ok

    def who(self, target_id: str) -> str:
        r = self.conn.execute("SELECT sender FROM messages WHERE id=?", (target_id,)).fetchone()
        return r["sender"] if r else target_id

    # ---------- results ----------
    async def sync(self) -> list[tuple[str, int | None]]:
        """Sending results: [(line for the panel, id for "Try again" or None)]; the "Outbox" sheet is updated."""
        out = []
        for o in self.conn.execute(
                "SELECT * FROM outbox WHERE status IN (?,?) AND notified=0 ORDER BY id",
                (outbox.SENT, outbox.ERROR)).fetchall():
            o = dict(o)
            ok = o["status"] == outbox.SENT
            who = self.who(o["target_id"])
            if o["origin"] == "sheet":
                if not await self.bot.ensure_sheets():
                    break
                try:
                    await asyncio.to_thread(with_retry, self.bot.sheets.update_outbox, 2,
                                            {"status": SHEET_DONE if ok else SHEET_ERROR,
                                             "result": o["result"] or ""}, o["sheet_id"])
                except Exception as e:
                    log.error("Result was not written to \"Outbox\": %s", e)
                    break
                where = "Outbox: "
            else:
                where = ""
            if ok:
                out.append((f"✅ {where}Reply sent: {who}", None))
            else:
                out.append((f"❌ {where}Reply not sent ({who}): {o['result']}",
                            o["id"] if o["origin"] == "bot" else None))
            self.conn.execute("UPDATE outbox SET notified=1 WHERE id=?", (o["id"],))
        return out

    # ---------- "Outbox" sheet ----------
    async def poll_sheet(self) -> list[str]:
        loop = asyncio.get_running_loop()
        if loop.time() < self.next_sheet:
            return []
        self.next_sheet = loop.time() + SHEET_POLL
        if not await self.bot.ensure_sheets():
            return []
        sh = self.bot.sheets
        try:
            rows = await asyncio.to_thread(with_retry, sh.outbox_rows)
        except Exception as e:
            log.error("Could not read the \"Outbox\" sheet: %s", e)
            return []
        flashes = []
        for rownum, r in rows:
            if (r.get("status") or "").strip().lower() != "confirmed":
                continue
            if (r.get("command") or "").strip().lower() not in SHEET_REPLY_CMDS:
                continue  # "trash", "unsubscribe": later stages
            try:
                f = await self._sheet_row(sh, rownum, r)
                if f:
                    flashes.append(f)
            except Exception as e:
                log.error("\"Outbox\" row %d was not processed: %s", rownum, e)
        return flashes

    async def _sheet_row(self, sh, rownum: int, r: dict) -> str | None:
        sid = (r.get("id") or "").strip()
        if not sid:
            sid = f"out-{db.now()}-{rownum}"
            await asyncio.to_thread(with_retry, sh.update_outbox, rownum, {"id": sid})
        prev = self.conn.execute("SELECT status, result FROM outbox WHERE sheet_id=?", (sid,)).fetchone()
        if prev:  # already queued: only fix the status in the sheet (protects from sending twice)
            st = {outbox.SENT: SHEET_DONE, outbox.ERROR: SHEET_ERROR}.get(prev["status"], SHEET_QUEUED)
            await asyncio.to_thread(with_retry, sh.update_outbox, rownum,
                                    {"status": st, "result": prev["result"] or ""}, sid)
            return None
        text = (r.get("text") or "").strip()
        source = (r.get("source") or "").strip().lower()
        target = outbox.resolve_target(self.conn, r.get("chat") or "", source)
        err = None
        if not text:
            err = "empty text"
        elif target is None:
            err = "chat not found in the inbox (we only write to existing chats)"
        elif source and source != target["source"]:
            err = f"source \"{source}\" does not match the chat source \"{target['source']}\""
        else:
            err = outbox.reply_block(target, set(self.mail))
            if not err and target["source"] == "telegram" and len(text) > outbox.TG_MAX:
                err = f"text is longer than {outbox.TG_MAX} characters"
        if err:
            log.warning("Outbox %s: %s", sid, err)
            await asyncio.to_thread(with_retry, sh.update_outbox, rownum,
                                    {"status": SHEET_ERROR, "result": err}, sid)
            return f"❌ Outbox, row {sid}: {err}"
        outbox.create(self.conn, origin="sheet", sheet_id=sid, target_id=target["id"],
                      source=target["source"], text=text, status=outbox.CONFIRMED)
        actions.record("reply_confirmed", origin="sheet", sheet_id=sid, source=target["source"],
                       target=target["id"], to=target["sender"], text=text)
        log.info("Outbox %s → queue (%s, %s)", sid, target["source"], target["sender"])
        await asyncio.to_thread(with_retry, sh.update_outbox, rownum,
                                {"status": SHEET_QUEUED, "result": f"queued: {target['sender']}"}, sid)
        return f"⏳ Outbox: reply for {target['sender']} queued"
