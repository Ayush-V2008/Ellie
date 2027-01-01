import unittest
from types import SimpleNamespace
from unittest.mock import patch

import input_control


class FakePyAutoGUI:
    def __init__(self, size=(1920, 1080)):
        self._size = size
        self.calls = []

    def size(self):
        return self._size

    def moveTo(self, x, y, duration=0.0):
        self.calls.append(("moveTo", x, y, duration))

    def click(self, button="left"):
        self.calls.append(("click", button))

    def scroll(self, amount):
        self.calls.append(("scroll", amount))

    def write(self, text):
        self.calls.append(("write", text))

    def hotkey(self, *keys):
        self.calls.append(("hotkey",) + tuple(keys))


class InputControlTests(unittest.TestCase):
    def setUp(self):
        self.backend = FakePyAutoGUI()
        self._backend_patch = patch.object(input_control, "pyautogui", self.backend)
        self._interval_patch = patch.object(input_control, "MIN_INTERVAL_SECONDS", 0.0)
        self._backend_patch.start()
        self._interval_patch.start()
        input_control.reset_rate_limit()

    def tearDown(self):
        input_control.reset_rate_limit()
        self._interval_patch.stop()
        self._backend_patch.stop()

    def test_move_mouse_clamps_duration_and_calls_backend(self):
        msg, ok = input_control.move_mouse(100, 200, duration=5.0)
        self.assertTrue(ok)
        self.assertEqual(self.backend.calls, [("moveTo", 100, 200, 0.5)])
        self.assertIn("Moved mouse", msg)

    def test_move_mouse_rejects_out_of_bounds_and_negative(self):
        for x, y in ((-1, 10), (10, -1), (1920, 10), (10, 1080)):
            with self.subTest(x=x, y=y):
                msg, ok = input_control.move_mouse(x, y)
                self.assertFalse(ok)
                self.assertIn("outside", msg)
        self.assertEqual(self.backend.calls, [])

    def test_move_mouse_rejects_non_numeric(self):
        self.assertFalse(input_control.move_mouse("abc", 5)[1])
        self.assertFalse(input_control.move_mouse(5, 5, "fast")[1])
        self.assertEqual(self.backend.calls, [])

    def test_click_validates_button(self):
        self.assertTrue(input_control.click("right")[1])
        self.assertFalse(input_control.click("side")[1])
        self.assertEqual(self.backend.calls, [("click", "right")])

    def test_scroll_is_bounded_and_nonzero(self):
        self.assertTrue(input_control.scroll(99)[1])
        self.assertEqual(self.backend.calls[-1], ("scroll", 10))
        self.assertTrue(input_control.scroll(-99)[1])
        self.assertEqual(self.backend.calls[-1], ("scroll", -10))
        self.assertFalse(input_control.scroll(0)[1])
        self.assertFalse(input_control.scroll("lots")[1])

    def test_type_text_rejects_controls_and_over_limit(self):
        msg, ok = input_control.type_text("hello\nworld")
        self.assertFalse(ok)
        self.assertIn("control characters", msg)
        self.assertFalse(input_control.type_text("x" * 501)[1])
        self.assertFalse(input_control.type_text("")[1])
        self.assertEqual(self.backend.calls, [])
        self.assertTrue(input_control.type_text("x" * 500)[1])
        self.assertEqual(self.backend.calls[-1], ("write", "x" * 500))

    def test_type_text_no_newline_or_enter(self):
        self.assertTrue(input_control.type_text("dir")[1])
        self.assertEqual(self.backend.calls, [("write", "dir")])

    def test_hotkey_accepts_valid_and_rejects_blocked_or_invalid(self):
        self.assertTrue(input_control.press_hotkey("ctrl+s")[1])
        self.assertEqual(self.backend.calls[-1], ("hotkey", "ctrl", "s"))
        self.assertFalse(input_control.press_hotkey("alt+f4")[1])
        self.assertFalse(input_control.press_hotkey(["win", "r"])[1])
        self.assertFalse(input_control.press_hotkey(["ctrl", "madeupkey"])[1])
        self.assertFalse(input_control.press_hotkey("ctrl")[1])
        self.assertEqual(self.backend.calls, [("hotkey", "ctrl", "s")])

    def test_rate_limit_refuses_second_input_within_interval(self):
        with patch.object(input_control, "MIN_INTERVAL_SECONDS", 0.1), \
             patch.object(input_control.time, "monotonic", side_effect=[10.0, 10.01, 10.2]):
            input_control.reset_rate_limit()
            first = input_control.click("left")
            second = input_control.click("left")
            third = input_control.click("left")
        self.assertTrue(first[1])
        self.assertFalse(second[1])
        self.assertIn("rate limited", second[0])
        self.assertTrue(third[1])
        self.assertEqual(len(self.backend.calls), 2)

    def test_missing_dependency_is_reported(self):
        with patch.object(input_control, "pyautogui", None):
            msg, ok = input_control.click("left")
        self.assertFalse(ok)
        self.assertIn("pyautogui", msg)
        self.assertEqual(input_control.DEPENDENCY, "pyautogui")

    def test_screen_size_failure_is_reported(self):
        broken = SimpleNamespace(size=lambda: (_ for _ in ()).throw(RuntimeError("no screen")))
        with patch.object(input_control, "pyautogui", broken):
            msg, ok = input_control.move_mouse(10, 10)
        self.assertFalse(ok)
        self.assertIn("screen size", msg)


if __name__ == "__main__":
    unittest.main()
