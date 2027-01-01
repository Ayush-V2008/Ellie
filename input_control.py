"""Bounded mouse and keyboard input for Ellie (Stage 2).

This module is the only place that moves the real mouse, clicks, scrolls,
types visible text or presses hotkeys.  Every public action validates its
arguments, enforces a small minimum interval between inputs and requires the
optional ``pyautogui`` dependency.  Functions return ``(message, ok)`` just
like the existing PC action handlers.

The dependency is lazy/optional: tests patch ``input_control.pyautogui`` (or
the individual helpers) so no live input is ever generated during tests.
"""

from __future__ import annotations

import logging
import math
import threading
import time
import unicodedata
from typing import Any, Iterable, Sequence

try:  # optional runtime dependency, documented in requirements.txt
    import pyautogui  # type: ignore
except Exception:  # pragma: no cover - exercised only when missing/broken
    pyautogui = None  # type: ignore[assignment]

log = logging.getLogger(__name__)

DEPENDENCY = "pyautogui"
PYAUTOGUI_AVAILABLE = pyautogui is not None

MIN_INTERVAL_SECONDS = 0.08
MAX_MOVE_DURATION = 0.5
MAX_TEXT_LENGTH = 500
MAX_SCROLL_NOTCHES = 10
VALID_BUTTONS = frozenset({"left", "right", "middle"})

# Keys accepted inside a hotkey combo.  Aliases are normalized before use.
_KEY_ALIASES = {
    "control": "ctrl",
    "return": "enter",
    "escape": "esc",
    "del": "delete",
    "windows": "win",
}
_SPECIAL_KEYS = frozenset(
    {
        "ctrl", "alt", "shift", "win",
        "enter", "esc", "tab", "space", "backspace", "delete", "insert",
        "home", "end", "pageup", "pagedown",
        "up", "down", "left", "right",
        "plus", "minus", "comma", "period", "slash", "backslash",
    }
)
# Explicitly blocked combos: close/kill windows, open Run, Task Manager, etc.
_BLOCKED_COMBO_SETS = (
    frozenset({"alt", "f4"}),
    frozenset({"ctrl", "alt", "delete"}),
    frozenset({"win", "r"}),
    frozenset({"ctrl", "shift", "esc"}),
)

_rate_lock = threading.Lock()
_last_input_at = 0.0


def reset_rate_limit() -> None:
    """Reset the shared input throttle (used by tests and after stop)."""
    global _last_input_at
    with _rate_lock:
        _last_input_at = 0.0


def _allow_input() -> bool:
    """Return True when enough time passed since the previous input action."""
    global _last_input_at
    now = time.monotonic()
    with _rate_lock:
        if _last_input_at and (now - _last_input_at) < MIN_INTERVAL_SECONDS:
            return False
        _last_input_at = now
        return True


def _require_backend() -> tuple[Any | None, str]:
    if pyautogui is None:
        return (
            None,
            "Input control needs the optional 'pyautogui' package. "
            "Install it with: pip install pyautogui",
        )
    return pyautogui, ""


def _screen_bounds(backend: Any) -> tuple[int, int] | None:
    try:
        width, height = backend.size()
        return int(width), int(height)
    except Exception:
        return None


def move_mouse(x: int, y: int, duration: float = 0.2) -> tuple[str, bool]:
    """Move the pointer to screen coordinates ``(x, y)``.

    ``duration`` is clamped to ``0..0.5`` seconds.  Coordinates must be inside
    the current screen bounds.
    """
    try:
        ix, iy = int(x), int(y)
    except (TypeError, ValueError):
        return "Mouse coordinates must be whole numbers.", False
    try:
        seconds = float(duration)
    except (TypeError, ValueError):
        return "Move duration must be a number.", False
    if not math.isfinite(seconds):
        return "Move duration must be finite.", False
    seconds = max(0.0, min(seconds, MAX_MOVE_DURATION))

    backend, error = _require_backend()
    if backend is None:
        return error, False
    bounds = _screen_bounds(backend)
    if bounds is None:
        return "I couldn't read the screen size for mouse movement.", False
    width, height = bounds
    if not (0 <= ix < width and 0 <= iy < height):
        return (
            f"Mouse coordinates {ix}, {iy} are outside the screen "
            f"(0-{max(width - 1, 0)}, 0-{max(height - 1, 0)})."
        ), False
    if not _allow_input():
        return "Mouse input is rate limited; please wait a moment.", False
    try:
        backend.moveTo(ix, iy, duration=seconds)
    except Exception as exc:  # noqa: BLE001
        return f"I couldn't move the mouse: {exc}", False
    log.info("INPUT_MOVE x=%s y=%s duration=%.2f", ix, iy, seconds)
    return f"Moved mouse to {ix}, {iy}.", True


def click(button: str = "left") -> tuple[str, bool]:
    """Click once with ``left``, ``right`` or ``middle`` mouse button."""
    name = str(button or "").strip().lower()
    if name not in VALID_BUTTONS:
        return "Mouse button must be left, right or middle.", False
    backend, error = _require_backend()
    if backend is None:
        return error, False
    if not _allow_input():
        return "Mouse input is rate limited; please wait a moment.", False
    try:
        backend.click(button=name)
    except Exception as exc:  # noqa: BLE001
        return f"I couldn't click: {exc}", False
    log.info("INPUT_CLICK button=%s", name)
    return f"{name.capitalize()} clicked.", True


def scroll(amount: int) -> tuple[str, bool]:
    """Scroll by ``amount`` notches (positive up, negative down), bounded."""
    try:
        notches = int(amount)
    except (TypeError, ValueError):
        return "Scroll amount must be a whole number.", False
    if notches == 0:
        return "Scroll amount cannot be zero.", False
    notches = max(-MAX_SCROLL_NOTCHES, min(MAX_SCROLL_NOTCHES, notches))
    backend, error = _require_backend()
    if backend is None:
        return error, False
    if not _allow_input():
        return "Mouse input is rate limited; please wait a moment.", False
    try:
        backend.scroll(notches)
    except Exception as exc:  # noqa: BLE001
        return f"I couldn't scroll: {exc}", False
    log.info("INPUT_SCROLL amount=%s", notches)
    direction = "up" if notches > 0 else "down"
    return f"Scrolled {direction} by {abs(notches)} notches.", True


def _has_control_chars(text: str) -> bool:
    return any(unicodedata.category(ch) == "Cc" for ch in text)


def type_text(text: str) -> tuple[str, bool]:
    """Type bounded visible text without pressing Enter."""
    if not isinstance(text, str):
        text = str(text)
    if not text:
        return "There is no text to type.", False
    if len(text) > MAX_TEXT_LENGTH:
        return f"Text is too long to type (maximum {MAX_TEXT_LENGTH} characters).", False
    if _has_control_chars(text):
        return "I won't type control characters.", False
    backend, error = _require_backend()
    if backend is None:
        return error, False
    if not _allow_input():
        return "Keyboard input is rate limited; please wait a moment.", False
    try:
        backend.write(text)
    except Exception as exc:  # noqa: BLE001
        return f"I couldn't type that: {exc}", False
    log.info("INPUT_TYPE chars=%d", len(text))
    return f"Typed {len(text)} characters.", True


def _normalize_key(token: str) -> str | None:
    value = str(token or "").strip().lower()
    if not value:
        return None
    value = _KEY_ALIASES.get(value, value)
    if value in _SPECIAL_KEYS:
        return value
    if len(value) == 1 and value.isalnum():
        return value
    if value.startswith("f") and value[1:].isdigit():
        number = int(value[1:])
        if 1 <= number <= 12:
            return value
    return None


def normalize_hotkey(keys: str | Sequence[str]) -> tuple[list[str] | None, str]:
    """Validate and normalize a hotkey combo into a list of key names."""
    if isinstance(keys, str):
        raw = keys.replace("+", " ").split()
    elif isinstance(keys, Iterable):
        raw = [str(part) for part in keys]
        if len(raw) == 1 and ("+" in raw[0] or " " in raw[0].strip()):
            raw = raw[0].replace("+", " ").split()
    else:
        return None, "Hotkey must be a key combination."
    if len(raw) < 2:
        return None, "A hotkey needs at least two keys."
    if len(raw) > 4:
        return None, "A hotkey can contain at most four keys."
    normalized: list[str] = []
    for token in raw:
        key = _normalize_key(token)
        if key is None:
            return None, f"Unsupported hotkey key: {token}"
        if key in normalized:
            return None, "A hotkey cannot repeat the same key."
        normalized.append(key)
    combo = frozenset(normalized)
    if any(blocked <= combo for blocked in _BLOCKED_COMBO_SETS):
        return None, "That hotkey combination is blocked for safety."
    return normalized, ""


def press_hotkey(keys: str | Sequence[str]) -> tuple[str, bool]:
    """Press a validated hotkey combination such as ``ctrl+s`` or ``ctrl c``."""
    normalized, error = normalize_hotkey(keys)
    if normalized is None:
        return error, False
    backend, backend_error = _require_backend()
    if backend is None:
        return backend_error, False
    if not _allow_input():
        return "Keyboard input is rate limited; please wait a moment.", False
    try:
        backend.hotkey(*normalized)
    except Exception as exc:  # noqa: BLE001
        return f"I couldn't press that hotkey: {exc}", False
    label = "+".join(normalized)
    log.info("INPUT_HOTKEY combo=%s", label)
    return f"Pressed {label}.", True
