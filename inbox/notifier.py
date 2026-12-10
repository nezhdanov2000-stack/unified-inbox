"""Notification bot (Telegram Bot API, long polling): a single panel message (panel.py).

- New incoming message: the old panel is deleted and a new one is sent. Importance 3–5 with sound,
  1–2 silent (disable_notification).
- Importance 5: the panel is re-sent the same way every URGENT_REPEAT_SECONDS (3 min)
  until "👁" is pressed. Importance 3–4: one reminder after NORMAL_REMINDER_SECONDS (1 h).
- Evening digest at DIGEST_TIME: also a re-sent panel with the day's summary on top.
- "👁 Read" sets status "seen" in the DB and in the "Inbox" sheet; answered
  ("answered") and read items disappear from the panel.
- Replies (Telegram and email): ✍️ / 📝 on a row → preview in the panel → "Send".
  Plus rows of the "Outbox" sheet with status "confirmed". See bot_replies.py.
- Service warnings from collectors (alerts.py) appear as a "⚠️" line at the top of the panel.

The bot answers only the owner (OWNER_CHAT_ID). The bot itself sends nothing to third parties:
confirmed replies are sent by the collectors (outbox queue).
Run: .venv/bin/python -m inbox.notifier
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

SEEN = "seen"
EXCHANGE_FLUSH_SECONDS = 60       # our "Exchange" and "Contacts" rows → sheet
EXCHANGE_READ_SECONDS = 15 * 60   # rows from Daily Tracker (payment_reminder) ← sheet
CLEANUP_KEY = "panel_cleanup_v1"


class Bot:
    def __init__(self):
        if not config.BOT_TOKEN:
            log.error("BOT_TOKEN is not set in .env")
            sys.exit(2)
        self.api = f"https://api.telegram.org/bot{config.BOT_TOKEN}/"
        # the token is in the URL: don't let httpx log URLs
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
                log.error("Google Sheet is unavailable: %s", e)
                return False
        return True

    # ---------- Bot API ----------
    async def call(self, method: str, **params):
        try:
            r = await self.http.post(self.api + method, json=params)
        except httpx.HTTPError as e:
            raise RuntimeError(f"{method}: network: {type(e).__name__}") from None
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

    # ---------- new items and repeats ----------
    def dispatch(self) -> bool | None:
        """What arrived and what is due for a repeat. True: panel with sound, False: silent, None: nothing."""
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
            if n["state"] == "digest":  # importance 1–2: into the panel silently
                self.conn.execute("UPDATE notifications SET sends=1, next_at=NULL WHERE id=?", (n["id"],))
                sound = sound or False
                new.append(n)
                continue
            if imp >= 5:
                next_at = now + config.URGENT_REPEAT_SECONDS
            elif n["state"] == "pending":
                next_at = now + config.NORMAL_REMINDER_SECONDS
            else:
                next_at = None  # 3–4: one reminder
            (new if n["state"] == "pending" else rep).append(n)
            self.conn.execute(
                "UPDATE notifications SET state='active', sends=sends+1, next_at=? "
                "WHERE id=? AND state IN ('pending','active')", (next_at, n["id"]))
            sound = True
        if sound is None:
            return None
        self.panel.st["flash"] = []  # the panel is sent again: on top only the reason why
        if new:
            self.panel.flash("🔔 New: " + ", ".join(self._who(n) for n in new[:4])
                             + (f" and {len(new) - 4} more" if len(new) > 4 else ""))
        if rep:
            self.panel.flash("🔁 Not read: " + ", ".join(self._who(n) for n in rep[:4]))
        log.info("Panel: new %d, repeats %d, sound: %s", len(new), len(rep), sound)
        return sound

    def _who(self, n) -> str:
        ids = db.loads(n["message_ids"], [])
        r = self.conn.execute("SELECT sender FROM messages WHERE id=?", (ids[-1],)).fetchone() if ids else None
        return short_name(r["sender"]) if r else "?"

    # ---------- evening digest (in the panel) ----------
    def _digest_due(self) -> bool:
        hh, mm = (int(x) for x in config.DIGEST_TIME.split(":"))
        now = datetime.now()
        if now < now.replace(hour=hh, minute=mm, second=0, microsecond=0):
            return False
        return db.kv_get(self.conn, "digest_last_date") != now.strftime("%Y-%m-%d")

    def digest_text(self) -> str:
        since = int((datetime.now() - timedelta(days=1)).timestamp())
        c = self.conn
        # bank notifications (bank.py) are not counted in the digest
        got = c.execute("SELECT COUNT(*) FROM messages WHERE created_at>=? AND IFNULL(kind,'')!=?",
                        (since, BANK)).fetchone()[0]
        answered = c.execute("SELECT COUNT(*) FROM messages WHERE created_at>=? AND status='answered' "
                             "AND IFNULL(kind,'')!=?", (since, BANK)).fetchone()[0]
        sent = c.execute("SELECT COUNT(*) FROM outbox WHERE status='sent' AND sent_at>=?", (since,)).fetchone()[0]
        cnt = [0, 0, 0]
        for i in self.panel.items():
            cnt[group_of(i.imp)] += 1
        return (f"🗒 Daily summary: received {got}, answered {answered} (from here {sent}). "
                f"Waiting: 🔴 {cnt[0]} · 🟡 {cnt[1]} · ⚪ {cnt[2]}")

    def digest(self, force: bool = False) -> bool:
        if not force and not self._digest_due():
            return False
        db.kv_set(self.conn, "digest_last_date", datetime.now().strftime("%Y-%m-%d"))
        if self.panel.st["view"] not in ("reply", "preview"):
            self.panel.go_home()
        self.panel.st["flash"] = [self.digest_text()]
        log.info("Evening digest in the panel")
        return True

    # ---------- "Read" ----------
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
                        f"UPDATE messages SET status=? WHERE id IN ({','.join('?' * len(ids))}) AND status='new'",
                        [SEEN, *ids])
                n += 1
        if n:
            log.info("Notifications marked read: %d", n)
            asyncio.create_task(self.sync_seen())
        return n

    def sync_answered(self) -> bool:
        """The reply was already sent (pipeline.mark_answered): close the notifications, the row leaves the panel."""
        n = self.conn.execute("UPDATE notifications SET state='done', next_at=NULL WHERE state='answered'").rowcount
        if n:
            log.info("Closed as answered: %d", n)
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
                log.error("Status \"seen\" was not written to the sheet: %s", e)
                return

    def new_alerts(self) -> bool:
        return self.conn.execute("UPDATE alerts SET shown=1 WHERE shown=0 AND dismissed=0").rowcount > 0

    # ---------- one scheduler tick ----------
    async def tick(self) -> None:
        p = self.panel
        async with p.lock:
            sound = self.dispatch()
            changed = self.sync_answered()
            if pending.expire(self.conn):  # proposed with no answer for 7 days → dropped
                changed = True
            for line in exchange.follow_outbox(self.conn):  # payment reminder sent → done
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

    # ---------- incoming updates ----------
    async def handle(self, upd: dict) -> None:
        if "callback_query" in upd:
            cq = upd["callback_query"]
            if cq["from"]["id"] != self.owner:
                await self.call("answerCallbackQuery", callback_query_id=cq["id"])
                return
            data = cq.get("data", "")
            if data.startswith("p:"):
                await self.panel.on_callback(data, cq)
            else:  # buttons from old notifications
                await self.call("answerCallbackQuery", callback_query_id=cq["id"], text="Outdated: everything is in the panel")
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
                                text=f"Your id: {uid}. Put it into .env as OWNER_CHAT_ID and restart the bot.")
            return  # we don't answer strangers
        # only the panel stays in the chat: Gleb's messages are removed once read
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
            ne = c.execute("SELECT COUNT(*) FROM messages WHERE eval_status='pending'").fetchone()[0]
            q = c.execute("SELECT COUNT(*) FROM outbox WHERE status IN (?,?)",
                          (outbox.CONFIRMED, outbox.SENDING)).fetchone()[0]
            async with p.lock:
                p.st["flash"] = [f"ℹ️ Not evaluated: {ne} · replies queued for sending: {q}"]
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
                        log.exception("Error while handling an update")
            except RuntimeError as e:
                log.warning("getUpdates: %s", e)
                await asyncio.sleep(5)

    # ---------- "Exchange" sheet (Daily Tracker) ----------
    @staticmethod
    def _in_thread(fn, *args):
        """Own SQLite connection in the thread: the bot's connection must not be passed to another thread."""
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
                log.info("Exchange: taken from DT %d: %s", len(taken), ", ".join(taken))
        # to the sheet: "taken" right away so DT does not wait for the draft
        n = await asyncio.to_thread(self._in_thread, lambda c: with_retry(exchange.flush, c, self.sheets))
        if n:
            log.info("Exchange: rows written to the sheet: %d", n)
        for ex in [r for r in exchange.reminders(self.conn) if r["draft"] is None]:
            try:
                await exchange.make_draft(self.conn, ex)
                self._exchange_new = True
                log.info("Exchange: reminder draft %s is ready", ex["id"])
            except Exception as e:
                log.error("Reminder draft %s failed: %s", ex["id"], e)

    async def exchange_loop(self) -> None:
        last_read = 0.0
        while True:
            try:
                read_dt = db.now() - last_read >= EXCHANGE_READ_SECONDS
                await self.exchange_once(read_dt)
                if read_dt:
                    last_read = db.now()
            except Exception as e:
                log.error("Exchange: %s: %s", type(e).__name__, str(e)[:300])
            await asyncio.sleep(EXCHANGE_FLUSH_SECONDS)

    async def schedule_loop(self) -> None:
        while True:
            try:
                if self.owner:
                    await self.tick()
                elif not self._warned_no_owner:
                    log.warning("No recipient known: set OWNER_CHAT_ID or start the collector")
                    self._warned_no_owner = True
            except Exception:
                log.exception("Error in the notification loop")
            await asyncio.sleep(5)

    # ---------- switch to the panel: remove old messages ----------
    async def cleanup_old(self) -> None:
        """Once: remove from the chat everything sent before the panel (notifications, digests, service messages).

        The Bot API does not return chat history, so all ids below the panel are deleted in batches
        (deleteMessages skips missing ones). Telegram does not allow deleting messages older than 48 h:
        for known ones (notifications, previews) the text is replaced with "—" and the buttons are removed.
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
            try:  # still exists but can't be deleted (older than 48 h)
                await self.call("editMessageText", chat_id=self.owner, message_id=mid, text="—",
                                reply_markup={"inline_keyboard": []})
                left += 1
            except RuntimeError:
                pass  # already deleted in a batch
        db.kv_set(self.conn, CLEANUP_KEY, db.now())
        log.info("Old messages removed (id < %d); older than 48 h, replaced with \"—\": %d", top, left)

    async def run(self) -> None:
        me = await self.call("getMe")
        log.info("Bot @%s started, owner: %s", me["username"], self.owner or "not set")
        await self.cleanup_old()
        if self.owner and self.panel.st.get("msg_id"):
            async with self.panel.lock:  # new bot version: redraw the panel right away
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
