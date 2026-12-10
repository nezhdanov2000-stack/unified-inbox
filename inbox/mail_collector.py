"""Mail collector: IMAP IDLE for each mailbox from MAIL_ACCOUNTS (see mail_accounts.py).

- The folder is opened read-only (EXAMINE), emails are read with BODY.PEEK:
  nothing is marked as read, moved or deleted.
- Stores UIDVALIDITY and the last processed UID; on the first run
  old emails are skipped.
- Email kind: "bank" (Sber text messages forwarded to himself with subject SBER; K PLUS from KBank):
  no Claude, importance 1, status "seen", no notification (bank.py); "promo" (Gmail: Promotions/Social): no Claude call, importance 1,
  goes to the daily digest; "newsletter" (List-Unsubscribe/List-Id/Precedence):
  evaluated by Claude with a hint; everything else is "email".
- Then the shared pipeline: row in "Inbox" → debounce by sender →
  claude -p → notification.
- Replies confirmed by Gleb (outbox queue) go out via SMTP of the mailbox
  the email came to (mail_send.py).
- Mail commands from the "Outbox" sheet ("trash", "read", "move",
  "archive"): only with status "confirmed"; searches only after a second one (mail_commands.py).

Run: .venv/bin/python -m inbox.mail_collector [--check]
"""
import argparse
import asyncio
import logging
import signal
import socket
import ssl
import sys
import threading
import time
from datetime import datetime

import re
from datetime import timedelta

from imapclient.imapclient import SENT as SENT_FOLDER
from imapclient import IMAPClient, SocketTimeout
from imapclient.exceptions import IMAPClientError, LoginError

from . import bank, config, db, mail_commands, mail_migrations, mail_send, otp, outbox
from .mail_accounts import Account, load_accounts
from .mail_parse import IMG_EXT, ParsedMail, parse
from .pipeline import Incoming, Pipeline

log = logging.getLogger("mail")

IDLE_RESTART = 9 * 60          # reopen IDLE before Gmail/NAT timeouts
FULL_FETCH_MAX = 15 * 1024 * 1024
PARTIAL_BYTES = 1024 * 1024    # for huge emails take only the first megabyte
PROMO_QUERY = "category:promotions OR category:social"
# Separate TCP connect timeout: one of imap.mail.ru's DNS addresses does not answer;
# with the shared 60 s timeout every connection waited a minute before trying the second address.
TIMEOUT = SocketTimeout(connect=10, read=60)
SENT_POLL = 5 * 60             # how often to check Sent (replies → "answered")
SENT_LOOKBACK_DAYS = 3         # on the first run: replies from the last days
_MSGID = re.compile(r"<[^<>\s]+>")


def _ts(idate) -> int:
    """INTERNALDATE -> unix time. IMAPClient returns local time without a zone (normalise_times):
    a naive datetime is local time, not UTC (this used to cause a +7 h shift)."""
    if isinstance(idate, datetime):
        return int(idate.timestamp())
    return int(time.time())


def _otp_preset(subject: str) -> dict:
    return {"importance": 2, "summary": f"Email with a one-time code: {subject}"[:300],
            "reason": "one-time code (hidden), not evaluated by Claude"}


def _promo_preset(pm: ParsedMail, category: str) -> dict:
    return {"importance": 1, "summary": pm.subject[:300],
            "reason": f"promo (Gmail: {category}), not evaluated by Claude"}


class Mailbox(threading.Thread):
    def __init__(self, acc: Account, pipe: Pipeline, loop: asyncio.AbstractEventLoop, stop: threading.Event,
                 own_addrs: set[str] = frozenset()):
        super().__init__(name=f"mail-{acc.name}", daemon=True)
        self.acc, self.pipe, self.loop, self.stop = acc, pipe, loop, stop
        self.own_addrs = set(own_addrs) or {acc.user.lower()}  # own mailboxes: forwarded Sber text messages
        self.log = logging.getLogger(f"mail.{acc.name}")
        self.conn = None  # own SQLite session: connections can't be shared between threads
        self.sent_folder: str | None = None
        self.next_sent = 0.0

    # ---------- state ----------
    def _kv(self, k, default=None):
        return db.kv_get(self.conn, f"mail:{self.acc.name}:{k}", default)

    def _kv_set(self, k, v):
        db.kv_set(self.conn, f"mail:{self.acc.name}:{k}", v)

    # ---------- lifecycle ----------
    def run(self):
        self.conn = db.connect()
        delay = 10
        while not self.stop.is_set():
            try:
                self.session()
                delay = 10
            except LoginError as e:
                # wrong password: don't hammer, Google temporarily blocks sign-in
                self.log.error("Mailbox login refused (%s). Check the login and app password. Retrying in 30 min.",
                               str(e)[:200])
                self.stop.wait(1800)
            except (IMAPClientError, OSError, socket.error, ssl.SSLError, TimeoutError) as e:
                self.log.warning("Connection lost: %s: %s. Reconnecting in %d s",
                                 type(e).__name__, str(e)[:200], delay)
                self.stop.wait(delay)
                delay = min(delay * 2, 300)
            except Exception:
                self.log.exception("Unexpected error, reconnecting in %d s", delay)
                self.stop.wait(delay)
                delay = min(delay * 2, 300)

    def connect(self) -> IMAPClient:
        c = IMAPClient(self.acc.host, port=self.acc.port, ssl=True, timeout=TIMEOUT)
        c.login(self.acc.user, self.acc.password)
        return c

    def session(self):
        with self.connect() as c:
            info = c.select_folder(self.acc.folder, readonly=True)
            uidvalidity = int(info[b"UIDVALIDITY"])
            uidnext = int(info.get(b"UIDNEXT", 0)) or (max(c.search(["ALL"]) or [0]) + 1)
            if str(uidvalidity) != self._kv("uidvalidity"):
                if self._kv("uidvalidity"):
                    self.log.warning("UIDVALIDITY changed: starting over, old emails are left alone")
                self._kv_set("uidvalidity", uidvalidity)
                self._kv_set("last_uid", uidnext - 1)
                self.log.info("First run: skipping old emails, starting from UID %d", uidnext - 1)
            if not c.has_capability("IDLE"):
                raise IMAPClientError("server does not support IDLE")
            self.sent_folder = self.find_sent(c)
            self.log.info("Connected to %s/%s, waiting for emails (IDLE); checking replies in %s", self.acc.host,
                          self.acc.folder, self.sent_folder or "— (Sent folder not found)")

            while not self.stop.is_set():
                if self.sent_folder and time.monotonic() >= self.next_sent:
                    self.check_sent(c)
                    self.next_sent = time.monotonic() + SENT_POLL
                self.fetch_new(c, uidvalidity)
                c.idle()
                started = time.monotonic()
                try:
                    while (not self.stop.is_set() and time.monotonic() - started < IDLE_RESTART
                           and not (self.sent_folder and time.monotonic() >= self.next_sent)):
                        resp = c.idle_check(timeout=30)
                        if any(len(r) > 1 and r[1] == b"EXISTS" for r in resp):
                            break
                finally:
                    c.idle_done()

    # ---------- new emails ----------
    def fetch_new(self, c: IMAPClient, uidvalidity: int):
        last = int(self._kv("last_uid", 0))
        uids = sorted(u for u in c.search(["UID", f"{last + 1}:*"]) if u > last)
        if not uids:
            return
        self.log.info("New emails: %d", len(uids))
        for i in range(0, len(uids), 20):
            chunk = uids[i:i + 20]
            items = ["RFC822.SIZE", "INTERNALDATE"]
            if self.acc.is_gmail:
                items += ["X-GM-MSGID", "X-GM-THRID"]
            meta = c.fetch(chunk, items)
            promo = set()
            if self.acc.is_gmail:
                try:
                    promo = set(c.search(["UID", f"{chunk[0]}:{chunk[-1]}", "X-GM-RAW", PROMO_QUERY]))
                except IMAPClientError as e:
                    self.log.warning("Could not get Gmail categories: %s", e)
            for uid in chunk:
                if uid not in meta:
                    continue
                self.handle(c, uid, uidvalidity, meta[uid], uid in promo)
                self._kv_set("last_uid", uid)

    def handle(self, c: IMAPClient, uid: int, uidvalidity: int, m: dict, is_promo: bool):
        size = int(m.get(b"RFC822.SIZE", 0))
        if size <= FULL_FETCH_MAX:
            raw = c.fetch([uid], ["BODY.PEEK[]"])[uid].get(b"BODY[]") or b""
        else:
            resp = c.fetch([uid], [f"BODY.PEEK[]<0.{PARTIAL_BYTES}>"])[uid]
            raw = next((v for k, v in resp.items() if k.startswith(b"BODY[]")), b"")
        ts = _ts(m.get(b"INTERNALDATE"))

        try:
            pm = parse(raw, collect_images=not is_promo)
        except Exception as e:
            self.log.exception("Could not parse email UID %d", uid)
            pm = ParsedMail(from_name="", from_addr="?", subject="(could not parse the email)",
                            body=f"[parse error: {type(e).__name__}]", message_id="",
                            list_unsubscribe="", list_unsubscribe_post="", is_bulk=False, bulk_reason="")

        kind = "promo" if is_promo else ("newsletter" if pm.is_bulk else "email")
        bank_name = bank.detect(pm.from_addr, pm.subject, self.own_addrs)
        is_code = otp.is_otp(pm.subject, pm.body)
        if is_code:
            # the code must not reach the sheet, Claude or the bot; images are not kept either
            pm.subject, pm.body, pm.images = otp.mask(pm.subject), otp.mask(pm.body), []
            kind = "code"
        if bank_name:
            pm.images = []
            kind = bank.KIND
        images = self.save_images(uid, ts, pm)
        notes = []
        if pm.attachments:
            notes.append("[attachments: " + "; ".join(pm.attachments[:10]) + "]")
        if size > FULL_FETCH_MAX:
            notes.append(f"[email {size // (1024 * 1024)} MB, only the beginning was read]")

        text = f"Subject: {pm.subject}"
        if pm.body:
            text += f"\n\n{pm.body}"
        inc = Incoming(
            id=f"{self.acc.name}:{uidvalidity}:{uid}",
            source=self.acc.name,
            chat_key=f"{self.acc.name}:{pm.from_addr}",
            msg_id=uid,
            sender=pm.sender,
            text=text,
            ts=ts,
            kind=kind,
            media_kind="email" if (notes or images) else None,
            media_text=" ".join(notes) or None,
            media_path=images[0] if images else None,
            frames=images,
            meta={
                "subject": pm.subject, "from": pm.from_addr, "message_id": pm.message_id,
                "uid": uid, "uidvalidity": uidvalidity, "folder": self.acc.folder,
                "gm_msgid": m.get(b"X-GM-MSGID"), "gm_thrid": m.get(b"X-GM-THRID"),
                "list_unsubscribe": pm.list_unsubscribe, "list_unsubscribe_post": pm.list_unsubscribe_post,
                "bulk_reason": pm.bulk_reason,
                **({"invite": pm.invite} if pm.invite else {}),
            },
            preset=(bank.preset(bank_name, pm.subject) if bank_name else
                    _otp_preset(pm.subject) if is_code else
                    _promo_preset(pm, "Promotions/Social") if is_promo and not config.MAIL_EVALUATE_PROMO else None),
        )
        fut = asyncio.run_coroutine_threadsafe(self.pipe.ingest(inc), self.loop)
        fut.result(timeout=180)

    # ---------- Sent: replies ----------
    def find_sent(self, c: IMAPClient) -> str | None:
        if self.acc.sent_folder:
            return self.acc.sent_folder
        try:
            return c.find_special_folder(SENT_FOLDER)
        except IMAPClientError as e:
            self.log.warning("Sent folder not found: %s", e)
            return None

    def check_sent(self, c: IMAPClient) -> None:
        """New emails in Sent → mark "answered" by In-Reply-To/References.

        The folder is opened read-only, emails are read with BODY.PEEK (headers only).
        At the end the main folder is selected again.
        """
        try:
            info = c.select_folder(self.sent_folder, readonly=True)
            uidvalidity = str(info[b"UIDVALIDITY"])
            last = int(self._kv("sent_last_uid", 0))
            if uidvalidity != self._kv("sent_uidvalidity"):
                # first run: start from the current end of the folder + replies from the last days
                uidnext = int(info.get(b"UIDNEXT", 0)) or (max(c.search(["ALL"]) or [0]) + 1)
                last = uidnext - 1
                since = (datetime.now() - timedelta(days=SENT_LOOKBACK_DAYS)).date()
                uids = sorted(c.search(["SINCE", since]))
                self._kv_set("sent_uidvalidity", uidvalidity)
                self._kv_set("sent_last_uid", last)
            else:
                uids = sorted(u for u in c.search(["UID", f"{last + 1}:*"]) if u > last)
            refs: set[str] = set()
            for i in range(0, len(uids), 100):
                chunk = uids[i:i + 100]
                for data in c.fetch(chunk, ["BODY.PEEK[HEADER.FIELDS (IN-REPLY-TO REFERENCES)]"]).values():
                    raw = next((v for k, v in data.items() if k.startswith(b"BODY[HEADER")), b"") or b""
                    refs.update(_MSGID.findall(raw.decode("utf-8", "replace")))
            if uids:
                self._kv_set("sent_last_uid", max(uids[-1], last))
        finally:
            c.select_folder(self.acc.folder, readonly=True)
        if not refs:
            return
        q = ",".join("?" * len(refs))
        ids = [r[0] for r in self.conn.execute(
            f"SELECT id FROM messages WHERE source=? AND json_extract(meta, '$.message_id') IN ({q})",
            (self.acc.name, *refs))]
        if ids:
            fut = asyncio.run_coroutine_threadsafe(self.pipe.mark_answered(ids), self.loop)
            fut.result(timeout=180)

    def save_images(self, uid: int, ts: int, pm: ParsedMail) -> list[str]:
        if not pm.images:
            return []
        folder = config.MEDIA_DIR / datetime.fromtimestamp(ts).strftime("%Y-%m-%d")
        folder.mkdir(parents=True, exist_ok=True)
        out = []
        for i, (ctype, data) in enumerate(pm.images, 1):
            p = folder / f"{self.acc.name}_{uid}_{i}{IMG_EXT[ctype]}"
            p.write_bytes(data)
            out.append(str(p.relative_to(config.ROOT)) if p.is_relative_to(config.ROOT) else str(p))
        return out


def check(accounts: list[Account]) -> int:
    """Login check: login, folder, IDLE, number of emails. Writes nothing."""
    ok = True
    for acc in accounts:
        try:
            with IMAPClient(acc.host, port=acc.port, ssl=True, timeout=TIMEOUT) as c:
                c.login(acc.user, acc.password)
                info = c.select_folder(acc.folder, readonly=True)
                print(f"{acc.name}: login OK, {acc.folder}: {info[b'EXISTS']} emails, "
                      f"IDLE: {'yes' if c.has_capability('IDLE') else 'NO'}")
        except LoginError as e:
            ok = False
            print(f"{acc.name}: LOGIN REFUSED — {str(e)[:200]}")
        except Exception as e:
            ok = False
            print(f"{acc.name}: error — {type(e).__name__}: {str(e)[:200]}")
    return 0 if ok else 1


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true", help="only check login to the mailboxes")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, stream=sys.stdout, format="%(levelname)s %(name)s: %(message)s")
    logging.getLogger("imapclient").setLevel(logging.WARNING)

    accounts, errors = load_accounts()
    for e in errors:
        log.error("Mailbox skipped — %s", e)
    if not accounts:
        log.error("No mailbox is configured (MAIL_ACCOUNTS and mailbox variables in .env)")
        sys.exit(2)
    if args.check:
        sys.exit(check(accounts))

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    stop = threading.Event()
    pipe = Pipeline({a.name for a in accounts})

    async def run():
        await pipe._sheets()
        await mail_migrations.run(pipe, {a.name for a in accounts})  # before the mailboxes: new emails already get the right time
        own = {a.user.strip().lower() for a in accounts}
        workers = [Mailbox(a, pipe, loop, stop, own) for a in accounts]
        for w in workers:
            w.start()
        log.info("Mail: started %d mailboxes (%s)", len(workers), ", ".join(a.name for a in accounts))
        by_name = {a.name: a for a in accounts}

        async def send_reply(o: dict, target: dict) -> str:
            return await asyncio.to_thread(mail_send.send, by_name[o["source"]], target, o["text"])

        asyncio.create_task(outbox.Worker(pipe, set(by_name), send_reply).run())
        asyncio.create_task(mail_commands.Commands(pipe, accounts).run())
        pipe.resume()
        await pipe.retry_loop()

    task = loop.create_task(run())

    def shutdown():
        stop.set()
        task.cancel()

    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, shutdown)
    try:
        loop.run_until_complete(task)
    except asyncio.CancelledError:
        pass


if __name__ == "__main__":
    main()
