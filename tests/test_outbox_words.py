"""Russian words in the "Outbox" sheet map to the English command/status the code expects."""
import unittest

from inbox.sheets import outbox_command, outbox_status


class OutboxWords(unittest.TestCase):
    def test_commands(self):
        for raw, want in [("в корзину", "trash"), ("В  корзину ", "trash"), ("удалить", "trash"),
                          ("trash", "trash"), ("Trash", "trash"), ("прочитать", "read"), ("в архив", "archive"),
                          ("переместить", "move"), ("ответ", "reply"), ("", ""), ("unsubscribe", "unsubscribe")]:
            self.assertEqual(outbox_command(raw), want, raw)

    def test_statuses(self):
        for raw, want in [("подтверждено", "confirmed"), ("Подтверждено", "confirmed"), ("confirmed", "confirmed"),
                          (" Confirmed ", "confirmed"), ("ждет подтверждения", "awaiting confirmation"),
                          ("ждёт подтверждения", "awaiting confirmation"), ("done", "done"), ("", "")]:
            self.assertEqual(outbox_status(raw), want, raw)


if __name__ == "__main__":
    unittest.main()
