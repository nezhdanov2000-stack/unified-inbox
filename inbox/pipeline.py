"""Shared pipeline for all collectors: row → sheet → debounce → evaluation → notification.

A collector (Telegram, mail, WhatsApp, LINE) only turns incoming data into
an `Incoming` record and calls `ingest()`. Everything else is the same:
  1. write to the local DB and right away a row in "Inbox" (evaluation: "pending");
  2. debounce by `chat_key`: several messages in a row → one claude -p call;
  3. the result updates the same rows, and a notification is created for the bot;
  4. on error the row stays "pending" and is retried every RETRY_INTERVAL.

Each process serves only its own sources (`sources`), so that
two services do not evaluate the same rows.
"""
import asyncio
import json
import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import Awaitable, Callable

from . import config, db
from . import meeting as mtg
from . import exchange, pending
from .evaluator import evaluate
from .sheets import TEXT_LIMIT, Sheets, with_retry

log = logging.getLogger("pipeline")

NOT_EVALUATED = "pending"
EVALUATED = "evaluated"
ANSWERED = "answered"
# notification for rows that were already answered: no repeats or digest needed,
# the bot removes the button and moves it to done
NOTIF_ANSWERED = "answered"


@dataclass
class Incoming:
    id: str                 # unique: tg:<chat>:<msg>, gmail-main:<uidvalidity>:<uid>
    source: str             # telegram / gmail-main / ...
    chat_key: str           # used for debounce and grouping into one call
    sender: str
    text: str
    ts: int
    chat_id: int = 0
    msg_id: int = 0
    kind: str | None = None          # personal / email / newsletter / promo
    media_kind: str | None = None
    media_text: str | None = None
    media_path: str | None = None
    frames: list[str] = field(default_factory=list)
    meta: dict = field(default_factory=dict)
    # if set, Claude is not called (e.g. promo): {importance, summary, reason};
    # optional: status (set right away, e.g. "seen"), notify=False means no notification, panel or digest
    preset: dict | None = None


ContextFn = Callable[[str, list[dict]], Awaitable[list[str]]]


def lesson_str(lesson) -> str:
    if not lesson:
        return ""
    if isinstance(lesson, str):
        lesson = db.loads(lesson, {})
    parts = [lesson.get("student"), lesson.get("datetime"), lesson.get("note")]
    return " · ".join(p for p in parts if p)


def row_fields(r) -> dict:
    """DB row -> fields of the "Inbox" sheet."""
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
        "kind": r["kind"],
        **meeting_fields(r),
    }


def meeting_fields(r) -> dict:
    """Columns "meeting", "options", "meeting analysis"."""
    keys = r.keys() if hasattr(r, "keys") else r
    data = db.loads(r["meeting"], None) if "meeting" in keys else None
    if not data:
        return {"meeting": mtg.NO_MEETING if r["eval_status"] == EVALUATED else "",
                "meeting_options": "", "meeting_analysis": ""}
    a = data.get("analysis") or {}
    return {"meeting": a.get("status") or "unclear",
            "meeting_options": json.dumps(a.get("options") or [], ensure_ascii=False),
            "meeting_analysis": mtg.analysis_text(data.get("meeting") or {}, a)}


class Pipeline:
    def __init__(self, sources: set[str], context_fn: ContextFn | None = None, claude_parallel: int = 2):
        self.conn = db.connect()
        self.sources = set(sources)
        self.context_fn = context_fn
        self.sheets: Sheets | None = None
        self.timers: dict[str, asyncio.Task] = {}
        self.first_seen: dict[str, float] = {}
        self.processing: dict[str, int] = {}
        self.chat_locks: dict[str, asyncio.Lock] = {}
        self.claude_sem = asyncio.Semaphore(claude_parallel)

    def _src_sql(self) -> tuple[str, list[str]]:
        return f"source IN ({','.join('?' * len(self.sources))})", sorted(self.sources)

    # ---------- sheet ----------
    async def _sheets(self) -> Sheets | None:
        if self.sheets is None:
            try:
                self.sheets = await asyncio.to_thread(Sheets)
            except Exception as e:
                log.error("Google Sheet is unavailable: %s", e)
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
                fields.pop("status", None)  # status is changed by the bot and Gleb
            try:
                await asyncio.to_thread(with_retry, s.upsert_inbox, fields)
                self.conn.execute("UPDATE messages SET sheet_synced=1 WHERE id=?", (mid,))
            except Exception as e:
                log.error("Failed to write to the sheet %s: %s", mid, e)

    # ---------- intake ----------
    def exists(self, msg_id: str) -> bool:
        return self.conn.execute("SELECT 1 FROM messages WHERE id=?", (msg_id,)).fetchone() is not None

    async def ingest(self, m: Incoming, *, schedule: bool = True) -> bool:
        """Stores the message and a sheet row. False if it already exists."""
        if m.source not in self.sources:
            raise ValueError(f"source {m.source} is not served by this pipeline")
        p = m.preset or {}
        with db.tx(self.conn):
            cur = self.conn.execute(
                """INSERT OR IGNORE INTO messages(id, source, chat_id, msg_id, chat_key, sender, text, ts, kind,
                   media_kind, media_text, media_path, frames, meta, eval_status, importance, summary, reason,
                   topic, category, status, created_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (m.id, m.source, m.chat_id, m.msg_id, m.chat_key, m.sender, m.text, m.ts, m.kind,
                 m.media_kind, m.media_text, m.media_path, json.dumps(m.frames),
                 json.dumps(m.meta, ensure_ascii=False) if m.meta else None,
                 EVALUATED if p else NOT_EVALUATED, p.get("importance"), p.get("summary"), p.get("reason"),
                 p.get("topic"), p.get("category") or ("other" if p else None),
                 p.get("status") or "new", db.now()),
            )
            if cur.rowcount == 0:
                return False
            if p and p.get("notify", True):
                row = dict(self.conn.execute("SELECT * FROM messages WHERE id=?", (m.id,)).fetchone())
                self.add_notification([row], {"importance": p["importance"], "summary": p.get("summary", ""),
                                              "reason": p.get("reason", ""), "lesson": None, "draft": None})
        log.info("New %s from %s (%s)%s", m.id, m.sender, m.kind or m.media_kind or "text",
                 f" — no evaluation: {p.get('reason')}" if p else "")
        await self.sync_rows([m.id])
        if schedule and not p:
            self.schedule(m.chat_key)
        return True

    async def update_media(self, msg_id: str, media_path, media_text, frames) -> None:
        self.conn.execute("UPDATE messages SET media_path=?, media_text=?, frames=? WHERE id=?",
                          (media_path, media_text, json.dumps(frames or []), msg_id))
        await self.sync_rows([msg_id], only={"text", "media"})

    def begin_processing(self, chat_key: str) -> None:
        self.processing[chat_key] = self.processing.get(chat_key, 0) + 1

    def end_processing(self, chat_key: str) -> None:
        self.processing[chat_key] = max(0, self.processing.get(chat_key, 0) - 1)

    # ---------- debounce ----------
    def schedule(self, chat_key: str, delay: float | None = None) -> None:
        loop = asyncio.get_running_loop()
        first = self.first_seen.setdefault(chat_key, loop.time())
        if delay is None:
            delay = min(config.DEBOUNCE_SECONDS, max(0.0, first + config.DEBOUNCE_MAX_WAIT - loop.time()))
        t = self.timers.get(chat_key)
        if t and not t.done():
            t.cancel()
        self.timers[chat_key] = asyncio.create_task(self._fire(chat_key, delay))

    async def _fire(self, chat_key: str, delay: float) -> None:
        try:
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            return
        if self.processing.get(chat_key):
            self.timers[chat_key] = asyncio.create_task(self._fire(chat_key, 2))
            return
        self.first_seen.pop(chat_key, None)
        await self.evaluate_chat(chat_key)

    # ---------- evaluation ----------
    async def evaluate_chat(self, chat_key: str) -> None:
        lock = self.chat_locks.setdefault(chat_key, asyncio.Lock())
        async with lock:
            rows = [dict(r) for r in self.conn.execute(
                "SELECT * FROM messages WHERE chat_key=? AND eval_status=? ORDER BY ts, msg_id LIMIT 20",
                (chat_key, NOT_EVALUATED),
            )]
            if not rows:
                return
            ids = [r["id"] for r in rows]
            context: list[str] = []
            if self.context_fn:
                try:
                    context = await self.context_fn(chat_key, rows)
                except Exception as e:
                    log.warning("No context for %s: %s", chat_key, e)
            pend = pending.open_for_chat(self.conn, chat_key)
            try:
                async with self.claude_sem:
                    res = await evaluate(rows[-1]["sender"], rows, context,
                                         pending.context_for_model(pend) if pend else None)
            except Exception as e:
                self.conn.execute(
                    f"UPDATE messages SET eval_attempts=eval_attempts+1 WHERE id IN ({','.join('?' * len(ids))})", ids)
                log.error("Evaluation failed for %s (%d msgs): %s", chat_key, len(ids), e)
                return

            if pend and res.get("pending_choice"):
                agreed = pending.choose(self.conn, pend["id"], res["pending_choice"])
                if agreed:  # the other side confirmed a slot: panel shows "Add to calendar?"
                    res["importance"] = max(res["importance"], 3)
                    res["summary"] = f"✅ Confirmed {pending.slot_str(agreed['slot'])}. {res['summary']}"[:500]
                    log.info("Meeting %s: slot confirmed %s", chat_key, pending.slot_str(agreed["slot"]))
            meeting_json = None
            if res.get("meeting") and res["meeting"].get("action") == "cancel":
                analysis = mtg.cancel_analysis(res["meeting"])
                res["importance"] = max(res["importance"], 3)
                meeting_json = json.dumps({"meeting": res["meeting"], "analysis": analysis}, ensure_ascii=False)
            elif res.get("meeting"):
                analysis = await self.analyze_meeting(chat_key, rows, res["meeting"])
                res["importance"] = max(res["importance"], 3)  # a meeting is at least "medium"
                res["draft"] = mtg.draft_of(analysis) or res["draft"]
                meeting_json = json.dumps({"meeting": res["meeting"], "analysis": analysis}, ensure_ascii=False)

            with db.tx(self.conn):
                for mid in ids:
                    self.conn.execute(
                        """UPDATE messages SET eval_status=?, importance=?, summary=?, reason=?,
                           lesson=?, draft=?, topic=?, category=?, meeting=? WHERE id=?""",
                        (EVALUATED, res["importance"], res["summary"], res["reason"],
                         json.dumps(res["lesson"], ensure_ascii=False) if res["lesson"] else None,
                         res["draft"], res.get("topic"), res.get("category"), meeting_json, mid),
                    )
                self.add_notification(rows, res)
            if res.get("payment_claim"):  # "I paid" → payment_claimed row in "Exchange"
                try:
                    exchange.payment_claimed(self.conn, rows[-1], res["payment_claim"], res.get("summary") or "")
                except Exception as e:
                    log.error("Failed to create payment_claimed row: %s", e)
            log.info("Evaluated %s: importance %s — %s", ids, res["importance"], res["summary"])
            await self.sync_rows(ids, only={"importance", "reason", "summary", "lesson", "draft", "eval",
                                            "meeting", "meeting_options", "meeting_analysis"})

    async def analyze_meeting(self, chat_key: str, rows: list[dict], meeting: dict) -> dict:
        """Calendar check + a second Sonnet call. An error does not block evaluation: status "unclear"."""
        try:
            async with self.claude_sem:
                a = await mtg.analyze(rows, meeting)
            log.info("Meeting %s: %s, %d options", chat_key, a["status"], len(a["options"]))
            return a
        except Exception as e:
            log.error("Meeting analysis failed for %s: %s", chat_key, e)
            return mtg.failed(e)

    def add_notification(self, rows: list[dict], res: dict) -> None:
        imp = res["importance"]
        icon = {5: "🔴", 4: "🟠", 3: "🟡", 2: "⚪", 1: "⚪"}[imp]
        last = rows[-1]
        kind = f" · {last['kind']}" if last.get("kind") in ("newsletter", "promo") else ""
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
        body = [f"{icon} {imp} · {last['source']}{kind} · {last['sender']}", res["summary"] or ""]
        if quote:
            body += ["", f'"{quote}"']
        body += ["", f"Why: {res['reason']}"]
        if res.get("lesson"):
            body.append(f"📅 Lesson: {lesson_str(res['lesson'])}")
        if res.get("draft"):
            body += ["", f"✍️ Draft (not sent automatically):\n{res['draft']}"]
        state = "pending" if imp >= 3 else "digest"
        ids = [r["id"] for r in rows]
        answered = self.conn.execute(
            f"SELECT COUNT(*) FROM messages WHERE id IN ({','.join('?' * len(ids))}) AND status=?",
            (*ids, ANSWERED)).fetchone()[0]
        if answered == len(ids):
            state = NOTIF_ANSWERED  # Gleb replied before the evaluation finished
        self.conn.execute(
            "INSERT INTO notifications(message_ids, importance, body, state, next_at, created_at) VALUES(?,?,?,?,?,?)",
            (json.dumps([r["id"] for r in rows]), imp, "\n".join(body), state, db.now(), db.now()),
        )

    # ---------- "answered" ----------
    async def mark_answered(self, ids: list[str]) -> list[str]:
        """Sets "answered" on rows and stops repeats of their notifications. Returns changed ids."""
        if not ids:
            return []
        q = ",".join("?" * len(ids))
        changed = [r[0] for r in self.conn.execute(
            f"SELECT id FROM messages WHERE id IN ({q}) AND status!=?", (*ids, ANSWERED))]
        if not changed:
            return []
        with db.tx(self.conn):
            self.conn.execute(f"UPDATE messages SET status=? WHERE id IN ({','.join('?' * len(changed))})",
                              (ANSWERED, *changed))
            ch = set(changed)
            for n in self.conn.execute(
                    "SELECT id, message_ids FROM notifications WHERE state IN ('pending','active','digest') "
                    "AND importance>0").fetchall():
                if ch & set(db.loads(n["message_ids"], [])):
                    self.conn.execute("UPDATE notifications SET state=?, next_at=NULL WHERE id=?",
                                      (NOTIF_ANSWERED, n["id"]))
        log.info("Answered: %s", changed)
        s = await self._sheets()
        if s is not None:
            try:
                await asyncio.to_thread(with_retry, s.set_status, changed, ANSWERED)
            except Exception as e:
                log.error("Failed to write \"answered\" status to the sheet: %s", e)
        return changed

    async def mark_chat_answered(self, chat_key: str, until_ts: int) -> list[str]:
        """Gleb wrote in the chat: everything incoming there up to now is "answered"."""
        ids = [r[0] for r in self.conn.execute(
            "SELECT id FROM messages WHERE chat_key=? AND ts<=? AND status!=?", (chat_key, until_ts, ANSWERED))]
        return await self.mark_answered(ids)

    # ---------- background ----------
    def resume(self) -> None:
        """Queue whatever was left unevaluated since the last run."""
        where, args = self._src_sql()
        for (key,) in self.conn.execute(
                f"SELECT DISTINCT chat_key FROM messages WHERE eval_status=? AND {where}", (NOT_EVALUATED, *args)):
            if key:
                self.schedule(key, delay=5)

    async def retry_loop(self) -> None:
        where, args = self._src_sql()
        while True:
            await asyncio.sleep(config.RETRY_INTERVAL)
            try:
                keys = [r[0] for r in self.conn.execute(
                    f"SELECT DISTINCT chat_key FROM messages WHERE eval_status=? AND created_at < ? AND {where}",
                    (NOT_EVALUATED, db.now() - 60, *args))]
                for key in keys:
                    t = self.timers.get(key)
                    if not key or (t and not t.done()) or self.processing.get(key):
                        continue
                    log.info("Re-evaluating %s", key)
                    await self.evaluate_chat(key)
                unsynced = [r[0] for r in self.conn.execute(
                    f"SELECT id FROM messages WHERE sheet_synced=0 AND {where} ORDER BY created_at LIMIT 50", args)]
                if unsynced:
                    log.info("Sending %d pending rows to the sheet", len(unsynced))
                    await self.sync_rows(unsynced)
            except Exception:
                log.exception("Error in the retry loop")
