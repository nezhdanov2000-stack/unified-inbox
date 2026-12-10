"""Google Calendar: busy times and free slots (read only).

Not named calendar.py: that would shadow the standard Python module `calendar`.

- get_busy(start, end) — events of all CALENDAR_BUSY_IDS via events.list
  (titles and colors are needed, so not freebusy).
- free_slots(day_from, day_to, duration) — free slots within the day
  MEET_EARLIEST..MEET_LATEST, no buffer between meetings (lessons go back to back).
- check_option(start, end, busy) — what blocks an option.

Time zone Asia/Bangkok. All-day events do not count as busy unless they are
a vacation or a trip. Cancelled, "free" (transparent) and declined events do not count.
An event with a given iCalUID (the same invitation, already in the calendar
as tentative) can be excluded.

Access: a service account (GOOGLE_SA_FILE); the owner shared the calendars with it.
Writes (only to the primary calendar CALENDAR_PRIMARY_ID and only after Gleb
taps a button in the panel, see pending.py): create_event, find_lesson, move_event, delete_event.
Lessons are green (colorId 10, like the existing ones); other meetings are never green.
"""
import logging
import re
import threading
import time
from dataclasses import dataclass
from datetime import date, datetime, time as dtime, timedelta
from urllib.parse import quote
from zoneinfo import ZoneInfo

from . import config

log = logging.getLogger(__name__)

TZ = ZoneInfo(config.MEET_TZ)
API = "https://www.googleapis.com/calendar/v3"
SCOPES = ["https://www.googleapis.com/auth/calendar.readonly",
          "https://www.googleapis.com/auth/spreadsheets.readonly"]
WRITE_SCOPES = ["https://www.googleapis.com/auth/calendar.events"]
LESSON_COLOR = "10"            # "basil": lessons are marked this way in the calendar
GREEN_COLORS = {"2", "10"}     # sage and basil: never use for other meetings
OTHER_COLOR = "7"              # "peacock"
REMINDER_MIN = 30
# Google event colors (colorId)
COLORS = {"1": "lavender", "2": "sage", "3": "grape", "4": "flamingo", "5": "banana",
          "6": "tangerine", "7": "peacock", "8": "graphite", "9": "blueberry", "10": "basil",
          "11": "tomato"}
# an all-day event is busy only if it is a vacation or a trip
# matches Russian and English event titles
_AWAY = re.compile(r"отпуск|отъезд|уезжа|уеду|поездк|командировк|перел[её]т|в дорог|нет на месте|"
                   r"vacation|holiday|trip|travel|away|out of office|out of town|\booo\b|flight|leave", re.I)


@dataclass
class Busy:
    start: datetime
    end: datetime
    title: str
    color: str = ""
    calendar: str = ""
    ical_uid: str | None = None
    all_day: bool = False
    tentative: bool = False
    event_id: str | None = None

    def short(self) -> str:
        if self.all_day:
            when = f"{fmt(self.start, False)} all day"
        else:
            when = f"{fmt(self.start)}–{self.end:%H:%M}"
        extra = ", ".join(x for x in (self.color, "tentative" if self.tentative else "") if x)
        return f"{when} {self.title}" + (f" ({extra})" if extra else "")


WD = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


def fmt(d: datetime, with_time: bool = True) -> str:
    """"Fri 11.12 14:00" — English weekday, independent of the locale."""
    return f"{WD[d.weekday()]} {d:%d.%m}" + (f" {d:%H:%M}" if with_time else "")


def _hm(s: str) -> dtime:
    h, m = (int(x) for x in s.split(":"))
    return dtime(h, m)


# ---------- pure logic (tested without network) ----------
def is_away(title: str) -> bool:
    return bool(_AWAY.search(title or ""))


def merge(intervals: list[tuple[datetime, datetime]]) -> list[tuple[datetime, datetime]]:
    out: list[list[datetime]] = []
    for s, e in sorted(intervals):
        if out and s <= out[-1][1]:
            out[-1][1] = max(out[-1][1], e)
        else:
            out.append([s, e])
    return [(s, e) for s, e in out]


def compute_free(busy: list[Busy], day_from: date, day_to: date, duration: timedelta,
                 earliest: str | None = None, latest: str | None = None,
                 now: datetime | None = None, exclude_uid: str | None = None) -> list[tuple[datetime, datetime]]:
    """Free slots of at least duration on days day_from..day_to (inclusive)."""
    e_t, l_t = _hm(earliest or config.MEET_EARLIEST), _hm(latest or config.MEET_LATEST)
    now = now or datetime.now(TZ)
    blocks = merge([(b.start, b.end) for b in busy if not (exclude_uid and b.ical_uid == exclude_uid)])
    out = []
    d = day_from
    while d <= day_to:
        cur = max(datetime.combine(d, e_t, TZ), now)
        day_end = datetime.combine(d, l_t, TZ)
        for s, e in blocks:
            if e <= cur or s >= day_end:
                continue
            if s - cur >= duration:
                out.append((cur, s))
            cur = max(cur, e)
        if day_end - cur >= duration:
            out.append((cur, day_end))
        d += timedelta(days=1)
    return out


def conflicts(start: datetime, end: datetime, busy: list[Busy], exclude_uid: str | None = None,
              exclude_event: str | None = None) -> list[Busy]:
    """Events that overlap [start, end). Back to back is not an overlap."""
    return [b for b in busy if b.start < end and start < b.end
            and not (exclude_uid and b.ical_uid == exclude_uid)
            and not (exclude_event and b.event_id == exclude_event)]


def within_hours(start: datetime, end: datetime) -> bool:
    s, e = start.astimezone(TZ), end.astimezone(TZ)
    return s.date() == e.date() and _hm(config.MEET_EARLIEST) <= s.time() and e.time() <= _hm(config.MEET_LATEST)


def busy_from_items(items: list[dict], calendar: str) -> list[Busy]:
    """events.list response -> busy list (filters: cancelled, free, declined, all-day)."""
    out = []
    for ev in items:
        if ev.get("status") == "cancelled" or ev.get("transparency") == "transparent":
            continue
        me = next((a for a in ev.get("attendees") or [] if a.get("self")), None)
        if me and me.get("responseStatus") == "declined":
            continue
        title = ev.get("summary") or "(no title)"
        st, en = ev.get("start") or {}, ev.get("end") or {}
        all_day = "date" in st
        if all_day:
            if not (is_away(title) or ev.get("eventType") == "outOfOffice"):
                continue
            start = datetime.combine(date.fromisoformat(st["date"]), dtime(0), TZ)
            end = datetime.combine(date.fromisoformat(en.get("date") or st["date"]), dtime(0), TZ)
            if end <= start:
                end = start + timedelta(days=1)
        else:
            start = datetime.fromisoformat(st["dateTime"]).astimezone(TZ)
            end = datetime.fromisoformat(en["dateTime"]).astimezone(TZ)
        out.append(Busy(start, end, title, COLORS.get(str(ev.get("colorId") or ""), ""), calendar,
                        ev.get("iCalUID"), all_day, event_id=ev.get("id"),
                        tentative=(ev.get("status") == "tentative"
                                   or bool(me and me.get("responseStatus") in ("needsAction", "tentative")))))
    return out


# ---------- network ----------
_session = None
_lock = threading.Lock()


def session():
    global _session
    with _lock:
        if _session is None:
            from google.auth.transport.requests import AuthorizedSession
            from google.oauth2.service_account import Credentials
            creds = Credentials.from_service_account_file(str(config.GOOGLE_SA_FILE), scopes=SCOPES)
            _session = AuthorizedSession(creds)
        return _session


def _events(cal_id: str, start: datetime, end: datetime) -> list[dict]:
    items, token = [], None
    while True:
        params = {"timeMin": start.isoformat(), "timeMax": end.isoformat(), "singleEvents": "true",
                  "orderBy": "startTime", "maxResults": 250, "timeZone": config.MEET_TZ}
        if token:
            params["pageToken"] = token
        r = session().get(f"{API}/calendars/{quote(cal_id)}/events", params=params, timeout=30)
        if r.status_code in (403, 404):
            raise PermissionError(f"no access to calendar {cal_id[:12]}… (HTTP {r.status_code}): "
                                  "share it with the service account")
        r.raise_for_status()
        data = r.json()
        items += data.get("items", [])
        token = data.get("nextPageToken")
        if not token:
            return items


def get_busy(start: datetime, end: datetime, calendars: list[str] | None = None) -> list[Busy]:
    """Busy events of all CALENDAR_BUSY_IDS in [start, end), sorted by start time."""
    out = []
    for cal in calendars or config.CALENDAR_BUSY_IDS:
        out += busy_from_items(_events(cal, start, end), cal)
    return sorted(out, key=lambda b: (b.start, b.end))


def day_range(day_from: date, day_to: date) -> tuple[datetime, datetime]:
    return datetime.combine(day_from, dtime(0), TZ), datetime.combine(day_to + timedelta(days=1), dtime(0), TZ)


def free_slots(day_from: date, day_to: date, duration: timedelta | int,
               exclude_uid: str | None = None, busy: list[Busy] | None = None) -> list[tuple[datetime, datetime]]:
    if isinstance(duration, int):
        duration = timedelta(minutes=duration)
    if busy is None:
        busy = get_busy(*day_range(day_from, day_to))
    return compute_free(busy, day_from, day_to, duration, exclude_uid=exclude_uid)


def check_option(start: datetime, end: datetime, exclude_uid: str | None = None) -> list[Busy]:
    """Fresh calendar check of one option."""
    return conflicts(start, end, get_busy(start - timedelta(hours=12), end + timedelta(hours=12)), exclude_uid)


# ---------- writing to the primary calendar ----------
_wsession = None


def write_session():
    global _wsession
    with _lock:
        if _wsession is None:
            from google.auth.transport.requests import AuthorizedSession
            from google.oauth2.service_account import Credentials
            _wsession = AuthorizedSession(
                Credentials.from_service_account_file(str(config.GOOGLE_SA_FILE), scopes=WRITE_SCOPES))
        return _wsession


def _primary_url(event_id: str | None = None) -> str:
    if not config.CALENDAR_PRIMARY_ID:
        raise RuntimeError("CALENDAR_PRIMARY_ID is not set in .env")
    url = f"{API}/calendars/{quote(config.CALENDAR_PRIMARY_ID)}/events"
    return url + (f"/{quote(event_id)}" if event_id else "")


def _check(r, what: str) -> dict:
    if r.status_code == 403:
        raise PermissionError(f"{what}: no permission to change the primary calendar (HTTP 403)")
    if r.status_code == 404:
        raise LookupError(f"{what}: event not found (HTTP 404)")
    r.raise_for_status()
    return r.json() if r.content else {}


def event_body(summary: str, start: datetime, end: datetime, lesson: bool, description: str = "") -> dict:
    body = {
        "summary": summary,
        "start": {"dateTime": start.astimezone(TZ).isoformat(), "timeZone": config.MEET_TZ},
        "end": {"dateTime": end.astimezone(TZ).isoformat(), "timeZone": config.MEET_TZ},
        "colorId": LESSON_COLOR if lesson else OTHER_COLOR,
    }
    if not lesson:
        body["reminders"] = {"useDefault": False, "overrides": [{"method": "popup", "minutes": REMINDER_MIN}]}
    if description:
        body["description"] = description
    assert lesson or body["colorId"] not in GREEN_COLORS
    return body  # no attendees: we never invite guests


def create_event(summary: str, start: datetime, end: datetime, lesson: bool, description: str = "") -> dict:
    r = write_session().post(_primary_url(), json=event_body(summary, start, end, lesson, description),
                             params={"sendUpdates": "none"}, timeout=30)
    return _check(r, "creating event")


def move_event(event_id: str, start: datetime, end: datetime) -> dict:
    body = {"start": {"dateTime": start.astimezone(TZ).isoformat(), "timeZone": config.MEET_TZ},
            "end": {"dateTime": end.astimezone(TZ).isoformat(), "timeZone": config.MEET_TZ}}
    r = write_session().patch(_primary_url(event_id), json=body, params={"sendUpdates": "none"}, timeout=30)
    return _check(r, "moving event")


def delete_event(event_id: str) -> None:
    r = write_session().delete(_primary_url(event_id), params={"sendUpdates": "none"}, timeout=30)
    if r.status_code == 410:
        return  # already deleted
    _check(r, "deleting event")


def get_event(event_id: str) -> dict:
    return _check(write_session().get(_primary_url(event_id), timeout=30), "reading event")


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").replace("\ufe0f", "")).strip().casefold()


def pick_lesson(items: list[dict], name: str, start_hint: datetime | None = None) -> dict | None:
    """The student's green event among events.list items (no network, for tests)."""
    found = [ev for ev in items
             if ev.get("status") != "cancelled" and "dateTime" in (ev.get("start") or {})
             and ev.get("colorId") == LESSON_COLOR and _norm(ev.get("summary")) == _norm(name)]
    if not found:
        return None
    if start_hint is None:
        return found[0]
    return min(found, key=lambda ev: abs((datetime.fromisoformat(ev["start"]["dateTime"]) - start_hint)
                                         .total_seconds()))


def find_lesson(name: str, day: date, start_hint: datetime | None = None) -> dict | None:
    """This student's green lesson event in the primary calendar on a date (for moving and cancelling)."""
    start, end = day_range(day, day)
    r = write_session().get(_primary_url(), params={
        "timeMin": start.isoformat(), "timeMax": end.isoformat(), "singleEvents": "true",
        "orderBy": "startTime", "maxResults": 100, "timeZone": config.MEET_TZ}, timeout=30)
    return pick_lesson(_check(r, "finding lesson").get("items", []), name, start_hint)


# ---------- students (Students sheet, read only) ----------
_students: tuple[float, list[dict]] = (0.0, [])


def students() -> list[dict]:
    """[{id, name}] from the Students sheet. Cached for an hour; on error, the previous list."""
    global _students
    if not config.SPREADSHEET_STUDENTS_ID:
        return []
    if time.time() - _students[0] < 3600:
        return _students[1]
    try:
        import gspread
        from google.oauth2.service_account import Credentials
        gc = gspread.authorize(Credentials.from_service_account_file(str(config.GOOGLE_SA_FILE), scopes=SCOPES))
        values = gc.open_by_key(config.SPREADSHEET_STUDENTS_ID).sheet1.get_all_values()
    except Exception as e:
        log.warning("Cannot read the Students sheet: %s", str(e)[:200])
        return _students[1]
    out = []
    if values:
        hdr = [h.strip().lower() for h in values[0]]
        id_col = next((i for i, h in enumerate(hdr) if h.replace(" ", "") in ("studentid", "id")), 0)
        # matches Russian and English column headers of the Students sheet
        name_col = next((i for i, h in enumerate(hdr) if h in ("name", "имя", "student", "ученик", "student name")),
                        1 if len(hdr) > 1 else 0)
        for r in values[1:]:
            sid = r[id_col].strip() if id_col < len(r) else ""
            name = r[name_col].strip() if name_col < len(r) else ""
            if sid or name:
                out.append({"id": sid, "name": name})
    _students = (time.time(), out)
    return out
