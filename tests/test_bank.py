"""Офлайн-тест: банковские письма без Claude и без уведомления, обычное письмо — как раньше.

Без сети: IMAP подменён, таблица отключена, Claude не вызывается. Отдельная временная БД.
Запуск: .venv/bin/python -m unittest tests.test_bank -v
"""
import asyncio
import concurrent.futures
import os
import tempfile
import unittest
from email.message import EmailMessage
from unittest import mock

os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="inbox-test-")

from inbox import bank, db, notifier, pipeline  # noqa: E402
from inbox.mail_accounts import Account  # noqa: E402
from inbox.mail_collector import Mailbox  # noqa: E402

OWN = "owner@example.com"  # вымышленные адреса
ACC = Account(name="test-mail", user=OWN, password="x", host="imap.example.com")


def raw_mail(from_addr: str, subject: str, body: str) -> bytes:
    m = EmailMessage()
    m["From"], m["To"], m["Subject"] = from_addr, OWN, subject
    m["Message-ID"] = f"<{abs(hash((from_addr, subject)))}@example.com>"
    m.set_content(body)
    return m.as_bytes()


class FakeImap:
    def __init__(self, raw: bytes):
        self.raw = raw

    def fetch(self, uids, items):
        return {uids[0]: {b"BODY[]": self.raw}}


class BankMailTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.loop = asyncio.new_event_loop()
        cls.pipe = cls.loop.run_until_complete(cls._make_pipe())
        cls.box = Mailbox(ACC, cls.pipe, cls.loop, None, {OWN})
        cls.uid = 0

    @staticmethod
    async def _make_pipe():
        return pipeline.Pipeline({ACC.name})

    @classmethod
    def tearDownClass(cls):
        cls.loop.close()

    def deliver(self, from_addr, subject, body):
        """Письмо через Mailbox.handle → pipeline.ingest. Возвращает строку БД и вызовы schedule."""
        type(self).uid += 1
        uid = self.uid
        scheduled = []
        box = self.box

        async def no_sheets(_self):
            return None

        def run_coro(coro, loop):  # handle() шлёт корутину в цикл другого потока; здесь — сразу
            fut = concurrent.futures.Future()
            fut.set_result(loop.run_until_complete(coro))
            return fut

        with mock.patch.object(pipeline.Pipeline, "_sheets", no_sheets), \
                mock.patch.object(pipeline.Pipeline, "schedule", lambda s, key, delay=None: scheduled.append(key)), \
                mock.patch.object(pipeline, "evaluate", side_effect=AssertionError("Claude вызван")), \
                mock.patch("inbox.mail_collector.asyncio.run_coroutine_threadsafe", run_coro):
            box.conn = self.pipe.conn
            box.handle(FakeImap(raw_mail(from_addr, subject, body)), uid, 1, {b"RFC822.SIZE": 500}, False)
        mid = f"{ACC.name}:1:{uid}"
        row = self.pipe.conn.execute("SELECT * FROM messages WHERE id=?", (mid,)).fetchone()
        notifs = [n for n in self.pipe.conn.execute("SELECT message_ids FROM notifications").fetchall()
                  if mid in db.loads(n["message_ids"], [])]
        return row, scheduled, notifs

    def assert_bank(self, row, scheduled, notifs):
        self.assertEqual(row["kind"], bank.KIND)
        self.assertEqual(row["importance"], 1)
        self.assertEqual(row["status"], "увидено")
        self.assertEqual(row["eval_status"], pipeline.EVALUATED)
        self.assertEqual(scheduled, [], "банковское письмо не должно уходить в Claude")
        self.assertEqual(notifs, [], "банковское письмо не должно давать уведомление")

    def test_sber_forwarded_sms(self):
        self.assert_bank(*self.deliver(f"Owner <{OWN}>", "SBER", "Покупка 100р Баланс 1000р"))

    def test_kbank_alert(self):
        self.assert_bank(*self.deliver("K PLUS <KPLUS@kasikornbank.com>", "Result of Funds Transfer (Success)",
                                       "Transaction completed"))

    def test_sber_subject_from_stranger_is_normal_mail(self):
        row, scheduled, _ = self.deliver("Someone <someone@example.org>", "SBER", "hello")
        self.assertEqual(row["kind"], "письмо")
        self.assertEqual(scheduled, [row["chat_key"]])

    def test_normal_mail_unchanged(self):
        row, scheduled, notifs = self.deliver("Friend <friend@example.org>", "Встреча завтра", "Привет! Встретимся?")
        self.assertEqual(row["kind"], "письмо")
        self.assertEqual(row["status"], "новое")
        self.assertEqual(row["eval_status"], pipeline.NOT_EVALUATED)
        self.assertEqual(scheduled, [row["chat_key"]], "обычное письмо уходит в очередь к Claude")
        self.assertEqual(notifs, [])  # уведомление появится после оценки

    def test_digest_skips_bank(self):
        self.deliver(f"Owner <{OWN}>", "Fwd: SBER", "Перевод 500р")
        before = self.pipe.conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        bank_n = self.pipe.conn.execute("SELECT COUNT(*) FROM messages WHERE kind=?", (bank.KIND,)).fetchone()[0]
        bot = notifier.Bot.__new__(notifier.Bot)
        bot.conn = self.pipe.conn
        bot.panel = mock.Mock(items=lambda: [])
        self.assertIn(f"пришло {before - bank_n},", bot.digest_text())


class DetectTest(unittest.TestCase):
    def test_detect(self):
        own = {OWN}
        self.assertEqual(bank.detect(OWN, "SBER", own), "sber")
        self.assertEqual(bank.detect(OWN.upper(), "Fwd: SBER", own), "sber")
        self.assertIsNone(bank.detect(OWN, "Сбербанк онлайн: новости", own))
        self.assertIsNone(bank.detect(OWN, "Отчёт", own))
        self.assertEqual(bank.detect("KPLUS@kasikornbank.com", "Result of Bill Payment (Success)", own), "kbank")
        self.assertIsNone(bank.detect("other@kasikornbank.com", "E-statement", own))


if __name__ == "__main__":
    unittest.main()
