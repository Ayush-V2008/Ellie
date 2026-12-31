"""Native Win32 system tray icon and global Ctrl+Alt+E hotkey for Ellie.

Zero external dependencies: uses ``ctypes`` against user32 / shell32 / kernel32.
Runs its own Win32 message loop on a daemon thread so it never blocks Tkinter.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import logging
from pathlib import Path
import threading
import popup_debug
from typing import Callable

log = logging.getLogger(__name__)

# Win32 constants
WM_DESTROY = 0x0002
WM_CLOSE = 0x0010
WM_COMMAND = 0x0111
WM_COPYDATA = 0x004A
WM_HOTKEY = 0x0312
WM_LBUTTONDBLCLK = 0x0203
WM_RBUTTONUP = 0x0205
WM_CONTEXTMENU = 0x007B
WM_APP = 0x8000
WM_TRAYICON = WM_APP + 20
WM_UPDATE_TRAY = WM_APP + 21
WM_GUI_STATUS = WM_APP + 22
WM_CHAT_STATE = WM_APP + 23
CHAT_COMMAND_DATA_TAG = 0x454C4C49

WS_POPUP = 0x80000000

NIM_ADD = 0x00000000
NIM_MODIFY = 0x00000001
NIM_DELETE = 0x00000002

NIF_MESSAGE = 0x00000001
NIF_ICON = 0x00000002
NIF_TIP = 0x00000004

IMAGE_ICON = 1
LR_LOADFROMFILE = 0x00000010
LR_DEFAULTSIZE = 0x00000040

MF_STRING = 0x00000000
MF_SEPARATOR = 0x00000800
MF_CHECKED = 0x00000008

TPM_LEFTALIGN = 0x0000
TPM_BOTTOMALIGN = 0x0000
TPM_RIGHTBUTTON = 0x0002

IDI_APPLICATION = 32512

MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_NOREPEAT = 0x4000

# Menu command IDs
ID_TOGGLE = 1001
ID_OPEN_LOGS = 1002
ID_QUIT = 1003
ID_MODE_AUTO = 1010
ID_MODE_GEMINI = 1011
ID_MODE_QWEN = 1012
ID_FOCUS_HUD = 1004
ID_RELOAD_POPUP_POSITION = 1005
ID_TOGGLE_SCREEN_AWARENESS = 1006
ID_RESTART = 1007
_MODE_MENU_IDS = {
    "auto": ID_MODE_AUTO,
    "gemini": ID_MODE_GEMINI,
    "qwen": ID_MODE_QWEN,
}
_MODE_MENU_LABELS = {
    "auto": "Auto",
    "gemini": "Gemini",
    "qwen": "Qwen",
}

HOTKEY_ID_TOGGLE = 1
VK_E = 0x45

# 64-bit safe pointer-sized types
LRESULT = ctypes.c_ssize_t
WPARAM = ctypes.c_size_t
LPARAM = ctypes.c_ssize_t

WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, WPARAM, LPARAM)


class WNDCLASSEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.UINT),
        ("style", wintypes.UINT),
        ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wintypes.HINSTANCE),
        ("hIcon", wintypes.HICON),
        ("hCursor", wintypes.HANDLE),
        ("hbrBackground", wintypes.HBRUSH),
        ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR),
        ("hIconSm", wintypes.HICON),
    ]


class NOTIFYICONDATAW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("hWnd", wintypes.HWND),
        ("uID", wintypes.UINT),
        ("uFlags", wintypes.UINT),
        ("uCallbackMessage", wintypes.UINT),
        ("hIcon", wintypes.HICON),
        ("szTip", wintypes.WCHAR * 128),
        ("dwState", wintypes.DWORD),
        ("dwStateMask", wintypes.DWORD),
        ("szInfo", wintypes.WCHAR * 256),
        ("uVersion", wintypes.UINT),
        ("szInfoTitle", wintypes.WCHAR * 64),
        ("dwInfoFlags", wintypes.DWORD),
        ("guidItem", ctypes.c_byte * 16),
        ("hBalloonIcon", wintypes.HICON),
    ]


class COPYDATASTRUCT(ctypes.Structure):
    _fields_ = [
        ("dwData", ctypes.c_size_t),
        ("cbData", wintypes.DWORD),
        ("lpData", ctypes.c_void_p),
    ]


user32 = ctypes.windll.user32
shell32 = ctypes.windll.shell32
kernel32 = ctypes.windll.kernel32

# Explicit prototypes for 64-bit safety
kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
kernel32.GetModuleHandleW.restype = wintypes.HMODULE

user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, WPARAM, LPARAM]
user32.DefWindowProcW.restype = LRESULT
user32.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
user32.RegisterClassExW.restype = wintypes.ATOM
user32.CreateWindowExW.argtypes = [
    wintypes.DWORD,
    wintypes.LPCWSTR,
    wintypes.LPCWSTR,
    wintypes.DWORD,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    wintypes.HWND,
    wintypes.HMENU,
    wintypes.HINSTANCE,
    wintypes.LPVOID,
]
user32.CreateWindowExW.restype = wintypes.HWND
user32.DestroyWindow.argtypes = [wintypes.HWND]
user32.DestroyWindow.restype = wintypes.BOOL
user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, WPARAM, LPARAM]
user32.PostMessageW.restype = wintypes.BOOL
user32.PostQuitMessage.argtypes = [ctypes.c_int]
user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
user32.GetMessageW.restype = wintypes.BOOL
user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
user32.LoadImageW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR, wintypes.UINT, ctypes.c_int, ctypes.c_int, wintypes.UINT]
user32.LoadImageW.restype = wintypes.HANDLE
user32.LoadIconW.argtypes = [wintypes.HINSTANCE, ctypes.c_void_p]
user32.LoadIconW.restype = wintypes.HICON
user32.DestroyIcon.argtypes = [wintypes.HICON]
user32.DestroyIcon.restype = wintypes.BOOL
user32.CreatePopupMenu.argtypes = []
user32.CreatePopupMenu.restype = wintypes.HMENU
user32.AppendMenuW.argtypes = [wintypes.HMENU, wintypes.UINT, ctypes.c_size_t, wintypes.LPCWSTR]
user32.AppendMenuW.restype = wintypes.BOOL
user32.DestroyMenu.argtypes = [wintypes.HMENU]
user32.DestroyMenu.restype = wintypes.BOOL
user32.TrackPopupMenu.argtypes = [
    wintypes.HMENU,
    wintypes.UINT,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    wintypes.HWND,
    wintypes.LPVOID,
]
user32.TrackPopupMenu.restype = wintypes.BOOL
user32.SetForegroundWindow.argtypes = [wintypes.HWND]
user32.SetForegroundWindow.restype = wintypes.BOOL
user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
user32.GetCursorPos.restype = wintypes.BOOL
user32.RegisterWindowMessageW.argtypes = [wintypes.LPCWSTR]
user32.RegisterWindowMessageW.restype = wintypes.UINT
user32.RegisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT]
user32.RegisterHotKey.restype = wintypes.BOOL
user32.UnregisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int]
user32.UnregisterHotKey.restype = wintypes.BOOL

shell32.Shell_NotifyIconW.argtypes = [wintypes.DWORD, ctypes.POINTER(NOTIFYICONDATAW)]
shell32.Shell_NotifyIconW.restype = wintypes.BOOL


def _load_ico(path: Path, size: int = 32) -> int | None:
    if not path.is_file():
        return None
    handle = user32.LoadImageW(
        None,
        str(path),
        IMAGE_ICON,
        size,
        size,
        LR_LOADFROMFILE | LR_DEFAULTSIZE,
    )
    return int(handle) if handle else None


class TrayController:
    """Manages Ellie's system tray icon, right-click menu, and Ctrl+Alt+E hotkey."""

    def __init__(
        self,
        *,
        icon_active: Path,
        icon_paused: Path,
        on_toggle_listening: Callable[[], None],
        on_open_logs: Callable[[], None],
        on_quit: Callable[[], None],
        on_focus_hud: Callable[[], None] | None = None,
        on_reload_popup_position: Callable[[], None] | None = None,
        on_health_query: Callable[[], int] | None = None,
        on_toggle_screen_awareness: Callable[[], None] | None = None,
        on_restart: Callable[[], None] | None = None,
        on_submit_command: Callable[[str], None] | None = None,
        initial_mode: str = "auto",
        on_mode_change: Callable[[str], None] | None = None,
        paused_toggle_label: str = "Start listening",
        hotkey_vk: int = VK_E,
        hotkey_mods: int = MOD_CONTROL | MOD_ALT | MOD_NOREPEAT,
        hotkey_label: str = "Ctrl+Alt+E",
    ) -> None:
        self._icon_active_path = icon_active
        self._icon_paused_path = icon_paused
        self._on_toggle = on_toggle_listening
        self._on_open_logs = on_open_logs
        self._on_quit = on_quit
        self._on_focus_hud = on_focus_hud
        self._on_reload_popup_position = on_reload_popup_position
        self._on_health_query = on_health_query or (lambda: 0)
        self._on_toggle_screen_awareness = on_toggle_screen_awareness
        self._on_restart = on_restart
        self._on_submit_command = on_submit_command
        self._on_mode_change = on_mode_change
        self._paused_toggle_label = paused_toggle_label
        mode = str(initial_mode or "auto").strip().lower()
        self._mode = mode if mode in _MODE_MENU_IDS else "auto"
        self._hotkey_vk = hotkey_vk
        self._hotkey_mods = hotkey_mods
        self._hotkey_label = hotkey_label

        self._lock = threading.Lock()
        self._paused = False
        self._chat_state = 0
        self._tip = f"Ellie — Starting ({hotkey_label})"
        self._hotkey_registered = False

        self._hwnd: int | None = None
        self._hicon_active: int | None = None
        self._hicon_paused: int | None = None
        self._owns_active_icon = False
        self._owns_paused_icon = False
        self._wm_taskbar_created = 0
        self._wndproc_ref = None
        self._ready = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def hotkey_registered(self) -> bool:
        return self._hotkey_registered

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._run, name="ellie-tray", daemon=True)
        self._thread.start()
        self._ready.wait(timeout=3.0)

    def stop(self) -> None:
        hwnd = self._hwnd
        if hwnd:
            try:
                user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
            except Exception:
                pass
        thread = self._thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=2.0)

    def set_paused(self, paused: bool) -> None:
        with self._lock:
            self._paused = bool(paused)
            status = "Paused" if self._paused else "Listening"
            self._tip = f"Ellie — {status} ({self._hotkey_label})"
        self._request_refresh()

    def set_tip(self, text: str) -> None:
        with self._lock:
            self._tip = (text or "Ellie")[:127]
        self._request_refresh()

    def set_chat_state(self, state: str) -> None:
        code = {
            "Listening": 1,
            "Idle": 1,
            "Reviewing": 1,
            "Thinking": 2,
            "Executing": 2,
            "Looking": 2,
            "Speaking": 3,
            "Paused": 4,
            "Error": 5,
            "Starting": 0,
            "Loading": 0,
        }.get(str(state or ""), 0)
        with self._lock:
            self._chat_state = code

    def set_mode(self, mode: str) -> None:
        normalized = str(mode or "auto").strip().lower()
        if normalized not in _MODE_MENU_IDS:
            normalized = "auto"
        with self._lock:
            self._mode = normalized

    def _request_refresh(self) -> None:
        hwnd = self._hwnd
        if hwnd:
            try:
                user32.PostMessageW(hwnd, WM_UPDATE_TRAY, 0, 0)
            except Exception:
                pass

    # ------------------------------------------------------------ Win32 internals
    def _current_nid(self) -> NOTIFYICONDATAW:
        with self._lock:
            paused = self._paused
            tip = self._tip[:127]
        nid = NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        nid.hWnd = self._hwnd
        nid.uID = 1
        nid.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP
        nid.uCallbackMessage = WM_TRAYICON
        nid.hIcon = self._hicon_paused if paused else self._hicon_active
        nid.szTip = tip
        return nid

    def _add_icon(self) -> None:
        nid = self._current_nid()
        if not shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(nid)):
            log.warning("Shell_NotifyIconW(NIM_ADD) returned False")

    def _modify_icon(self) -> None:
        nid = self._current_nid()
        shell32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(nid))

    def _remove_icon(self) -> None:
        if not self._hwnd:
            return
        nid = NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        nid.hWnd = self._hwnd
        nid.uID = 1
        shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(nid))

    def _show_context_menu(self) -> None:
        popup_debug.event("TRAY_MENU_OPEN")
        menu = user32.CreatePopupMenu()
        if not menu:
            return
        try:
            with self._lock:
                paused = self._paused
                mode = self._mode
            toggle_label = self._paused_toggle_label if paused else "Pause listening"
            user32.AppendMenuW(menu, MF_STRING, ID_TOGGLE, f"{toggle_label}\t{self._hotkey_label}")
            user32.AppendMenuW(menu, MF_SEPARATOR, 0, None)
            for mode_name in ("auto", "gemini", "qwen"):
                flags = MF_STRING | (MF_CHECKED if mode == mode_name else 0)
                user32.AppendMenuW(
                    menu, flags, _MODE_MENU_IDS[mode_name], _MODE_MENU_LABELS[mode_name]
                )
            user32.AppendMenuW(menu, MF_SEPARATOR, 0, None)
            user32.AppendMenuW(menu, MF_STRING, ID_OPEN_LOGS, "Open logs")
            user32.AppendMenuW(menu, MF_SEPARATOR, 0, None)
            user32.AppendMenuW(menu, MF_STRING, ID_QUIT, "Quit")

            pt = wintypes.POINT()
            user32.GetCursorPos(ctypes.byref(pt))
            user32.SetForegroundWindow(self._hwnd)
            user32.TrackPopupMenu(
                menu,
                TPM_LEFTALIGN | TPM_BOTTOMALIGN | TPM_RIGHTBUTTON,
                pt.x,
                pt.y,
                0,
                self._hwnd,
                None,
            )
            user32.PostMessageW(self._hwnd, 0, 0, 0)
        finally:
            user32.DestroyMenu(menu)

    def _safe_call(self, fn: Callable[[], None], name: str) -> None:
        try:
            fn()
        except Exception:
            log.exception("Tray callback %s failed", name)

    def _safe_call_mode(self, fn: Callable[[str], None], mode: str) -> None:
        try:
            fn(mode)
        except Exception:
            log.exception("Tray mode callback failed")

    def _wndproc(self, hwnd: int, msg: int, wparam: int, lparam: int) -> int:
        if msg == WM_CHAT_STATE:
            with self._lock:
                return self._chat_state

        if msg == WM_COPYDATA and self._on_submit_command is not None:
            try:
                payload = ctypes.cast(
                    lparam, ctypes.POINTER(COPYDATASTRUCT)
                ).contents
                if (
                    payload.dwData != CHAT_COMMAND_DATA_TAG
                    or payload.lpData is None
                    or payload.cbData < ctypes.sizeof(ctypes.c_wchar)
                    or payload.cbData > 32768
                    or payload.cbData % ctypes.sizeof(ctypes.c_wchar)
                ):
                    return 0
                text = ctypes.wstring_at(
                    payload.lpData,
                    payload.cbData // ctypes.sizeof(ctypes.c_wchar),
                ).split("\0", 1)[0]
                if not text.strip():
                    return 0
                self._on_submit_command(text)
                return 1
            except Exception:
                log.exception("Could not submit chat command from the control panel")
                return 0

        if msg == WM_GUI_STATUS:
            with self._lock:
                paused = self._paused
            try:
                health_flags = int(self._on_health_query()) & 0x3E
            except Exception:
                log.exception("Backend health query failed")
                health_flags = 0
            return health_flags | int(paused)

        if msg == WM_TRAYICON:
            event = lparam & 0xFFFF
            popup_debug.event("TRAY_WM_TRAYICON", mouse_event=hex(event), lparam=lparam)
            if event in (WM_RBUTTONUP, WM_CONTEXTMENU):
                self._show_context_menu()
                return 0
            if event == WM_LBUTTONDBLCLK:
                threading.Thread(
                    target=self._safe_call, args=(self._on_toggle, "toggle"), daemon=True
                ).start()
                return 0
            return 0

        if msg == WM_UPDATE_TRAY:
            self._modify_icon()
            return 0

        if msg == WM_COMMAND:
            cmd = wparam & 0xFFFF
            popup_debug.event("TRAY_WM_COMMAND", cmd=cmd)
            if cmd == ID_TOGGLE:
                threading.Thread(
                    target=self._safe_call, args=(self._on_toggle, "toggle"), daemon=True
                ).start()
                return 0
            if cmd == ID_OPEN_LOGS:
                threading.Thread(
                    target=self._safe_call, args=(self._on_open_logs, "open_logs"), daemon=True
                ).start()
                return 0
            if cmd in (ID_MODE_AUTO, ID_MODE_GEMINI, ID_MODE_QWEN):
                selected = {
                    ID_MODE_AUTO: "auto",
                    ID_MODE_GEMINI: "gemini",
                    ID_MODE_QWEN: "qwen",
                }[cmd]
                self.set_mode(selected)
                callback = self._on_mode_change
                if callback is not None:
                    threading.Thread(
                        target=self._safe_call_mode, args=(callback, selected), daemon=True
                    ).start()
                return 0
            if cmd == ID_QUIT:
                threading.Thread(
                    target=self._safe_call, args=(self._on_quit, "quit"), daemon=True
                ).start()
                return 0
            if cmd == ID_FOCUS_HUD and self._on_focus_hud is not None:
                threading.Thread(
                    target=self._safe_call, args=(self._on_focus_hud, "focus_hud"), daemon=True
                ).start()
                return 0
            if cmd == ID_RELOAD_POPUP_POSITION and self._on_reload_popup_position is not None:
                threading.Thread(
                    target=self._safe_call,
                    args=(self._on_reload_popup_position, "reload_popup_position"),
                    daemon=True,
                ).start()
                return 0
            if cmd == ID_TOGGLE_SCREEN_AWARENESS and self._on_toggle_screen_awareness is not None:
                threading.Thread(
                    target=self._safe_call,
                    args=(self._on_toggle_screen_awareness, "toggle_screen_awareness"),
                    daemon=True,
                ).start()
                return 0
            if cmd == ID_RESTART and self._on_restart is not None:
                threading.Thread(
                    target=self._safe_call, args=(self._on_restart, "restart"), daemon=True
                ).start()
                return 0

        if msg == WM_HOTKEY and wparam == HOTKEY_ID_TOGGLE:
            popup_debug.event("TRAY_WM_HOTKEY", hotkey_id=wparam)
            log.info("Global hotkey %s pressed.", self._hotkey_label)
            threading.Thread(
                target=self._safe_call, args=(self._on_toggle, "hotkey_toggle"), daemon=True
            ).start()
            return 0

        if self._wm_taskbar_created and msg == self._wm_taskbar_created:
            self._add_icon()
            return 0

        if msg == WM_CLOSE:
            self._remove_icon()
            if self._hotkey_registered:
                user32.UnregisterHotKey(hwnd, HOTKEY_ID_TOGGLE)
                self._hotkey_registered = False
            user32.DestroyWindow(hwnd)
            return 0

        if msg == WM_DESTROY:
            user32.PostQuitMessage(0)
            return 0

        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    def _run(self) -> None:
        hinst = kernel32.GetModuleHandleW(None)
        class_name = "EllieTrayWindowClass"
        self._wm_taskbar_created = user32.RegisterWindowMessageW("TaskbarCreated")

        self._hicon_active = _load_ico(self._icon_active_path, 32)
        if self._hicon_active:
            self._owns_active_icon = True
        else:
            self._hicon_active = user32.LoadIconW(None, ctypes.c_void_p(IDI_APPLICATION))

        self._hicon_paused = _load_ico(self._icon_paused_path, 32)
        if self._hicon_paused:
            self._owns_paused_icon = True
        else:
            self._hicon_paused = self._hicon_active

        self._wndproc_ref = WNDPROC(self._wndproc)
        wc = WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
        wc.lpfnWndProc = self._wndproc_ref
        wc.hInstance = hinst
        wc.lpszClassName = class_name
        user32.RegisterClassExW(ctypes.byref(wc))

        hwnd = user32.CreateWindowExW(
            0,
            class_name,
            "Ellie Tray",
            WS_POPUP,
            0,
            0,
            0,
            0,
            None,
            None,
            hinst,
            None,
        )
        if not hwnd:
            log.error("Could not create tray message window.")
            self._ready.set()
            return

        self._hwnd = hwnd
        self._add_icon()

        if user32.RegisterHotKey(hwnd, HOTKEY_ID_TOGGLE, self._hotkey_mods, self._hotkey_vk):
            self._hotkey_registered = True
            popup_debug.event("TRAY_HOTKEY_REGISTERED", hotkey=self._hotkey_label)
            log.info("Registered global hotkey %s.", self._hotkey_label)
        else:
            popup_debug.event("TRAY_HOTKEY_REGISTER_FAILED", hotkey=self._hotkey_label)
            log.warning(
                "Could not register global hotkey %s (already in use by another app?).",
                self._hotkey_label,
            )

        self._ready.set()

        msg = wintypes.MSG()
        try:
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
        finally:
            self._remove_icon()
            if self._hotkey_registered and self._hwnd:
                user32.UnregisterHotKey(self._hwnd, HOTKEY_ID_TOGGLE)
                self._hotkey_registered = False
            if self._owns_active_icon and self._hicon_active:
                user32.DestroyIcon(self._hicon_active)
            if self._owns_paused_icon and self._hicon_paused and self._hicon_paused != self._hicon_active:
                user32.DestroyIcon(self._hicon_paused)
            self._hwnd = None
            log.info("Tray controller stopped.")
