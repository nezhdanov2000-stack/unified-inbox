"""Offline tests for meetings: free slots, option checks, analysis window, .ics, the meeting field.

No network, no Claude. All names and events are made up.
Run: .venv/bin/python -m unittest tests.test_meeting -v
"""
import os
import tempfile
import unittest
from datetime import date, datetime, timedelta

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="inbox-test-"))
os.environ["MEET_EARLIEST"] = "08:00"
os.environ["MEET_LATEST"] = "21:00"

from inbox import evaluator, gcal, ics, meeting  # noqa: E402

TZ = gcal.TZ
D = date(2030, 3, 4)  # Monday
NOW = datetime(2030, 3, 1, 9, 0, tzinfo=TZ)


def at(h, m=0, d=D):
    return datetime(d.year, d.month, d.day, h, m, tzinfo=TZ)


def ev(h1, h2, title="Lesson", uid=None, d=D):
    return gcal.Busy(at(h1, 0, d), at(h2, 0, d), title, ical_uid=uid)


class FreeSlotsTest(unittest.TestCase):
    def test_empty_day_is_one_window(self):
        free = gcal.compute_free([], D, D, timedelta(minutes=60), now=NOW)
        self.assertEqual(free, [(at(8), at(21))])

    def test_back_to_back_no_buffer(self):
        busy = [ev(8, 10, "Class"), ev(10, 11), ev(12, 13)]
        free = gcal.compute_free(busy, D, D, timedelta(minutes=60), now=NOW)
        self.assertEqual(free, [(at(11), at(12)), (at(13), at(21))])

    def test_short_gap_skipped(self):
        busy = [ev(8, 11), gcal.Busy(at(11, 30), at(13), "Lesson")]
        free = gcal.compute_free(busy, D, D, timedelta(minutes=60), now=NOW)
        self.assertEqual(free, [(at(13), at(21))])

    def test_overlapping_and_outside_hours(self):
        busy = [ev(6, 9), gcal.Busy(at(8, 30), at(10), "B"), ev(20, 23)]
        free = gcal.compute_free(busy, D, D, timedelta(minutes=60), now=NOW)
        self.assertEqual(free, [(at(10), at(20))])

    def test_now_cuts_today(self):
        free = gcal.compute_free([], D, D, timedelta(minutes=60), now=at(15, 20))
        self.assertEqual(free, [(at(15, 20), at(21))])

    def test_several_days_and_excluded_uid(self):
        d2 = D + timedelta(days=1)
        busy = [ev(8, 21, uid="invite-1", d=d2)]
        self.assertEqual(gcal.compute_free(busy, d2, d2, timedelta(minutes=60), now=NOW), [])
        self.assertEqual(gcal.compute_free(busy, d2, d2, timedelta(minutes=60), now=NOW, exclude_uid="invite-1"),
                         [(at(8, d=d2), at(21, d=d2))])

    def test_all_day_events(self):
        items = [{"summary": "Friend's birthday", "start": {"date": "2030-03-04"}, "end": {"date": "2030-03-05"}},
                 {"summary": "Vacation", "start": {"date": "2030-03-05"}, "end": {"date": "2030-03-06"}},
                 {"summary": "Lesson", "status": "cancelled",
                  "start": {"dateTime": "2030-03-04T10:00:00+07:00"}, "end": {"dateTime": "2030-03-04T11:00:00+07:00"}},
                 {"summary": "Free", "transparency": "transparent",
                  "start": {"dateTime": "2030-03-04T12:00:00+07:00"}, "end": {"dateTime": "2030-03-04T13:00:00+07:00"}},
                 {"summary": "Lesson", "colorId": "11", "iCalUID": "u1",
                  "start": {"dateTime": "2030-03-04T07:00:00+04:00"}, "end": {"dateTime": "2030-03-04T08:00:00+04:00"}}]
        busy = gcal.busy_from_items(items, "cal")
        self.assertEqual([b.title for b in busy], ["Vacation", "Lesson"])
        self.assertTrue(busy[0].all_day)
        self.assertEqual(busy[1].start, at(10))  # 07:00 +04 = 10:00 Bangkok
        self.assertEqual(busy[1].color, "tomato")


class VerifyOptionsTest(unittest.TestCase):
    busy = [ev(10, 11), ev(14, 16, uid="inv")]
    dur = timedelta(minutes=60)

    def opt(self, h, m=0, end=None):
        s = at(h, m)
        return {"start": s.isoformat(), "end": end.isoformat() if end else None, "reply_text": f"at {h}:{m:02d}"}

    def test_keeps_free_drops_busy(self):
        keep, dropped = meeting.verify_options([self.opt(9), self.opt(10, 30), self.opt(11)], self.busy, self.dur,
                                               now=NOW)
        self.assertEqual([o["start"] for o in keep], [at(9).isoformat(), at(11).isoformat()])
        self.assertEqual(len(dropped), 1)
        self.assertIn("busy", dropped[0])

    def test_back_to_back_is_free(self):
        keep, _ = meeting.verify_options([self.opt(11)], self.busy, self.dur, now=NOW)  # 11–12 right after 10–11
        self.assertEqual(len(keep), 1)

    def test_past_outside_hours_and_garbage(self):
        opts = [self.opt(9), self.opt(20, 30), {"start": "tomorrow", "end": None, "reply_text": ""}]
        keep, dropped = meeting.verify_options(opts, [], self.dur, now=at(12))
        self.assertEqual(keep, [])
        self.assertEqual(len(dropped), 3)

    def test_excluded_invite_and_moscow_offset(self):
        moscow = {"start": "2030-03-04T10:00:00+03:00", "end": "2030-03-04T11:00:00+03:00", "reply_text": ""}
        keep, _ = meeting.verify_options([moscow], self.busy, self.dur, exclude_uid="inv", now=NOW)
        self.assertEqual(keep[0]["start"], at(14).isoformat())  # 10:00 Moscow = 14:00 Bangkok, the invite is excluded
        keep, _ = meeting.verify_options([moscow], self.busy, self.dur, now=NOW)
        self.assertEqual(keep, [])

    def test_naive_time_is_bangkok_and_max_three(self):
        opts = [{"start": f"2030-03-04T{h:02d}:00", "end": None, "reply_text": ""} for h in (8, 12, 17, 18, 19)]
        keep, _ = meeting.verify_options(opts, [], self.dur, now=NOW)
        self.assertEqual(len(keep), 3)
        self.assertEqual(keep[0]["end"], at(9).isoformat())


class WindowAndChecksTest(unittest.TestCase):
    def test_window(self):
        ts = int(at(9).timestamp())
        m = {"proposed": [{"date": "2030-03-05"}, {"date": "2030-03-06"}]}
        self.assertEqual(meeting.window(m, ts, today=D), (date(2030, 3, 5), date(2030, 3, 8)))
        m = {"proposed": [{"date": "2030-03-04"}, {"date": "2030-03-20"}]}
        self.assertEqual(meeting.window(m, ts, today=D), (D, D + timedelta(days=6)))
        self.assertEqual(meeting.window({"proposed": []}, ts, today=D), (D, D + timedelta(days=6)))

    def test_proposed_checks_two_zones(self):
        m = {"proposed": [{"date": "2030-03-04", "start": "10:00", "end": None}], "tz_hint": None}
        lines = meeting.proposed_checks(m, [ev(14, 15)], timedelta(minutes=60), None)
        self.assertEqual(len(lines), 2)
        self.assertIn("Moscow", lines[0])
        self.assertIn("busy", lines[0])   # 10 Moscow = 14 Bangkok
        self.assertIn("free", lines[1])  # 10 Bangkok


class IcsAndParseTest(unittest.TestCase):
    ICS = (b"BEGIN:VCALENDAR\r\nMETHOD:REQUEST\r\nBEGIN:VEVENT\r\nUID:test-uid-1@example.com\r\n"
           b"SUMMARY:Interview\r\nDTSTART:20300305T030000Z\r\nDTEND:20300305T040000Z\r\n"
           b"ORGANIZER:mailto:hr@example.com\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n")

    def test_ics(self):
        inv = ics.parse_ics(self.ICS)
        self.assertEqual(inv["uid"], "test-uid-1@example.com")
        self.assertEqual(inv["start"], "2030-03-05T10:00:00+07:00")
        m = ics.to_meeting(inv)
        self.assertEqual(m["proposed"], [{"date": "2030-03-05", "start": "10:00", "end": "11:00"}])
        self.assertEqual(m["duration_min"], 60)
        self.assertEqual(m["ical_uid"], "test-uid-1@example.com")

    def test_meeting_field(self):
        raw = {"importance": 2, "summary": "s", "reason": "r", "draft": None, "topic": "t", "category": "students",
               "meeting": {"detected": True, "kind": "lesson", "duration_min": 60, "tz_hint": None,
                           "proposed": [{"date": "2030-03-05", "start": "18:00", "end": None},
                                        {"date": "tomorrow", "start": None, "end": None}],
                           "quote": "let's do tomorrow at 18", "student": "Student"}}
        res = evaluator._parse(raw)
        self.assertEqual(len(res["meeting"]["proposed"]), 1)
        self.assertEqual(res["lesson"]["datetime"], "2030-03-05 18:00")
        raw["meeting"] = {"detected": False, "kind": "other", "proposed": [], "duration_min": None,
                          "tz_hint": None, "quote": "", "student": None}
        res = evaluator._parse(raw)
        self.assertIsNone(res["meeting"])
        self.assertIsNone(res["lesson"])


if __name__ == "__main__":
    unittest.main()
