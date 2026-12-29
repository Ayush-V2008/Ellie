import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

import chat_history
from chat_history import ChatHistoryWriter


class ChatHistoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "data" / "chat_history.jsonl"

    def tearDown(self):
        self.tmp.cleanup()

    def lines(self):
        return [json.loads(x) for x in self.path.read_text(encoding="utf-8").splitlines()]

    def test_append_exchange_format(self):
        w = ChatHistoryWriter(self.path)
        self.assertTrue(w.append_exchange("hello", "hi there", "typed"))
        rows = self.lines()
        self.assertEqual(len(rows), 2)
        self.assertEqual([r["role"] for r in rows], ["you", "ellie"])
        self.assertEqual([r["text"] for r in rows], ["hello", "hi there"])
        self.assertEqual([r["source"] for r in rows], ["typed", "typed"])
        for row in rows:
            self.assertEqual(set(row), {"ts", "role", "text", "source"})
            datetime.fromisoformat(row["ts"])

    def test_all_four_sources(self):
        w = ChatHistoryWriter(self.path, dedupe_seconds=0)
        for source in ("voice", "typed", "screen_peek", "proactive"):
            self.assertTrue(w.append_exchange(f"u-{source}", f"e-{source}", source))
        rows = self.lines()
        self.assertEqual([r["source"] for r in rows[::2]],
                         ["voice", "typed", "screen_peek", "proactive"])

    def test_rotation_keeps_last_4000_at_5000(self):
        w = ChatHistoryWriter(self.path, max_lines=5000, keep_lines=4000, dedupe_seconds=0)
        for i in range(2501):
            w.append_exchange(f"u{i}", f"e{i}", "voice")
        self.assertEqual(len(self.path.read_text(encoding="utf-8").splitlines()), 4000)
        rows = self.lines()
        self.assertEqual(rows[0]["text"], "u501")
        self.assertEqual(rows[-1]["text"], "e2500")

    def test_rotation_boundary_not_triggered_at_5000(self):
        w = ChatHistoryWriter(self.path, max_lines=5000, keep_lines=4000, dedupe_seconds=0)
        for i in range(2500):
            w.append_exchange(f"u{i}", f"e{i}", "voice")
        self.assertEqual(len(self.lines()), 5000)
        self.assertEqual(self.lines()[0]["text"], "u0")

    def test_write_failure_is_safe(self):
        w = ChatHistoryWriter(self.path)
        with mock.patch.object(Path, "open", side_effect=OSError("disk full")):
            with self.assertLogs(chat_history.log, level="WARNING"):
                self.assertFalse(w.append_exchange("hi", "hello", "voice"))
                self.assertFalse(w.append("you", "hi", "typed"))
        # Later successful write still works.
        self.assertTrue(w.append_exchange("hi", "hello", "voice"))

    def test_rotate_failure_is_safe(self):
        w = ChatHistoryWriter(self.path, max_lines=2, keep_lines=1, dedupe_seconds=0)
        self.assertTrue(w.append_exchange("u1", "e1", "voice"))
        with mock.patch("chat_history.os.replace", side_effect=OSError("locked")):
            with self.assertLogs(chat_history.log, level="WARNING"):
                self.assertTrue(w.append_exchange("u2", "e2", "voice"))

    def test_retry_fallback_duplicate_suppressed(self):
        w = ChatHistoryWriter(self.path, dedupe_seconds=30)
        self.assertTrue(w.append_exchange("hi", "hello", "typed"))
        self.assertFalse(w.append_exchange("hi", "hello", "typed"))
        self.assertEqual(len(self.lines()), 2)
        # A distinct exchange with the same text is still allowed after window.
        self.assertTrue(w.append_exchange("hi", "hello there", "typed"))

    def test_invalid_source_does_not_write_or_raise(self):
        w = ChatHistoryWriter(self.path)
        with self.assertLogs(chat_history.log, level="WARNING"):
            self.assertFalse(w.append_exchange("hi", "hello", "bogus"))
        self.assertFalse(self.path.exists())


if __name__ == "__main__":
    unittest.main()
