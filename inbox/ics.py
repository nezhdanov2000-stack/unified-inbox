"""Приглашения в письмах (text/calendar, .ics): разбор кодом, без модели.

Из письма берётся первое событие VEVENT: время, тема, UID (iCalUID), организатор.
Время переводится в Asia/Bangkok. Результат кладётся в meta письма («invite») и
превращается в поле meeting той же формы, что выдаёт оценщик.
"""
import logging
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from icalendar import Calendar

from . import config

log = logging.getLogger(__name__)

ICS_TYPES = ("text/calendar", "application/ics")


def is_ics_part(ctype: str, filename: str | None) -> bool:
    return ctype in ICS_TYPES or (filename or "").lower().endswith(".ics")


def _dt(v) -> tuple[datetime | None, bool]:
    """(время в поясе встреч, это весь день?)."""
    if v is None:
        return None, False
    v = v.dt
    tz = ZoneInfo(config.MEET_TZ)
    if isinstance(v, datetime):
        return (v.replace(tzinfo=tz) if v.tzinfo is None else v.astimezone(tz)), False
    if isinstance(v, date):
        return datetime(v.year, v.month, v.day, tzinfo=tz), True
    return None, False


def parse_ics(data: bytes) -> dict | None:
    """Первое событие приглашения -> {uid, summary, start, end, all_day, method, organizer, location}."""
    try:
        cal = Calendar.from_ical(data)
    except Exception as e:
        log.warning("Не разобрался .ics: %s", e)
        return None
    method = str(cal.get("METHOD") or "").upper()
    for ev in cal.walk("VEVENT"):
        start, all_day = _dt(ev.get("DTSTART"))
        if start is None:
            continue
        end, _ = _dt(ev.get("DTEND"))
        if end is None and ev.get("DURATION") is not None:
            end = start + ev.get("DURATION").dt
        if end is None:
            end = start + (timedelta(days=1) if all_day else timedelta(hours=1))
        org = str(ev.get("ORGANIZER") or "")
        return {
            "uid": str(ev.get("UID") or "") or None,
            "summary": str(ev.get("SUMMARY") or "")[:200],
            "start": start.isoformat(), "end": end.isoformat(), "all_day": all_day,
            "method": method, "organizer": org.split(":", 1)[-1] if org else "",
            "location": str(ev.get("LOCATION") or "")[:200],
            "status": str(ev.get("STATUS") or "").upper(),
        }
    return None


def to_meeting(inv: dict) -> dict:
    """Приглашение -> поле meeting в формате оценщика."""
    start = datetime.fromisoformat(inv["start"])
    end = datetime.fromisoformat(inv["end"])
    slot = {"date": start.strftime("%Y-%m-%d"),
            "start": None if inv.get("all_day") else start.strftime("%H:%M"),
            "end": None if inv.get("all_day") else end.strftime("%H:%M")}
    return {
        "detected": inv.get("method") != "CANCEL",
        "kind": "other",
        "proposed": [slot],
        "duration_min": None if inv.get("all_day") else int((end - start).total_seconds() // 60),
        "tz_hint": config.MEET_TZ,
        "quote": f"Приглашение: {inv.get('summary') or '(без темы)'}"[:300],
        "student": None,
        "action": "new",
        "original": None,
        "ical_uid": inv.get("uid"),
        "source": "ics",
    }
