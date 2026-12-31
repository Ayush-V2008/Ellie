import unittest
from unittest.mock import Mock

import hud


class ChatStatusCallbackTests(unittest.TestCase):
    def test_status_updates_notify_the_existing_chat_callback(self):
        instance = object.__new__(hud.HUD)
        instance._current_state = "Idle"
        instance._countdown_end = 10.0
        instance._countdown_total = 10.0
        instance._countdown_detail = "follow up"
        instance._on_status_change = Mock()
        instance._format_status_detail = Mock(return_value="Processing")
        instance._send_renderer = Mock()

        instance._apply_status("Thinking", "Processing")

        instance._on_status_change.assert_called_once_with("Thinking")
        instance._send_renderer.assert_called_once()


if __name__ == "__main__":
    unittest.main()
