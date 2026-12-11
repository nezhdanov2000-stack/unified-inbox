"""Offline tests for the meeting and calendar buttons: no network, no Telegram, no Claude.

The calendar is mocked, the bot is mocked (the Bot API is never really called).
All names, numbers and events are made up.
Run: .venv/bin/python -m unittest tests.test_meeting_actions -v
"""
import asyncio
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta
from unittest import mock

os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="inbox-test-")

from inbox import actions, db, gcal, pending  # noqa: E402
from inbox.bot_replies import Replies  # noqa: E402
from inbox.panel import Panel  # noqa: E402

TZ = gcal.TZ
FUT = (datetime.now(TZ) + timedelta(days=3)).replace(hour=16, minute=0, second=0, microsecond=0)


def iso(dt):
    return dt.isoformat()


class FakeBot:
    def __init__(self, conn):
        self.conn = conn
        self.owner = 1
        self.calls = []
        self.replies = Replies(self)

    async def call(self, method, **kw):
        self.calls.append((method, kw))
        return {"message_id": 100 + len(self.calls)}

    async def ensure_sheets(self):
        return False

    async def ack(self, ids):
        return len(ids)


def add_message(conn, *, mid, source, chat_key, sender, meeting, analysis, meta=None):
    conn.execute(
        """INSERT INTO messages(id, source, chat_id, msg_id, chat_key, sender, text, ts, kind, eval_status,
           importance, summary, topic, category, meta, meeting, created_at)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (mid, source, 42, 7, chat_key, sender, "Can we do Thursday at 16?", int(datetime.now().timestamp()) - 60,
         "personal", "evaluated", 4, "asks for a lesson", "lesson on Thursday", "students",
         json.dumps(meta or {}), json.dumps({"meeting": meeting, "analysis": analysis}, ensure_ascii=False),
         db.now()))
    cur = conn.execute("INSERT INTO notifications(message_ids, importance, body, state, next_at, created_at) "
                       "VALUES(?,?,?,?,?,?)", (json.dumps([mid]), 4, "", "active", None, db.now()))
    return cur.lastrowid


MEETING = {"detected": True, "kind": "lesson", "action": "new", "original": None,
           "proposed": [{"date": FUT.strftime("%Y-%m-%d"), "start": "16:00", "end": None}],
           "duration_min": 60, "tz_hint": "Asia/Bangkok", "quote": "at 16?", "student": "Test"}
ANALYSIS = {"status": "free", "verdict": "free", "tz_assumed": "Asia/Bangkok", "tz_confidence": "high",
            "accept_reply_text": "Yes, 16:00 works!", "student_id": "S-T1", "note": "",
            "options": [{"start": iso(FUT + timedelta(hours=1)), "end": iso(FUT + timedelta(hours=2)),
                         "reply_text": "I can do 17:00"},
                        {"start": iso(FUT + timedelta(days=1)), "end": iso(FUT + timedelta(days=1, hours=1)),
                         "reply_text": "I can do the next day at 16:00"}]}


class PendingLogicTest(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect()
        self.conn.execute("DELETE FROM pending_meetings")

    def test_proposed_slot_moscow(self):
        m = dict(MEETING, tz_hint="Europe/Moscow")
        slot = pending.proposed_slot(m, {"tz_assumed": "Europe/Moscow"})
        self.assertEqual(datetime.fromisoformat(slot["start"]).hour, 20)  # 16 Moscow = 20 Bangkok
        self.assertEqual(datetime.fromisoformat(slot["end"]) - datetime.fromisoformat(slot["start"]),
                         timedelta(hours=1))

    def test_create_choose_expire(self):
        msg = {"id": "t:1", "chat_key": "tg:1", "source": "telegram", "sender": "Test"}
        slots = [{"start": iso(FUT), "end": iso(FUT + timedelta(hours=1))},
                 {"start": iso(FUT + timedelta(days=1)), "end": iso(FUT + timedelta(days=1, hours=1))}]
        pid = pending.create(self.conn, msg=msg, meeting=MEETING, analysis=ANALYSIS, slots=slots,
                             status=pending.PROPOSED)
        self.assertEqual(pending.open_for_chat(self.conn, "tg:1")["id"], pid)
        self.assertIn("2)", pending.context_for_model(pending.get(self.conn, pid)))
        p = pending.choose(self.conn, pid, 2)
        self.assertEqual(p["status"], pending.AGREED)
        self.assertEqual(p["slot"], slots[1])
        self.assertEqual(p["agreed_by"], "them")
        self.assertEqual([x["id"] for x in pending.actionable(self.conn)], [pid])
        self.assertIsNone(pending.choose(self.conn, pid, 1))  # no longer proposed
        # proposed with no answer for 7 days → dropped
        pid2 = pending.create(self.conn, msg=dict(msg, chat_key="tg:2"), meeting=MEETING, analysis=ANALYSIS,
                              slots=slots, status=pending.PROPOSED)
        self.assertEqual(pending.expire(self.conn, now=datetime.now(TZ) + timedelta(days=1)), 0)
        # day 6: the agreed slot (in 4–5 days) has passed, the proposed one still waits for an answer
        self.assertEqual(pending.expire(self.conn, now=datetime.now(TZ) + timedelta(days=6)), 1)
        self.assertEqual(pending.get(self.conn, pid)["status"], pending.DROPPED)
        self.assertEqual(pending.get(self.conn, pid2)["status"], pending.PROPOSED)
        # day 8: proposed with no answer for 7 days → dropped
        self.assertEqual(pending.expire(self.conn, now=datetime.now(TZ) + timedelta(days=8)), 1)
        self.assertEqual(pending.get(self.conn, pid2)["status"], pending.DROPPED)

    def test_event_body(self):
        s, e = FUT, FUT + timedelta(hours=1)
        lesson = gcal.event_body("Ivan ⚽️", s, e, lesson=True)
        self.assertEqual(lesson["colorId"], "10")
        other = gcal.event_body("Alex — call", s, e, lesson=False)
        self.assertNotIn(other["colorId"], gcal.GREEN_COLORS)
        self.assertEqual(other["reminders"]["overrides"], [{"method": "popup", "minutes": 30}])
        self.assertNotIn("attendees", other)
        self.assertNotIn("attendees", lesson)

    def test_clean_topic(self):
        # Russian topics stay Russian: clean_topic matches Russian and English text
        cases = {"созвон в субботу в 15:00": "созвон", "созвон по проекту в понедельник": "созвон по проекту",
                 "встреча 14 декабря в 19:00 по МСК": "встреча", "обсудить договор завтра вечером": "обсудить договор",
                 "занятие в четверг в 16": "занятие", "перенос урока на 14.12, 15:00–16:00": "перенос урока",
                 "в 10 утра": "meeting", "": "meeting", "2 урока английского": "2 урока английского",
                 # English topics
                 "call on Saturday at 3pm": "call", "meeting Dec 14 at 19:00 MSK": "meeting",
                 "discuss the contract tomorrow evening": "discuss the contract"}
        for src, want in cases.items():
            self.assertEqual(pending.clean_topic(src), want, src)

    def test_pick_lesson(self):
        items = [{"id": "a", "summary": "Ivan ⚽️", "colorId": "10", "start": {"dateTime": "2030-01-01T10:00:00+07:00"}},
                 {"id": "b", "summary": "Ivan ⚽️", "colorId": "10", "start": {"dateTime": "2030-01-01T18:00:00+07:00"}},
                 {"id": "c", "summary": "Ivan ⚽️", "start": {"dateTime": "2030-01-01T12:00:00+07:00"}},
                 {"id": "d", "summary": "Ivan", "colorId": "10", "start": {"dateTime": "2030-01-01T12:00:00+07:00"}}]
        hint = datetime(2030, 1, 1, 17, tzinfo=TZ)
        self.assertEqual(gcal.pick_lesson(items, "Ivan ⚽", hint)["id"], "b")
        self.assertIsNone(gcal.pick_lesson(items[2:3], "Ivan ⚽️"))  # not green: not a lesson

    def _p(self, **kw):
        base = {"kind": "lesson", "action": "new", "student_id": "S-T1", "who": "Test <t@example.com>",
                "topic": "lesson", "slot": {"start": iso(FUT), "end": iso(FUT + timedelta(hours=1))},
                "original": None, "status": pending.AGREED}
        base.update(kw)
        return base

    def test_plan(self):
        with mock.patch.object(gcal, "students", lambda: [{"id": "S-T1", "name": "Test 🎸"}]), \
                mock.patch.object(gcal, "get_busy", lambda s, e: []):
            pl = pending.plan(self._p())
            self.assertEqual((pl["op"], pl["title"], pl["lesson"]), ("create", "Test 🎸", True))
            pl = pending.plan(self._p(kind="personal", topic="call on Saturday at 3pm"))
            self.assertEqual(pl["title"], "Test — call")
            self.assertFalse(pl["lesson"])
            self.assertIn("error", pending.plan(self._p(student_id=None)))
        busy = [gcal.Busy(FUT, FUT + timedelta(hours=1), "Another lesson", event_id="x")]
        ev = {"id": "x", "start": {"dateTime": iso(FUT - timedelta(days=1))},
              "end": {"dateTime": iso(FUT - timedelta(days=1) + timedelta(hours=1))}}
        with mock.patch.object(gcal, "students", lambda: [{"id": "S-T1", "name": "Test 🎸"}]), \
                mock.patch.object(gcal, "get_busy", lambda s, e: busy), \
                mock.patch.object(gcal, "find_lesson", lambda name, day, hint=None: ev):
            self.assertEqual(pending.plan(self._p())["conflicts"], [busy[0].short()])
            orig = {"date": (FUT - timedelta(days=1)).strftime("%Y-%m-%d"), "start": "16:00"}
            pl = pending.plan(self._p(action="reschedule", original=orig))
            self.assertEqual((pl["op"], pl["event_id"], pl["conflicts"]), ("move", "x", []))  # the event itself is not a conflict
            pl = pending.plan(self._p(action="cancel", original=orig, slot=None))
            self.assertEqual(pl["op"], "delete")

    def test_execute_refuses_conflict_and_logs(self):
        msg = {"id": "t:9", "chat_key": "tg:9", "source": "telegram", "sender": "Test"}
        slot = {"start": iso(FUT), "end": iso(FUT + timedelta(hours=1))}
        pid = pending.create(self.conn, msg=msg, meeting=dict(MEETING, kind="personal"), analysis=ANALYSIS,
                             slots=[slot], status=pending.AGREED, agreed_by="me")
        busy = [gcal.Busy(FUT, FUT + timedelta(hours=1), "Busy")]
        create = mock.Mock(return_value={"id": "new1"})
        with mock.patch.object(gcal, "get_busy", lambda s, e: busy), mock.patch.object(gcal, "create_event", create):
            ok, line = pending.execute(self.conn, pid)
        self.assertFalse(ok)
        create.assert_not_called()
        with mock.patch.object(gcal, "get_busy", lambda s, e: []), mock.patch.object(gcal, "create_event", create):
            ok, line = pending.execute(self.conn, pid)
        self.assertTrue(ok, line)
        self.assertIn("In calendar: Test — ", line)
        self.assertEqual(create.call_args.args[3], False)  # not a lesson → not green
        self.assertEqual(pending.get(self.conn, pid)["status"], pending.SCHEDULED)
        log = actions.LOG_PATH.read_text().splitlines()
        self.assertEqual(json.loads(log[-1])["action"], "calendar_create")
        self.assertFalse(any("token" in l.lower() for l in log))


class PanelFlowTest(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect()
        for t in ("messages", "notifications", "pending_meetings", "outbox"):
            self.conn.execute(f"DELETE FROM {t}")
        self.bot = FakeBot(self.conn)
        self.panel = Panel(self.bot)
        self.loop = asyncio.new_event_loop()

    def tearDown(self):
        self.loop.close()

    def press(self, data):
        self.loop.run_until_complete(self.panel.on_callback(data, {"id": "cq", "message": {"message_id": None}}))
        return self.panel.render()

    def kb_texts(self, kb):
        return [b["text"] for row in kb["inline_keyboard"] for b in row]

    def test_telegram_variant_to_calendar(self):
        nid = add_message(self.conn, mid="tg:42:7", source="telegram", chat_key="tg:42", sender="Test",
                          meeting=MEETING, analysis=ANALYSIS)
        text, kb = self.press(f"p:i:{nid}")
        names = self.kb_texts(kb)
        self.assertIn("📅 <b>Meeting</b>", text)
        self.assertTrue(any(n.startswith("Option 1") for n in names))
        self.assertTrue(any(n.startswith("Option 2") for n in names))
        self.assertIn("✅ Accept", names)
        self.assertIn("✍️ Own reply", names)
        self.assertIn("⏭ Skip", names)
        # tap 1: "Option 2" → draft in the outbox and a preview
        text, kb = self.press(f"p:mo:{nid}.2")
        self.assertEqual(self.panel.st["view"], "preview")
        o = self.conn.execute("SELECT * FROM outbox").fetchone()
        self.assertEqual((o["text"], o["status"]), ("I can do the next day at 16:00", "draft"))
        self.assertIn("✅ Send", self.kb_texts(kb))
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM pending_meetings").fetchone()[0], 0)
        # tap 2: "Send" → queue + pending meeting (the chosen option first)
        self.press(f"p:os:{o['id']}")
        self.assertEqual(self.conn.execute("SELECT status FROM outbox").fetchone()[0], "confirmed")
        p = pending.open_for_chat(self.conn, "tg:42")
        self.assertEqual(p["status"], pending.PROPOSED)
        self.assertEqual(p["slots"][0]["start"], ANALYSIS["options"][1]["start"])
        # the other side confirmed → "confirmed … Add to calendar?" on the home view
        pending.choose(self.conn, p["id"], 1)
        self.panel.go_home()
        text, kb = self.panel.render()
        self.assertIn("confirmed", text)
        self.assertTrue(any(n.startswith("📅 Add to calendar") for n in self.kb_texts(kb)))
        # tap 1: confirmation screen; tap 2: create
        with mock.patch.object(gcal, "students", lambda: [{"id": "S-T1", "name": "Test 🎸"}]), \
                mock.patch.object(gcal, "get_busy", lambda s, e: []), \
                mock.patch.object(gcal, "create_event", mock.Mock(return_value={"id": "ev1"})) as create:
            text, kb = self.press(f"p:mc:{p['id']}")
            self.assertIn("Create event", text)
            self.assertIn("Test 🎸", text)
            create.assert_not_called()
            text, kb = self.press(f"p:mcy:{p['id']}")
            create.assert_called_once()
        self.assertIn("📅 In calendar: Test 🎸", text)
        self.assertEqual(pending.get(self.conn, p["id"])["status"], pending.SCHEDULED)

    def test_agree_shows_calendar_button_right_away(self):
        nid = add_message(self.conn, mid="tg:42:8", source="telegram", chat_key="tg:43", sender="Test",
                          meeting=MEETING, analysis=ANALYSIS)
        self.press(f"p:ma:{nid}")
        o = self.conn.execute("SELECT * FROM outbox").fetchone()
        self.assertEqual(o["text"], "Yes, 16:00 works!")
        text, kb = self.press(f"p:os:{o['id']}")
        self.assertTrue(any(n.startswith("📅 Add to calendar") for n in self.kb_texts(kb)))
        self.assertIn("you agreed to", text)

    def test_whatsapp_copy_and_link(self):
        nid = add_message(self.conn, mid="wa:x:1", source="whatsapp", chat_key="wa:123@lid",
                          sender="Test (+70000000001)", meeting=MEETING, analysis=ANALYSIS,
                          meta={"jid": "123@lid"})
        text, kb = self.press(f"p:i:{nid}")
        self.assertNotIn("✍️ Own reply", self.kb_texts(kb))  # no replies to WhatsApp from here
        text, kb = self.press(f"p:mo:{nid}.1")
        self.assertEqual(self.panel.st["view"], "copy")
        self.assertIn("<pre>I can do 17:00</pre>", text)
        self.assertIn("https://wa.me/70000000001?text=I%20can%20do", text)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM outbox").fetchone()[0], 0)
        self.assertFalse(any(m == "sendMessage" and kw.get("chat_id") != 1 for m, kw in self.bot.calls))

    def test_skip_and_cancel_lesson(self):
        nid = add_message(self.conn, mid="tg:42:9", source="telegram", chat_key="tg:44", sender="Test",
                          meeting=MEETING, analysis=ANALYSIS)
        text, kb = self.press(f"p:mk:{nid}")
        text, kb = self.press(f"p:i:{nid}")
        self.assertIn("✍️ Reply", self.kb_texts(kb))
        self.assertFalse(any(n.startswith("Option") for n in self.kb_texts(kb)))
        cancel = dict(MEETING, action="cancel", proposed=[],
                      original={"date": FUT.strftime("%Y-%m-%d"), "start": "16:00"})
        nid2 = add_message(self.conn, mid="tg:42:10", source="telegram", chat_key="tg:45", sender="Test",
                           meeting=cancel, analysis={"status": "unclear", "verdict": "unclear", "options": [],
                                                     "student_id": "S-T1", "cancel": True})
        text, kb = self.press(f"p:i:{nid2}")
        self.assertIn("🗑 Remove lesson from calendar", self.kb_texts(kb))
        ev = {"id": "les1", "start": {"dateTime": iso(FUT)}, "end": {"dateTime": iso(FUT + timedelta(hours=1))}}
        with mock.patch.object(gcal, "students", lambda: [{"id": "S-T1", "name": "Test 🎸"}]), \
                mock.patch.object(gcal, "find_lesson", lambda n, d, h=None: ev), \
                mock.patch.object(gcal, "delete_event", mock.Mock()) as delete:
            text, kb = self.press(f"p:mx:{nid2}")
            self.assertIn("Delete lesson from calendar", text)
            delete.assert_not_called()  # the first tap deletes nothing
            text, kb = self.press(f"p:mcy:{self.panel.st['cal']['pid']}")
            delete.assert_called_once_with("les1")
        self.assertIn("🗑 Removed from calendar: Test 🎸", text)

    def _cancel_without_id(self, chat_key, mid):
        cancel = dict(MEETING, action="cancel", proposed=[],
                      original={"date": FUT.strftime("%Y-%m-%d"), "start": None})
        return add_message(self.conn, mid=mid, source="telegram", chat_key=chat_key, sender="Test",
                           meeting=cancel, analysis={"status": "unclear", "verdict": "unclear", "options": [],
                                                     "student_id": None, "cancel": True})

    def _remove(self, nid):
        ev = {"id": "les2", "start": {"dateTime": iso(FUT)}, "end": {"dateTime": iso(FUT + timedelta(hours=1))}}
        with mock.patch.object(gcal, "students", lambda: [{"id": "S-T1", "name": "Test 🎸"}]), \
                mock.patch.object(gcal, "find_lesson", lambda n, d, h=None: ev), \
                mock.patch.object(gcal, "delete_event", mock.Mock()) as delete:
            text, kb = self.press(f"p:mx:{nid}")
            if "Delete lesson from calendar" not in text:
                return text, kb, delete
            text, kb = self.press(f"p:mcy:{self.panel.st['cal']['pid']}")
        return text, kb, delete

    def test_cancel_takes_student_from_contacts(self):
        from inbox import exchange
        exchange.save_contact(self.conn, chat_key="tg:46", source="telegram", name="Test",
                              student_id="S-T1", role="student")
        nid = self._cancel_without_id("tg:46", "tg:46:1")
        text, kb, delete = self._remove(nid)
        delete.assert_called_once_with("les2")
        self.assertIn("🗑 Removed from calendar: Test 🎸", text)

    def test_cancel_without_student_says_remove(self):
        nid = self._cancel_without_id("tg:47", "tg:47:1")
        text, kb, delete = self._remove(nid)
        delete.assert_not_called()
        self.assertIn("cannot remove the lesson", text)
        self.assertIn("✖️ Don't remove", self.kb_texts(kb))
        # Gleb then says who this chat is: the open request gets the ID and removal works
        from inbox import exchange
        exchange.save_contact(self.conn, chat_key="tg:47", source="telegram", name="Test",
                              student_id="S-T1", role="student")
        pid = self.panel.st["cal"]["pid"]
        self.assertEqual(pending.get(self.conn, pid)["student_id"], "S-T1")
        with mock.patch.object(gcal, "students", lambda: [{"id": "S-T1", "name": "Test 🎸"}]), \
                mock.patch.object(gcal, "find_lesson", lambda n, d, h=None: {
                    "id": "les3", "start": {"dateTime": iso(FUT)}, "end": {"dateTime": iso(FUT)}}), \
                mock.patch.object(gcal, "delete_event", mock.Mock()) as delete:
            ok, line = pending.execute(self.conn, pid)
        self.assertTrue(ok)
        delete.assert_called_once_with("les3")


if __name__ == "__main__":
    unittest.main()
