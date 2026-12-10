"""Offline tests for selecting several rows in the panel list: no network, no Telegram.

Mail is mocked (nothing really goes to the trash). The data is made up.
Run: .venv/bin/python -m unittest tests.test_panel_select -v
"""
import asyncio
import json
import os
import tempfile
import unittest
from unittest import mock

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="inbox-test-"))

from inbox import db, mail_trash  # noqa: E402
from inbox.panel import PAGE, Panel  # noqa: E402
from tests.test_meeting_actions import FakeBot  # noqa: E402

SRC = "mailtest"


class AckBot(FakeBot):
    def __init__(self, conn):
        super().__init__(conn)
        self.acked = []

    async def ack(self, ids):
        self.acked += list(ids)
        for nid in ids:
            self.conn.execute("UPDATE notifications SET state='acked' WHERE id=?", (nid,))
        return len(ids)


def add(conn, i, source=SRC, imp=2):
    mid = f"{source}:1:{i}"
    meta = {"subject": f"Email {i}", "uidvalidity": 1, "uid": i} if source == SRC else {}
    conn.execute(
        """INSERT INTO messages(id, source, chat_id, msg_id, chat_key, sender, text, ts, kind, eval_status,
           importance, summary, topic, category, meta, status, created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (mid, source, 1, i, f"{source}:a{i}", f"Sender {i} <a{i}@example.com>", "text", db.now() - 60 - i,
         "email" if source == SRC else "personal", "evaluated", imp, "summary", f"topic {i}", "other",
         json.dumps(meta), "new", db.now()))
    return conn.execute("INSERT INTO notifications(message_ids, importance, body, state, created_at) "
                        "VALUES(?,?,?,?,?)", (json.dumps([mid]), imp, "", "digest", db.now())).lastrowid


class SelectTest(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect()
        for t in ("messages", "notifications", "outbox", "pending_meetings", "exchange", "contacts"):
            self.conn.execute(f"DELETE FROM {t}")
        self.bot = AckBot(self.conn)
        self.bot.replies.mail = {SRC: mock.Mock(user="test@example.com")}
        self.panel = Panel(self.bot)
        self.loop = asyncio.new_event_loop()
        self.nids = [add(self.conn, i) for i in range(1, PAGE + 3)]  # more than one page
        self.tg = add(self.conn, 99, source="telegram")
        self.press(f"p:s:{SRC}")
        # order of rows on screen (number 1, 2, …): older emails on top
        self.order = [i.nid for i in self.panel.in_scope(self.panel.items(), f"src:{SRC}")]

    def tearDown(self):
        self.loop.close()

    def press(self, data):
        self.loop.run_until_complete(self.panel.on_callback(data, {"id": "cq", "message": {"message_id": None}}))
        return self.panel.render()

    @staticmethod
    def names(kb):
        return [b["text"] for row in kb["inline_keyboard"] for b in row]

    def test_normal_list_unchanged_plus_select_button(self):
        text, kb = self.panel.render()
        names = self.names(kb)
        self.assertIn("☑️ Select", names)
        self.assertFalse(any("Read all unimportant" in n for n in names))
        self.assertTrue(any(n == "1" for n in names))
        self.assertIn("Tap a number to open", text)

    def test_keypad_grid_and_no_dot(self):
        from inbox.panel import grid
        self.assertEqual([len(r) for r in grid(list(range(8)))], [4, 4])
        self.assertEqual([len(r) for r in grid(list(range(7)))], [4, 3])
        self.assertEqual([len(r) for r in grid(list(range(5)))], [3, 2])
        self.assertEqual([len(r) for r in grid(list(range(3)))], [3])
        text, kb = self.panel.render()
        rows = [[b["text"] for b in r] for r in kb["inline_keyboard"]]
        self.assertEqual(rows[0], ["1", "2", "3", "4"])
        self.assertEqual(rows[1], ["5", "6", "7", "8"])
        self.assertEqual(rows[2], ["Next ▶️"])
        self.assertEqual(rows[3], ["☑️ Select"])  # no "·" on the first page
        self.assertNotIn("·", self.names(kb))
        text, kb = self.press("p:pg:1")
        self.assertIn(["◀️ Back"], [[b["text"] for b in r] for r in kb["inline_keyboard"]])

    def test_toggle_and_read(self):
        text, kb = self.press("p:sm")
        names = self.names(kb)
        self.assertTrue(all(not n == "1" for n in names))
        self.assertTrue(any(n == "☐ 1" for n in names))
        self.assertNotIn("👁 Read (0)", names)  # nothing selected yet, so no actions
        self.press(f"p:sx:{self.order[0]}")
        text, kb = self.press(f"p:sx:{self.order[1]}")
        names = self.names(kb)
        self.assertTrue(any(n == "☑ 1" for n in names))
        self.assertTrue(any(n == "☐ 3" for n in names))
        self.assertIn("👁 Read (2)", names)
        self.assertIn("🗑 To trash (2)", names)
        text, kb = self.press(f"p:sx:{self.order[1]}")  # untick
        self.assertIn("👁 Read (1)", self.names(kb))
        self.press("p:sr")
        self.assertEqual(self.bot.acked, [self.order[0]])
        self.assertIsNone(self.panel.st["sel"])  # select mode is over

    def test_select_page_and_keep_across_pages(self):
        self.press("p:sm")
        text, kb = self.press("p:sa")
        self.assertIn(f"👁 Read ({PAGE})", self.names(kb))
        self.assertIn("☐ Clear page", self.names(kb))
        self.press("p:pg:1")
        text, kb = self.press(f"p:sx:{self.order[-1]}")  # a row from the second page
        self.assertIn(f"👁 Read ({PAGE + 1})", self.names(kb))
        text, kb = self.press("p:sc")
        self.assertIn("☑️ Select", self.names(kb))
        self.assertEqual(self.bot.acked, [])

    def test_trash_needs_confirmation(self):
        self.press("p:sm")
        self.press(f"p:sx:{self.nids[0]}")
        self.press(f"p:sx:{self.nids[2]}")
        move = mock.Mock(return_value="Trash")
        with mock.patch.object(mail_trash, "move_to_trash", move):
            text, kb = self.press("p:st")
            self.assertIn("Move to trash: 2 emails?", text)
            self.assertIn("Email 1", text)
            self.assertIn("Email 3", text)
            move.assert_not_called()  # the first tap deletes nothing
            text, kb = self.press("p:sb")  # back to selection: the selection is kept
            self.assertIn("🗑 To trash (2)", self.names(kb))
            self.press("p:st")
            text, kb = self.press("p:sty")
        self.assertEqual(move.call_count, 2)
        self.assertIn("🗑 In trash: 2 of 2", text)
        st = {r[0] for r in self.conn.execute("SELECT status FROM messages WHERE id IN (?,?)",
                                                (f"{SRC}:1:1", f"{SRC}:1:3"))}
        self.assertEqual(st, {"trashed"})
        self.assertIsNone(self.panel.st["sel"])

    def test_messengers_only_read_not_trash(self):
        self.press("p:f:other")
        self.press("p:sm")
        text, kb = self.press(f"p:sx:{self.tg}")
        names = self.names(kb)
        self.assertIn("👁 Read (1)", names)
        self.assertFalse(any(n.startswith("🗑") for n in names))
        self.press(f"p:sx:{self.nids[0]}")
        text, kb = self.press("p:st")
        self.assertIn("Move to trash: 1 email?", text)
        self.assertIn("Messenger messages (1) can't go to the trash", text)


if __name__ == "__main__":
    unittest.main()
