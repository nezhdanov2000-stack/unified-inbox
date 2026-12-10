"""Офлайн-тесты кнопок встреч и календаря: без сети, без Telegram, без Claude.

Календарь подменён, бот подменён (Bot API не вызывается по-настоящему).
Все имена, номера и события вымышленные.
Запуск: .venv/bin/python -m unittest tests.test_meeting_actions -v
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
        (mid, source, 42, 7, chat_key, sender, "Можно в четверг в 16?", int(datetime.now().timestamp()) - 60,
         "личное", "оценено", 4, "просит занятие", "занятие в четверг", "ученики",
         json.dumps(meta or {}), json.dumps({"meeting": meeting, "analysis": analysis}, ensure_ascii=False),
         db.now()))
    cur = conn.execute("INSERT INTO notifications(message_ids, importance, body, state, next_at, created_at) "
                       "VALUES(?,?,?,?,?,?)", (json.dumps([mid]), 4, "", "active", None, db.now()))
    return cur.lastrowid


MEETING = {"detected": True, "kind": "lesson", "action": "new", "original": None,
           "proposed": [{"date": FUT.strftime("%Y-%m-%d"), "start": "16:00", "end": None}],
           "duration_min": 60, "tz_hint": "Asia/Bangkok", "quote": "в 16?", "student": "Тест"}
ANALYSIS = {"status": "свободно", "verdict": "free", "tz_assumed": "Asia/Bangkok", "tz_confidence": "высокая",
            "accept_reply_text": "Да, в 16:00 подходит!", "student_id": "S-T1", "note": "",
            "options": [{"start": iso(FUT + timedelta(hours=1)), "end": iso(FUT + timedelta(hours=2)),
                         "reply_text": "Могу в 17:00"},
                        {"start": iso(FUT + timedelta(days=1)), "end": iso(FUT + timedelta(days=1, hours=1)),
                         "reply_text": "Могу на следующий день в 16:00"}]}


class PendingLogicTest(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect()
        self.conn.execute("DELETE FROM pending_meetings")

    def test_proposed_slot_moscow(self):
        m = dict(MEETING, tz_hint="Europe/Moscow")
        slot = pending.proposed_slot(m, {"tz_assumed": "Europe/Moscow"})
        self.assertEqual(datetime.fromisoformat(slot["start"]).hour, 20)  # 16 МСК = 20 Бангкок
        self.assertEqual(datetime.fromisoformat(slot["end"]) - datetime.fromisoformat(slot["start"]),
                         timedelta(hours=1))

    def test_create_choose_expire(self):
        msg = {"id": "t:1", "chat_key": "tg:1", "source": "telegram", "sender": "Тест"}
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
        self.assertIsNone(pending.choose(self.conn, pid, 1))  # уже не proposed
        # proposed без ответа 7 дней → dropped
        pid2 = pending.create(self.conn, msg=dict(msg, chat_key="tg:2"), meeting=MEETING, analysis=ANALYSIS,
                              slots=slots, status=pending.PROPOSED)
        self.assertEqual(pending.expire(self.conn, now=datetime.now(TZ) + timedelta(days=1)), 0)
        # день 6: согласованный слот (через 4–5 дней) прошёл, предложенное ещё ждёт ответа
        self.assertEqual(pending.expire(self.conn, now=datetime.now(TZ) + timedelta(days=6)), 1)
        self.assertEqual(pending.get(self.conn, pid)["status"], pending.DROPPED)
        self.assertEqual(pending.get(self.conn, pid2)["status"], pending.PROPOSED)
        # день 8: предложенное без ответа 7 дней → dropped
        self.assertEqual(pending.expire(self.conn, now=datetime.now(TZ) + timedelta(days=8)), 1)
        self.assertEqual(pending.get(self.conn, pid2)["status"], pending.DROPPED)

    def test_event_body(self):
        s, e = FUT, FUT + timedelta(hours=1)
        lesson = gcal.event_body("Ivan ⚽️", s, e, lesson=True)
        self.assertEqual(lesson["colorId"], "10")
        other = gcal.event_body("Alex — созвон", s, e, lesson=False)
        self.assertNotIn(other["colorId"], gcal.GREEN_COLORS)
        self.assertEqual(other["reminders"]["overrides"], [{"method": "popup", "minutes": 30}])
        self.assertNotIn("attendees", other)
        self.assertNotIn("attendees", lesson)

    def test_clean_topic(self):
        cases = {"созвон в субботу в 15:00": "созвон", "созвон по проекту в понедельник": "созвон по проекту",
                 "встреча 14 декабря в 19:00 по МСК": "встреча", "обсудить договор завтра вечером": "обсудить договор",
                 "занятие в четверг в 16": "занятие", "перенос урока на 14.12, 15:00–16:00": "перенос урока",
                 "в 10 утра": "встреча", "": "встреча", "2 урока английского": "2 урока английского"}
        for src, want in cases.items():
            self.assertEqual(pending.clean_topic(src), want, src)

    def test_pick_lesson(self):
        items = [{"id": "a", "summary": "Ivan ⚽️", "colorId": "10", "start": {"dateTime": "2030-01-01T10:00:00+07:00"}},
                 {"id": "b", "summary": "Ivan ⚽️", "colorId": "10", "start": {"dateTime": "2030-01-01T18:00:00+07:00"}},
                 {"id": "c", "summary": "Ivan ⚽️", "start": {"dateTime": "2030-01-01T12:00:00+07:00"}},
                 {"id": "d", "summary": "Ivan", "colorId": "10", "start": {"dateTime": "2030-01-01T12:00:00+07:00"}}]
        hint = datetime(2030, 1, 1, 17, tzinfo=TZ)
        self.assertEqual(gcal.pick_lesson(items, "Ivan ⚽", hint)["id"], "b")
        self.assertIsNone(gcal.pick_lesson(items[2:3], "Ivan ⚽️"))  # не зелёное — не урок

    def _p(self, **kw):
        base = {"kind": "lesson", "action": "new", "student_id": "S-T1", "who": "Тест <t@example.com>",
                "topic": "занятие", "slot": {"start": iso(FUT), "end": iso(FUT + timedelta(hours=1))},
                "original": None, "status": pending.AGREED}
        base.update(kw)
        return base

    def test_plan(self):
        with mock.patch.object(gcal, "students", lambda: [{"id": "S-T1", "name": "Тест 🎸"}]), \
                mock.patch.object(gcal, "get_busy", lambda s, e: []):
            pl = pending.plan(self._p())
            self.assertEqual((pl["op"], pl["title"], pl["lesson"]), ("create", "Тест 🎸", True))
            pl = pending.plan(self._p(kind="personal", topic="созвон в субботу в 15:00"))
            self.assertEqual(pl["title"], "Тест — созвон")
            self.assertFalse(pl["lesson"])
            self.assertIn("error", pending.plan(self._p(student_id=None)))
        busy = [gcal.Busy(FUT, FUT + timedelta(hours=1), "Другой урок", event_id="x")]
        ev = {"id": "x", "start": {"dateTime": iso(FUT - timedelta(days=1))},
              "end": {"dateTime": iso(FUT - timedelta(days=1) + timedelta(hours=1))}}
        with mock.patch.object(gcal, "students", lambda: [{"id": "S-T1", "name": "Тест 🎸"}]), \
                mock.patch.object(gcal, "get_busy", lambda s, e: busy), \
                mock.patch.object(gcal, "find_lesson", lambda name, day, hint=None: ev):
            self.assertEqual(pending.plan(self._p())["conflicts"], [busy[0].short()])
            orig = {"date": (FUT - timedelta(days=1)).strftime("%Y-%m-%d"), "start": "16:00"}
            pl = pending.plan(self._p(action="reschedule", original=orig))
            self.assertEqual((pl["op"], pl["event_id"], pl["conflicts"]), ("move", "x", []))  # само событие не мешает
            pl = pending.plan(self._p(action="cancel", original=orig, slot=None))
            self.assertEqual(pl["op"], "delete")

    def test_execute_refuses_conflict_and_logs(self):
        msg = {"id": "t:9", "chat_key": "tg:9", "source": "telegram", "sender": "Тест"}
        slot = {"start": iso(FUT), "end": iso(FUT + timedelta(hours=1))}
        pid = pending.create(self.conn, msg=msg, meeting=dict(MEETING, kind="personal"), analysis=ANALYSIS,
                             slots=[slot], status=pending.AGREED, agreed_by="me")
        busy = [gcal.Busy(FUT, FUT + timedelta(hours=1), "Занято")]
        create = mock.Mock(return_value={"id": "new1"})
        with mock.patch.object(gcal, "get_busy", lambda s, e: busy), mock.patch.object(gcal, "create_event", create):
            ok, line = pending.execute(self.conn, pid)
        self.assertFalse(ok)
        create.assert_not_called()
        with mock.patch.object(gcal, "get_busy", lambda s, e: []), mock.patch.object(gcal, "create_event", create):
            ok, line = pending.execute(self.conn, pid)
        self.assertTrue(ok, line)
        self.assertIn("В календаре: Тест — ", line)
        self.assertEqual(create.call_args.args[3], False)  # не урок → не зелёный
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
        nid = add_message(self.conn, mid="tg:42:7", source="telegram", chat_key="tg:42", sender="Тест",
                          meeting=MEETING, analysis=ANALYSIS)
        text, kb = self.press(f"p:i:{nid}")
        names = self.kb_texts(kb)
        self.assertIn("📅 <b>Встреча</b>", text)
        self.assertTrue(any(n.startswith("Вариант 1") for n in names))
        self.assertTrue(any(n.startswith("Вариант 2") for n in names))
        self.assertIn("✅ Согласиться", names)
        self.assertIn("✍️ Свой ответ", names)
        self.assertIn("⏭ Пропустить", names)
        # нажатие 1: «Вариант 2» → черновик в outbox и предпросмотр
        text, kb = self.press(f"p:mo:{nid}.2")
        self.assertEqual(self.panel.st["view"], "preview")
        o = self.conn.execute("SELECT * FROM outbox").fetchone()
        self.assertEqual((o["text"], o["status"]), ("Могу на следующий день в 16:00", "draft"))
        self.assertIn("✅ Отправить", self.kb_texts(kb))
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM pending_meetings").fetchone()[0], 0)
        # нажатие 2: «Отправить» → очередь + ожидающая встреча (выбранный вариант первым)
        self.press(f"p:os:{o['id']}")
        self.assertEqual(self.conn.execute("SELECT status FROM outbox").fetchone()[0], "confirmed")
        p = pending.open_for_chat(self.conn, "tg:42")
        self.assertEqual(p["status"], pending.PROPOSED)
        self.assertEqual(p["slots"][0]["start"], ANALYSIS["options"][1]["start"])
        # собеседник подтвердил → «Подтвердил … Поставить в календарь?» на главной
        pending.choose(self.conn, p["id"], 1)
        self.panel.go_home()
        text, kb = self.panel.render()
        self.assertIn("подтвердил", text)
        self.assertTrue(any(n.startswith("📅 Поставить в календарь") for n in self.kb_texts(kb)))
        # нажатие 1: экран подтверждения; 2: создание
        with mock.patch.object(gcal, "students", lambda: [{"id": "S-T1", "name": "Тест 🎸"}]), \
                mock.patch.object(gcal, "get_busy", lambda s, e: []), \
                mock.patch.object(gcal, "create_event", mock.Mock(return_value={"id": "ev1"})) as create:
            text, kb = self.press(f"p:mc:{p['id']}")
            self.assertIn("Создать событие", text)
            self.assertIn("Тест 🎸", text)
            create.assert_not_called()
            text, kb = self.press(f"p:mcy:{p['id']}")
            create.assert_called_once()
        self.assertIn("📅 В календаре: Тест 🎸", text)
        self.assertEqual(pending.get(self.conn, p["id"])["status"], pending.SCHEDULED)

    def test_agree_shows_calendar_button_right_away(self):
        nid = add_message(self.conn, mid="tg:42:8", source="telegram", chat_key="tg:43", sender="Тест",
                          meeting=MEETING, analysis=ANALYSIS)
        self.press(f"p:ma:{nid}")
        o = self.conn.execute("SELECT * FROM outbox").fetchone()
        self.assertEqual(o["text"], "Да, в 16:00 подходит!")
        text, kb = self.press(f"p:os:{o['id']}")
        self.assertTrue(any(n.startswith("📅 Поставить в календарь") for n in self.kb_texts(kb)))
        self.assertIn("вы согласились", text)

    def test_whatsapp_copy_and_link(self):
        nid = add_message(self.conn, mid="wa:x:1", source="whatsapp", chat_key="wa:123@lid",
                          sender="Тест (+70000000001)", meeting=MEETING, analysis=ANALYSIS,
                          meta={"jid": "123@lid"})
        text, kb = self.press(f"p:i:{nid}")
        self.assertNotIn("✍️ Свой ответ", self.kb_texts(kb))  # в WhatsApp отсюда не отвечаем
        text, kb = self.press(f"p:mo:{nid}.1")
        self.assertEqual(self.panel.st["view"], "copy")
        self.assertIn("<pre>Могу в 17:00</pre>", text)
        self.assertIn("https://wa.me/70000000001?text=%D0%9C", text)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM outbox").fetchone()[0], 0)
        self.assertFalse(any(m == "sendMessage" and kw.get("chat_id") != 1 for m, kw in self.bot.calls))

    def test_skip_and_cancel_lesson(self):
        nid = add_message(self.conn, mid="tg:42:9", source="telegram", chat_key="tg:44", sender="Тест",
                          meeting=MEETING, analysis=ANALYSIS)
        text, kb = self.press(f"p:mk:{nid}")
        text, kb = self.press(f"p:i:{nid}")
        self.assertIn("✍️ Ответить", self.kb_texts(kb))
        self.assertFalse(any(n.startswith("Вариант") for n in self.kb_texts(kb)))
        cancel = dict(MEETING, action="cancel", proposed=[],
                      original={"date": FUT.strftime("%Y-%m-%d"), "start": "16:00"})
        nid2 = add_message(self.conn, mid="tg:42:10", source="telegram", chat_key="tg:45", sender="Тест",
                           meeting=cancel, analysis={"status": "неясно", "verdict": "unclear", "options": [],
                                                     "student_id": "S-T1", "cancel": True})
        text, kb = self.press(f"p:i:{nid2}")
        self.assertIn("🗑 Убрать урок из календаря", self.kb_texts(kb))
        ev = {"id": "les1", "start": {"dateTime": iso(FUT)}, "end": {"dateTime": iso(FUT + timedelta(hours=1))}}
        with mock.patch.object(gcal, "students", lambda: [{"id": "S-T1", "name": "Тест 🎸"}]), \
                mock.patch.object(gcal, "find_lesson", lambda n, d, h=None: ev), \
                mock.patch.object(gcal, "delete_event", mock.Mock()) as delete:
            text, kb = self.press(f"p:mx:{nid2}")
            self.assertIn("Удалить урок из календаря", text)
            delete.assert_not_called()  # первое нажатие ничего не удаляет
            text, kb = self.press(f"p:mcy:{self.panel.st['cal']['pid']}")
            delete.assert_called_once_with("les1")
        self.assertIn("🗑 Удалено из календаря: Тест 🎸", text)


if __name__ == "__main__":
    unittest.main()
