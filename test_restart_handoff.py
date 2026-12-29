import queue
import threading
import unittest

from assistant import EllieAssistant
from restart_handoff import is_self_restart_request


class SelfRestartRequestTests(unittest.TestCase):
    def test_explicit_self_restart_phrases_match(self):
        for phrase in (
            "restart yourself",
            "reboot yourself",
            "Hey Ellie, reboot yourself please",
            "Could you restart yourself?",
            "restart Ellie",
        ):
            with self.subTest(phrase=phrase):
                self.assertTrue(is_self_restart_request(phrase))

    def test_computer_restart_requests_do_not_match(self):
        for phrase in (
            "restart my computer",
            "reboot the computer",
            "restart",
            "restart the app",
        ):
            with self.subTest(phrase=phrase):
                self.assertFalse(is_self_restart_request(phrase))

    def test_only_one_restart_request_is_queued(self):
        assistant = EllieAssistant.__new__(EllieAssistant)
        assistant._shutdown = threading.Event()
        assistant._restart_pending = threading.Event()
        assistant._restart_lock = threading.Lock()
        assistant._events = queue.Queue()
        assistant._current_gen = lambda: 7

        self.assertTrue(assistant.request_restart())
        self.assertFalse(assistant.request_restart())
        self.assertEqual(assistant._events.get_nowait(), ("restart", 7))
        self.assertTrue(assistant._events.empty())


if __name__ == "__main__":
    unittest.main()
