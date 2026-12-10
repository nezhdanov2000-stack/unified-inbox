"""Mail moves go in batches; refused batches are split and retried; partial moves are reported."""
import unittest

from imapclient.exceptions import IMAPClientAbortError, IMAPClientError

from inbox import mail_actions as A


class FakeIMAP:
    def __init__(self, max_batch=None, bad=(), abort_after=None, caps=("MOVE",)):
        self.max_batch, self.bad, self.abort_after, self.caps = max_batch, set(bad), abort_after, caps
        self.calls, self.moved = [], []

    def has_capability(self, cap):
        return cap in self.caps

    def move(self, uids, dest):
        self.calls.append(list(uids))
        if self.abort_after is not None and len(self.calls) > self.abort_after:
            raise IMAPClientAbortError("socket error")
        if (self.max_batch and len(uids) > self.max_batch) or self.bad & set(uids):
            raise IMAPClientError("move failed: System Error (Failure)")
        self.moved += uids


class MoveBatches(unittest.TestCase):
    def test_batches_of_50(self):
        c = FakeIMAP()
        uids = list(range(1, 366))
        self.assertEqual(A._move(c, uids, "[Gmail]/Trash", pause=0), uids)
        self.assertTrue(all(len(x) <= 50 for x in c.calls))
        self.assertEqual(len(c.calls), 8)

    def test_split_on_refusal(self):
        c = FakeIMAP(max_batch=20)
        uids = list(range(1, 121))
        self.assertEqual(sorted(A._move(c, uids, "T", pause=0)), uids)

    def test_one_bad_email_is_reported(self):
        c = FakeIMAP(bad={7})
        with self.assertRaises(A.PartialMove) as cm:
            A._move(c, list(range(1, 101)), "T", pause=0)
        self.assertEqual(cm.exception.failed, [7])
        self.assertEqual(len(cm.exception.moved), 99)

    def test_all_refused_raises_plain_error(self):
        c = FakeIMAP(max_batch=0.5)  # nothing goes through
        with self.assertRaises(RuntimeError) as cm:
            A._move(c, list(range(1, 200)), "T", pause=0)
        self.assertNotIsInstance(cm.exception, A.PartialMove)
        self.assertLess(len(c.calls), 120)  # stops after the first batch, does not hammer the server

    def test_abort_keeps_moved_part(self):
        c = FakeIMAP(abort_after=3)
        with self.assertRaises(A.PartialMove) as cm:
            A._move(c, list(range(1, 366)), "T", pause=0)
        self.assertEqual(len(cm.exception.moved), 150)
        self.assertEqual(len(cm.exception.failed), 215)

    def test_no_move_no_uidplus(self):
        with self.assertRaises(RuntimeError):
            A._move(FakeIMAP(caps=()), [1, 2], "T", pause=0)


if __name__ == "__main__":
    unittest.main()
