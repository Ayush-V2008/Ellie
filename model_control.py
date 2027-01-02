"""Model control for Ellie: gemini / auto / qwen.

The selected mode is persisted in ``config.json`` next to this file.
"""

from __future__ import annotations

import difflib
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
DEFAULT_SCREEN_AWARENESS_BLOCKLIST = (
    "1password.exe",
    "bitwarden.exe",
    "dashlane.exe",
    "enpass.exe",
    "keepass.exe",
    "keepassxc.exe",
    "lastpass.exe",
    "nordpass.exe",
    "roboform.exe",
)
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
    _write_config(data)


def _write_config(data: dict) -> bool:
    tmp = CONFIG_PATH.with_name(CONFIG_PATH.name + ".tmp")
    try:
        tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, CONFIG_PATH)
        return True
    except Exception as exc:
        log.warning("Could not save settings to %s: %s", CONFIG_PATH, exc)
        try:
            tmp.unlink(missing_ok=True)
        except Exception:
            pass
        return False


def get_screen_awareness_enabled() -> bool:
    with _state_lock:
        value = _read_config().get("screen_awareness_enabled")
    # Cheap screen awareness is on by default; only an explicit false disables it.
    return value is not False


def set_screen_awareness_enabled(enabled: bool) -> bool:
    if not isinstance(enabled, bool):
        raise TypeError("screen awareness enabled must be a boolean")
    with _state_lock:
        data = _read_config()
        data["screen_awareness_enabled"] = enabled
        if not _write_config(data):
            raise OSError(f"Could not save screen awareness settings to {CONFIG_PATH}.")
    return enabled


def get_screen_awareness_blocklist() -> frozenset[str]:
    with _state_lock:
        configured = _read_config().get("screen_awareness_blocklist")
    if not isinstance(configured, list):
        configured = DEFAULT_SCREEN_AWARENESS_BLOCKLIST
    return frozenset(
        name.strip().casefold()
        for name in configured
        if isinstance(name, str) and name.strip()
    )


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


# ---------------------------------------------------------------------------
# Manual voice switching: XTTS <-> Edge TTS (local command, never sent to LLM)
# ---------------------------------------------------------------------------
_VOICE_ENTITY_TAG_RE = re.compile(r"【[^】]*】")
_VOICE_PHONETIC_REPLACEMENTS = (
    (re.compile(r"\bedge\s+tee\s+tee\s+ess\b"), "edge tts"),
    (re.compile(r"\bex\s+tee\s+tee\s+ess\b"), "xtts"),
    (re.compile(r"\bx\s+tee\s+tee\s+ess\b"), "xtts"),
    (re.compile(r"\bedge\s+t\s+t\s+s\b"), "edge tts"),
    (re.compile(r"\btee\s+tee\s+ess\b"), "tts"),
    (re.compile(r"\bex\s+tts\b"), "xtts"),
    (re.compile(r"\bx\s+tts\b"), "xtts"),
    (re.compile(r"\bxts\b"), "xtts"),
    (re.compile(r"\betch\s+tts\b"), "edge tts"),
    (re.compile(r"\bh\s+tts\b"), "edge tts"),
)

_VOICE_EDGE_COMMANDS = frozenset(
    {
        "go to edge tts",
        "switch to edge",
        "switch to edge tts",
        "switch to edge voice",
        "use edge tts",
        "use edge voice",
        "use edge",
        "go to edge voice",
        "go to edge",
        "go edge",
        "edge tts",
        "edge voice",
        "edge tee tee ess",
        "etch tts",
        "h tts",
        "free the gpu",
        "free gpu",
        "unload gpu",
        "unload the gpu",
        "unload voice",
        "unload the voice",
        "unload xtts",
        "go lightweight",
        "go light",
        "lightweight mode",
        "go to sleep",
    }
)
_VOICE_XTTS_COMMANDS = frozenset(
    {
        "come back to xtts",
        "come back to x tts",
        "come back to your real voice",
        "come back to real voice",
        "switch to xtts",
        "switch to x tts",
        "switch to your real voice",
        "use xtts",
        "use xtts voice",
        "use x tts",
        "use your real voice",
        "use real voice",
        "load xtts",
        "load x tts",
        "load your voice",
        "load voice",
        "load your real voice",
        "go back to xtts",
        "go to xtts",
        "back to xtts",
        "xtts",
        "xts",
        "x tts",
        "ex tts",
        "real voice",
        "your real voice",
        "wake up",
    }
)
_VOICE_ELLIE_COMMANDS = frozenset(
    {
        "switch to ellie voice",
        "use ellie voice",
        "go to ellie voice",
        "ellie voice",
        "switch to your own voice",
        "use your own voice",
        "go to your own voice",
        "your own voice",
        "own voice",
        "talk in your own voice",
        "speak in your own voice",
        "switch to gpt sovits",
        "use gpt sovits",
        "gpt sovits",
        "switch to native voice",
        "use native voice",
        "native voice",
    }
)
_VOICE_FUZZY_THRESHOLD = 0.80


def _normalize_voice_switch_text(text: str) -> str:
    cleaned = _VOICE_ENTITY_TAG_RE.sub(" ", text or "")
    cleaned = cleaned.replace("\u2019", "'").replace("\u2018", "'").strip()
    # A bare "ellie voice" (optionally with "please") is itself a voice alias,
    # but it also looks like the wake prefix "Ellie ...". Normalize the whole
    # utterance first and keep it intact when it is an exact alias.
    bare = re.sub(r"[^\w\s]+", " ", cleaned.lower())
    bare = " ".join(bare.split())
    bare = re.sub(r"\s+please$", "", bare).strip()
    if bare in _VOICE_ELLIE_COMMANDS:
        cleaned = bare
    else:
        cleaned = _WAKE_PREFIX_RE.sub("", cleaned).strip()
        previous = None
        while previous != cleaned:
            previous = cleaned
            cleaned = _FILLER_RE.sub("", cleaned).strip()
        cleaned = re.sub(r"[^\w\s]+", " ", cleaned.lower())
        cleaned = " ".join(cleaned.split())
        cleaned = re.sub(r"\s+please$", "", cleaned).strip()
    for pattern, replacement in _VOICE_PHONETIC_REPLACEMENTS:
        cleaned = pattern.sub(replacement, cleaned)
    return " ".join(cleaned.split())


def _voice_fuzzy_score(query: str, alias: str) -> float:
    if query == alias:
        return 1.0
    q_compact = query.replace(" ", "")
    a_compact = alias.replace(" ", "")
    if q_compact == a_compact:
        return 1.0
    return max(
        difflib.SequenceMatcher(None, query, alias).ratio(),
        difflib.SequenceMatcher(None, q_compact, a_compact).ratio(),
    )


def parse_voice_switch_command(text: str) -> str | None:
    """Return 'edge', 'xtts' or 'ellie_voice' for an explicit manual voice switch, else None."""
    cleaned = _normalize_voice_switch_text(text)
    if not cleaned:
        return None
    if cleaned in _VOICE_EDGE_COMMANDS:
        return "edge"
    if cleaned in _VOICE_XTTS_COMMANDS:
        return "xtts"
    if cleaned in _VOICE_ELLIE_COMMANDS:
        return "ellie_voice"

    best_mode: str | None = None
    best_score = 0.0
    tie = False
    for mode, aliases in (
        ("edge", _VOICE_EDGE_COMMANDS),
        ("xtts", _VOICE_XTTS_COMMANDS),
        ("ellie_voice", _VOICE_ELLIE_COMMANDS),
    ):
        score = max((_voice_fuzzy_score(cleaned, alias) for alias in aliases), default=0.0)
        if score > best_score:
            best_score = score
            best_mode = mode
            tie = False
        elif score == best_score:
            tie = True
    if best_score >= _VOICE_FUZZY_THRESHOLD and not tie:
        return best_mode
    return None
