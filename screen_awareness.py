"""Local foreground-window monitoring and opt-in screen awareness."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import logging
import os
import re
import threading
import time
from typing import Callable

import model_control

log = logging.getLogger(__name__)

POLL_SECONDS = 5.0
SCREENSHOT_COOLDOWN_SECONDS = 60.0
COMMENT_COOLDOWN_SECONDS = 180.0
IDLE_NAG_SECONDS = 45 * 60.0
_BACKOFF_CAP_SECONDS = 15 * 60.0
_FULLSCREEN_TOLERANCE_PIXELS = 2
_OWN_PROCESS_NAMES = frozenset({"ellie.exe", "ellie"})

RectTuple = tuple[int, int, int, int]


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
    if cleaned in {"start watching", "start screen awareness", "enable screen awareness"}:
        return True
    if cleaned in {"stop watching", "stop screen awareness", "disable screen awareness"}:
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
        raise ScreenAwarenessError("Could not identify the foreground process.")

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
        poll: Callable[[], ForegroundWindow | None] = get_foreground_window,
    ) -> None:
        self._capture = capture
        self._observe = observe
        self._on_observation = on_observation
        self._on_idle_nag = on_idle_nag
        self._on_error = on_error
        self._poll = poll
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
        self._error_count = 0
        self._retry_after = 0.0
        self._last_pause_reason: str | None = None
        self._last_non_own_window: ForegroundWindow | None = None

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
            self._last_key = None
            self._same_since = 0.0
            log.info("SCREEN_AWARENESS %s.", "enabled" if enabled else "disabled")
        return enabled

    def toggle(self) -> bool:
        return self.set_enabled(not self.enabled)

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._thread = threading.Thread(
            target=self._run, name="ellie-screen-awareness", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=1.0)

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
            return None, "There is no active window to inspect."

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

    def capture_for_user(self) -> tuple[ForegroundWindow | None, bytes | None, str | None]:
        if not self.enabled:
            self._log_gate("deny", "screen awareness is off", None, mode="direct")
            return None, None, "Screen awareness is off. Turn it on in Ellie's control panel first."
        with self._capture_lock:
            if not self.enabled:
                self._log_gate("deny", "screen awareness was turned off", None, mode="direct")
                return None, None, "Screen awareness is off. No screenshot was taken."
            window, message = self._allowed_window(for_user=True)
            if window is None:
                return None, None, message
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

    def _handle_change(self, window: ForegroundWindow, now: float) -> None:
        if self._is_backing_off() or now - self._last_capture_at < SCREENSHOT_COOLDOWN_SECONDS:
            return
        with self._capture_lock:
            if not self.enabled or now - self._last_capture_at < SCREENSHOT_COOLDOWN_SECONDS:
                return
            current, _message = self._allowed_window(for_user=False)
            if current is None or _window_key(current) != _window_key(window):
                return
            window = current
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
        if now - self._last_comment_at < COMMENT_COOLDOWN_SECONDS:
            log.info("SCREEN_AWARENESS_COMMENT_SKIPPED (comment cooldown).")
            return
        self._last_comment_at = now
        self._on_observation(observation, window)

    def _run(self) -> None:
        while not self._stop.wait(POLL_SECONDS):
            if not self.enabled:
                self._last_key = None
                self._same_since = 0.0
                self._last_pause_reason = None
                continue
            try:
                window, message = self._allowed_window(for_user=False)
                if window is None:
                    self._pause(message or "window not allowed")
                    continue
                self._last_pause_reason = None
                now = time.monotonic()
                key = _window_key(window)
                if key != self._last_key:
                    previous_key = self._last_key
                    self._last_key = key
                    self._same_since = now
                    if previous_key is not None:
                        self._handle_change(window, now)
                    continue
                if (
                    now - self._same_since >= IDLE_NAG_SECONDS
                    and now - self._last_comment_at >= COMMENT_COOLDOWN_SECONDS
                ):
                    self._last_comment_at = now
                    self._same_since = now
                    self._on_idle_nag(window)
            except Exception as exc:
                self.report_error(exc)
