"""Google Календарь: занятость и свободные окна (только чтение).

Имя не calendar.py: оно закрыло бы стандартный модуль Python `calendar`.

- get_busy(start, end) — события всех CALENDAR_BUSY_IDS через events.list
  (нужны названия и цвет, поэтому не freebusy).
- free_slots(day_from, day_to, duration) — свободные окна в пределах дня
  MEET_EARLIEST..MEET_LATEST, без запаса между встречами (занятия идут встык).
- check_option(start, end, busy) — что мешает варианту.

Пояс Asia/Bangkok. События на весь день не считаются занятостью, если это не
отпуск или отъезд. Отменённые, «свободно» (transparent) и отклонённые мной не считаются.
Событие с заданным iCalUID (то самое приглашение, уже стоящее в календаре
как предварительное) можно исключить.

Доступ: сервисный аккаунт (GOOGLE_SA_FILE), календари открыты ему владельцем.
Событий этот модуль не создаёт.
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
# цвета событий Google (colorId)
COLORS = {"1": "лавандовый", "2": "шалфей", "3": "виноградный", "4": "фламинго", "5": "банановый",
          "6": "мандариновый", "7": "павлиний", "8": "графитовый", "9": "черничный", "10": "базилик",
          "11": "томатный"}
# весь день — занятость, только если это отпуск или отъезд
_AWAY = re.compile(r"отпуск|отъезд|уезжа|уеду|поездк|командировк|перел[её]т|в дорог|нет на месте|"
                   r"vacation|holiday|trip|travel|away|out of office|\booo\b|flight|leave", re.I)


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

    def short(self) -> str:
        if self.all_day:
            when = f"{fmt(self.start, False)} весь день"
        else:
            when = f"{fmt(self.start)}–{self.end:%H:%M}"
        extra = ", ".join(x for x in (self.color, "предварительно" if self.tentative else "") if x)
        return f"{when} {self.title}" + (f" ({extra})" if extra else "")


WD = ("пн", "вт", "ср", "чт", "пт", "сб", "вс")


def fmt(d: datetime, with_time: bool = True) -> str:
    """«пт 11.12 14:00» — день недели по-русски, без зависимости от локали."""
    return f"{WD[d.weekday()]} {d:%d.%m}" + (f" {d:%H:%M}" if with_time else "")


def _hm(s: str) -> dtime:
    h, m = (int(x) for x in s.split(":"))
    return dtime(h, m)


# ---------- чистая логика (тестируется без сети) ----------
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
    """Свободные окна не короче duration по дням day_from..day_to (включительно)."""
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


def conflicts(start: datetime, end: datetime, busy: list[Busy], exclude_uid: str | None = None) -> list[Busy]:
    """События, которые пересекаются с [start, end). Встык — не пересечение."""
    return [b for b in busy if b.start < end and start < b.end
            and not (exclude_uid and b.ical_uid == exclude_uid)]


def within_hours(start: datetime, end: datetime) -> bool:
    s, e = start.astimezone(TZ), end.astimezone(TZ)
    return s.date() == e.date() and _hm(config.MEET_EARLIEST) <= s.time() and e.time() <= _hm(config.MEET_LATEST)


def busy_from_items(items: list[dict], calendar: str) -> list[Busy]:
    """Ответ events.list -> занятость (фильтры: отменённые, свободно, отклонённые, весь день)."""
    out = []
    for ev in items:
        if ev.get("status") == "cancelled" or ev.get("transparency") == "transparent":
            continue
        me = next((a for a in ev.get("attendees") or [] if a.get("self")), None)
        if me and me.get("responseStatus") == "declined":
            continue
        title = ev.get("summary") or "(без названия)"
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
                        ev.get("iCalUID"), all_day,
                        tentative=(ev.get("status") == "tentative"
                                   or bool(me and me.get("responseStatus") in ("needsAction", "tentative")))))
    return out


# ---------- сеть ----------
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
            raise PermissionError(f"нет доступа к календарю {cal_id[:12]}… (HTTP {r.status_code}): "
                                  "откройте его сервисному аккаунту")
        r.raise_for_status()
        data = r.json()
        items += data.get("items", [])
        token = data.get("nextPageToken")
        if not token:
            return items


def get_busy(start: datetime, end: datetime, calendars: list[str] | None = None) -> list[Busy]:
    """Занятость по всем CALENDAR_BUSY_IDS за [start, end), по времени начала."""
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
    """Свежая проверка одного варианта по календарю."""
    return conflicts(start, end, get_busy(start - timedelta(hours=12), end + timedelta(hours=12)), exclude_uid)


# ---------- ученики (таблица Students, только чтение) ----------
_students: tuple[float, list[dict]] = (0.0, [])


def students() -> list[dict]:
    """[{id, name}] из таблицы Students. Кэш на час; при ошибке — прошлый список."""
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
        log.warning("Таблица Students не читается: %s", str(e)[:200])
        return _students[1]
    out = []
    if values:
        hdr = [h.strip().lower() for h in values[0]]
        id_col = next((i for i, h in enumerate(hdr) if h.replace(" ", "") in ("studentid", "id")), 0)
        name_col = next((i for i, h in enumerate(hdr) if h in ("name", "имя", "student", "ученик", "student name")),
                        1 if len(hdr) > 1 else 0)
        for r in values[1:]:
            sid = r[id_col].strip() if id_col < len(r) else ""
            name = r[name_col].strip() if name_col < len(r) else ""
            if sid or name:
                out.append({"id": sid, "name": name})
    _students = (time.time(), out)
    return out
