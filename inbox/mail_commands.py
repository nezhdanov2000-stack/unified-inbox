"""Mail commands from the "Outbox" sheet (runs in the mail collector, inbox-mail).

Commands: "trash", "read", "move" (folder in the "text" column), "archive".
Only rows with status "confirmed" are taken. Russian words in "command"/"status" are mapped
to these by sheets.outbox_rows. A confirmed row with an unknown command gets "error". The "chat" column holds:
- an "Inbox" row id (gmail-main:1:6412): one email, done right away;
- a Message-ID (<...@...>): one email in the mailbox INBOX, done right away;
- an IMAP search (FROM duolingo.com BEFORE 01-Jan-2026): mailbox in the "source" column
  or as a prefix "gmail-main: FROM ...". First we only count: "result" gets the
  number of emails and examples, status "awaiting confirmation". The action runs only after
  a second "confirmed", and only on the emails found during the count.

Nothing is deleted for good (see mail_actions). Row state lives in kv (mailcmd:<id>).
"""
import asyncio
import hashlib
import json
import logging
import re

from . import db, mail_actions as A
from .mail_accounts import Account
from .sheets import with_retry

log = logging.getLogger("mail.commands")

POLL = 60
CONFIRMED, WAITING, RUNNING = "confirmed", "awaiting confirmation", "running"
DONE, ERROR = "done", "error"
COMMANDS = {
    "trash": A.TRASH_CMD, "delete": A.TRASH_CMD,
    "read": A.READ_CMD,
    "move": A.MOVE_CMD,
    "archive": A.ARCHIVE_CMD,
}
REPLY_CMDS = {"", "reply"}  # same as bot_replies.SHEET_REPLY_CMDS
KNOWN = ["trash", "delete", "read", "move", "archive", "reply"]
VERB = {A.TRASH_CMD: "trash", A.READ_CMD: "read", A.MOVE_CMD: "move", A.ARCHIVE_CMD: "archive"}
# status of the "Inbox" row after the action (closes it in the panel)
ROW_STATUS = {A.TRASH_CMD: "trashed", A.READ_CMD: "seen", A.MOVE_CMD: "seen", A.ARCHIVE_CMD: "seen"}
CLOSED = ("answered", "seen", "trashed")


def letters(n: int) -> str:
    return f"{n} email" if n == 1 else f"{n} emails"


class BadRow(Exception):
    pass


class Commands:
    def __init__(self, pipe, accounts: list[Account]):
        self.pipe, self.conn = pipe, pipe.conn
        self.acc = {a.name: a for a in accounts}

    # ---------- row parsing ----------
    def parse(self, r: dict) -> dict:
        """→ {action, arg, mode: row|msgid|search, account, ...}. BadRow means an error in the row."""
        action = COMMANDS[(r.get("command") or "").strip().lower()]
        arg = (r.get("text") or "").strip()
        chat = " ".join((r.get("chat") or "").split())
        src = (r.get("source") or "").strip().lower()
        if not chat:
            raise BadRow("empty \"chat\" column: need a row id, a Message-ID or an IMAP search")
        if action == A.MOVE_CMD and not arg:
            raise BadRow("for \"move\" put the folder in the \"text\" column")
        row = self.conn.execute("SELECT * FROM messages WHERE id=?", (chat,)).fetchone()
        if row is not None:
            meta = db.loads(row["meta"], {}) or {}
            if row["source"] not in self.acc or not meta.get("uid"):
                raise BadRow(f"row {chat} is not an email ({row['source']}); mail commands work only for mailboxes")
            if src and src != row["source"]:
                raise BadRow(f"source \"{src}\" does not match the row's mailbox \"{row['source']}\"")
            return dict(action=action, arg=arg, mode="row", account=row["source"], row_id=chat,
                        folder=meta.get("folder") or self.acc[row["source"]].folder,
                        uidvalidity=meta.get("uidvalidity"), uid=meta.get("uid"),
                        message_id=meta.get("message_id"))
        m = re.match(r"^([a-z0-9_-]+)\s*:\s*(.+)$", chat, re.I)
        if m and m.group(1).lower() in self.acc:  # "gmail-main: FROM ..."
            if src and src != m.group(1).lower():
                raise BadRow(f"mailbox in \"chat\" ({m.group(1)}) and in \"source\" ({src}) differ")
            src, chat = m.group(1).lower(), m.group(2).strip()
        if src and src not in self.acc:
            raise BadRow(f"mailbox \"{src}\" not found; available: {', '.join(sorted(self.acc))}")
        if re.fullmatch(r"<?[^\s<>@]+@[^\s<>@]+>?", chat):
            mid = chat if chat.startswith("<") else f"<{chat.strip('<>')}>"
            return dict(action=action, arg=arg, mode="msgid", account=src or None, message_id=mid)
        if not src:
            raise BadRow("for an IMAP search, give the mailbox: the \"source\" column or \"gmail-main: FROM ...\"")
        return dict(action=action, arg=arg, mode="search", account=src, query=chat)

    @staticmethod
    def sig(r: dict) -> str:
        key = [(r.get(k) or "").strip() for k in ("command", "source", "chat", "text")]
        return hashlib.sha1(json.dumps(key, ensure_ascii=False).encode()).hexdigest()[:16]

    def state(self, sid: str) -> dict | None:
        return db.loads(db.kv_get(self.conn, f"mailcmd:{sid}"), None)

    def save(self, sid: str, st: dict) -> None:
        db.kv_set(self.conn, f"mailcmd:{sid}", json.dumps(st, ensure_ascii=False))

    # ---------- loop ----------
    async def run(self) -> None:
        log.info("Mail commands from \"Outbox\": checking every %d s", POLL)
        await asyncio.sleep(10)
        while True:
            try:
                await self.poll()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Mail commands: polling error")
            await asyncio.sleep(POLL)

    async def poll(self) -> None:
        sh = await self.pipe._sheets()
        if sh is None:
            return
        rows = await asyncio.to_thread(with_retry, sh.outbox_rows)
        for rownum, r in rows:
            if (r.get("status") or "").strip().lower() != CONFIRMED:
                continue
            cmd = (r.get("command") or "").strip().lower()
            if cmd in REPLY_CMDS:
                continue  # replies are handled by the bot (bot_replies.py)
            if cmd not in COMMANDS:
                await self.unknown(sh, rownum, r, cmd)
                continue
            try:
                await self.row(sh, rownum, r)
            except Exception as e:
                log.error("\"Outbox\", row %d: %s: %s", rownum, type(e).__name__, e)

    async def unknown(self, sh, rownum: int, r: dict, cmd: str) -> None:
        """A confirmed row with a command nobody runs: say so in "result" instead of skipping it silently."""
        sid = (r.get("id") or "").strip()
        msg = (f"unknown command \"{cmd}\"; use one of: " + ", ".join(KNOWN)
               + " (Russian works too: \"в корзину\", \"прочитать\", \"в архив\", \"переместить\", \"ответ\")")
        log.warning("\"Outbox\", row %d: %s", rownum, msg)
        await asyncio.to_thread(with_retry, sh.update_outbox, rownum, {"status": ERROR, "result": msg}, sid or None)

    async def write(self, sh, rownum: int, sid: str, status: str, result: str) -> None:
        await asyncio.to_thread(with_retry, sh.update_outbox, rownum,
                                {"status": status, "result": result[:45000]}, sid)

    async def row(self, sh, rownum: int, r: dict) -> None:
        sid = (r.get("id") or "").strip()
        if not sid:
            sid = f"mail-{db.now()}-{rownum}"
            await asyncio.to_thread(with_retry, sh.update_outbox, rownum, {"id": sid})
        sig = self.sig(r)
        st = self.state(sid)
        if st and st.get("sig") == sig and st.get("stage") in ("done", "error", "running"):
            # already done (status was not written to the sheet): don't repeat
            if st["stage"] == "running":
                st.update(stage="error", result="interrupted by a restart: check the mailbox and create the row again")
                self.save(sid, st)
            await self.write(sh, rownum, sid, DONE if st["stage"] == "done" else ERROR, st.get("result", ""))
            return
        try:
            cmd = self.parse(r)
        except BadRow as e:
            self.save(sid, {"sig": sig, "stage": "error", "result": str(e)})
            await self.write(sh, rownum, sid, ERROR, str(e))
            return
        if cmd["mode"] == "search":
            if st and st.get("sig") == sig and st.get("stage") == "waiting":
                await self.execute(sh, rownum, sid, sig, cmd, st)  # second "confirmed"
            else:
                await self.count(sh, rownum, sid, sig, cmd)
            return
        await self.execute(sh, rownum, sid, sig, cmd, await self.locate(cmd))

    # ---------- search / count ----------
    async def locate(self, cmd: dict) -> dict:
        """One email ("Inbox" row or Message-ID) → {account, folder, uidvalidity, uids}."""
        if cmd["mode"] == "row":
            acc = self.acc[cmd["account"]]
            if cmd.get("uidvalidity") and cmd.get("uid"):
                return dict(account=acc.name, folder=cmd["folder"], uidvalidity=int(cmd["uidvalidity"]),
                            uids=[int(cmd["uid"])], what=cmd["row_id"])
        names = [cmd["account"]] if cmd.get("account") else sorted(self.acc)
        hits = []
        for name in names:
            try:
                f = await asyncio.to_thread(A.find_message_id, self.acc[name], cmd["message_id"],
                                            cmd.get("folder"))
            except Exception as e:
                log.warning("%s: Message-ID search failed: %s", name, e)
                continue
            if f.uids:
                hits.append((name, f))
        if not hits:
            return dict(error="no email with this Message-ID in the mailbox INBOXes")
        if len(hits) > 1:
            return dict(error="the email is in several mailboxes ("
                        + ", ".join(n for n, _ in hits) + "): put the mailbox in the \"source\" column")
        name, f = hits[0]
        return dict(account=name, folder=f.folder, uidvalidity=f.uidvalidity, uids=f.uids,
                    what=(f.samples[0] if f.samples else cmd["message_id"]))

    async def count(self, sh, rownum: int, sid: str, sig: str, cmd: dict) -> None:
        acc = self.acc[cmd["account"]]
        try:
            f = await asyncio.to_thread(A.search, acc, cmd["query"])
        except Exception as e:
            msg = f"search failed: {type(e).__name__}: {str(e)[:300]}"
            self.save(sid, {"sig": sig, "stage": "error", "result": msg})
            await self.write(sh, rownum, sid, ERROR, msg)
            return
        if not f.uids:
            msg = f"{acc.name}, \"{f.folder}\": nothing found"
            self.save(sid, {"sig": sig, "stage": "done", "result": msg})
            await self.write(sh, rownum, sid, DONE, msg)
            return
        verb = VERB[cmd["action"]] + (f" \"{cmd['arg']}\"" if cmd["action"] == A.MOVE_CMD else "")
        lines = [f"Found {letters(len(f.uids))} in {acc.name}, \"{f.folder}\". Latest:"]
        lines += [f"• {s}" for s in f.samples]
        lines.append(f"To run \"{verb}\" on these emails, set the status to \"confirmed\" again.")
        # sheet first, then state: if the sheet write fails, a repeated "confirmed" won't act blindly
        await self.write(sh, rownum, sid, WAITING, "\n".join(lines))
        self.save(sid, {"sig": sig, "stage": "waiting", "account": acc.name, "folder": f.folder,
                        "uidvalidity": f.uidvalidity, "uids": f.uids, "counted_at": db.now()})
        log.info("\"Outbox\" %s: found %d (%s), awaiting confirmation", sid, len(f.uids), acc.name)

    # ---------- execution ----------
    async def execute(self, sh, rownum: int, sid: str, sig: str, cmd: dict, loc: dict) -> None:
        if loc.get("error"):
            self.save(sid, {"sig": sig, "stage": "error", "result": loc["error"]})
            await self.write(sh, rownum, sid, ERROR, loc["error"])
            return
        acc = self.acc[loc["account"]]
        self.save(sid, {**loc, "sig": sig, "stage": "running"})
        await self.write(sh, rownum, sid, RUNNING, "")
        try:
            done, dest = await asyncio.to_thread(A.apply, acc, cmd["action"], loc["folder"],
                                                 loc["uidvalidity"], loc["uids"], cmd["arg"])
        except A.PartialMove as e:
            msg = (f"{acc.name}: {letters(len(e.moved))} → \"{e.dest}\", {letters(len(e.failed))} not moved"
                   f" ({e.error[:200]}). Create the row again to retry the rest: the search finds only what is left.")
            log.error("\"Outbox\" %s: %s", sid, msg)
            self.save(sid, {"sig": sig, "stage": "error", "result": msg})
            await self.write(sh, rownum, sid, ERROR, msg)
            await self.close_rows(acc.name, loc["folder"], loc["uidvalidity"], e.moved, ROW_STATUS[cmd["action"]])
            return
        except Exception as e:
            msg = f"{type(e).__name__}: {str(e)[:300]}"
            log.error("\"Outbox\" %s: %s", sid, msg)
            self.save(sid, {"sig": sig, "stage": "error", "result": msg})
            await self.write(sh, rownum, sid, ERROR, msg)
            return
        n, total = len(done), len(loc["uids"])
        if not done:
            msg = f"{acc.name}: the emails are no longer in \"{loc['folder']}\" (moved or deleted earlier)"
        elif cmd["action"] == A.READ_CMD:
            msg = f"{acc.name}: marked as read: {letters(n)}"
        else:
            msg = f"{acc.name}: {letters(n)} → \"{dest}\""
        if done and n < total:
            msg += f" ({total - n} more were no longer in the folder)"
        self.save(sid, {"sig": sig, "stage": "done", "result": msg})
        await self.write(sh, rownum, sid, DONE, msg)
        log.info("\"Outbox\" %s: %s", sid, msg)
        await self.close_rows(acc.name, loc["folder"], loc["uidvalidity"], done, ROW_STATUS[cmd["action"]])

    async def close_rows(self, source: str, folder: str, uidvalidity: int, uids: list[int], status: str) -> None:
        """Set a new status on the "Inbox" rows of these emails (they leave the panel) and close notifications."""
        if not uids:
            return
        ids = []
        for r in self.conn.execute(
                "SELECT id, status, meta FROM messages WHERE source=?", (source,)).fetchall():
            m = db.loads(r["meta"], {}) or {}
            if (m.get("uid") in uids and str(m.get("uidvalidity")) == str(uidvalidity)
                    and (m.get("folder") or folder) == folder and r["status"] != status
                    and not (status == "seen" and r["status"] in CLOSED)):
                ids.append(r["id"])
        if not ids:
            return
        with db.tx(self.conn):
            self.conn.execute(f"UPDATE messages SET status=? WHERE id IN ({','.join('?' * len(ids))})",
                              (status, *ids))
            for n in self.conn.execute(
                    "SELECT id, message_ids FROM notifications WHERE state IN ('pending','active','digest')").fetchall():
                mids = db.loads(n["message_ids"], [])
                if not mids or not set(mids) & set(ids):
                    continue
                q = ",".join("?" * len(mids))
                open_ = self.conn.execute(f"SELECT COUNT(*) FROM messages WHERE id IN ({q}) AND status NOT IN (?,?,?)",
                                          (*mids, *CLOSED)).fetchone()[0]
                if not open_:
                    self.conn.execute("UPDATE notifications SET state='done', next_at=NULL WHERE id=?", (n["id"],))
        sh = await self.pipe._sheets()
        if sh is not None:
            try:
                await asyncio.to_thread(with_retry, sh.set_status, ids, status)
            except Exception as e:
                log.error("Status \"%s\" was not written to the sheet: %s", status, e)
