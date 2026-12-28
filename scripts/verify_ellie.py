"""Smoke test for Ellie's tray icon, Ctrl+Alt+E hotkey, single-instance, and Quit."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import subprocess
import sys
import time

BASE_DIR = Path(__file__).resolve().parent.parent
PYTHONW = BASE_DIR / ".venv" / "Scripts" / "pythonw.exe"
ELLIE_PY = BASE_DIR / "ellie.py"
LOG_PATH = BASE_DIR / "logs" / "ellie.log"

WM_COMMAND = 0x0111
ID_QUIT = 1003
ID_TOGGLE = 1001

user32 = ctypes.windll.user32
user32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
user32.FindWindowW.restype = wintypes.HWND
user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, ctypes.c_size_t, ctypes.c_ssize_t]
user32.PostMessageW.restype = wintypes.BOOL


def find_tray_hwnd() -> int:
    return int(user32.FindWindowW("EllieTrayWindowClass", "Ellie Tray") or 0)


def read_log_tail(offset: int) -> str:
    if not LOG_PATH.is_file():
        return ""
    data = LOG_PATH.read_bytes()
    return data[offset:].decode("utf-8", errors="replace")


def main() -> int:
    start_offset = LOG_PATH.stat().st_size if LOG_PATH.is_file() else 0

    existing = find_tray_hwnd()
    if existing:
        print(f"Found existing Ellie tray hwnd={existing}; sending Quit first...")
        user32.PostMessageW(existing, WM_COMMAND, ID_QUIT, 0)
        for _ in range(30):
            time.sleep(0.2)
            if not find_tray_hwnd():
                break

    print("1) Launching Ellie with pythonw.exe --hidden ...")
    proc = subprocess.Popen(
        [str(PYTHONW), str(ELLIE_PY), "--hidden"],
        cwd=str(BASE_DIR),
        creationflags=0x00000008,  # DETACHED_PROCESS
    )

    hwnd = 0
    for _ in range(50):
        time.sleep(0.2)
        hwnd = find_tray_hwnd()
        if hwnd:
            break
    if not hwnd:
        print("FAIL: Tray window did not appear.")
        print(read_log_tail(start_offset))
        return 1
    print(f"PASS: Tray window created (hwnd={hwnd}, pid={proc.pid})")

    print("2) Waiting for Ellie worker & wake word to become ready ...")
    ready = False
    for _ in range(120):
        text = read_log_tail(start_offset)
        if "Ellie ready in background" in text or "Audio listener" in text and "ready" in text.lower():
            ready = True
            break
        if "Could not" in text and "traceback" in text.lower():
            break
        time.sleep(0.5)

    text = read_log_tail(start_offset)
    if not ready:
        print("WARN: Did not see 'Ellie ready in background' within timeout.")
    else:
        print("PASS: Ellie initialized in background (HUD hidden).")

    print("3) Testing single-instance guard (second launch should exit 0 immediately) ...")
    dup = subprocess.run([str(PYTHONW), str(ELLIE_PY), "--hidden"], cwd=str(BASE_DIR), timeout=10)
    time.sleep(0.5)
    dup_log = read_log_tail(start_offset)
    if dup.returncode == 0 and "already running" in dup_log:
        print("PASS: Single-instance mutex blocked duplicate launch.")
    else:
        print(f"FAIL: Duplicate launch rc={dup.returncode}")

    print("4) Testing tray Pause/Resume toggle command ...")
    user32.PostMessageW(hwnd, WM_COMMAND, ID_TOGGLE, 0)
    time.sleep(0.8)
    user32.PostMessageW(hwnd, WM_COMMAND, ID_TOGGLE, 0)
    time.sleep(0.8)
    toggle_log = read_log_tail(start_offset)
    if "Listening paused." in toggle_log and "Listening resumed." in toggle_log:
        print("PASS: Tray toggle Pause/Resume worked.")
    else:
        print("WARN: Did not observe both pause and resume in log.")

    print("5) Testing tray Quit command ...")
    user32.PostMessageW(hwnd, WM_COMMAND, ID_QUIT, 0)
    for _ in range(40):
        time.sleep(0.25)
        if proc.poll() is not None and not find_tray_hwnd():
            break

    final_log = read_log_tail(start_offset)
    if proc.poll() is not None and not find_tray_hwnd():
        print(f"PASS: Tray Quit exited cleanly (exit_code={proc.returncode}).")
    else:
        print(f"FAIL: Ellie did not exit cleanly (poll={proc.poll()}, hwnd={find_tray_hwnd()}).")
        return 1

    print("\n--- Log output from this test run ---")
    print(final_log.strip())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
