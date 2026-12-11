"""Pending meetings (pending_meetings table) and calendar actions.

Lifecycle:
- Gleb picked "Option N" in the panel and sent the reply → proposed (slots: all options, the chosen one first).
- "Accept" → agreed (agreed_by=me, slot = the proposed time).
- Next message in this chat: the model sees the slots and says which one was confirmed
  (pending_choice) → agreed (agreed_by=them). Panel: "confirmed <slot>. Add to calendar?".
- "Add to calendar" → confirmation screen → event → scheduled (event_id).
- proposed with no reply for 7 days → dropped. agreed whose slot has passed → dropped.

The calendar changes only here and only when Gleb taps (two buttons):
a lesson is a green event named as in Students; moving a lesson patches the found
green event; cancelling deletes it after a separate confirmation; anything else is
"<who> — <topic>", not green, a reminder 30 minutes before, no guests.
Before writing, conflicts are checked again. Everything is logged to data/actions.log.
"""
import json
import logging
import re
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from . import actions, db, gcal

log = logging.getLogger("pending")

PROPOSED, AGREED, SCHEDULED, DROPPED = "proposed", "agreed", "scheduled", "dropped"
EXPIRE_DAYS = 7
DEFAULT_MIN = 60
TZ = gcal.TZ


# ---------- slots ----------
def slot_str(slot: dict) -> str:
    s, e = datetime.fromisoformat(slot["start"]).astimezone(TZ), datetime.fromisoformat(slot["end"]).astimezone(TZ)
    return f"{gcal.fmt(s)}–{e:%H:%M}"


def _tz(name: str | None):
    n = (name or "").strip()
    low = n.lower()
    # accepts Russian and English time zone hints
    if not n or "bangkok" in low or "+7" in low or "бангкок" in low:
        return TZ
    if "moscow" in low or "msk" in low or "мск" in low or "+3" in low or "москв" in low:
        return ZoneInfo("Europe/Moscow")
    try:
        return ZoneInfo(n)
    except Exception:
        return TZ


def proposed_slot(meeting: dict, analysis: dict) -> dict | None:
    """Time proposed by the other side -> slot in Bangkok time (in the time zone found by the analysis)."""
    p = next((p for p in meeting.get("proposed") or [] if p.get("start")), None)
    if not p:
        return None
    tz = _tz(analysis.get("tz_assumed") or meeting.get("tz_hint"))
    try:
        s = datetime.fromisoformat(f"{p['date']}T{p['start']}").replace(tzinfo=tz)
    except ValueError:
        return None
    e = s + timedelta(minutes=meeting.get("duration_min") or DEFAULT_MIN)
    if p.get("end"):
        try:
            e2 = datetime.fromisoformat(f"{p['date']}T{p['end']}").replace(tzinfo=tz)
            e = e2 if e2 > s else e
        except ValueError:
            pass
    return {"start": s.astimezone(TZ).isoformat(), "end": e.astimezone(TZ).isoformat()}


def original_of(meeting: dict) -> dict | None:
    o = meeting.get("original")
    return o if isinstance(o, dict) and o.get("date") else None


# ---------- table ----------
def contact_student(conn, chat_key: str) -> str | None:
    """Student ID that Gleb set for this chat in the panel ("Contacts"), for a student or a parent."""
    r = conn.execute("SELECT student_id FROM contacts WHERE chat_key=? AND role IN ('student','parent') "
                     "AND student_id IS NOT NULL AND student_id!=''", (chat_key,)).fetchone()
    return r["student_id"] if r else None


def fill_student(conn, p: dict) -> dict:
    """A lesson without a Student ID (cancellations never get one from the analysis): take it from "Contacts"."""
    if p.get("kind") == "lesson" and not p.get("student_id"):
        sid = contact_student(conn, p["chat_key"])
        if sid:
            conn.execute("UPDATE pending_meetings SET student_id=?, updated_at=? WHERE id=?", (sid, db.now(), p["id"]))
            p["student_id"] = sid
    return p


def create(conn, *, msg: dict, meeting: dict, analysis: dict, slots: list[dict], status: str,
           agreed_by: str | None = None, outbox_id: int | None = None) -> int:
    """New pending meeting; earlier open ones in this chat → dropped (replaced by this one)."""
    now = db.now()
    with db.tx(conn):
        conn.execute("UPDATE pending_meetings SET status=?, updated_at=?, note='replaced by a new one' "
                     "WHERE chat_key=? AND status IN (?,?)", (DROPPED, now, msg["chat_key"], PROPOSED, AGREED))
        cur = conn.execute(
            """INSERT INTO pending_meetings(chat_key, source, message_id, who, kind, action, original, topic, slots,
               slot, student_id, status, agreed_by, outbox_id, created_at, updated_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (msg["chat_key"], msg["source"], msg["id"], msg.get("sender") or "?", meeting.get("kind") or "other",
             meeting.get("action") or "new", json.dumps(original_of(meeting)) if original_of(meeting) else None,
             msg.get("topic") or msg.get("summary") or "", json.dumps(slots),
             json.dumps(slots[0]) if status == AGREED and slots else None,
             analysis.get("student_id") or contact_student(conn, msg["chat_key"]), status, agreed_by, outbox_id, now, now))
    pid = cur.lastrowid
    actions.record("meeting_" + status, pending_id=pid, chat=msg["chat_key"], who=msg.get("sender"),
                   kind=meeting.get("kind"), meeting_action=meeting.get("action") or "new",
                   slots=[slot_str(s) for s in slots], by=agreed_by or "me")
    return pid


def get(conn, pid: int) -> dict | None:
    r = conn.execute("SELECT * FROM pending_meetings WHERE id=?", (pid,)).fetchone()
    if not r:
        return None
    d = dict(r)
    d["slots"] = db.loads(d["slots"], []) or []
    d["slot"] = db.loads(d["slot"], None)
    d["original"] = db.loads(d["original"], None)
    return d


def open_for_chat(conn, chat_key: str) -> dict | None:
    r = conn.execute("SELECT id FROM pending_meetings WHERE chat_key=? AND status=? ORDER BY id DESC LIMIT 1",
                     (chat_key, PROPOSED)).fetchone()
    return get(conn, r["id"]) if r else None


def actionable(conn) -> list[dict]:
    """Agreed but not yet in the calendar: for the panel."""
    return [get(conn, r["id"]) for r in conn.execute(
        "SELECT id FROM pending_meetings WHERE status=? ORDER BY updated_at", (AGREED,)).fetchall()]


def choose(conn, pid: int, index: int, by: str = "them") -> dict | None:
    """The other side confirmed slot number index (from 1)."""
    p = get(conn, pid)
    if not p or p["status"] != PROPOSED or not 1 <= index <= len(p["slots"]):
        return None
    slot = p["slots"][index - 1]
    conn.execute("UPDATE pending_meetings SET status=?, slot=?, agreed_by=?, updated_at=? WHERE id=?",
                 (AGREED, json.dumps(slot), by, db.now(), pid))
    actions.record("meeting_agreed", pending_id=pid, chat=p["chat_key"], who=p["who"], slot=slot_str(slot), by=by)
    return get(conn, pid)


def drop(conn, pid: int, note: str) -> None:
    conn.execute("UPDATE pending_meetings SET status=?, note=?, updated_at=? WHERE id=? AND status IN (?,?)",
                 (DROPPED, note, db.now(), pid, PROPOSED, AGREED))
    actions.record("meeting_dropped", pending_id=pid, note=note)


def expire(conn, now: datetime | None = None) -> int:
    """proposed older than 7 days and agreed with a past slot → dropped."""
    now = now or datetime.now(TZ)
    n = 0
    for r in conn.execute("SELECT id, status, created_at, slot FROM pending_meetings WHERE status IN (?,?)",
                          (PROPOSED, AGREED)).fetchall():
        if r["status"] == PROPOSED and now.timestamp() - r["created_at"] >= EXPIRE_DAYS * 86400:
            drop(conn, r["id"], "no reply for 7 days")
            n += 1
        elif r["status"] == AGREED and r["slot"]:
            if datetime.fromisoformat(json.loads(r["slot"])["end"]) < now:
                drop(conn, r["id"], "time has passed, not added to calendar")
                n += 1
    return n


# ---------- context for the model ----------
def context_for_model(p: dict) -> str:
    lines = ["Pending meeting in this chat: Gleb earlier proposed these times (Bangkok time, UTC+7):"]
    for i, s in enumerate(p["slots"], 1):
        st = datetime.fromisoformat(s["start"]).astimezone(TZ)
        msk = st.astimezone(ZoneInfo("Europe/Moscow"))
        lines.append(f"  {i}) {slot_str(s)} (= {msk:%H:%M} Moscow time)")
    lines.append("If in the new messages the other person clearly confirms one of these options, put its number "
                 "in pending_choice. If they decline, propose another time or do not answer this, use null.")
    return "\n".join(lines)


# ---------- calendar ----------
def student_name(student_id: str | None) -> str | None:
    if not student_id:
        return None
    return next((s["name"] for s in gcal.students() if s["id"] == student_id), None)


def short_who(who: str) -> str:
    s = re.sub(r"\s*<[^>]*>\s*|\s*\([^)]*\)", " ", who or "").strip().strip('"')
    return s or (who or "?")


# Date/time words in a topic. Matches Russian and English text: topics used to be Russian,
# now the model writes them in English.
_WD = (r"(?:понедельник|вторник|сред[ау]|четверг|пятниц[ау]|суббот[ау]|воскресенье"
       r"|monday|tuesday|wednesday|thursday|friday|saturday|sunday)s?")
_MON = r"(?:январ|феврал|март|апрел|ма[йя]|июн|июл|август|сентябр|октябр|ноябр|декабр)[а-я]*"
_MON_EN = (r"(?:january|february|march|april|may|june|july|august|september|october|november|december"
           r"|jan|feb|mar|apr|jun|jul|aug|sept?|oct|nov|dec)\.?")
_DAY_PART = r"(?:morning|afternoon|evening|night)"
_WHEN = re.compile(
    r"\b(?:в|во|на|к|с|до|около|после|at|on|by|around|about|after|before|from|until|till|for)?\s*(?:"
    r"\d{1,2}[:.]\d{2}(?:\s*[-–]\s*\d{1,2}[:.]\d{2})?(?:\s*(?:am|pm))?"  # 15:00, 15:00–16:00, 3:30 pm
    r"|\d{1,2}\s*(?:ч(?:ас(?:а|ов)?)?|утра|дня|вечера)\b"       # 10 утра, 3 часа
    r"|\d{1,2}\s*(?:am|pm|o'clock)"                             # 3pm, 10 am, 5 o'clock
    r"|\d{1,2}\s+" + _MON +                                   # 14 декабря
    r"|\d{1,2}(?:st|nd|rd|th)?\s+(?:of\s+)?" + _MON_EN +        # 14 December, 14th of Dec
    r"|" + _MON_EN + r"\s+\d{1,2}(?:st|nd|rd|th)?\b"            # Dec 14, December 14th
    r"|\d{1,2}[./]\d{1,2}(?:[./]\d{2,4})?"                     # 14.12
    r"|(?:это|следующ\w+|ближайш\w+|this|next|coming)?\s*" + _WD + r"(?:\s+" + _DAY_PART + r")?"
    r"|сегодня|завтра|послезавтра|утром|днём|днем|вечером"
    r"|(?:the\s+)?day\s+after\s+tomorrow|today|tomorrow|tonight"
    r"|(?:this|in\s+the)\s+" + _DAY_PART +
    r"|(?:на\s+)?(?:этой|следующей)\s+неделе"
    r"|(?:this|next|the\s+following)\s+(?:week(?:end)?|month)"
    r"|in\s+(?:a|an|one|two|three|\d+)\s+(?:days?|weeks?)"
    r"|по\s+(?:мск|москве|бангкоку|\w+\s+времени)"
    r"|(?:moscow|bangkok|msk|local|thai)\s+time|msk|(?:utc|gmt)\s*[+-]\s*\d{1,2}"
    r")\b", re.I)
_LEFT_DAY_PART = re.compile(r"(?<=\s)" + _DAY_PART + r"\b(?=\s*(?:[,.;:!?]|$))", re.I)  # "tomorrow evening" leftovers


def clean_topic(topic: str) -> str:
    """Topic without dates and times: they only confuse in an event title (the time is in the event itself)."""
    t = _WHEN.sub(" ", topic or "")
    t = _LEFT_DAY_PART.sub(" ", t)
    t = re.sub(r"\(\s*\)", " ", t)  # "(MSK)" leaves empty brackets
    # "в 16", "at 16" (matches Russian and English text)
    t = re.sub(r"\b(?:в|к|до|около|после|at|by|around|after|before)\s+\d{1,2}\b(?![:./\d])", " ", t, flags=re.I)
    t = re.sub(r"\s+([,.;:!?])", r"\1", re.sub(r"\s{2,}", " ", t)).strip(" ,.;:-–—")
    # dangling prepositions (matches Russian and English text)
    t = re.sub(r"\s+(?:в|во|на|к|с|до|и|по|at|on|in|by|for|and|to|from|around)$", "", t, flags=re.I).strip(" ,.;:-–—")
    return t or "meeting"


def plan(p: dict) -> dict:
    """What exactly will be done in the calendar (for the confirmation screen). No writes.

    -> {op: create|move|delete, title, start, end, event_id?, lesson, error?, conflicts: [str]}
    """
    lesson = p["kind"] == "lesson"
    action = p["action"] if lesson else "new"
    out = {"op": {"new": "create", "reschedule": "move", "cancel": "delete"}.get(action, "create"),
           "lesson": lesson, "conflicts": []}
    if lesson:
        name = student_name(p.get("student_id"))
        if not name:
            verb = {"create": "add", "move": "move", "delete": "remove"}[out["op"]]
            out["error"] = (f"student not found in the Students sheet: cannot {verb} the lesson "
                            "(the event title must match the name there). Set who this chat is in the panel.")
            return out
        out["title"] = name
    else:
        out["title"] = f"{short_who(p['who'])} — {clean_topic(p.get('topic') or '')}"[:120]
    if out["op"] in ("move", "delete"):
        orig = p.get("original") or {}
        try:
            day = date.fromisoformat(orig["date"])
        except (KeyError, TypeError, ValueError):
            out["error"] = "original lesson date is unknown"
            return out
        hint = None
        if orig.get("start"):
            hint = datetime.fromisoformat(f"{orig['date']}T{orig['start']}").replace(tzinfo=TZ)
        ev = gcal.find_lesson(out["title"], day, hint)
        if not ev:
            out["error"] = f"green event \"{out['title']}\" not found on {day:%d.%m}"
            return out
        out["event_id"] = ev["id"]
        out["from"] = slot_str({"start": ev["start"]["dateTime"], "end": ev["end"]["dateTime"]})
        if out["op"] == "delete":
            return out
    slot = p.get("slot")
    if not slot:
        out["error"] = "time is not agreed"
        return out
    s, e = datetime.fromisoformat(slot["start"]), datetime.fromisoformat(slot["end"])
    out["start"], out["end"] = s.isoformat(), e.isoformat()
    busy = gcal.get_busy(s - timedelta(hours=1), e + timedelta(hours=1))
    out["conflicts"] = [b.short() for b in gcal.conflicts(s, e, busy, exclude_event=out.get("event_id"))]
    return out


def execute(conn, pid: int) -> tuple[bool, str]:
    """Write to the calendar according to the plan (after confirmation). -> (success, line for the panel)."""
    p = get(conn, pid)
    if not p or (p["status"] != AGREED and not (p["action"] == "cancel" and p["status"] in (PROPOSED, AGREED))):
        return False, "No longer relevant"
    try:
        pl = plan(fill_student(conn, p))  # fresh check: the event is there, no conflicts
        if pl.get("error"):
            return False, f"❌ Calendar: {pl['error']}"
        if pl["conflicts"]:
            return False, "❌ Not added, the time is already taken: " + "; ".join(pl["conflicts"])
        if pl["op"] == "delete":
            gcal.delete_event(pl["event_id"])
            line = f"🗑 Removed from calendar: {pl['title']}, {pl['from']} (Bangkok)"
            ev_id = pl["event_id"]
        else:
            s, e = datetime.fromisoformat(pl["start"]), datetime.fromisoformat(pl["end"])
            if pl["op"] == "move":
                ev = gcal.move_event(pl["event_id"], s, e)
                line = f"📅 Moved: {pl['title']}, {pl['from']} → {slot_str(pl)} (Bangkok)"
            else:
                ev = gcal.create_event(pl["title"], s, e, pl["lesson"],
                                       description="Created from Unified Inbox after confirmation.")
                line = f"📅 In calendar: {pl['title']}, {slot_str(pl)} (Bangkok)"
            ev_id = ev.get("id")
    except Exception as ex:
        actions.record("calendar_error", pending_id=pid, op=locals().get("pl", {}).get("op"),
                       error=f"{type(ex).__name__}: {str(ex)[:300]}")
        log.error("Calendar: %s", ex)
        return False, f"❌ Calendar: {type(ex).__name__}: {str(ex)[:200]}"
    conn.execute("UPDATE pending_meetings SET status=?, event_id=?, updated_at=? WHERE id=?",
                 (SCHEDULED if pl["op"] != "delete" else DROPPED, ev_id, db.now(), pid))
    actions.record({"create": "calendar_create", "move": "calendar_move", "delete": "calendar_delete"}[pl["op"]],
                   pending_id=pid, event_id=ev_id, title=pl["title"], slot=pl.get("start"),
                   end=pl.get("end"), was=pl.get("from"), lesson=pl["lesson"])
    try:  # lesson → row in "Exchange" for Daily Tracker (notifier writes it to the sheet)
        from . import exchange
        exchange.lesson_event(conn, pl["op"], p, pl)
    except Exception as ex:
        log.error("Failed to create the Exchange row: %s", ex)
    log.info("%s", line)
    return True, line
