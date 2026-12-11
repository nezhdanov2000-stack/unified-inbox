""""Exchange" sheet — the bridge to the Daily Tracker (DT) project, and the "Contacts" sheet.

Exchange rows in both directions first live in the local `exchange` table (SQLite);
only inbox-notifier writes them to the Google Sheet (flush): this way rows from different
services do not get mixed up, and SQLite hands out the NN number in the id.

From us (UI), status new — then DT picks them up:
- lesson_added / lesson_moved / lesson_cancelled — after a calendar action (pending.execute);
- payment_claimed — the evaluator saw "I paid" (payment_claim field).
From DT: payment_reminder ("summary" holds the amount owed and the number of lessons). Every 15 minutes
the notifier takes rows with status new → taken; Sonnet writes a reminder draft in the student's language;
the panel shows "Send / Edit / Not needed". Sent → done, "Not needed" → rejected.

"Contacts": whose chat this is (student / parent / other), one question per chat in the panel.
"""
import logging
import re
from datetime import datetime

from . import actions, db, gcal
from .sheets import CONTACTS, EXCHANGE

log = logging.getLogger("exchange")

UI, DT = "UI", "DT"
NEW, TAKEN, DONE, REJECTED = "new", "taken", "done", "rejected"
LESSON_TYPES = {"create": "lesson_added", "move": "lesson_moved", "delete": "lesson_cancelled"}
PAYMENT_CLAIMED, PAYMENT_REMINDER = "payment_claimed", "payment_reminder"
DT_TYPES = {PAYMENT_REMINDER}
ROLES = ("student", "parent", "other")
TS_FMT = "%Y-%m-%d %H:%M"

# sheet column -> exchange table field
COLS = {"id": "id", "created": "created_at", "from": "origin", "type": "type", "Student ID": "student_id",
        "who": "who", "summary": "summary", "lesson date": "lesson_date", "source message": "source_msg",
        "status": "status", "result": "result", "processed": "processed_at"}
CONTACT_COLS = {"source": "source", "chat/address": "chat_key", "name": "name", "Student ID": "student_id",
                "role": "role"}


def _ts(v) -> str:
    return datetime.fromtimestamp(v).strftime(TS_FMT) if v else ""


def get(conn, ex_id: str) -> dict | None:
    r = conn.execute("SELECT * FROM exchange WHERE id=?", (ex_id,)).fetchone()
    return dict(r) if r else None


# ---------- rows from us ----------
def next_id(conn, prefix: str = "U", day: datetime | None = None) -> str:
    """U-YYYYMMDD-NN; the daily counter in SQLite is shared by all services."""
    d = (day or datetime.now()).strftime("%Y%m%d")
    with db.tx(conn):
        k = f"exchange_seq:{prefix}-{d}"
        n = int(db.kv_get(conn, k, 0) or 0) + 1
        db.kv_set(conn, k, n)
    return f"{prefix}-{d}-{n:02d}"


def add_ui(conn, type_: str, *, student_id=None, who=None, summary=None, lesson_date=None,
           source_msg=None) -> str:
    ex_id = next_id(conn)
    conn.execute(
        """INSERT INTO exchange(id, created_at, origin, type, student_id, who, summary, lesson_date, source_msg,
           status, synced) VALUES(?,?,?,?,?,?,?,?,?,?,0)""",
        (ex_id, db.now(), UI, type_, student_id, who, (summary or "")[:500], lesson_date, source_msg, NEW))
    actions.record("exchange_add", id=ex_id, type=type_, student_id=student_id, who=who, summary=summary,
                   lesson_date=lesson_date, source_msg=source_msg)
    log.info("Exchange: %s %s %s", ex_id, type_, summary)
    return ex_id


def lesson_event(conn, op: str, p: dict, pl: dict) -> str | None:
    """After a lesson is written to the calendar (pending.execute): lesson_added / moved / cancelled."""
    if not pl.get("lesson") or op not in LESSON_TYPES:
        return None
    if op == "delete":
        when = pl.get("from") or ""
        day = (p.get("original") or {}).get("date")
        summary = f"{pl['title']}: lesson cancelled {when} (Bangkok)"
    else:
        s = datetime.fromisoformat(pl["start"]).astimezone(gcal.TZ)
        day = s.strftime("%Y-%m-%d")
        slot = f"{gcal.fmt(s)}–{datetime.fromisoformat(pl['end']).astimezone(gcal.TZ):%H:%M}"
        summary = (f"{pl['title']}: {pl.get('from')} → {slot} (Bangkok)" if op == "move"
                   else f"{pl['title']}: lesson {slot} (Bangkok)")
    return add_ui(conn, LESSON_TYPES[op], student_id=p.get("student_id"), who=p.get("who"), summary=summary,
                  lesson_date=day, source_msg=p.get("message_id"))


def payment_claimed(conn, msg: dict, claim: dict, summary: str = "") -> str | None:
    """The student says they paid. Once per message."""
    if not claim or not claim.get("detected"):
        return None
    if conn.execute("SELECT 1 FROM exchange WHERE type=? AND source_msg=?", (PAYMENT_CLAIMED, msg["id"])).fetchone():
        return None
    c = contact(conn, msg["chat_key"])
    amount = claim.get("amount")
    money = " ".join(x for x in (_num(amount), claim.get("currency") or "") if x) or "amount not stated"
    text = f"Reports payment: {money}" + (f". {summary}" if summary else "")
    return add_ui(conn, PAYMENT_CLAIMED, student_id=c["student_id"] if c else None,
                  who=msg.get("sender"), summary=text, source_msg=msg["id"])


def _num(v) -> str:
    if v is None:
        return ""
    return str(int(v)) if isinstance(v, (int, float)) and float(v).is_integer() else str(v)


# ---------- rows from DT ----------
def take_dt(conn, sheet_rows: list[tuple[int, dict]]) -> list[str]:
    """DT rows with status new → taken (locally; goes to the sheet on flush). -> new ids."""
    taken = []
    for _, r in sheet_rows:
        ex_id = (r.get("id") or "").strip()
        if (r.get("from") or "").strip().upper() != DT or (r.get("status") or "").strip().lower() != NEW:
            continue
        if not ex_id or (r.get("type") or "").strip() not in DT_TYPES or get(conn, ex_id):
            continue
        conn.execute(
            """INSERT INTO exchange(id, created_at, origin, type, student_id, who, summary, lesson_date, source_msg,
               status, synced) VALUES(?,?,?,?,?,?,?,?,?,?,0)""",
            (ex_id, db.now(), DT, r["type"].strip(), (r.get("Student ID") or "").strip() or None,
             r.get("who") or None, r.get("summary") or "", r.get("lesson date") or None,
             r.get("source message") or None, TAKEN))
        actions.record("exchange_taken", id=ex_id, type=r["type"], student_id=r.get("Student ID"),
                       summary=r.get("summary"))
        taken.append(ex_id)
    return taken


def set_status(conn, ex_id: str, status: str, result: str | None = None) -> None:
    conn.execute("UPDATE exchange SET status=?, result=?, processed_at=?, synced=0 WHERE id=?",
                 (status, (result or "")[:500], db.now(), ex_id))
    actions.record("exchange_" + status, id=ex_id, result=result)


def reminders(conn) -> list[dict]:
    """Payment reminders waiting for Gleb's decision (for the panel)."""
    return [dict(r) for r in conn.execute(
        "SELECT * FROM exchange WHERE origin=? AND type=? AND status=? ORDER BY created_at",
        (DT, PAYMENT_REMINDER, TAKEN))]


def follow_outbox(conn) -> list[str]:
    """What happened to sent reminders: sent → done, cancelled → waits for a decision again. -> lines for the panel."""
    lines = []
    for r in conn.execute("SELECT e.id, e.who, o.status, o.result FROM exchange e JOIN outbox o ON o.id=e.outbox_id "
                          "WHERE e.origin=? AND e.status=?", (DT, TAKEN)).fetchall():
        if r["status"] == "sent":
            set_status(conn, r["id"], DONE, r["result"] or "sent")
            lines.append(f"💸 Payment reminder sent: {r['who'] or r['id']}")
        elif r["status"] == "cancelled":
            conn.execute("UPDATE exchange SET outbox_id=NULL WHERE id=?", (r["id"],))
        elif r["status"] == "error":
            conn.execute("UPDATE exchange SET outbox_id=NULL, result=? WHERE id=?",
                         (f"send error: {(r['result'] or '')[:300]}", r["id"]))
            lines.append(f"❌ Reminder was not sent: {r['who'] or r['id']}")
    return lines


def student_name(student_id: str | None) -> str | None:
    if not student_id:
        return None
    try:
        return next((s["name"] for s in gcal.students() if s["id"] == student_id), None)
    except Exception:
        return None


def reminder_chat(conn, student_id: str | None):
    """Latest personal chat with this student (from "Contacts"): a messages row or None."""
    if not student_id:
        return None
    keys = [r["chat_key"] for r in conn.execute(
        "SELECT chat_key FROM contacts WHERE student_id=? AND role IN ('student','parent')", (student_id,))]
    if not keys:
        return None
    q = ",".join("?" * len(keys))
    return conn.execute(f"SELECT * FROM messages WHERE chat_key IN ({q}) ORDER BY ts DESC LIMIT 1", keys).fetchone()


REMINDER_SCHEMA = {
    "type": "object",
    "properties": {"language": {"type": "string"}, "text": {"type": "string"}},
    "required": ["language", "text"],
}
REMINDER_PROMPT = """You help Gleb, a tutor, write a short polite reminder to a student (or their parent)
about paying for lessons. Write in the language of your conversation with this person (see the examples below);
if there are no examples, write in Russian. Warm tone, no pressure and no apologies; state the amount and the number
of lessons exactly as in the data, do not make anything up (no payment details, no deadlines). 2–4 sentences, no signature.
Return language (the name of the language) and text (the ready message text)."""


async def make_draft(conn, ex: dict) -> str:
    """Reminder draft (Sonnet). Saves it to exchange.draft and chat_key."""
    from .evaluator import run_claude
    target = reminder_chat(conn, ex.get("student_id"))
    name = student_name(ex.get("student_id")) or ex.get("who") or "student"
    lines = [f"Student: {name}", f"Data from the tracker (amount owed, number of lessons): {ex.get('summary') or ''}"]
    if target is not None:
        lines.append(f"Chat: {target['sender']}")
        rows = conn.execute("SELECT text FROM messages WHERE chat_key=? AND text!='' ORDER BY ts DESC LIMIT 6",
                            (target["chat_key"],)).fetchall()
        if rows:
            lines.append("Latest messages from this person (for the language):")
            lines += [f"- {(r['text'] or '')[:300]}" for r in reversed(rows)]
    res = await run_claude(REMINDER_PROMPT, REMINDER_SCHEMA, [{"type": "text", "text": "\n".join(lines)}])
    text = (res.get("text") if isinstance(res, dict) else str(res or "")).strip()
    conn.execute("UPDATE exchange SET draft=?, chat_key=? WHERE id=?",
                 (text, target["chat_key"] if target is not None else None, ex["id"]))
    return text


# ---------- contacts ----------
def contact(conn, chat_key: str) -> dict | None:
    r = conn.execute("SELECT * FROM contacts WHERE chat_key=?", (chat_key,)).fetchone()
    return dict(r) if r else None


def save_contact(conn, *, chat_key: str, source: str, name: str, student_id: str | None, role: str) -> None:
    assert role in ROLES
    conn.execute(
        """INSERT INTO contacts(chat_key, source, address, name, student_id, role, created_at, synced)
           VALUES(?,?,?,?,?,?,?,0)
           ON CONFLICT(chat_key) DO UPDATE SET name=excluded.name, student_id=excluded.student_id,
           role=excluded.role, synced=0""",
        (chat_key, source, chat_key, name, student_id, role, db.now()))
    if student_id and role in ("student", "parent"):  # open lesson requests of this chat get the ID too
        conn.execute("UPDATE pending_meetings SET student_id=? WHERE chat_key=? AND kind='lesson' "
                     "AND status IN ('proposed','agreed') AND (student_id IS NULL OR student_id='')",
                     (student_id, chat_key))
    actions.record("contact_saved", chat=chat_key, source=source, name=name, student_id=student_id, role=role)


def _norm(s: str) -> str:
    return re.sub(r"[^\w\s]", " ", (s or "").replace("️", "")).casefold().split()


def guess_student(sender: str, hint_id: str | None = None, hint_name: str | None = None,
                  students: list[dict] | None = None) -> dict | None:
    """Which Students entry this person is: by student_id from the meeting analysis, the name from the evaluation
    or the sender name. Ambiguous (two students with the same name) — None."""
    st = students if students is not None else gcal.students()
    if hint_id:
        s = next((s for s in st if s["id"] == hint_id), None)
        if s:
            return s
    for src in (hint_name, sender):
        words = set(_norm(src or ""))
        if not words:
            continue
        hits = [s for s in st if (n := _norm(s["name"])) and n[0] in words]
        if len(hits) == 1:
            return hits[0]
    return None


# ---------- writing to the sheet (notifier only) ----------
def sheet_values(r: dict) -> dict:
    out = {h: r.get(f) for h, f in COLS.items()}
    out["created"] = _ts(r["created_at"])
    out["processed"] = _ts(r.get("processed_at"))
    return out


def flush(conn, sheets) -> int:
    """Unsaved changes → the "Exchange" and "Contacts" sheets. Synchronous (call from to_thread)."""
    n = 0
    for r in conn.execute("SELECT * FROM exchange WHERE synced=0 ORDER BY created_at").fetchall():
        r = dict(r)
        vals = sheet_values(r)
        if r["origin"] == DT:  # a DT row is not rewritten in full: only status, result, time
            vals = {k: vals[k] for k in ("status", "result", "processed")}
            if not sheets.update_by_key(EXCHANGE, r["id"], vals):
                log.warning("DT row %s is missing from the sheet", r["id"])
        elif not sheets.update_by_key(EXCHANGE, r["id"], vals):
            sheets.append(EXCHANGE, vals)
        conn.execute("UPDATE exchange SET synced=1 WHERE id=?", (r["id"],))
        n += 1
    for c in conn.execute("SELECT * FROM contacts WHERE synced=0").fetchall():
        vals = {h: c[f] for h, f in CONTACT_COLS.items()}
        if not sheets.update_by_key(CONTACTS, c["chat_key"], vals, key_col=2):
            sheets.append(CONTACTS, vals)
        conn.execute("UPDATE contacts SET synced=1 WHERE chat_key=?", (c["chat_key"],))
        n += 1
    return n


def dt_rows(sheets) -> list[tuple[int, dict]]:
    return sheets.rows(EXCHANGE)
