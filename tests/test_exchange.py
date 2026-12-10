"""Offline tests for the "Exchange" and "Contacts" sheets: no network, no Telegram, no Claude.

All names, ids and amounts are made up.
Run: .venv/bin/python -m unittest tests.test_exchange -v
"""
import asyncio
import json
import os
import re
import tempfile
import unittest
from datetime import datetime, timedelta
from unittest import mock

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="inbox-test-"))

from inbox import db, exchange, gcal, outbox  # noqa: E402
from inbox.evaluator import _payment  # noqa: E402
from inbox.panel import Panel  # noqa: E402
from tests.test_meeting_actions import FakeBot  # noqa: E402

TZ = gcal.TZ
STUDENTS = [{"id": "S-T1", "name": "Tim 🎸"}, {"id": "S-T2", "name": "Iva ⚽️"}, {"id": "S-T3", "name": "Iva 🎨"}]


class FakeSheets:
    """In-memory sheet: {name: [dict]}; the key is the first (or second) column."""

    def __init__(self, rows=None):
        self.data = {"Exchange": list(rows or []), "Contacts": []}
        self.keys = {"Exchange": "id", "Contacts": "chat/address"}

    def rows(self, name):
        return [(i, dict(r)) for i, r in enumerate(self.data[name], start=2)]

    def append(self, name, values):
        self.data[name].append(dict(values))

    def update_by_key(self, name, key, values, key_col=1):
        k = self.keys[name]
        for r in self.data[name]:
            if r.get(k) == key:
                r.update(values)
                return True
        return False


def clean(conn):
    for t in ("messages", "notifications", "exchange", "contacts", "outbox", "pending_meetings"):
        conn.execute(f"DELETE FROM {t}")
    conn.execute("DELETE FROM kv WHERE k LIKE 'exchange_seq:%'")


def add_msg(conn, *, mid, source, chat_key, sender, text="Hi", category="students", meta=None, notif=True):
    conn.execute(
        """INSERT INTO messages(id, source, chat_id, msg_id, chat_key, sender, text, ts, kind, eval_status,
           importance, summary, topic, category, meta, created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (mid, source, 50, 1, chat_key, sender, text, db.now() - 30, "personal", "evaluated", 3, "summary", "topic",
         category, json.dumps(meta or {}), db.now()))
    if not notif:
        return None
    return conn.execute("INSERT INTO notifications(message_ids, importance, body, state, created_at) "
                        "VALUES(?,?,?,?,?)", (json.dumps([mid]), 3, "", "active", db.now())).lastrowid


class ExchangeLogicTest(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect()
        clean(self.conn)

    def test_ids(self):
        day = datetime(2030, 1, 2)
        self.assertEqual(exchange.next_id(self.conn, day=day), "U-20300102-01")
        self.assertEqual(exchange.next_id(self.conn, day=day), "U-20300102-02")
        self.assertRegex(exchange.add_ui(self.conn, "payment_claimed", summary="x"), r"^U-\d{8}-\d{2}$")

    def test_lesson_events(self):
        s = datetime(2030, 1, 3, 16, tzinfo=TZ)
        p = {"student_id": "S-T1", "who": "Tim", "message_id": "tg:50:1", "original": {"date": "2030-01-02"}}
        base = {"lesson": True, "title": "Tim 🎸", "start": s.isoformat(), "end": (s + timedelta(hours=1)).isoformat()}
        a = exchange.get(self.conn, exchange.lesson_event(self.conn, "create", p, base))
        self.assertEqual((a["type"], a["lesson_date"], a["status"], a["origin"]), ("lesson_added", "2030-01-03", "new", "UI"))
        m = exchange.get(self.conn, exchange.lesson_event(self.conn, "move", p, dict(base, **{"from": "Wed 02.01 16:00–17:00"})))
        self.assertEqual(m["type"], "lesson_moved")
        self.assertIn("→", m["summary"])
        c = exchange.get(self.conn, exchange.lesson_event(self.conn, "delete", p, {"lesson": True, "title": "Tim 🎸",
                                                                                   "from": "Wed 02.01 16:00–17:00"}))
        self.assertEqual((c["type"], c["lesson_date"], c["source_msg"]), ("lesson_cancelled", "2030-01-02", "tg:50:1"))
        self.assertIsNone(exchange.lesson_event(self.conn, "create", p, dict(base, lesson=False)))

    def test_payment_claimed(self):
        self.assertEqual(_payment({"detected": True, "amount": 1500, "currency": "thb"}),
                         {"detected": True, "amount": 1500, "currency": "THB"})
        self.assertIsNone(_payment({"detected": False, "amount": None, "currency": None}))
        exchange.save_contact(self.conn, chat_key="tg:50", source="telegram", name="Tim", student_id="S-T1",
                              role="parent")
        msg = {"id": "tg:50:7", "chat_key": "tg:50", "sender": "Tim"}
        ex_id = exchange.payment_claimed(self.conn, msg, {"detected": True, "amount": 1500, "currency": None})
        r = exchange.get(self.conn, ex_id)
        self.assertEqual((r["type"], r["student_id"], r["source_msg"]), ("payment_claimed", "S-T1", "tg:50:7"))
        self.assertIn("1500", r["summary"])
        self.assertIsNone(exchange.payment_claimed(self.conn, msg, {"detected": True}))  # once per message
        self.assertIsNone(exchange.payment_claimed(self.conn, dict(msg, id="tg:50:8"), None))

    def test_take_flush_follow(self):
        sheet = FakeSheets([
            {"id": "D-1", "from": "DT", "type": "payment_reminder", "Student ID": "S-T1", "who": "Tim",
             "summary": "owes 3000 THB for 2 lessons", "status": "new"},
            {"id": "D-2", "from": "DT", "type": "payment_reminder", "status": "taken"},
            {"id": "D-3", "from": "DT", "type": "something else", "status": "new"},
            {"id": "U-x", "from": "UI", "type": "lesson_added", "status": "new"},
        ])
        self.assertEqual(exchange.take_dt(self.conn, sheet.rows("Exchange")), ["D-1"])
        self.assertEqual(exchange.take_dt(self.conn, sheet.rows("Exchange")), [])  # already taken
        ui = exchange.add_ui(self.conn, "lesson_moved", student_id="S-T1", summary="moved")
        exchange.save_contact(self.conn, chat_key="tg:50", source="telegram", name="Tim", student_id="S-T1",
                              role="student")
        self.assertEqual(exchange.flush(self.conn, sheet), 3)
        rows = {r["id"]: r for r in sheet.data["Exchange"]}
        self.assertEqual(rows["D-1"]["status"], "taken")
        self.assertEqual(rows["D-1"]["summary"], "owes 3000 THB for 2 lessons")  # the DT row is not rewritten
        self.assertEqual((rows[ui]["from"], rows[ui]["status"], rows[ui]["type"]), ("UI", "new", "lesson_moved"))
        self.assertEqual(sheet.data["Contacts"][0]["Student ID"], "S-T1")
        self.assertEqual(exchange.flush(self.conn, sheet), 0)
        # sending through the outbox → done
        add_msg(self.conn, mid="tg:50:1", source="telegram", chat_key="tg:50", sender="Tim", notif=False)
        oid = outbox.create(self.conn, origin="bot", target_id="tg:50:1", source="telegram", text="t",
                            status=outbox.SENT)
        self.conn.execute("UPDATE exchange SET outbox_id=? WHERE id='D-1'", (oid,))
        self.assertEqual(len(exchange.follow_outbox(self.conn)), 1)
        self.assertEqual(exchange.get(self.conn, "D-1")["status"], "done")
        exchange.flush(self.conn, sheet)
        self.assertEqual(rows["D-1"]["status"], "done")
        self.assertTrue(rows["D-1"]["processed"])

    def test_guess_student(self):
        g = exchange.guess_student
        self.assertEqual(g("Tim Example (+70000000000)", students=STUDENTS)["id"], "S-T1")
        self.assertIsNone(g("Iva", students=STUDENTS))  # two students with this name
        self.assertEqual(g("Iva", hint_id="S-T3", students=STUDENTS)["id"], "S-T3")
        self.assertIsNone(g("Stranger", students=STUDENTS))

    def test_cleanup_touches_only_inbox(self):
        from inbox import cleanup
        src = open(cleanup.__file__, encoding="utf-8").read()
        self.assertNotRegex(src, r"\bEXCHANGE\b|\bCONTACTS\b|FROM exchange|FROM contacts")


class PanelExchangeTest(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect()
        clean(self.conn)
        self.bot = FakeBot(self.conn)
        self.panel = Panel(self.bot)
        self.loop = asyncio.new_event_loop()
        self.p = mock.patch.object(gcal, "students", lambda: STUDENTS)
        self.p.start()

    def tearDown(self):
        self.p.stop()
        self.loop.close()

    def press(self, data):
        self.loop.run_until_complete(self.panel.on_callback(data, {"id": "cq", "message": {"message_id": None}}))
        return self.panel.render()

    def names(self, kb):
        return [b["text"] for row in kb["inline_keyboard"] for b in row]

    def reminder(self, chat_key, source, sender):
        add_msg(self.conn, mid=f"{chat_key}:1", source=source, chat_key=chat_key, sender=sender, notif=False,
                meta={"jid": "70000000002@s.whatsapp.net"} if source == "whatsapp" else None)
        exchange.save_contact(self.conn, chat_key=chat_key, source=source, name=sender, student_id="S-T1",
                              role="student")
        exchange.take_dt(self.conn, [(2, {"id": "D-9", "from": "DT", "type": "payment_reminder", "Student ID": "S-T1",
                                          "who": "Tim", "summary": "owes 3000 THB, 2 lessons", "status": "new"})])
        self.conn.execute("UPDATE exchange SET draft='Hi! A reminder about the payment: 3000 THB for 2 lessons.' "
                          "WHERE id='D-9'")

    def test_reminder_telegram(self):
        self.reminder("tg:50", "telegram", "Tim")
        self.panel.go_home()
        text, kb = self.panel.render()
        self.assertIn("payment reminder", text)
        text, kb = self.press("p:pv:D-9")
        self.assertIn("3000 THB for 2 lessons", text)
        self.assertEqual([n for n in self.names(kb) if n.startswith(("✅", "✏️", "🚫"))],
                         ["✅ Send", "✏️ Edit", "🚫 Not needed"])
        # "Edit" → own text
        self.press("p:pe:D-9")
        self.loop.run_until_complete(self.panel.on_text("Good afternoon! 3000 THB for 2 lessons, whenever convenient."))
        self.assertEqual(self.panel.st["view"], "pay")
        # "Send" → preview (nothing sent yet) → "✅ Send"
        text, kb = self.press("p:ps:D-9")
        self.assertEqual(self.panel.st["view"], "preview")
        o = self.conn.execute("SELECT * FROM outbox").fetchone()
        self.assertEqual((o["status"], o["text"]), ("draft", "Good afternoon! 3000 THB for 2 lessons, whenever convenient."))
        self.press(f"p:os:{o['id']}")
        self.assertEqual(self.conn.execute("SELECT status FROM outbox").fetchone()[0], "confirmed")
        self.assertEqual(exchange.get(self.conn, "D-9")["status"], "taken")
        outbox.set_status(self.conn, o["id"], outbox.SENT, "sent")
        exchange.follow_outbox(self.conn)
        self.assertEqual(exchange.get(self.conn, "D-9")["status"], "done")

    def test_reminder_whatsapp_copy_and_reject(self):
        self.reminder("wa:70000000002@s.whatsapp.net", "whatsapp", "Tim")
        text, kb = self.press("p:ps:D-9")
        self.assertEqual(self.panel.st["view"], "copy")
        self.assertIn("<pre>Hi! A reminder", text)
        self.assertIn("https://wa.me/70000000002?text=", text)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM outbox").fetchone()[0], 0)
        self.press("p:pn:D-9")
        r = exchange.get(self.conn, "D-9")
        self.assertEqual((r["status"], r["synced"]), ("rejected", 0))

    def test_contact_question_once(self):
        nid = add_msg(self.conn, mid="tg:60:1", source="telegram", chat_key="tg:60", sender="Tim (@tim)")
        text, kb = self.press(f"p:i:{nid}")
        self.assertIn("Is this student <b>Tim 🎸</b> (S-T1)?", text)
        self.assertIn("✅ Yes", self.names(kb))
        self.press(f"p:cy:{nid}")
        c = exchange.contact(self.conn, "tg:60")
        self.assertEqual((c["student_id"], c["role"]), ("S-T1", "student"))
        text, kb = self.press(f"p:i:{nid}")
        self.assertNotIn("Is this student", text)
        self.assertNotIn("✅ Yes", self.names(kb))
        # "Choose" → student → parent
        nid2 = add_msg(self.conn, mid="tg:61:1", source="telegram", chat_key="tg:61", sender="Mom")
        text, kb = self.press(f"p:i:{nid2}")
        self.assertIn("📋 Choose", self.names(kb))
        text, kb = self.press(f"p:cp:{nid2}")
        self.assertTrue(any("S-T3" in n for n in self.names(kb)))
        self.press(f"p:cs:{nid2}.2")
        self.press(f"p:cr:{nid2}.p")
        c = exchange.contact(self.conn, "tg:61")
        self.assertEqual((c["student_id"], c["role"]), ("S-T3", "parent"))
        # "No" is remembered too: no more questions
        nid3 = add_msg(self.conn, mid="tg:62:1", source="telegram", chat_key="tg:62", sender="Someone")
        self.press(f"p:cn:{nid3}")
        self.assertEqual(exchange.contact(self.conn, "tg:62")["role"], "other")
        text, _ = self.press(f"p:i:{nid3}")
        self.assertNotIn("Is this student", text)
        # not students: no question
        nid4 = add_msg(self.conn, mid="tg:63:1", source="telegram", chat_key="tg:63", sender="Tim", category="work")
        text, _ = self.press(f"p:i:{nid4}")
        self.assertNotIn("Is this student", text)


if __name__ == "__main__":
    unittest.main()
