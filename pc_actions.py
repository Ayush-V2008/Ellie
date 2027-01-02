"""Tier 1 PC actions layered on top of the existing PC-control gate.

All actions are parsed locally and require ``control_state.is_enabled()``.
Nothing here sends messages, clicks coordinates, or deletes files.
"""

from __future__ import annotations

import ctypes
import logging
import os
import re
import time
import webbrowser
from pathlib import Path
from urllib.parse import quote_plus

import control_state
from local_commands import (
    CONTROL_BLOCKED_REPLY,
    CommandResult,
    LocalCommandHandler,
)

log = logging.getLogger(__name__)

KNOWN_SITES = {
    "google": "https://www.google.com",
    "youtube": "https://www.youtube.com",
    "github": "https://github.com",
    "wikipedia": "https://www.wikipedia.org",
    "gmail": "https://mail.google.com",
    "maps": "https://maps.google.com",
    "google maps": "https://maps.google.com",
    "chatgpt": "https://chatgpt.com",
    "stackoverflow": "https://stackoverflow.com",
    "stack overflow": "https://stackoverflow.com",
    "reddit": "https://www.reddit.com",
    "twitter": "https://x.com",
    "x": "https://x.com",
    "amazon": "https://www.amazon.in",
    "flipkart": "https://www.flipkart.com",
    "netflix": "https://www.netflix.com",
    "spotify": "https://open.spotify.com",
}

_DOMAIN_RE = re.compile(
    r"^(?:(?:https?://)[^\s]+|(?:localhost|\d{1,3}(?:\.\d{1,3}){3})(?::\d+)?(?:/\S*)?|"
    r"(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z]{2,}(?:/\S*)?)$",
    re.IGNORECASE,
)

_WEBSITE_PATTERNS = (
    re.compile(
        r"^(?:open|visit|go\s+to|launch)\s+(?:the\s+)?(?:website|site|webpage|web\s+page)\s+(.+)$",
        re.IGNORECASE,
    ),
    re.compile(r"^(?:open|visit)\s+((?:https?://|www\.)\S+)$", re.IGNORECASE),
    re.compile(r"^(?:visit|go\s+to)\s+(\S+)$", re.IGNORECASE),
)

_SCROLL_RE = re.compile(
    r"^(?:please\s+)?(?:scroll|page)\s+(?:(thoda|zyada|zada|little|bit|slightly|more|a\s+lot)\s+)?"
    r"(up|down|upward|downward)(?:\s+(thoda|zyada|zada|little|bit|slightly|more|a\s+lot))?$",
    re.IGNORECASE,
)

_SWITCH_PATTERNS = (
    re.compile(
        r"^(?:switch|change|go)\s+(?:the\s+)?(?:window\s+|focus\s+)?to\s+(?:the\s+)?(.+?)(?:\s+window)?$",
        re.IGNORECASE,
    ),
    re.compile(
        r"^(?:switch|focus|activate|bring)\s+(?:to\s+)?(?:the\s+)?(.+?)(?:\s+window)?(?:\s+(?:to\s+front|forward))?$",
        re.IGNORECASE,
    ),
    re.compile(r"^alt[\s-]*tab(?:\s+to)?\s+(.+)$", re.IGNORECASE),
)

_NEXT_WINDOW_PHRASES = frozenset(
    {"alt tab", "switch window", "switch the window", "next window", "switch windows"}
)


def _flat(text: str) -> str:
    cleaned = re.sub(r"[^\w\s]+", " ", (text or "").lower())
    return " ".join(cleaned.split())


def parse_scroll(text: str) -> tuple[str, int] | None:
    """Return (direction, notches) for a scroll command, else None."""
    cleaned = (text or "").strip().strip(" .!?")
    match = _SCROLL_RE.match(cleaned)
    if not match:
        return None
    amount_word = (match.group(1) or match.group(3) or "").lower()
    direction = match.group(2).lower()
    direction = "up" if direction.startswith("up") else "down"
    if amount_word in {"thoda", "little", "bit", "slightly"}:
        notches = 3
    elif amount_word in {"zyada", "zada", "more", "a lot"}:
        notches = 10
    else:
        notches = 5
    return direction, notches


def parse_website(text: str) -> str | None:
    """Return a validated URL to open, or None if this is not a website command."""
    raw = (text or "").strip().strip(" .!?")
    for pattern in _WEBSITE_PATTERNS:
        match = pattern.match(raw)
        if not match:
            continue
        target = match.group(1).strip().strip(".,!?;:\"'")
        if not target:
            return None
        # Only the explicit "website/site" form accepts known-site names;
        # "go to X" and "visit X" must look like a URL/domain.
        explicit = "website" in raw.lower() or "webpage" in raw.lower() or "web page" in raw.lower()
        if explicit:
            return resolve_website_url(target)
        if _DOMAIN_RE.match(target):
            return _normalize_url(target)
        return None
    return None


def resolve_website_url(target: str) -> str | None:
    """Resolve a known site alias or a domain; never auto-search unknown names."""
    cleaned = (target or "").strip().strip(".,!?;:\"'")
    if not cleaned:
        return None
    if _DOMAIN_RE.match(cleaned):
        return _normalize_url(cleaned)
    key = _flat(cleaned)
    if key in KNOWN_SITES:
        return KNOWN_SITES[key]
    return None


def _normalize_url(value: str) -> str:
    if re.match(r"^https?://", value, re.IGNORECASE):
        return value
    return "https://" + value


def parse_switch(text: str) -> str | None:
    """Return target app/window name, ``"__next__"`` for alt-tab, or None."""
    flat = _flat(text)
    if flat in _NEXT_WINDOW_PHRASES:
        return "__next__"
    cleaned = (text or "").strip().strip(" .!?")
    for pattern in _SWITCH_PATTERNS:
        match = pattern.match(cleaned)
        if not match:
            continue
        target = match.group(1).strip().strip(" .,!?:;\"'")
        target = re.sub(r"^(?:the|my)\s+", "", target, flags=re.IGNORECASE)
        if target and _flat(target) not in {"window", "app", "application"}:
            return target
    return None


_MOVE_MOUSE_RE = re.compile(
    r"^(?:move|put)\s+(?:the\s+)?(?:mouse|cursor|pointer)\s+(?:to\s+)?"
    r"(-?\d+)\s*(?:,|\s)\s*(-?\d+)$",
    re.IGNORECASE,
)
_OPEN_SITE_RE = re.compile(r"^open\s+(?:the\s+)?site\s+(.+)$", re.IGNORECASE)
_TERMINAL_TYPE_RE = re.compile(
    r"^(?:type|enter|write)\s+(.+?)\s+in\s+"
    r"(cmd|cmd\.exe|command\s+prompt|powershell|powershell\.exe|power\s+shell)$",
    re.IGNORECASE,
)
_HOTKEY_RE = re.compile(
    r"^(?:press\s+)?hotkey\s+(.+)$|^press\s+(.+?)\s+hotkey$", re.IGNORECASE
)
_SCROLL_NUMBER_RE = re.compile(
    r"^(?:mouse\s+)?scroll\s+(?:by\s+)?([+-]?\d+)(?:\s+(?:notches?|clicks?))?$",
    re.IGNORECASE,
)
_SCROLL_DIR_NUMBER_RE = re.compile(
    r"^(?:mouse\s+)?scroll\s+(up|down)\s+(\d+)(?:\s+(?:notches?|clicks?))?$",
    re.IGNORECASE,
)
_ENGINE_ALIAS = (
    r"(brave(?:\s+search)?|google(?:\s+search)?|duck\s*duck\s*go|duckduckgo|ddg|"
    r"default|browser(?:\s+default)?)"
)
_ENGINE_SEARCH_PATTERNS = (
    # search <query> on/with/using <engine>  (also "search for <query> on ...")
    re.compile(
        r"^(?:search|find|look\s+up)\s+(?:for\s+)?(?P<query>.+?)\s+"
        r"(?:on|with|using|via)\s+(?P<engine>" + _ENGINE_ALIAS + r")$",
        re.IGNORECASE,
    ),
    # search [on] <engine> [search] [for] <query>
    re.compile(
        r"^(?:search|find|look\s+up)\s+(?:on\s+|with\s+|using\s+)?"
        r"(?P<engine>" + _ENGINE_ALIAS + r")(?:\s+search)?\s+"
        r"(?:for\s+)?(?P<query>.+)$",
        re.IGNORECASE,
    ),
    # <engine> [search] [for] <query>  (non-Google bare forms stay here;
    # "google <query>" is kept on the legacy search_google path)
    re.compile(
        r"^(?P<engine>brave(?:\s+search)?|duck\s*duck\s*go|duckduckgo|ddg|"
        r"default|browser(?:\s+default)?)\s+(?:search\s+)?(?:for\s+)?(?P<query>.+)$",
        re.IGNORECASE,
    ),
    # google search [for] <query>
    re.compile(
        r"^(?P<engine>google)\s+search\s+(?:for\s+)?(?P<query>.+)$",
        re.IGNORECASE,
    ),
)
_ENGINE_CANONICAL = {
    "brave": "brave",
    "brave search": "brave",
    "google": "google",
    "google search": "google",
    "duckduckgo": "duckduckgo",
    "duck duck go": "duckduckgo",
    "ddg": "duckduckgo",
    "default": "default",
    "browser": "default",
    "browser default": "default",
}


def _canonical_engine_name(value: str) -> str:
    key = " ".join(str(value or "").strip().lower().split())
    if key.startswith("duckduckgo"):
        return "duckduckgo"
    return _ENGINE_CANONICAL.get(key, key)
_MOUSE_CLICK_RE = re.compile(
    r"^(?:click\s+(left|right|middle)(?:\s+mouse)?(?:\s+button)?|"
    r"click\s+(?:mouse\s+)?button\s+(left|right|middle))$",
    re.IGNORECASE,
)


def parse_move_mouse(text: str) -> tuple[int, int] | None:
    match = _MOVE_MOUSE_RE.match((text or "").strip().strip(" .!?"))
    if not match:
        return None
    return int(match.group(1)), int(match.group(2))


def parse_open_site(text: str) -> str | None:
    match = _OPEN_SITE_RE.match((text or "").strip().strip(" .!?"))
    if not match:
        return None
    target = match.group(1).strip().strip(" .,!?:;\"'")
    return target or None


def parse_terminal_type(text: str) -> tuple[str, str] | None:
    match = _TERMINAL_TYPE_RE.match((text or "").strip().strip(" .!?"))
    if not match:
        return None
    command = match.group(1).strip()
    target = " ".join(match.group(2).strip().lower().split())
    if not command or not target:
        return None
    return command, target


def parse_hotkey(text: str) -> str | None:
    match = _HOTKEY_RE.match((text or "").strip().strip(" .!?"))
    if not match:
        return None
    combo = (match.group(1) or match.group(2) or "").strip()
    return combo or None


def parse_input_scroll(text: str) -> int | None:
    cleaned = (text or "").strip().strip(" .!?")
    match = _SCROLL_DIR_NUMBER_RE.match(cleaned)
    if match:
        amount = int(match.group(2))
        return amount if match.group(1).lower() == "up" else -amount
    match = _SCROLL_NUMBER_RE.match(cleaned)
    if match:
        return int(match.group(1))
    return None


def parse_engine_search(text: str) -> tuple[str, str] | None:
    """Return ``(query, canonical_engine)`` for explicit-engine search phrases."""
    cleaned = (text or "").strip().strip(" .!?")
    for pattern in _ENGINE_SEARCH_PATTERNS:
        match = pattern.match(cleaned)
        if not match:
            continue
        query = match.group("query").strip().strip(" .,!?:;\"'")
        if query:
            return query, _canonical_engine_name(match.group("engine"))
    return None


_PLAIN_SEARCH_RE = re.compile(r"^search\s+(?:for\s+)?(.+)$", re.IGNORECASE)


def parse_plain_search(text: str) -> str | None:
    """Return the query for a plain ``search <query>`` (default engine)."""
    match = _PLAIN_SEARCH_RE.match((text or "").strip().strip(" .!?"))
    if not match:
        return None
    query = match.group(1).strip().strip(" .,!?:;\"'")
    return query or None


def parse_mouse_click(text: str) -> str | None:
    match = _MOUSE_CLICK_RE.match((text or "").strip().strip(" .!?"))
    if not match:
        return None
    return (match.group(1) or match.group(2)).lower()


def _log_action(name: str, target: str, result: str) -> None:
    log.info("ACTION name=%s target=%r result=%s", name, target, result)


def _send_alt_tab() -> None:
    user32 = ctypes.windll.user32
    user32.keybd_event(0x12, 0, 0, 0)  # Alt down
    user32.keybd_event(0x09, 0, 0, 0)  # Tab down
    user32.keybd_event(0x09, 0, 2, 0)  # Tab up
    user32.keybd_event(0x12, 0, 2, 0)  # Alt up


def _scroll(direction: str, notches: int) -> tuple[str, bool]:
    if os.name != "nt":
        return "Scrolling is only supported on Windows.", False
    try:
        user32 = ctypes.windll.user32
        delta = 120 * (notches if direction == "up" else -notches)
        for _ in range(max(1, notches)):
            user32.mouse_event(0x0800, 0, 0, ctypes.c_long(120 if direction == "up" else -120), 0)
            time.sleep(0.01)
        return f"Scrolled {direction} by {abs(delta) // 120} notches.", True
    except Exception as exc:  # noqa: BLE001
        return f"I couldn't scroll: {exc}", False


def _open_url(url: str, target: str) -> tuple[str, bool]:
    try:
        opened = webbrowser.open(url, new=2)
    except Exception as exc:  # noqa: BLE001
        return f"I couldn't open that website: {exc}", False
    if not opened:
        return f"I couldn't open a browser for {target}.", False
    return f"Opening {target} in your browser.", True


def _list_windows() -> list[tuple[int, str, str]]:
    """Return visible top-level windows as (hwnd, title, process_name)."""
    if os.name != "nt":
        return []
    user32 = ctypes.windll.user32
    results: list[tuple[int, str, str]] = []
    try:
        import psutil  # type: ignore
    except Exception:  # pragma: no cover
        psutil = None

    EnumWindowsProc = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

    def _callback(hwnd, _lparam):
        try:
            if not user32.IsWindowVisible(hwnd):
                return True
            length = user32.GetWindowTextLengthW(hwnd)
            if length <= 0:
                return True
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buf, length + 1)
            title = buf.value.strip()
            if not title:
                return True
            proc_name = ""
            pid = ctypes.c_ulong(0)
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if pid.value and psutil is not None:
                try:
                    proc_name = psutil.Process(pid.value).name()
                except Exception:
                    proc_name = ""
            results.append((int(hwnd), title, proc_name))
        except Exception:
            pass
        return True

    try:
        user32.EnumWindows(EnumWindowsProc(_callback), 0)
    except Exception:
        pass
    return results


def _score_window(target_norm: str, title: str, proc_name: str) -> int:
    title_norm = _flat(title)
    stem = _flat(Path(proc_name).stem) if proc_name else ""
    if not title_norm and not stem:
        return 0
    if stem == target_norm:
        return 100
    if title_norm == target_norm:
        return 95
    if target_norm and stem and (target_norm in stem or stem in target_norm):
        return 80
    if target_norm and (title_norm.startswith(target_norm + " ") or title_norm == target_norm):
        return 75
    if target_norm and target_norm in title_norm:
        return 60
    target_tokens = [t for t in target_norm.split() if len(t) > 1]
    haystack = f"{title_norm} {stem}"
    if target_tokens and all(tok in haystack for tok in target_tokens):
        return 50
    return 0


def _focus_window(hwnd: int) -> bool:
    user32 = ctypes.windll.user32
    try:
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, 9)  # SW_RESTORE
        user32.BringWindowToTop(hwnd)
        user32.SetForegroundWindow(hwnd)
        return True
    except Exception:
        return False


def _switch_window(target: str) -> tuple[str, bool]:
    if os.name != "nt":
        return "Window switching is only supported on Windows.", False
    if target == "__next__":
        try:
            _send_alt_tab()
            return "Switched to the next window.", True
        except Exception as exc:  # noqa: BLE001
            return f"I couldn't switch windows: {exc}", False
    target_norm = _flat(target)
    windows = _list_windows()
    ranked = sorted(
        (
            (_score_window(target_norm, title, proc), hwnd, title)
            for hwnd, title, proc in windows
        ),
        key=lambda item: item[0],
        reverse=True,
    )
    if not ranked or ranked[0][0] <= 0:
        return f"I couldn't find an open window for {target}.", False
    best_score, hwnd, title = ranked[0]
    if not _focus_window(hwnd):
        return f"I found {title} but couldn't switch to it.", False
    return f"Switched to {title}.", True


def _extract_target(action: str, text: str) -> str:
    raw = (text or "").strip()
    patterns = {
        "open_app": r"^(?:open|launch|start|run)\s+(?:the\s+)?(.+)$",
        "search_google": r"^(?:search|find|look\s+up)\s+(?:on\s+)?google\s+(?:for\s+)?(.+)$|^google\s+(?:search\s+)?(?:for\s+)?(.+)$|^search\s+(?:for\s+)?(.+)$|^look\s+up\s+(.+)$",
        "search_youtube": r"^(?:search|find|look\s+up|browse)\s+(?:on\s+)?youtube\s+(?:for\s+)?(.+)$|^play\s+(.+?)\s+on\s+youtube$",
        "open_website": r"^(?:open|visit|go\s+to|launch)\s+(?:the\s+)?(?:website|site|webpage|web\s+page)\s+(.+)$",
        "scroll": r"^(?:scroll|page)\s+(.+)$",
        "switch_window": r"^(?:switch|change|go|focus|activate|bring|alt[\s-]*tab)(?:\s+(?:the\s+)?)?(.+)$",
        "type": r"^(?:type|type\s+out|type\s+text)\s+(.+)$",
        "keys": r"^(?:press|hit|tap)(?:\s+key)?\s+(.+)$",
    }
    pattern = patterns.get(action)
    if pattern:
        match = re.match(pattern, raw, flags=re.IGNORECASE)
        if match:
            groups = [g for g in match.groups() if g]
            if groups:
                return groups[0].strip()
    return raw


class PCActionCommandHandler(LocalCommandHandler):
    """PC command handler; all routing comes from pc_capabilities.REGISTRY."""

    pass
