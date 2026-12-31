"""Persistent PC-control gate state for Ellie.

The gate is OFF by default and is reset to OFF every time Ellie starts.
GUI/voice/typed layers all share ``data/control_state.json``:
``{"enabled": bool, "changed_by": "ui" | "voice", "ts": iso8601}``.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
from datetime import datetime, timezone
from pathlib import Path

import config

log = logging.getLogger(__name__)

STATE_PATH = Path(config.BASE_DIR) / "data" / "control_state.json"

_lock = threading.RLock()

_WAKE_PREFIX_RE = re.compile(
    r"^\s*(?:(?:hey|ok|okay|yo)\s+)?(?:ellie|elly|elli|eli)\b[\s,:\-]*",
    re.IGNORECASE,
)
_FILLER_RE = re.compile(
    r"^(?:please|kindly|hey|ok|okay|can\s+you(?:\s+please)?|could\s+you(?:\s+please)?|"
    r"would\s+you(?:\s+please)?|will\s+you(?:\s+please)?)\b[\s,]*",
    re.IGNORECASE,
)

_CONTROL_ON_PHRASES = frozenset(
    {
        "take control",
        "control on",
        "pc control on",
        "take pc control",
        "take control of pc",
        "take control of the pc",
        "take control of my pc",
        "give me control",
        "enable control",
        "enable pc control",
        "turn on control",
        "turn on pc control",
    }
)
_CONTROL_OFF_PHRASES = frozenset(
    {
        "stop control",
        "control off",
        "pc control off",
        "stop pc control",
        "release control",
        "disable control",
        "disable pc control",
        "turn off control",
        "turn off pc control",
        "haath hatao",
        "haath hata do",
        "hath hatao",
        "hath hata do",
    }
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _default_state() -> dict:
    return {"enabled": False, "changed_by": "default", "ts": ""}


def _read_locked() -> dict:
    try:
        data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return _default_state()
    except Exception as exc:  # noqa: BLE001 - a broken file means OFF, never ON
        log.warning("CONTROL_STATE read failed; defaulting OFF: %s", exc)
        return _default_state()
    if not isinstance(data, dict):
        return _default_state()
    return {
        "enabled": data.get("enabled") is True,
        "changed_by": str(data.get("changed_by") or "default"),
        "ts": str(data.get("ts") or ""),
    }


def _write_locked(state: dict) -> bool:
    tmp = STATE_PATH.with_name(STATE_PATH.name + ".tmp")
    try:
        STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, STATE_PATH)
        return True
    except Exception as exc:  # noqa: BLE001
        log.warning("CONTROL_STATE write failed path=%s error=%s", STATE_PATH, exc)
        try:
            tmp.unlink(missing_ok=True)
        except Exception:
            pass
        return False


def get_state() -> dict:
    with _lock:
        return _read_locked()


def is_enabled() -> bool:
    return bool(get_state().get("enabled"))


def set_enabled(enabled: bool, changed_by: str = "system") -> dict:
    origin = "voice" if str(changed_by or "").strip().lower() == "voice" else "ui"
    state = {
        "enabled": bool(enabled),
        "changed_by": origin,
        "ts": _now_iso(),
    }
    with _lock:
        _write_locked(state)
    log.info(
        "CONTROL_STATE enabled=%s changed_by=%s",
        state["enabled"],
        state["changed_by"],
    )
    return state


def reset_on_startup() -> dict:
    """Force the gate OFF whenever Ellie starts (persisted for the GUI)."""
    state = set_enabled(False, "ui")
    log.info("CONTROL_RESET_ON_STARTUP enabled=False")
    return state


def parse_control_command(text: str) -> str | None:
    """Return ``"enable"`` / ``"disable"`` for control switch phrases, else None."""
    cleaned = (text or "").replace("\u2019", "'").replace("\u2018", "'").strip()
    cleaned = _WAKE_PREFIX_RE.sub("", cleaned).strip()
    previous = None
    while previous != cleaned:
        previous = cleaned
        cleaned = _FILLER_RE.sub("", cleaned).strip()
    cleaned = re.sub(r"[^\w\s]+", " ", cleaned.lower())
    cleaned = " ".join(cleaned.split())
    cleaned = re.sub(r"\s+please$", "", cleaned).strip()
    if cleaned in _CONTROL_OFF_PHRASES:
        return "disable"
    if cleaned in _CONTROL_ON_PHRASES:
        return "enable"
    return None
