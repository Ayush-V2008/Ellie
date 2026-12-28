"""TEMPORARY diagnostic logging for HUD popup investigation.

Diagnose-only instrumentation: writes to popup_debug.log and never raises.
Delete this module and its call sites after the investigation.
"""

from __future__ import annotations

import datetime as _dt
import os
import threading
import traceback
from collections import deque
from pathlib import Path

import config

ENABLED = bool(getattr(config, "POPUP_DEBUG", False))
LOG_PATH = Path(__file__).resolve().parent / "popup_debug.log"
_LOCK = threading.RLock()

_ctx: dict = {
    "last_event": "startup",
    "last_event_time": "",
    "recent_events": deque(maxlen=12),
    "last_wake_score": None,
    "last_custom_score": None,
    "last_transcript": None,
    "last_verify": None,
    "last_hotkey": None,
}


def _ts() -> str:
    return _dt.datetime.now().isoformat(timespec="milliseconds")


def _write(lines: list[str]) -> None:
    if not ENABLED:
        return
    try:
        text = "\n".join(lines) + "\n"
        with _LOCK:
            with open(LOG_PATH, "a", encoding="utf-8") as fh:
                fh.write(text)
    except Exception:
        pass


def _fmt(fields: dict) -> str:
    parts = []
    for key, value in fields.items():
        parts.append(f"{key}={value!r}")
    return " ".join(parts)


def _pid() -> int:
    try:
        return os.getpid()
    except Exception:
        return -1


def _snapshot_locked() -> dict:
    out = {k: v for k, v in _ctx.items() if k != "recent_events"}
    out["recent_events"] = list(_ctx["recent_events"])
    return out


def snapshot() -> dict:
    if not ENABLED:
        return {}
    with _LOCK:
        return _snapshot_locked()


def set_context(**kwargs) -> None:
    if not ENABLED:
        return
    try:
        with _LOCK:
            _ctx.update(kwargs)
    except Exception:
        pass


def event(name: str, **fields) -> None:
    if not ENABLED:
        return
    try:
        ts = _ts()
        entry = f"{ts} {name} {_fmt(fields)}".rstrip()
        with _LOCK:
            _ctx["last_event"] = entry
            _ctx["last_event_time"] = ts
            _ctx["recent_events"].append(entry)
        _write([f"{ts} pid={_pid()} tid={threading.get_ident()} EVENT {name} {_fmt(fields)}".rstrip()])
    except Exception:
        pass


def log_show_request(reason: str, *, visible: bool, current_state: str, queue_size: int = -1) -> None:
    if not ENABLED:
        return
    try:
        ts = _ts()
        with _LOCK:
            snap = _snapshot_locked()
        recent = snap.pop("recent_events", [])
        lines = [
            f"{ts} pid={_pid()} tid={threading.get_ident()} SHOW_REQUEST reason={reason!r} "
            f"visible={visible!r} current_state={current_state!r} queue_size={queue_size!r}",
            f"    {_fmt(snap)}",
            "    recent_events:",
        ]
        for item in recent:
            lines.append(f"      {item}")
        lines.append("    stack:")
        for frame in traceback.format_stack():
            for part in frame.rstrip().splitlines():
                lines.append(f"      {part}")
        _write(lines)
    except Exception:
        pass


def log_visibility(
    phase: str,
    *,
    show: bool,
    reason: str,
    allowed: bool | None = None,
    visible: bool | None = None,
    tk_state: str = "",
    viewable: str = "",
    extra: str = "",
) -> None:
    if not ENABLED:
        return
    try:
        ts = _ts()
        snap = snapshot()
        recent = snap.pop("recent_events", [])
        lines = [
            f"{ts} pid={_pid()} tid={threading.get_ident()} VISIBILITY phase={phase} show={show!r} "
            f"reason={reason!r} allowed={allowed!r} visible={visible!r} "
            f"tk_state={tk_state!r} viewable={viewable!r} extra={extra!r}",
            f"    preceding_event={snap.get('last_event')!r}",
            f"    last_wake_score={snap.get('last_wake_score')!r} "
            f"last_custom_score={snap.get('last_custom_score')!r} "
            f"last_transcript={snap.get('last_transcript')!r} last_verify={snap.get('last_verify')!r}",
        ]
        for item in recent[-6:]:
            lines.append(f"    recent: {item}")
        _write(lines)
    except Exception:
        pass
