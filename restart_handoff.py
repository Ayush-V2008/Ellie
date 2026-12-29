"""Restart intent parsing and the Windows ready-event handoff."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import uuid

_SELF_RESTART_RE = re.compile(
    r"^(?:(?:can|could|would)\s+you\s+)?(?:restart|reboot)\s+(?:yourself|ellie)$"
)
_WAIT_OBJECT_0 = 0
_EVENT_MODIFY_STATE = 0x0002


def _kernel32():
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateEventW.argtypes = [
        wintypes.HANDLE,
        wintypes.BOOL,
        wintypes.BOOL,
        wintypes.LPCWSTR,
    ]
    kernel32.CreateEventW.restype = wintypes.HANDLE
    kernel32.OpenEventW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.OpenEventW.restype = wintypes.HANDLE
    kernel32.SetEvent.argtypes = [wintypes.HANDLE]
    kernel32.SetEvent.restype = wintypes.BOOL
    kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.WaitForSingleObject.restype = wintypes.DWORD
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    return kernel32


def is_self_restart_request(text: str) -> bool:
    """Match explicit requests to restart Ellie, not the computer."""
    normalized = (text or "").lower().replace("’", "'")
    normalized = re.sub(r"[^a-z0-9\s]+", " ", normalized)
    normalized = " ".join(normalized.split())
    normalized = re.sub(r"^(?:(?:hey|okay|ok)\s+)?(?:ellie|elly|elli|eli)\s+", "", normalized)
    normalized = re.sub(r"^(?:(?:hey|okay|ok|please)\s+)+", "", normalized)
    normalized = re.sub(r"\s+(?:please|for me)$", "", normalized)
    return bool(_SELF_RESTART_RE.fullmatch(normalized))


class RestartHandoff:
    def __init__(self, event_name: str, event_handle: int, process: subprocess.Popen) -> None:
        self.event_name = event_name
        self.event_handle = event_handle
        self.process = process

    def wait_until_ready(self, timeout_seconds: float) -> bool:
        deadline = time.monotonic() + max(0.0, timeout_seconds)
        kernel32 = _kernel32()
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            timeout_ms = max(1, min(1000, int(remaining * 1000)))
            result = kernel32.WaitForSingleObject(self.event_handle, timeout_ms)
            if result == _WAIT_OBJECT_0:
                return True
            if result != 0x00000102 or self.process.poll() is not None:
                return False

    def close(self) -> None:
        if self.event_handle:
            _kernel32().CloseHandle(self.event_handle)
            self.event_handle = 0


def start_replacement(entrypoint: Path) -> RestartHandoff:
    """Start a detached copy under the same interpreter and await its ready signal."""
    if os.name != "nt":
        raise OSError("Ellie restart handoff is only supported on Windows.")

    event_name = f"Local\\EllieRestartReady_{uuid.uuid4().hex}"
    kernel32 = _kernel32()
    event_handle = kernel32.CreateEventW(None, True, False, event_name)
    if not event_handle:
        raise ctypes.WinError(ctypes.get_last_error())

    try:
        process = subprocess.Popen(
            [
                sys.executable,
                str(entrypoint.resolve()),
                "--hidden",
                "--restart-ready-event",
                event_name,
                "--restart-parent-pid",
                str(os.getpid()),
            ],
            cwd=str(entrypoint.resolve().parent),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP,
        )
    except Exception:
        kernel32.CloseHandle(event_handle)
        raise

    return RestartHandoff(event_name, event_handle, process)


def signal_restart_ready(event_name: str) -> None:
    """Signal the old process after this instance's listener is healthy."""
    if not event_name:
        return
    kernel32 = _kernel32()
    event_handle = kernel32.OpenEventW(_EVENT_MODIFY_STATE, False, event_name)
    if not event_handle:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        if not kernel32.SetEvent(event_handle):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        kernel32.CloseHandle(event_handle)
