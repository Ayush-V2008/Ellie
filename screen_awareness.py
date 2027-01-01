"""Local foreground-window monitoring and cheap screen awareness."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import logging
import math
import os
import random
import re
import threading
import time
from typing import Callable

import model_control

log = logging.getLogger(__name__)

POLL_SECONDS = 2.0
PEEK_INTERVAL_SECONDS = 2.0
SCREENSHOT_COOLDOWN_SECONDS = 60.0
COMMENT_COOLDOWN_SECONDS = 60.0
COMMENT_COOLDOWN_MIN_SECONDS = 45.0
COMMENT_COOLDOWN_MAX_SECONDS = 90.0
IDLE_NAG_SECONDS = 45 * 60.0
_BACKOFF_CAP_SECONDS = 15 * 60.0
_FULLSCREEN_TOLERANCE_PIXELS = 2
_OWN_PROCESS_NAMES = frozenset({"ellie.exe", "ellie"})

# Cheap visual fingerprint: 160x90 grayscale, compared outside the orb/panel mask.
THUMBNAIL_SIZE = (160, 90)
PIXEL_DIFF_THRESHOLD = 12
DIFF_THRESHOLD = 0.02
STABLE_SECONDS = 3.0
PENDING_STALE_SECONDS = 30.0
# Normalized (x0, y0, x1, y1) bottom-center region occupied by Ellie's orb/panel.
MASK_REGION = (0.25, 0.55, 0.75, 1.0)

RectTuple = tuple[int, int, int, int]


def to_thumbnail(image: object) -> object:
    """Return a 160x90 grayscale PIL thumbnail for cheap frame diffing."""
    from PIL import Image

    if isinstance(image, Image.Image):
        converted = image.convert("L")
    else:
        converted = Image.fromarray(image).convert("L")  # type: ignore[arg-type]
    return converted.resize(THUMBNAIL_SIZE, Image.Resampling.BILINEAR)


def capture_screen_thumbnail() -> object:
    """Grab the primary screen and downscale it for the cheap diff loop."""
    from PIL import ImageGrab

    try:
        image = ImageGrab.grab(all_screens=False)
    except Exception:
        image = ImageGrab.grab()
    return to_thumbnail(image)


def _unmasked_pixels(
    height: int, width: int, region: tuple[float, float, float, float] = MASK_REGION
) -> object:
    import numpy as np

    valid = np.ones((height, width), dtype=bool)
    x0 = max(0, min(width, int(width * region[0])))
    y0 = max(0, min(height, int(height * region[1])))
    x1 = max(0, min(width, int(math.ceil(width * region[2]))))
    y1 = max(0, min(height, int(math.ceil(height * region[3]))))
    if x1 > x0 and y1 > y0:
        valid[y0:y1, x0:x1] = False
    return valid


def compute_frame_diff(
    previous: object,
    current: object,
    *,
    pixel_threshold: int = PIXEL_DIFF_THRESHOLD,
    mask_region: tuple[float, float, float, float] = MASK_REGION,
) -> float:
    """Fraction of unmasked pixels whose grayscale value changed noticeably."""
    import numpy as np

    prev = np.asarray(to_thumbnail(previous), dtype=np.int16)
    cur = np.asarray(to_thumbnail(current), dtype=np.int16)
    if prev.shape != cur.shape:
        raise ValueError(f"thumbnail shape mismatch: {prev.shape} != {cur.shape}")
    valid = _unmasked_pixels(prev.shape[0], prev.shape[1], mask_region)
    total = int(np.count_nonzero(valid))
    if total <= 0:
        return 0.0
    changed = np.abs(cur - prev) > int(pixel_threshold)
    return float(np.count_nonzero(changed & valid) / total)


@dataclass
class _PendingPeek:
    created_at: float
    reason: str
    window: "ForegroundWindow"
    observation: str | None = None


def parse_awareness_command(text: str) -> bool | None:
    """Return the requested opt-in state for a clear start/stop watching command."""
    cleaned = (text or "").replace("\u2019", "'").lower()
    cleaned = " ".join(cleaned.split()).strip(" .,!?:;")
    cleaned = re.sub(
        r"^(?:(?:hey|ok|okay|yo)\s+)?(?:ellie|elly|elli|eli)\b[\s,:\-]*",
        "",
        cleaned,
    )
    cleaned = re.sub(
        r"^(?:please|kindly|hey|ok|okay|can you(?: please)?|could you(?: please)?)\s+",
        "",
        cleaned,
    )
    cleaned = cleaned.removesuffix(" please").strip()
    if cleaned in {
        "start watching",
        "watch again",
        "resume watching",
        "start watching again",
        "start screen awareness",
        "enable screen awareness",
    }:
        return True
    if cleaned in {
        "stop watching",
        "stop screen awareness",
        "disable screen awareness",
    }:
        return False
    return None


@dataclass(frozen=True)
class ForegroundWindow:
    process_name: str
    title: str
    fullscreen: bool = False
    locked: bool = False
    process_id: int = 0
    is_own: bool = False
    window_rect: RectTuple | None = None
    monitor_rect: RectTuple | None = None
    taskbar_covered: bool = False
    fullscreen_reason: str = ""


_NO_ACTIVE_WINDOW_MESSAGE = "There is no active window to inspect."
_FULLSCREEN_FALLBACK_WINDOW = ForegroundWindow("", "Full screen")


@dataclass(frozen=True)
class FullscreenDecision:
    fullscreen: bool
    taskbar_covered: bool
    reason: str


def is_own_process(process_name: str, process_id: int = 0) -> bool:
    """Return True for Ellie's backend or any of her GUI windows' processes."""
    if process_id and process_id == os.getpid():
        return True
    base_name = os.path.basename(process_name or "").casefold()
    return base_name in _OWN_PROCESS_NAMES


def _rect_tuple(rect: object) -> RectTuple:
    if isinstance(rect, tuple):
        return (int(rect[0]), int(rect[1]), int(rect[2]), int(rect[3]))
    rect_type = type(rect)
    if hasattr(rect_type, "_fields_"):
        fields = rect_type._fields_
        values = [getattr(rect, field[0]) for field in fields[:4]]
        return (int(values[0]), int(values[1]), int(values[2]), int(values[3]))
    return (int(rect[0]), int(rect[1]), int(rect[2]), int(rect[3]))  # type: ignore[index]


def _rect_covers(
    outer: RectTuple, inner: RectTuple, tolerance: float = _FULLSCREEN_TOLERANCE_PIXELS
) -> bool:
    return (
        outer[0] <= inner[0] + tolerance
        and outer[1] <= inner[1] + tolerance
        and outer[2] >= inner[2] - tolerance
        and outer[3] >= inner[3] - tolerance
    )


def _taskbar_bands(monitor_rect: RectTuple, work_rect: RectTuple) -> list[RectTuple]:
    """Return the monitor areas outside the taskbar-excluded work area."""
    monitor = _rect_tuple(monitor_rect)
    work = _rect_tuple(work_rect)
    bands: list[RectTuple] = []
    if work[1] > monitor[1]:
        bands.append((monitor[0], monitor[1], monitor[2], work[1]))
    if work[3] < monitor[3]:
        bands.append((monitor[0], work[3], monitor[2], monitor[3]))
    if work[0] > monitor[0]:
        bands.append((monitor[0], monitor[1], work[0], monitor[3]))
    if work[2] < monitor[2]:
        bands.append((work[2], monitor[1], monitor[2], monitor[3]))
    return bands


def detect_fullscreen(
    window_rect: RectTuple,
    monitor_rect: RectTuple,
    work_rect: RectTuple,
    *,
    visible_rect: RectTuple | None = None,
    is_maximized: bool = False,
    exclusive_fullscreen: bool = False,
    tolerance: float = _FULLSCREEN_TOLERANCE_PIXELS,
) -> FullscreenDecision:
    """Classify fullscreen using physical-pixel rectangles.

    A regular maximized window only covers the work area (taskbar visible), so
    it must never be treated as fullscreen. A true fullscreen window covers the
    full monitor rectangle including the taskbar area, or is exclusive D3D
    fullscreen. The DWM visible frame is used when available so invisible
    resize borders around a maximized window cannot masquerade as fullscreen.
    """
    monitor = _rect_tuple(monitor_rect)
    work = _rect_tuple(work_rect)
    raw = _rect_tuple(window_rect)
    effective = _rect_tuple(visible_rect) if visible_rect is not None else raw
    bands = _taskbar_bands(monitor, work)
    taskbar_covered = bool(bands) and all(
        _rect_covers(effective, band, tolerance) for band in bands
    )
    if exclusive_fullscreen:
        return FullscreenDecision(True, taskbar_covered, "exclusive fullscreen")
    if is_maximized:
        return FullscreenDecision(False, taskbar_covered, "window is maximized, not fullscreen")
    if not _rect_covers(effective, monitor, tolerance):
        return FullscreenDecision(
            False, taskbar_covered, "window rect does not cover the full monitor"
        )
    if bands and not taskbar_covered:
        return FullscreenDecision(False, taskbar_covered, "taskbar is not covered")
    if bands:
        return FullscreenDecision(
            True, True, "window covers the full monitor including the taskbar area"
        )
    return FullscreenDecision(
        True, False, "window covers the full monitor (no visible taskbar area)"
    )


class ScreenAwarenessError(RuntimeError):
    pass


def _win32() -> tuple[object, object]:
    if os.name != "nt":
        raise ScreenAwarenessError("Screen awareness is only available on Windows.")
    return (
        ctypes.WinDLL("user32", use_last_error=True),
        ctypes.WinDLL("kernel32", use_last_error=True),
    )


class _Rect(ctypes.Structure):
    _fields_ = [
        ("left", wintypes.LONG),
        ("top", wintypes.LONG),
        ("right", wintypes.LONG),
        ("bottom", wintypes.LONG),
    ]


class _MonitorInfo(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", _Rect),
        ("rcWork", _Rect),
        ("dwFlags", wintypes.DWORD),
    ]


def _screen_is_locked(user32: object) -> bool:
    open_input_desktop = user32.OpenInputDesktop
    open_input_desktop.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    open_input_desktop.restype = wintypes.HANDLE
    desktop = open_input_desktop(0, False, 0x0001)
    if not desktop:
        return True
    try:
        user32.CloseDesktop.argtypes = [wintypes.HANDLE]
        user32.CloseDesktop.restype = wintypes.BOOL
        get_user_object_information = user32.GetUserObjectInformationW
        get_user_object_information.argtypes = [
            wintypes.HANDLE,
            ctypes.c_int,
            wintypes.LPVOID,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
        ]
        get_user_object_information.restype = wintypes.BOOL
        name = ctypes.create_unicode_buffer(256)
        needed = wintypes.DWORD()
        if not get_user_object_information(
            desktop, 2, name, ctypes.sizeof(name), ctypes.byref(needed)
        ):
            return True
        return name.value.casefold() in {"winlogon", "screensaver"}
    finally:
        user32.CloseDesktop(desktop)


def _exclusive_fullscreen_active() -> bool:
    """Return True when Windows reports a full-screen D3D application."""
    if os.name != "nt":
        return False
    try:
        shell32 = ctypes.WinDLL("shell32", use_last_error=True)
        query_state = shell32.SHQueryUserNotificationState
        query_state.argtypes = [ctypes.POINTER(ctypes.c_int)]
        query_state.restype = ctypes.c_long
        state = ctypes.c_int()
        if query_state(ctypes.byref(state)) != 0:
            return False
        # QUNS_RUNNING_D3D_FULL_SCREEN = 3
        return state.value == 3
    except Exception:
        return False


def _enter_physical_pixel_coords(user32: object) -> tuple[object | None, object | None]:
    """Make this thread per-monitor DPI aware so all rect APIs use physical pixels."""
    if os.name != "nt":
        return None, None
    try:
        set_context = user32.SetThreadDpiAwarenessContext
        set_context.argtypes = [ctypes.c_void_p]
        set_context.restype = ctypes.c_void_p
        # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = (HANDLE)-4
        old_context = set_context(ctypes.c_void_p(-4))
        if not old_context:
            return None, None
        return set_context, old_context
    except Exception:
        return None, None


def _restore_dpi_context(set_context: object | None, old_context: object | None) -> None:
    if set_context is None or not old_context:
        return
    try:
        set_context(old_context)
    except Exception:
        pass


def get_foreground_window() -> ForegroundWindow | None:
    """Read the foreground process/title and detect lock or fullscreen state."""
    user32, _kernel32 = _win32()
    if _screen_is_locked(user32):
        return ForegroundWindow("", "", locked=True)

    get_foreground = user32.GetForegroundWindow
    get_foreground.argtypes = []
    get_foreground.restype = wintypes.HWND
    hwnd = get_foreground()
    if not hwnd:
        return None

    get_window_text_length = user32.GetWindowTextLengthW
    get_window_text_length.argtypes = [wintypes.HWND]
    get_window_text_length.restype = ctypes.c_int
    get_window_text = user32.GetWindowTextW
    get_window_text.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    get_window_text.restype = ctypes.c_int
    title = ctypes.create_unicode_buffer(max(2, get_window_text_length(hwnd) + 1))
    get_window_text(hwnd, title, len(title))

    get_window_thread_process_id = user32.GetWindowThreadProcessId
    get_window_thread_process_id.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    get_window_thread_process_id.restype = wintypes.DWORD
    process_id = wintypes.DWORD()
    if not get_window_thread_process_id(hwnd, ctypes.byref(process_id)) or not process_id.value:
        return None

    try:
        import psutil

        process_name = psutil.Process(process_id.value).name().casefold()
    except Exception as exc:
        raise ScreenAwarenessError(
            f"Could not read the foreground process name: {type(exc).__name__}: {exc}"
        ) from exc

    own_window = is_own_process(process_name, int(process_id.value))
    set_context, old_context = _enter_physical_pixel_coords(user32)
    try:
        get_window_rect = user32.GetWindowRect
        get_window_rect.argtypes = [wintypes.HWND, ctypes.POINTER(_Rect)]
        get_window_rect.restype = wintypes.BOOL
        window_rect = _Rect()
        monitor_from_window = user32.MonitorFromWindow
        monitor_from_window.argtypes = [wintypes.HWND, wintypes.DWORD]
        monitor_from_window.restype = wintypes.HANDLE
        monitor = monitor_from_window(hwnd, 2)
        get_monitor_info = user32.GetMonitorInfoW
        get_monitor_info.argtypes = [wintypes.HANDLE, ctypes.POINTER(_MonitorInfo)]
        get_monitor_info.restype = wintypes.BOOL
        monitor_info = _MonitorInfo()
        monitor_info.cbSize = ctypes.sizeof(_MonitorInfo)

        is_maximized = False
        try:
            is_zoomed = user32.IsZoomed
            is_zoomed.argtypes = [wintypes.HWND]
            is_zoomed.restype = wintypes.BOOL
            is_maximized = bool(is_zoomed(hwnd))
        except Exception:
            pass

        decision = FullscreenDecision(False, False, "monitor geometry unavailable")
        window_rect_tuple: RectTuple | None = None
        monitor_rect_tuple: RectTuple | None = None
        if monitor and get_window_rect(hwnd, ctypes.byref(window_rect)) and get_monitor_info(
            monitor, ctypes.byref(monitor_info)
        ):
            window_rect_tuple = _rect_tuple(window_rect)
            monitor_rect_tuple = _rect_tuple(monitor_info.rcMonitor)
            work_rect_tuple = _rect_tuple(monitor_info.rcWork)
            visible_rect = window_rect
            try:
                dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)
                get_window_attribute = dwmapi.DwmGetWindowAttribute
                get_window_attribute.argtypes = [
                    wintypes.HWND,
                    wintypes.DWORD,
                    wintypes.LPVOID,
                    wintypes.DWORD,
                ]
                get_window_attribute.restype = ctypes.c_long
                if (
                    get_window_attribute(
                        hwnd, 9, ctypes.byref(visible_rect), ctypes.sizeof(visible_rect)
                    )
                    != 0
                ):
                    visible_rect = window_rect
            except OSError:
                visible_rect = window_rect
            decision = detect_fullscreen(
                window_rect_tuple,
                monitor_rect_tuple,
                work_rect_tuple,
                visible_rect=_rect_tuple(visible_rect),
                is_maximized=is_maximized,
                exclusive_fullscreen=(not own_window and _exclusive_fullscreen_active()),
            )

        return ForegroundWindow(
            process_name,
            title.value.strip(),
            fullscreen=decision.fullscreen,
            process_id=int(process_id.value),
            is_own=own_window,
            window_rect=window_rect_tuple,
            monitor_rect=monitor_rect_tuple,
            taskbar_covered=decision.taskbar_covered,
            fullscreen_reason=decision.reason,
        )
    finally:
        _restore_dpi_context(set_context, old_context)


def _window_key(window: ForegroundWindow) -> tuple[str, str]:
    return window.process_name.casefold(), " ".join(window.title.split()).casefold()


class ScreenAwarenessWatcher:
    def __init__(
        self,
        *,
        capture: Callable[[], bytes],
        observe: Callable[[bytes, str], str],
        on_observation: Callable[[str, ForegroundWindow], None],
        on_idle_nag: Callable[[ForegroundWindow], None],
        on_error: Callable[[str], None],
        poll: Callable[[], ForegroundWindow | None] | None = None,
        is_busy: Callable[[], bool] | None = None,
        capture_thumb: Callable[[], object] | None = None,
    ) -> None:
        self._capture = capture
        self._observe = observe
        self._on_observation = on_observation
        self._on_idle_nag = on_idle_nag
        self._on_error = on_error
        self._poll = poll if poll is not None else get_foreground_window
        self._is_busy = is_busy or (lambda: False)
        self._capture_thumb = capture_thumb or capture_screen_thumbnail
        self._enabled = model_control.get_screen_awareness_enabled()
        self._enabled_lock = threading.Lock()
        self._capture_lock = threading.Lock()
        self._backoff_lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_key: tuple[str, str] | None = None
        self._same_since = 0.0
        self._last_capture_at = float("-inf")
        self._last_comment_at = float("-inf")
        self._next_comment_at = float("-inf")
        self._error_count = 0
        self._retry_after = 0.0
        self._last_pause_reason: str | None = None
        self._last_non_own_window: ForegroundWindow | None = None
        # Cheap visual diff state.
        self._last_thumb: object | None = None
        self._pending_diff_change = False
        self._last_change_at = 0.0
        self._pending_peek: _PendingPeek | None = None

    @property
    def enabled(self) -> bool:
        with self._enabled_lock:
            return self._enabled

    def set_enabled(self, enabled: bool) -> bool:
        enabled = bool(enabled)
        with self._capture_lock:
            model_control.set_screen_awareness_enabled(enabled)
            with self._enabled_lock:
                changed = enabled != self._enabled
                self._enabled = enabled
        if changed:
            self._reset_visual_state()
            self._last_pause_reason = None
            log.info("SCREEN_AWARENESS %s.", "enabled" if enabled else "disabled")
        return enabled

    def toggle(self) -> bool:
        return self.set_enabled(not self.enabled)

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run, name="ellie-screen-awareness", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=1.0)

    def _reset_visual_state(self) -> None:
        self._last_key = None
        self._same_since = 0.0
        self._last_thumb = None
        self._pending_diff_change = False
        self._last_change_at = 0.0
        self._pending_peek = None

    def _current_window(self) -> ForegroundWindow | None:
        """Resolve the monitored foreground window, ignoring Ellie's own windows."""
        window = self._poll()
        if window is None:
            return None
        if window.is_own:
            return self._last_non_own_window
        self._last_non_own_window = window
        return window

    @staticmethod
    def _log_gate(
        decision: str,
        reason: str,
        window: ForegroundWindow | None,
        *,
        mode: str,
    ) -> None:
        if window is None:
            log.info(
                "SCREEN_GATE mode=%s decision=%s reason=%s process=<none> title='' "
                "rect=None monitor_rect=None taskbar_covered=no",
                mode,
                decision,
                reason,
            )
            return
        log.info(
            "SCREEN_GATE mode=%s decision=%s reason=%s process=%s title=%r rect=%s "
            "monitor_rect=%s taskbar_covered=%s fullscreen=%s",
            mode,
            decision,
            reason,
            window.process_name,
            window.title,
            window.window_rect,
            window.monitor_rect,
            "yes" if window.taskbar_covered else "no",
            "yes" if window.fullscreen else "no",
        )

    def _evaluate_window(
        self, window: ForegroundWindow | None, *, for_user: bool
    ) -> tuple[ForegroundWindow | None, str | None]:
        mode = "direct" if for_user else "unprompted"
        if window is None:
            reason = "no active window"
            self._log_gate("deny", reason, window, mode=mode)
            return None, _NO_ACTIVE_WINDOW_MESSAGE

        if for_user:
            bypassed: list[str] = []
            if window.locked:
                bypassed.append("screen locked")
            if window.fullscreen:
                bypassed.append(f"fullscreen ({window.fullscreen_reason})")
            blocked = model_control.get_screen_awareness_blocklist()
            if window.process_name.casefold() in blocked:
                bypassed.append("blocklisted process")
            if self._is_backing_off():
                bypassed.append("cooldown/backoff")
            reason = "direct user request bypasses privacy gates"
            if bypassed:
                reason += f" (ignored: {', '.join(bypassed)})"
            self._log_gate("allow", reason, window, mode=mode)
            return window, None

        if window.locked:
            self._log_gate("deny", "screen locked", window, mode=mode)
            return None, "Screen awareness is paused while your screen is locked."
        if window.fullscreen:
            self._log_gate(
                "deny",
                f"fullscreen ({window.fullscreen_reason})",
                window,
                mode=mode,
            )
            return None, "Screen awareness is paused while a fullscreen app or game is open."
        blocked = model_control.get_screen_awareness_blocklist()
        if window.process_name.casefold() in blocked:
            self._log_gate("deny", "blocklisted process", window, mode=mode)
            return None, "Screen awareness is paused for this blocklisted app."
        self._log_gate("allow", "window allowed for unprompted awareness", window, mode=mode)
        return window, None

    def _allowed_window(self, *, for_user: bool = False) -> tuple[ForegroundWindow | None, str | None]:
        window = self._current_window()
        return self._evaluate_window(window, for_user=for_user)

    def capture_for_user(
        self, *, consent: bool = False
    ) -> tuple[ForegroundWindow | None, bytes | None, str | None]:
        if not self.enabled and not consent:
            self._log_gate("deny", "screen awareness is off", None, mode="direct")
            return None, None, "Screen awareness is off. Turn it on in Ellie's control panel first."
        with self._capture_lock:
            if not self.enabled and not consent:
                self._log_gate("deny", "screen awareness was turned off", None, mode="direct")
                return None, None, "Screen awareness is off. No screenshot was taken."
            if consent and not self.enabled:
                log.info(
                    "SCREEN_ONESHOT_CONSENT (explicit user screen request; "
                    "screen awareness stays off for proactive monitoring)."
                )
            window, message = self._allowed_window(for_user=True)
            if window is None:
                if message != _NO_ACTIVE_WINDOW_MESSAGE:
                    return None, None, message
                window = _FULLSCREEN_FALLBACK_WINDOW
                self._log_gate(
                    "allow",
                    "no active foreground window; full-screen capture fallback",
                    window,
                    mode="direct",
                )
            image = self._capture()
            self._last_capture_at = time.monotonic()
        return window, image, None

    def report_error(self, exc: Exception) -> None:
        with self._backoff_lock:
            self._error_count += 1
            delay = min(30.0 * (2 ** min(self._error_count - 1, 10)), _BACKOFF_CAP_SECONDS)
            self._retry_after = time.monotonic() + delay
        message = str(exc) or f"{type(exc).__name__}: {exc}"
        log.error("SCREEN_AWARENESS_ERROR (retry_seconds=%.0f): %s", delay, message)
        self._on_error(message)

    def report_success(self) -> None:
        with self._backoff_lock:
            self._error_count = 0
            self._retry_after = 0.0

    def _is_backing_off(self) -> bool:
        with self._backoff_lock:
            return time.monotonic() < self._retry_after

    def _pause(self, reason: str) -> None:
        self._last_key = None
        self._same_since = 0.0
        if reason != self._last_pause_reason:
            log.info("SCREEN_AWARENESS_PAUSED (reason=%s).", reason)
            self._last_pause_reason = reason

    def _cooldown_active(self, now: float) -> bool:
        return now < self._next_comment_at

    @staticmethod
    def _log_peek_skip(reason: str, *, trigger: str, window: ForegroundWindow | None = None) -> None:
        if window is None:
            log.info("SCREEN_PEEK_SKIP reason=%s trigger=%s", reason, trigger)
        else:
            log.info(
                "SCREEN_PEEK_SKIP reason=%s trigger=%s process=%s title=%r",
                reason,
                trigger,
                window.process_name,
                window.title,
            )

    def _queue_pending(
        self,
        now: float,
        reason: str,
        window: ForegroundWindow,
        observation: str | None = None,
    ) -> None:
        # Queue depth is deliberately 1: newest pending peek replaces the older one.
        self._pending_peek = _PendingPeek(now, reason, window, observation)

    def _trigger_peek(self, reason: str, window: ForegroundWindow, now: float) -> None:
        if not self.enabled:
            return
        log.info(
            "SCREEN_PEEK_TRIGGER reason=%s process=%s title=%r",
            reason,
            window.process_name,
            window.title,
        )
        if window.fullscreen:
            self._log_peek_skip("fullscreen", trigger=reason, window=window)
            return
        if window.locked:
            self._log_peek_skip("locked", trigger=reason, window=window)
            return
        if window.process_name.casefold() in model_control.get_screen_awareness_blocklist():
            self._log_peek_skip("blocklist", trigger=reason, window=window)
            return
        if self._is_backing_off():
            self._log_peek_skip("cooldown", trigger=reason, window=window)
            return
        if self._cooldown_active(now):
            self._log_peek_skip("cooldown", trigger=reason, window=window)
            return
        if self._is_busy():
            self._log_peek_skip("busy", trigger=reason, window=window)
            self._queue_pending(now, reason, window)
            return
        self._perform_peek(reason, window, now)

    def _process_pending(self, now: float, window: ForegroundWindow) -> None:
        pending = self._pending_peek
        if pending is None:
            return
        if now - pending.created_at > PENDING_STALE_SECONDS:
            age = now - pending.created_at
            self._pending_peek = None
            log.info("SCREEN_PEEK_DROP reason=stale age=%.1f trigger=%s", age, pending.reason)
            return
        if self._is_busy():
            return
        if self._cooldown_active(now):
            self._pending_peek = None
            self._log_peek_skip("cooldown", trigger=pending.reason, window=pending.window)
            return
        self._pending_peek = None
        if pending.observation is None:
            self._perform_peek(pending.reason, pending.window, now)
        else:
            self._deliver_observation(pending.observation, pending.window, now, pending.reason)

    def _perform_peek(self, reason: str, window: ForegroundWindow, now: float) -> None:
        if not self.enabled:
            return
        if self._is_busy():
            self._log_peek_skip("busy", trigger=reason, window=window)
            self._queue_pending(now, reason, window)
            return
        if self._cooldown_active(now):
            self._log_peek_skip("cooldown", trigger=reason, window=window)
            return
        with self._capture_lock:
            if not self.enabled or self._is_busy():
                if self.enabled and self._is_busy():
                    self._log_peek_skip("busy", trigger=reason, window=window)
                    self._queue_pending(now, reason, window)
                return
            self._last_capture_at = now
            image = self._capture()
        if not self.enabled:
            return
        try:
            observation = self._observe(image, window.title).strip()
        except Exception as exc:
            self.report_error(exc)
            return

        self.report_success()
        if observation.casefold().strip(" .!`*") == "skip":
            log.info("SCREEN_AWARENESS_SKIP.")
            return
        if not observation:
            log.info("SCREEN_AWARENESS_SKIP (empty observation).")
            return
        self._deliver_observation(observation, window, now, reason)

    def _deliver_observation(
        self,
        observation: str,
        window: ForegroundWindow,
        now: float,
        reason: str,
    ) -> None:
        if not self.enabled:
            return
        if self._cooldown_active(now):
            self._log_peek_skip("cooldown", trigger=reason, window=window)
            return
        if self._is_busy():
            self._log_peek_skip("busy", trigger=reason, window=window)
            self._queue_pending(now, reason, window, observation=observation)
            return
        self._last_comment_at = now
        self._next_comment_at = now + random.uniform(
            COMMENT_COOLDOWN_MIN_SECONDS, COMMENT_COOLDOWN_MAX_SECONDS
        )
        self._on_observation(observation, window)

    def _handle_change(self, window: ForegroundWindow, now: float) -> None:
        """Compatibility hook for a detected foreground-window change."""
        if self._is_backing_off():
            return
        self._trigger_peek("window", window, now)

    def _tick(self, now: float | None = None, window: ForegroundWindow | None = None) -> None:
        """One cheap-mode iteration: 2s thumbnail diff + window title change."""
        if not self.enabled:
            self._reset_visual_state()
            return
        now = time.monotonic() if now is None else float(now)
        try:
            if window is None:
                window = self._current_window()
        except Exception as exc:
            self.report_error(exc)
            return
        if window is None:
            self._pause("no active window")
            self._reset_visual_state()
            return

        blocked = model_control.get_screen_awareness_blocklist()
        if window.locked:
            if self._last_pause_reason is None or not self._last_pause_reason.startswith("screen locked"):
                self._log_peek_skip("fullscreen", trigger="locked", window=window)
            self._pause("screen locked")
            self._reset_visual_state()
            return
        if window.fullscreen:
            if self._last_pause_reason is None or not self._last_pause_reason.startswith("fullscreen"):
                self._log_peek_skip("fullscreen", trigger="fullscreen", window=window)
            self._pause(f"fullscreen ({window.fullscreen_reason})")
            self._reset_visual_state()
            return
        if window.process_name.casefold() in blocked:
            if self._last_pause_reason is None or not self._last_pause_reason.startswith("blocklisted"):
                self._log_peek_skip("blocklist", trigger="window", window=window)
            self._pause("blocklisted process")
            self._reset_visual_state()
            return
        self._last_pause_reason = None

        self._process_pending(now, window)

        try:
            thumb = to_thumbnail(self._capture_thumb())
        except Exception as exc:
            self.report_error(exc)
            return

        if self._last_thumb is None:
            diff = 0.0
            self._last_thumb = thumb
            self._last_change_at = now
            self._pending_diff_change = False
        else:
            diff = compute_frame_diff(self._last_thumb, thumb)
            self._last_thumb = thumb
            if diff > DIFF_THRESHOLD:
                self._pending_diff_change = True
                self._last_change_at = now
        log.info(
            "SCREEN_DIFF diff=%.4f threshold=%.2f changed=%s stable=%.1fs pending_diff=%s",
            diff,
            DIFF_THRESHOLD,
            "yes" if diff > DIFF_THRESHOLD else "no",
            max(0.0, now - self._last_change_at),
            "yes" if self._pending_diff_change else "no",
        )

        key = _window_key(window)
        if self._last_key is None:
            self._last_key = key
            self._same_since = now
        elif key != self._last_key:
            self._last_key = key
            self._same_since = now
            self._pending_diff_change = False
            self._last_change_at = now
            self._trigger_peek("window", window, now)
            return

        if (
            self._pending_diff_change
            and diff <= DIFF_THRESHOLD
            and now - self._last_change_at >= STABLE_SECONDS
        ):
            self._pending_diff_change = False
            self._trigger_peek("diff", window, now)
            return

        if now - self._same_since >= IDLE_NAG_SECONDS:
            if self._is_busy():
                self._log_peek_skip("busy", trigger="idle", window=window)
                return
            if self._cooldown_active(now):
                self._log_peek_skip("cooldown", trigger="idle", window=window)
                return
            self._same_since = now
            self._last_comment_at = now
            self._next_comment_at = now + random.uniform(
                COMMENT_COOLDOWN_MIN_SECONDS, COMMENT_COOLDOWN_MAX_SECONDS
            )
            self._on_idle_nag(window)

    def _run(self) -> None:
        while not self._stop.is_set():
            if not self.enabled:
                self._reset_visual_state()
                self._last_pause_reason = None
            else:
                try:
                    self._tick()
                except Exception as exc:
                    self.report_error(exc)
            if self._stop.wait(PEEK_INTERVAL_SECONDS):
                break
