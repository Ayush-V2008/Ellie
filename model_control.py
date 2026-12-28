"""Model control for Ellie: gemini / auto / qwen.

The selected mode is persisted in ``config.json`` next to this file.
"""

from __future__ import annotations

import json
import logging
import os
import re
import socket
import threading
import time
from pathlib import Path

import config

log = logging.getLogger(__name__)

MODES = ("auto", "gemini", "qwen")
DEFAULT_MODE = "gemini"
CONFIG_PATH = Path(config.BASE_DIR) / "config.json"

ONLINE_CACHE_SECONDS = 30.0
CHECK_HOST = "8.8.8.8"
CHECK_PORT = 53
CHECK_TIMEOUT = 1.0

_state_lock = threading.RLock()
_mode: str | None = None

_cache_lock = threading.Lock()
_online_cache: tuple[float, bool] | None = None


def _normalize_mode(value: object) -> str | None:
    text = str(value or "").strip().lower()
    return text if text in MODES else None


def _read_config() -> dict:
    try:
        raw = CONFIG_PATH.read_text(encoding="utf-8")
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except FileNotFoundError:
        return {}
    except Exception as exc:
        log.warning("Could not read %s: %s", CONFIG_PATH, exc)
        return {}


def _load_mode_from_disk() -> str:
    data = _read_config()
    mode = _normalize_mode(data.get("mode"))
    return mode or DEFAULT_MODE


def _write_mode(mode: str) -> None:
    data = _read_config()
    data["mode"] = mode
    tmp = CONFIG_PATH.with_name(CONFIG_PATH.name + ".tmp")
    try:
        tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, CONFIG_PATH)
    except Exception as exc:
        log.warning("Could not save mode to %s: %s", CONFIG_PATH, exc)
        try:
            tmp.unlink(missing_ok=True)
        except Exception:
            pass


def get_mode() -> str:
    global _mode
    with _state_lock:
        if _mode is None:
            _mode = _load_mode_from_disk()
        return _mode


def set_mode(mode: str) -> str:
    normalized = _normalize_mode(mode)
    if normalized is None:
        raise ValueError(f"unknown model mode: {mode!r}")
    global _mode
    with _state_lock:
        _mode = normalized
        _write_mode(normalized)
    log.info("MODEL_MODE set to %s.", normalized)
    return normalized


def check_connectivity(
    host: str = CHECK_HOST,
    port: int = CHECK_PORT,
    timeout: float = CHECK_TIMEOUT,
) -> bool:
    """Return True if a TCP socket to 8.8.8.8:53 connects within 1s."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(float(timeout))
    try:
        sock.connect((host, int(port)))
        return True
    except OSError:
        return False
    finally:
        try:
            sock.close()
        except OSError:
            pass


def is_online(*, force: bool = False) -> bool:
    """Cached (30s) internet connectivity check."""
    global _online_cache
    now = time.monotonic()
    with _cache_lock:
        if not force and _online_cache is not None:
            checked_at, result = _online_cache
            if now - checked_at < ONLINE_CACHE_SECONDS:
                return result
    result = check_connectivity()
    with _cache_lock:
        _online_cache = (time.monotonic(), bool(result))
    return bool(result)


def mark_offline() -> None:
    """Cache an offline result immediately (e.g. after a mid-query network error)."""
    global _online_cache
    with _cache_lock:
        _online_cache = (time.monotonic(), False)
    log.info("CONNECTIVITY marked offline (cached for %.0fs).", ONLINE_CACHE_SECONDS)


def clear_connectivity_cache() -> None:
    global _online_cache
    with _cache_lock:
        _online_cache = None


_WAKE_PREFIX_RE = re.compile(
    r"^(?:(?:hey|ok|okay|yo)\s+)?(?:ellie|elly|elli|eli)\b[\s,:\-]*",
    re.IGNORECASE,
)
_FILLER_RE = re.compile(
    r"^(?:please|kindly|hey|ok|okay|can\s+you(?:\s+please)?|could\s+you(?:\s+please)?)\b[\s,]*",
    re.IGNORECASE,
)
_MODE_COMMAND_RE = re.compile(
    r"^(?:switch|change|set|go|use)"
    r"(?:\s+(?:the|my|model|mode|it|back))*"
    r"\s+(?:to\s+)?(auto|gemini|qwen)(?:\s+mode)?$",
    re.IGNORECASE,
)

_VOICE_UNLOAD_RE = re.compile(
    r"^(?:unload\s+voice|free\s+(?:the\s+)?gpu|go\s+to\s+sleep)$",
    re.IGNORECASE,
)
_VOICE_LOAD_RE = re.compile(
    r"^(?:load\s+voice|wake\s+up)$",
    re.IGNORECASE,
)


def parse_mode_command(text: str) -> str | None:
    """Return the requested mode for e.g. 'switch to qwen mode', else None."""
    cleaned = (text or "").replace("\u2019", "'").replace("\u2018", "'").strip()
    cleaned = _WAKE_PREFIX_RE.sub("", cleaned).strip()
    previous = None
    while previous != cleaned:
        previous = cleaned
        cleaned = _FILLER_RE.sub("", cleaned).strip()
    cleaned = re.sub(r"[^\w\s]+", " ", cleaned.lower())
    cleaned = " ".join(cleaned.split())
    cleaned = re.sub(r"\s+please$", "", cleaned).strip()
    match = _MODE_COMMAND_RE.match(cleaned)
    return match.group(1).lower() if match else None


def parse_voice_command(text: str) -> str | None:
    """Return 'unload' or 'load' for voice model control, else None."""
    cleaned = (text or "").replace("\u2019", "'").replace("\u2018", "'").strip()
    cleaned = _WAKE_PREFIX_RE.sub("", cleaned).strip()
    previous = None
    while previous != cleaned:
        previous = cleaned
        cleaned = _FILLER_RE.sub("", cleaned).strip()
    cleaned = re.sub(r"[^\w\s]+", " ", cleaned.lower())
    cleaned = " ".join(cleaned.split())
    cleaned = re.sub(r"\s+please$", "", cleaned).strip()

    if _VOICE_UNLOAD_RE.match(cleaned):
        return "unload"
    if _VOICE_LOAD_RE.match(cleaned):
        return "load"
    return None
