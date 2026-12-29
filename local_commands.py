"""Local, offline-first commands for Ellie.

Everything in this module runs on the PC without calling Gemini:
  * open / launch / start <app>
  * close / quit / exit <app>
  * volume up / volume down / mute
  * brightness up / brightness down / set brightness to <0-100>
  * play / pause / next track / previous track / stop music
  * set timer for <duration> / cancel timer / how much time left
  * search google for <query> / search youtube for <query>
  * what time is it / what is the date
  * take a screenshot

The command matcher is intentionally strict: if nothing matches, ``handled`` is
False and the caller may send the transcript to Gemini.
"""

from __future__ import annotations

import ctypes
import datetime as dt
import difflib
import fnmatch
import json
import logging
import math
import os
import re
import shutil
import subprocess
import threading
import time
import unicodedata
import webbrowser
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, Sequence

import config
import control_state

log = logging.getLogger(__name__)

_INTERNAL_BRIGHTNESS_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
$action = '__ACTION__'
$requested = __VALUE__
$supported = $false
try {
    $internalNames = @(
        Get-CimInstance -Namespace root\wmi -ClassName WmiMonitorConnectionParams |
            Where-Object {
                $technology = [long]$_.VideoOutputTechnology
                $technology -in @(6, 11, 13, 2147483648, -2147483648)
            } |
            ForEach-Object { $_.InstanceName }
    )
    $displays = @(
        Get-CimInstance -Namespace root\wmi -ClassName WmiMonitorBrightness |
            Where-Object { $_.Active -and $internalNames -contains $_.InstanceName }
    )
    $methods = @(
        Get-CimInstance -Namespace root\wmi -ClassName WmiMonitorBrightnessMethods |
            Where-Object { $internalNames -contains $_.InstanceName }
    )
    if ($displays.Count -eq 0 -or $methods.Count -eq 0) {
        [pscustomobject]@{ supported = $false; error = 'No active internal display brightness provider.' } |
            ConvertTo-Json -Compress
        exit 0
    }
    $supported = $true

    $current = [int]$displays[0].CurrentBrightness
    if ($action -eq 'up') {
        $target = [math]::Min(100, $current + 10)
    } elseif ($action -eq 'down') {
        $target = [math]::Max(0, $current - 10)
    } else {
        $target = $requested
    }

    foreach ($display in $displays) {
        $method = $methods | Where-Object { $_.InstanceName -eq $display.InstanceName } | Select-Object -First 1
        if ($null -eq $method) {
            throw 'Internal display brightness method is unavailable.'
        }
        $result = Invoke-CimMethod -InputObject $method -MethodName WmiSetBrightness `
            -Arguments @{ Timeout = [uint32]1; Brightness = [byte]$target }
        if ([int]$result.ReturnValue -ne 0) {
            throw "WmiSetBrightness returned $($result.ReturnValue)."
        }
    }

    Start-Sleep -Milliseconds 150
    $confirmed = @(
        Get-CimInstance -Namespace root\wmi -ClassName WmiMonitorBrightness |
            Where-Object { $_.Active -and $internalNames -contains $_.InstanceName }
    )
    if ($confirmed.Count -eq 0) {
        throw 'Could not read back the internal display brightness.'
    }
    [pscustomobject]@{ supported = $true; brightness = [int]$confirmed[0].CurrentBrightness } |
        ConvertTo-Json -Compress
} catch {
    [pscustomobject]@{ supported = $supported; error = $_.Exception.Message } |
        ConvertTo-Json -Compress
}
"""

try:  # psutil is in requirements.txt, but keep local commands usable without it
    import psutil
except Exception:  # pragma: no cover - only hit in a broken install
    psutil = None  # type: ignore[assignment]


# ---------------------------------------------------------------------------
# Result type
# ---------------------------------------------------------------------------
@dataclass
class CommandResult:
    handled: bool
    message: str = ""
    success: bool = True
    action: str = ""


# ---------------------------------------------------------------------------
# Text helpers
# ---------------------------------------------------------------------------
# "Ellie" plus common Whisper spellings of the name, with or without "hey/ok/yo".
_WAKE_PREFIX_RE = re.compile(
    r"^\s*(?:(?:hey|ok|okay|yo)\s+)?(?:ellie|elly|elli|eli)\b[\s,:\-]*",
    re.IGNORECASE,
)
_LEADING_FILLER_RE = re.compile(
    r"^(?:please|kindly|hey|ok|okay|can\s+you(?:\s+please)?|could\s+you(?:\s+please)?|"
    r"would\s+you(?:\s+please)?|will\s+you(?:\s+please)?)\b[\s,]*",
    re.IGNORECASE,
)
_TRAILING_FILLER_RE = re.compile(r"[\s,]+(?:please|for\s+me)$", re.IGNORECASE)


def strip_wake_phrase(text: str) -> str:
    """Remove a leading 'Ellie' / 'Hey Ellie' if Whisper transcribed it."""
    cleaned = _WAKE_PREFIX_RE.sub("", text.strip())
    return cleaned.strip()


def clean_transcript_for_command(text: str) -> str:
    t = strip_wake_phrase(text)
    t = t.replace("\u2019", "'").replace("\u2018", "'").strip()
    previous = None
    while previous != t:
        previous = t
        t = _LEADING_FILLER_RE.sub("", t).strip()
    t = _TRAILING_FILLER_RE.sub("", t).strip()
    return t


def repair_local_command_transcript(text: str) -> str:
    repaired = str(text or "").lower()
    if not any(token in repaired for token in ("volume", "brightness", "timer", "bright ness")):
        return str(text or "")

    repaired = re.sub(r"\bbright ness\b", "brightness", repaired)
    repaired = re.sub(r"\bin crease\b", "increase", repaired)
    repaired = re.sub(r"\bde crease\b", "decrease", repaired)
    repaired = re.sub(r"\bgreece\b", "increase", repaired)
    repaired = re.sub(r"\bgrease\b", "increase", repaired)
    return repaired


def normalize_app_name(name: str) -> str:
    """Lower-case, de-punctuate and collapse spaces for fuzzy app matching."""
    s = unicodedata.normalize("NFKC", name).lower()
    s = s.replace("&", " and ")
    s = re.sub(r"[^\w\s+#]", " ", s, flags=re.UNICODE)
    s = s.replace("_", " ")
    s = re.sub(r"\s+", " ", s).strip()
    return s


def _compact(name: str) -> str:
    return re.sub(r"\s+", "", normalize_app_name(name))


def _flat(text: str) -> str:
    """Normalize a sentence for exact/simple-regex intent checks."""
    s = clean_transcript_for_command(text).lower().replace("&", " and ")
    s = s.replace("'", "")
    s = re.sub(r"[^\w\s]", " ", s, flags=re.UNICODE)
    s = s.replace("_", " ")
    return re.sub(r"\s+", " ", s).strip()


# ---------------------------------------------------------------------------
# LLM guard: only local code may confirm a PC action happened
# ---------------------------------------------------------------------------
UNHANDLED_ACTION_REPLY = "I can't do that yet, Ayush. That one's still out of my reach."
CONTROL_BLOCKED_REPLY = (
    "Easy there, Ayush. PC control is off right now, so my hands are tied. "
    "Say 'take control' if you want me in the driver's seat."
)

_ACTION_REQUEST_RE = re.compile(
    r"^(?:"
    r"(?:open|launch|start|run|close|quit|exit|kill|lock|shut\s*down|shutdown|"
    r"power\s+off|turn\s+off|reboot|restart|sleep|hibernate|delete|remove|"
    r"type|click|press|hit|tap)\b"
    r"|(?:volume|brightness|mute|unmute|power\s+saver|battery\s+saver)\b"
    r"|(?:set|increase|decrease|lower|raise|turn)\b.*"
    r"\b(?:volume|brightness|power\s+saver|battery\s+saver|mute)\b"
    r"|\w+\s+(?:kholo|khol|band\s+karo|chalu\s+karo)\b"
    r")",
    re.IGNORECASE,
)

_ACTION_CLAIM_RE = re.compile(
    r"\b(?:done|opened|opening|launched|launching|started|closed|locked|locking|"
    r"shut\s+down|shutdown|shutting\s+down|powered\s+off|powering\s+off|"
    r"turned\s+(?:it\s+|the\s+\w+\s+)?(?:off|on|up|down)|turning\s+(?:it\s+)?(?:off|on|up|down)|"
    r"muted|unmuted|muting|"
    r"increased|decreased|lowered|raised|adjusted|changed|enabled|activated|"
    r"switched|setting|is\s+(?:now\s+)?(?:open|closed|locked|muted|on|off))\b",
    re.IGNORECASE,
)

_CLAIM_NEGATION_RE = re.compile(
    r"\b(?:can't|cannot|can\s+not|couldn't|could\s+not|won't|will\s+not|"
    r"wouldn't|shouldn't|didn't|did\s+not|don't|do\s+not|haven't|have\s+not|"
    r"hasn't|not|unable|never|no\s+way|yet)\b",
    re.IGNORECASE,
)


def is_pc_action_request(text: str) -> bool:
    """True if the utterance looks like a PC-control command local code should handle."""
    flat = _flat(text)
    return bool(flat) and bool(_ACTION_REQUEST_RE.match(flat))


def reply_claims_action(reply: str) -> bool:
    """True if an LLM reply positively claims a PC action was done."""
    clauses = re.split(r"(?<=[.!?;])\s+|,\s*(?=(?:but|and|so|though|however)\b)", reply or "", flags=re.IGNORECASE)
    for clause in clauses:
        if not clause.strip():
            continue
        if _CLAIM_NEGATION_RE.search(clause):
            continue
        if _ACTION_CLAIM_RE.search(clause):
            return True
    return False


def guard_llm_action_reply(user_text: str, reply: str) -> str:
    """Block LLM success claims for PC commands that local code did not handle."""
    if not is_pc_action_request(user_text):
        return reply
    if not reply_claims_action(reply):
        return reply
    log.warning("Blocked LLM action claim for unhandled request %r: %r", user_text, reply)
    return UNHANDLED_ACTION_REPLY


def _extract_query(pattern: str, text: str) -> str | None:
    match = re.match(pattern, text, flags=re.IGNORECASE)
    if not match:
        return None
    query = match.group(1).strip().strip(" .,!?:;\"'")
    query = _TRAILING_FILLER_RE.sub("", query).strip().strip(" .,!?:;\"'")
    return query or None


# ---------------------------------------------------------------------------
# App definitions
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class AppSpec:
    key: str
    display_name: str
    aliases: tuple[str, ...]
    paths: tuple[str, ...] = ()
    shortcut_names: tuple[str, ...] = ()
    uri: str | None = None
    url: str | None = None
    process_patterns: tuple[str, ...] = ()
    safe_to_terminate: bool = True
    locate_godot: bool = False


COMMON_APPS: dict[str, AppSpec] = {
    "brave": AppSpec(
        key="brave",
        display_name="Brave",
        aliases=("brave", "brave browser", "brave web browser"),
        paths=(
            r"%PROGRAMFILES%\BraveSoftware\Brave-Browser\Application\brave.exe",
            r"%PROGRAMFILES(X86)%\BraveSoftware\Brave-Browser\Application\brave.exe",
            r"%LOCALAPPDATA%\BraveSoftware\Brave-Browser\Application\brave.exe",
        ),
        shortcut_names=("Brave Browser", "Brave"),
        url="https://search.brave.com",
        process_patterns=("brave.exe",),
    ),
    "godot": AppSpec(
        key="godot",
        display_name="Godot Engine",
        aliases=("godot", "godot engine", "godot game engine"),
        shortcut_names=("Godot Engine", "Godot"),
        process_patterns=("godot*.exe",),
        locate_godot=True,
    ),
    "vscode": AppSpec(
        key="vscode",
        display_name="Visual Studio Code",
        aliases=("vscode", "vs code", "visual studio code", "microsoft visual studio code", "code"),
        paths=(
            r"%LOCALAPPDATA%\Programs\Microsoft VS Code\Code.exe",
            r"%PROGRAMFILES%\Microsoft VS Code\Code.exe",
            r"%PROGRAMFILES(X86)%\Microsoft VS Code\Code.exe",
        ),
        shortcut_names=("Visual Studio Code",),
        process_patterns=("code.exe",),
    ),
    "steam": AppSpec(
        key="steam",
        display_name="Steam",
        aliases=("steam", "steam client"),
        paths=(
            r"%PROGRAMFILES(X86)%\Steam\steam.exe",
            r"%PROGRAMFILES%\Steam\steam.exe",
        ),
        shortcut_names=("Steam",),
        process_patterns=("steam.exe",),
    ),
    "spotify": AppSpec(
        key="spotify",
        display_name="Spotify",
        aliases=("spotify", "spotify music"),
        paths=(
            r"%APPDATA%\Spotify\Spotify.exe",
            r"%LOCALAPPDATA%\Microsoft\WindowsApps\Spotify.exe",
        ),
        shortcut_names=("Spotify",),
        url="https://open.spotify.com",
        process_patterns=("spotify.exe",),
    ),
    "youtube_music": AppSpec(
        key="youtube_music",
        display_name="YouTube Music",
        aliases=("youtube music", "yt music", "you tube music", "youtube music desktop"),
        shortcut_names=("YouTube Music", "YouTube Music Desktop App", "YT Music"),
        url="https://music.youtube.com",
        process_patterns=(),
    ),
    "file_explorer": AppSpec(
        key="file_explorer",
        display_name="File Explorer",
        aliases=("file explorer", "explorer", "files", "file manager", "my files", "this pc"),
        paths=(r"%WINDIR%\explorer.exe",),
        shortcut_names=("File Explorer",),
        process_patterns=("explorer.exe",),
        safe_to_terminate=False,
    ),
    "settings": AppSpec(
        key="settings",
        display_name="Settings",
        aliases=("settings", "windows settings", "system settings", "setting"),
        shortcut_names=("Settings",),
        uri="ms-settings:",
        process_patterns=("systemsettings.exe",),
    ),
    "notepad": AppSpec(
        key="notepad",
        display_name="Notepad",
        aliases=("notepad", "note pad", "text editor"),
        paths=(r"%WINDIR%\System32\notepad.exe", r"%WINDIR%\notepad.exe"),
        shortcut_names=("Notepad",),
        uri="notepad.exe",
        process_patterns=("notepad.exe",),
    ),
    "calculator": AppSpec(
        key="calculator",
        display_name="Calculator",
        aliases=("calculator", "calc", "windows calculator"),
        paths=("calc.exe",),
        shortcut_names=("Calculator",),
        uri="calculator:",
        process_patterns=("calculatorapp.exe", "calculator.exe", "calc.exe"),
    ),
}


_ENTRY_SOURCE_PRIORITY = {"start_apps": 4, "start_menu": 3, "taskbar": 3, "desktop": 2}
_VERSION_SUFFIX_RE = re.compile(r"(?:\s+v?\d+(?:\.\d+)+|\s+v\d+(?:\s+\d+)*|\s+\d+(?:\s+\d+)+)$")


def _base_app_name(normalized: str) -> str:
    """Strip trailing version numbers ('blender 5 3 1 0' -> 'blender', 'godot v4 7' -> 'godot')."""
    base = _VERSION_SUFFIX_RE.sub("", normalized).strip()
    return base or normalized


@dataclass(frozen=True)
class ShortcutEntry:
    display_name: str
    normalized: str
    compact: str
    path: Path | None = None
    source: str = "start_menu"
    app_id: str | None = None


def _query_start_apps(timeout: float = 15.0) -> list[tuple[str, str]]:
    """Return (Name, AppID) pairs from PowerShell Get-StartApps (Store/UWP + desktop)."""
    if os.name != "nt":
        return []
    script = (
        "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8; "
        "Get-StartApps | Select-Object Name,AppID | ConvertTo-Json -Compress"
    )
    try:
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception as exc:
        log.warning("Get-StartApps discovery failed: %s", exc)
        return []
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()[:200]
        log.warning("Get-StartApps discovery failed (exit %s): %s", proc.returncode, detail)
        return []
    raw = (proc.stdout or "").lstrip("\ufeff").strip()
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except Exception as exc:
        log.warning("Get-StartApps returned invalid JSON: %s", exc)
        return []
    if isinstance(data, dict):
        data = [data]
    if not isinstance(data, list):
        return []
    apps: list[tuple[str, str]] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        name = " ".join(str(item.get("Name") or "").split())
        app_id = str(item.get("AppID") or "").strip()
        if name and app_id:
            apps.append((name, app_id))
    return apps


class StartMenuIndex:
    """Merged index of installed apps from Get-StartApps and .lnk/.url shortcuts."""

    _BAD_WORDS = (
        "uninstall",
        "remove",
        "readme",
        "read me",
        "documentation",
        "manual",
        "help",
        "website",
        "release notes",
        "what's new",
        "whats new",
        "license",
        "repair",
        "troubleshoot",
        "safe mode",
        "updater",
        "update",
        "crash",
        "reporter",
        "on the web",
        "command line",
        "tutorial",
        "support",
        "reset settings",
        "reset preferences",
        "faqs",
        "frequently asked",
        "what is new",
        "additional tools",
        "unload kernel",
    )
    _BAD_DIRS = {"startup"}

    def __init__(
        self,
        roots: Sequence[Path] | None = None,
        *,
        start_apps_provider: Callable[[], Sequence[tuple[str, str]]] | None = None,
    ) -> None:
        self._custom_roots = roots is not None
        self._roots = tuple(roots) if roots is not None else tuple(p for p, _source in self._default_root_specs())
        self._start_apps_provider = start_apps_provider
        self._entries: dict[str, ShortcutEntry] = {}
        self._loaded_at = 0.0
        self.refresh()

    @staticmethod
    def _default_root_specs() -> list[tuple[Path, str]]:
        specs: list[tuple[Path, str]] = []
        seen: set[Path] = set()

        def add(path: Path, source: str) -> None:
            if path not in seen:
                seen.add(path)
                specs.append((path, source))

        appdata = os.environ.get("APPDATA")
        programdata = os.environ.get("PROGRAMDATA")
        if appdata:
            ad = Path(appdata)
            add(ad / "Microsoft" / "Windows" / "Start Menu" / "Programs", "start_menu")
            add(ad / "Microsoft" / "Internet Explorer" / "Quick Launch" / "User Pinned" / "StartMenu", "start_menu")
            add(ad / "Microsoft" / "Internet Explorer" / "Quick Launch" / "User Pinned" / "TaskBar", "taskbar")
        if programdata:
            pd = Path(programdata)
            add(pd / "Microsoft" / "Windows" / "Start Menu" / "Programs", "start_menu")
            add(pd / "Microsoft" / "Internet Explorer" / "Quick Launch" / "User Pinned" / "TaskBar", "taskbar")

        home = Path.home()
        for env_name in ("OneDrive", "OneDriveConsumer", "OneDriveCommercial"):
            value = os.environ.get(env_name)
            if value:
                add(Path(value) / "Desktop", "desktop")
        add(home / "Desktop", "desktop")
        add(home / "OneDrive" / "Desktop", "desktop")
        public = os.environ.get("PUBLIC")
        if public:
            add(Path(public) / "Desktop", "desktop")
        return specs

    @staticmethod
    def _default_roots() -> list[Path]:
        return [path for path, _source in StartMenuIndex._default_root_specs()]

    def _is_junk(self, name: str) -> bool:
        low = name.lower()
        return any(word in low for word in self._BAD_WORDS)

    @staticmethod
    def _priority(entry: ShortcutEntry) -> tuple[int, int]:
        suffix_rank = 1 if entry.path is not None and entry.path.suffix.lower() == ".lnk" else 0
        return (_ENTRY_SOURCE_PRIORITY.get(entry.source, 0), suffix_rank)

    def refresh(self) -> None:
        entries: dict[str, ShortcutEntry] = {}

        def add_entry(name: str, path: Path | None, source: str, app_id: str | None = None) -> None:
            name = " ".join(str(name or "").split())
            if not name or self._is_junk(name):
                return
            normalized = normalize_app_name(name)
            if not normalized:
                return
            entry = ShortcutEntry(name, normalized, _compact(normalized), path, source, app_id)
            dedupe_key = _base_app_name(normalized)
            existing = entries.get(dedupe_key)
            if existing is None or self._priority(entry) > self._priority(existing):
                entries[dedupe_key] = entry

        # 1) PowerShell Get-StartApps (covers Store/UWP apps like WhatsApp).
        provider = self._start_apps_provider
        if provider is None and not self._custom_roots:
            provider = _query_start_apps
        if provider is not None:
            try:
                start_apps = list(provider())
            except Exception as exc:
                log.warning("Get-StartApps provider failed: %s", exc)
                start_apps = []
            for name, app_id in start_apps:
                add_entry(name, None, "start_apps", app_id)

        # 2) Start Menu (user + common), Desktop, taskbar pinned shortcuts.
        source_by_root = {} if self._custom_roots else dict(self._default_root_specs())
        for root in self._roots:
            if not root.exists():
                continue
            source = "start_menu" if self._custom_roots else source_by_root.get(root, "start_menu")
            try:
                walker = os.walk(root)
                for dirpath, dirnames, filenames in walker:
                    dirnames[:] = [d for d in dirnames if d.lower() not in self._BAD_DIRS]
                    for filename in filenames:
                        if not filename.lower().endswith((".lnk", ".url")):
                            continue
                        name = Path(filename).stem.strip()
                        if not name or self._is_junk(name):
                            continue
                        add_entry(name, Path(dirpath) / filename, source)
            except OSError:
                continue
        self._entries = entries
        self._loaded_at = time.monotonic()
        counts: dict[str, int] = {}
        for entry in entries.values():
            counts[entry.source] = counts.get(entry.source, 0) + 1
        summary = ", ".join(f"{src}={count}" for src, count in sorted(counts.items()))
        log.info("App index: %d apps indexed (%s)", len(entries), summary or "none")

    def maybe_refresh(self, max_age_seconds: float = 300.0) -> None:
        if time.monotonic() - self._loaded_at > max_age_seconds:
            self.refresh()

    @property
    def entries(self) -> Iterable[ShortcutEntry]:
        return self._entries.values()

    def find_named(self, names: Sequence[str]) -> ShortcutEntry | None:
        wanted_norm = [normalize_app_name(n) for n in names]
        wanted_compact = [_compact(n) for n in names]
        # 1) exact full-name matches only (avoids launching a similar app)
        for entry in self._entries.values():
            if entry.normalized in wanted_norm or entry.compact in wanted_compact:
                return entry
        # 2) shortcuts that start with, or contain, one of the wanted names
        for name in sorted(wanted_norm, key=len, reverse=True):
            if len(name) < 4:
                continue
            matches = [e for e in self._entries.values() if name in e.normalized]
            if matches:
                matches.sort(key=lambda e: (len(e.normalized), e.display_name.lower()))
                return matches[0]
        return None


# ---------------------------------------------------------------------------
# Matching helpers
# ---------------------------------------------------------------------------
_GENERIC_VENDOR_WORDS = {"the", "microsoft", "google", "windows", "app", "application", "desktop"}


def _score_app(query_norm: str, candidate_norm: str) -> float:
    """Fuzzy score between normalized app names (0.0 - 1.0)."""
    if not query_norm or not candidate_norm:
        return 0.0
    if query_norm == candidate_norm:
        return 1.0

    q_compact = _compact(query_norm)
    c_compact = _compact(candidate_norm)
    if q_compact == c_compact:
        return 0.985

    q_tokens = [t for t in query_norm.split() if t]
    c_tokens = [t for t in candidate_norm.split() if t]
    q_set, c_set = set(q_tokens), set(c_tokens)
    q_chars = sum(len(t) for t in q_tokens)
    c_chars = sum(len(t) for t in c_tokens)
    best = 0.0

    # Every query word appears in the candidate ("brave" -> "brave browser").
    if q_set.issubset(c_set):
        coverage = q_chars / max(c_chars, 1)
        best = max(best, 0.84 + 0.13 * coverage)
    # Every candidate word appears in the query ("microsoft word" -> "word").
    if c_set and c_set.issubset(q_set):
        coverage = c_chars / max(q_chars, 1)
        best = max(best, 0.83 + 0.13 * coverage)

    # Typo tolerance: compare both spaced and compacted forms.
    ratio_spaced = difflib.SequenceMatcher(None, query_norm, candidate_norm).ratio()
    ratio_compact = difflib.SequenceMatcher(None, q_compact, c_compact).ratio()
    best = max(best, ratio_spaced, ratio_compact)

    # One is a prefix of the other ("chrome" vs "chromium" / version suffixes).
    if len(q_compact) >= 4 and (c_compact.startswith(q_compact) or q_compact.startswith(c_compact)):
        best = max(best, 0.86 + 0.08 * (min(len(q_compact), len(c_compact)) / max(len(q_compact), len(c_compact))))

    return min(best, 1.0)


# Known Whisper mishears / shorthand mapped to canonical COMMON_APPS keys.
# Keys are normalize_app_name() forms; values are testable without launching.
APP_MISHEAR_ALIASES: dict[str, str] = {
    "brief": "brave",
    "breathe": "brave",
    "breathing": "brave",
    "grave": "brave",
    "vs code": "vscode",
    "vs code editor": "vscode",
    "visual code": "vscode",
    "code": "vscode",
    "you tube music": "youtube_music",
    "yt music": "youtube_music",
    "explorer": "file_explorer",
    "file manager": "file_explorer",
}


@dataclass
class ResolvedApp:
    display_name: str
    common: AppSpec | None = None
    shortcut: ShortcutEntry | None = None
    score: float = 0.0
    source: str = ""


class LocalCommandHandler:
    def __init__(
        self,
        screenshot_dir: Path | None = None,
        start_menu: StartMenuIndex | None = None,
        on_timer_done: Callable[[], None] | None = None,
        on_vram_needed: Callable[[str], None] | None = None,
        on_vram_released: Callable[[str], None] | None = None,
    ) -> None:
        self.screenshot_dir = Path(screenshot_dir) if screenshot_dir else config.SCREENSHOT_DIR
        self.start_menu = start_menu or StartMenuIndex()
        self._on_vram_needed = on_vram_needed
        self._on_vram_released = on_vram_released
        self._muted = False
        self._pending_lock_confirm = False
        self._pending_shutdown_confirm = False
        self._pending_restart_confirm = False
        self._pending_close_confirm: str | None = None
        self._pending_delete_confirm: str | None = None
        self._godot_cache: Path | None = None
        self._godot_searched = False
        self._on_timer_done = on_timer_done
        self._timer_lock = threading.Lock()
        self._timer_deadline: float | None = None
        self._timer_cancel_event: threading.Event | None = None
        self._common_norms: dict[str, list[str]] = {
            key: list(dict.fromkeys(normalize_app_name(n) for n in (spec.display_name, *spec.aliases)))
            for key, spec in COMMON_APPS.items()
        }
        self._raw_transcript = ""

    # ------------------------------------------------------------------ entry
    def handle(self, transcript: str, *, source: str = "voice") -> CommandResult:
        raw = (transcript or "").strip()
        if not raw:
            return CommandResult(False)
        self._raw_transcript = raw
        raw = repair_local_command_transcript(raw)
        text = clean_transcript_for_command(raw)
        if not text:
            return CommandResult(False)

        flat = _flat(raw)

        # --- PC control switch (always allowed, even while gate is OFF) -----
        control_command = control_state.parse_control_command(raw)
        if control_command is not None:
            self._clear_pending_confirmations()
            origin = str(source or "voice")
            enabled = control_command == "enable"
            control_state.set_enabled(enabled, changed_by=origin)
            if enabled:
                log.info("CONTROL_ENABLED by=%s", origin)
                return CommandResult(
                    True,
                    "PC control is on. I'm in the driver's seat now, Ayush. Say it carefully.",
                    True,
                    "control_on",
                )
            log.info("CONTROL_DISABLED by=%s", origin)
            return CommandResult(
                True,
                "PC control is off. My hands are off the keyboard, Ayush.",
                True,
                "control_off",
            )

        yes_phrases = {
            "yes", "yeah", "yep", "sure", "confirm", "do it", "yes please", "ok", "okay",
        }
        no_phrases = {
            "no", "nope", "cancel", "stop", "dont", "do not", "never mind", "nevermind",
        }

        # --- pending lock PC confirmation -----------------------------------
        if self._pending_lock_confirm:
            self._pending_lock_confirm = False
            if flat in yes_phrases or flat in {"lock it", "yes lock"}:
                return self._run("lock_pc", self._lock_pc)
            if flat in no_phrases:
                return CommandResult(True, "Okay, lock cancelled.", True, "lock_pc_cancelled")
            # Any unrelated command clears the pending confirmation.

        # --- pending shutdown confirmation -----------------------------------
        if self._pending_shutdown_confirm:
            self._pending_shutdown_confirm = False
            if flat in yes_phrases or flat in {"shut it down", "yes shut down"}:
                return self._run("shutdown_pc", self._shutdown_pc)
            if flat in no_phrases:
                return CommandResult(True, "Okay, shutdown cancelled.", True, "shutdown_pc_cancelled")
            # Any unrelated command clears the pending confirmation.

        # --- pending restart confirmation ------------------------------------
        if self._pending_restart_confirm:
            self._pending_restart_confirm = False
            if flat in yes_phrases or flat in {"restart it", "reboot it", "yes restart"}:
                return self._run("restart_pc", self._restart_pc)
            if flat in no_phrases:
                return CommandResult(True, "Okay, restart cancelled.", True, "restart_pc_cancelled")

        # --- pending close app confirmation ----------------------------------
        if self._pending_close_confirm is not None:
            target = self._pending_close_confirm
            self._pending_close_confirm = None
            if flat in yes_phrases or flat in {"close it", "yes close", "close it now"}:
                return self._run("close_app", lambda: self._close_app(target))
            if flat in no_phrases:
                return CommandResult(True, "Okay, I'll leave it open.", True, "close_app_cancelled")

        # --- pending delete confirmation -------------------------------------
        if self._pending_delete_confirm is not None:
            target = self._pending_delete_confirm
            self._pending_delete_confirm = None
            if flat in yes_phrases or flat in {"delete it", "yes delete", "remove it"}:
                return self._run("delete", lambda: self._delete_target(target))
            if flat in no_phrases:
                return CommandResult(True, "Okay, nothing deleted.", True, "delete_cancelled")

        # --- battery percentage (local, no Gemini) --------------------------
        if re.fullmatch(
            r"(?:what(?:s| is)?(?: my| the)? battery(?: percentage| level| percent| status)?|"
            r"battery(?: percentage| level| percent| status| check)?|"
            r"how much battery(?: is left| left)?|"
            r"check battery)",
            flat,
        ):
            return self._run("battery", self._battery_status)

        # --- lock PC (asks for confirmation first) --------------------------
        if re.fullmatch(
            r"(?:lock(?: my| the)? (?:pc|computer|screen|laptop|windows)|lock pc|lock screen)",
            flat,
        ):
            blocked = self._blocked_if_off("lock_pc")
            if blocked is not None:
                return blocked
            self._pending_lock_confirm = True
            return CommandResult(
                True,
                "Lock the PC now? Say yes to confirm or no to cancel.",
                True,
                "lock_pc_confirm",
            )

        # --- shutdown PC (asks for confirmation first) ------------------------
        if re.fullmatch(
            r"(?:shut\s*down(?:\s+(?:(?:the|my|this)\s+)?(?:pc|computer|laptop|system|windows))?|"
            r"(?:power\s+off|turn\s+off)\s+(?:(?:the|my|this)\s+)?(?:pc|computer|laptop|system|windows))",
            flat,
        ):
            blocked = self._blocked_if_off("shutdown_pc")
            if blocked is not None:
                return blocked
            self._pending_shutdown_confirm = True
            return CommandResult(
                True,
                "Shut down the PC now? Say yes to confirm or no to cancel.",
                True,
                "shutdown_pc_confirm",
            )

        # --- restart PC (dangerous, asks for confirmation first) --------------
        if re.fullmatch(
            r"(?:(?:restart|reboot)(?:\s+(?:(?:the|my|this)\s+)?(?:pc|computer|laptop|system|windows))?)",
            flat,
        ):
            blocked = self._blocked_if_off("restart_pc")
            if blocked is not None:
                return blocked
            self._pending_restart_confirm = True
            return CommandResult(
                True,
                "Restart the PC now? Say yes to confirm or no to cancel.",
                True,
                "restart_pc_confirm",
            )

        # --- power saver / battery saver mode --------------------------------
        if re.fullmatch(
            r"(?:(?:turn\s+on|enable|activate|switch\s+to|start)\s+(?:the\s+)?)?"
            r"(?:power|battery)\s+saver(?:\s+mode)?(?:\s+on)?",
            flat,
        ):
            return self._run("power_saver", self._power_saver)

        # --- time / date / day (fast-path local tools, no Gemini call) -------
        if self._is_time_question(flat):
            return self._time_result()
        if self._is_day_question(flat):
            return self._day_result()
        if self._is_date_question(flat):
            return self._date_result()

        brightness_intent = self._brightness_intent(flat)
        if brightness_intent is not None:
            action, value = brightness_intent
            return self._run("brightness", lambda: self._brightness(action, value))

        # --- volume ----------------------------------------------------------
        volume_action = self._volume_intent(flat)
        if volume_action:
            if volume_action.startswith("set:"):
                try:
                    volume_value = int(volume_action.split(":", 1)[1])
                except ValueError:
                    volume_value = None
                return self._run("volume", lambda: self._volume("set", volume_value))
            return self._run("volume", lambda: self._volume(volume_action))

        # --- media keys ------------------------------------------------------
        media_action = self._media_intent(flat)
        if media_action is not None:
            return self._run("media", lambda: self._media(media_action))

        # --- type / click / keys (all PC actions behind the gate) ------------
        type_payload = self._type_intent(text)
        if type_payload is not None:
            return self._run("type", lambda: self._type_text(type_payload))

        click_action = self._click_intent(flat)
        if click_action is not None:
            return self._run("click", lambda: self._click(click_action))

        key_tokens = self._keys_intent(flat)
        if key_tokens is not None:
            return self._run("keys", lambda: self._press_keys(key_tokens))

        # --- timer -----------------------------------------------------------
        timer_intent = self._timer_intent(flat)
        if timer_intent is not None:
            action, duration_seconds, duration_label = timer_intent
            if action == "set":
                return self._run(
                    "timer",
                    lambda: self._set_timer(duration_seconds or 0, duration_label or ""),
                )
            if action == "cancel":
                return self._cancel_timer()
            return self._timer_time_left()

        # --- screenshot ------------------------------------------------------
        if flat in {
            "screenshot",
            "screen shot",
            "take screenshot",
            "take a screenshot",
            "click screenshot",
            "click a screenshot",
            "take screenshot of screen",
            "take a screenshot of the screen",
            "capture screen",
            "capture the screen",
            "capture screenshot",
            "capture a screenshot",
            "grab screenshot",
        }:
            return self._run("screenshot", self._screenshot)

        # --- search YouTube / Google ----------------------------------------
        yt_query = self._youtube_query(text)
        if yt_query is not None:
            return self._run("search_youtube", lambda: self._search("youtube", yt_query))
        google_query = self._google_query(text)
        if google_query is not None:
            return self._run("search_google", lambda: self._search("google", google_query))

        # --- close app (dangerous, always asks confirmation when ON) ---------
        close_target = self._match_target(text, close=True)
        if close_target is not None:
            blocked = self._blocked_if_off("close_app")
            if blocked is not None:
                return blocked
            self._pending_close_confirm = close_target
            return CommandResult(
                True,
                f"Close {close_target} now? Say yes to confirm or no to cancel.",
                True,
                "close_app_confirm",
            )

        # --- delete (dangerous, always asks confirmation when ON) ------------
        delete_target = self._match_delete_target(text)
        if delete_target is not None:
            blocked = self._blocked_if_off("delete")
            if blocked is not None:
                return blocked
            self._pending_delete_confirm = delete_target
            return CommandResult(
                True,
                f"Delete {delete_target}? Say yes to confirm or no to cancel.",
                True,
                "delete_confirm",
            )

        # --- open app --------------------------------------------------------
        open_target = self._match_target(text, close=False)
        if open_target is not None:
            return self._run("open_app", lambda: self._open_app(open_target))

        return CommandResult(False)

    def _clear_pending_confirmations(self) -> None:
        self._pending_lock_confirm = False
        self._pending_shutdown_confirm = False
        self._pending_restart_confirm = False
        self._pending_close_confirm = None
        self._pending_delete_confirm = None

    @staticmethod
    def _blocked(action: str) -> CommandResult:
        log.warning("CONTROL_BLOCKED action=%s", action)
        return CommandResult(True, CONTROL_BLOCKED_REPLY, False, action)

    @classmethod
    def _blocked_if_off(cls, action: str) -> CommandResult | None:
        if control_state.is_enabled():
            return None
        return cls._blocked(action)

    def _run(self, action: str, func) -> CommandResult:
        if not control_state.is_enabled():
            return self._blocked(action)
        try:
            message, success = func()
            return CommandResult(True, message, success, action)
        except Exception as exc:  # local commands must never crash Ellie
            return CommandResult(True, f"{action.replace('_', ' ')} failed: {self._short_error(exc)}", False, action)

    @staticmethod
    def _battery_status() -> tuple[str, bool]:
        if psutil is None:
            return "Battery status is unavailable (psutil not installed).", False
        batt = psutil.sensors_battery()
        if batt is None:
            return "No battery detected — looks like you're on desktop power.", True
        pct = int(round(batt.percent))
        charging = " and charging" if batt.power_plugged else ""
        return f"Battery is at {pct}%{charging}.", True

    @staticmethod
    def _lock_pc() -> tuple[str, bool]:
        if os.name != "nt":
            return "Lock PC is only supported on Windows.", False
        ok = bool(ctypes.windll.user32.LockWorkStation())
        return ("Locking your PC.", True) if ok else ("Could not lock the PC.", False)

    @staticmethod
    def _shutdown_pc() -> tuple[str, bool]:
        if os.name != "nt":
            return "Shutting down is only supported on Windows.", False
        try:
            subprocess.Popen(["shutdown", "/s", "/t", "0"], close_fds=True)
        except OSError as exc:
            return f"Could not shut down the PC: {LocalCommandHandler._short_error(exc)}", False
        return "Shutting down the PC.", True

    @staticmethod
    def _restart_pc() -> tuple[str, bool]:
        if os.name != "nt":
            return "Restarting is only supported on Windows.", False
        try:
            subprocess.Popen(["shutdown", "/r", "/t", "0"], close_fds=True)
        except OSError as exc:
            return f"Could not restart the PC: {LocalCommandHandler._short_error(exc)}", False
        return "Restarting the PC.", True

    @staticmethod
    def _delete_target(target: str) -> tuple[str, bool]:
        return f"I'm not deleting {target} yet, Ayush. I won't touch it.", False

    @staticmethod
    def _power_saver() -> tuple[str, bool]:
        if os.name != "nt":
            return "Power saver is only supported on Windows.", False
        try:
            proc = subprocess.run(
                ["powercfg", "/setactive", "SCHEME_MIN"],
                capture_output=True,
                text=True,
                timeout=10,
            )
        except Exception as exc:
            return f"Could not turn on power saver: {LocalCommandHandler._short_error(exc)}", False
        if proc.returncode == 0:
            return "Power saver mode is on.", True
        detail = (proc.stderr or proc.stdout or "").strip()
        return (f"Could not turn on power saver: {detail}" if detail else "Could not turn on power saver.", False)

    @staticmethod
    def _short_error(exc: Exception) -> str:
        text = str(exc).strip().replace("\n", " ")
        if not text:
            text = exc.__class__.__name__
        return text[:140]

    # ------------------------------------------------------- time / date / day
    @staticmethod
    def _is_time_question(flat: str) -> bool:
        patterns = (
            r"^(?:what(?:s| is)?(?: the)? time(?: is it| it is| is it now| it is now| right now| now)?)$",
            r"^(?:tell me(?: the)? time(?: right now| now)?|current time|time now|time please|time check|the time)$",
            r"^(?:do you (?:know|have) the time|got the time|can you tell me the time)$",
            r"^(?:samay kya h(?:ai|ua)|kitne baje h(?:ain|ai)|kya time h(?:ai|ua)|time kya h(?:ai|ua)|abhi kya time h(?:ai|ua))$",
        )
        return any(re.fullmatch(p, flat) for p in patterns)

    @staticmethod
    def _is_day_question(flat: str) -> bool:
        patterns = (
            r"^(?:what(?:s| is)?(?: the)? day(?: is it| it is| is today| today is| today| now)?)$",
            r"^(?:which day(?: is it| it is| is today| today is| today)?)$",
            r"^(?:what day of the week(?: is it| it is| is today)?)$",
            r"^(?:tell me(?: the| todays)? day|today(?:s)? day|day today)$",
            r"^(?:aaj ka din(?: kya h(?:ai|ua))?|aaj kya din h(?:ai|ua)|aaj kaun sa din h(?:ai|ua))$",
        )
        return any(re.fullmatch(p, flat) for p in patterns)

    @staticmethod
    def _is_date_question(flat: str) -> bool:
        patterns = (
            r"^(?:what(?:s| is)?(?: the| todays| today s)? date(?: today| is it| it is| now)?)$",
            r"^(?:what(?:s| is)?(?: the)? date today|what(?:s| is)? today(?:s)? date|todays date|date today|current date)$",
            r"^(?:tell me(?: the| todays)? date|what(?:s| is) today|today(?:s)? date please)$",
            r"^(?:aaj (?:ki )?tarikh(?: kya h(?:ai|ua))?|date kya h(?:ai|ua))$",
        )
        return any(re.fullmatch(p, flat) for p in patterns)

    def _time_result(self) -> CommandResult:
        now = dt.datetime.now().astimezone()
        hour = now.strftime("%I").lstrip("0") or "12"
        message = f"It's {hour}:{now.strftime('%M %p')}."
        return CommandResult(True, message, True, "time")

    def _day_result(self) -> CommandResult:
        today = dt.datetime.now().astimezone()
        message = f"Today is {today.strftime('%A')}."
        return CommandResult(True, message, True, "day")

    def _date_result(self) -> CommandResult:
        today = dt.datetime.now().astimezone()
        message = f"Today is {today.strftime('%A')}, {today.strftime('%B')} {today.day}, {today.year}."
        return CommandResult(True, message, True, "date")

    # ------------------------------------------------------------ brightness
    @staticmethod
    def _brightness_intent(flat: str) -> tuple[str, int | None] | None:
        if "brightness" not in flat:
            return None

        for match in re.finditer(r"(?<![\d.-])(\d{1,3})(?![\d.-])", flat):
            try:
                value = int(match.group(1))
            except ValueError:
                continue
            if 0 <= value <= 100:
                return "set", value

        words = set(flat.split())
        if flat in {
            "brightness up",
            "increase brightness",
            "increase the brightness",
            "turn brightness up",
            "turn up the brightness",
            "brightness badhao",
            "roshni badhao",
        } or words & {"increase", "up", "raise", "badhao"}:
            return "up", None
        if flat in {
            "brightness down",
            "decrease brightness",
            "decrease the brightness",
            "turn brightness down",
            "turn down the brightness",
            "brightness kam karo",
            "brightness ghatao",
            "roshni kam karo",
        } or words & {"decrease", "down", "lower", "kam", "ghatao"}:
            return "down", None

        return None

    def _brightness(self, action: str, value: int | None) -> tuple[str, bool]:
        if action == "set" and (value is None or not 0 <= value <= 100):
            return "Brightness must be between 0 and 100 percent.", False

        script = _INTERNAL_BRIGHTNESS_SCRIPT.replace("__ACTION__", action).replace(
            "__VALUE__", str(value if value is not None else 0)
        )
        try:
            result = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            log.warning("Could not access internal display brightness controls: %s", exc)
            return "I couldn't access the internal display brightness controls.", False

        if result.returncode != 0:
            detail = (result.stderr or result.stdout).strip()[:300]
            log.warning("Internal display brightness command failed: %s", detail or result.returncode)
            return "I couldn't change the internal display brightness.", False
        try:
            response = json.loads(result.stdout.strip())
        except (json.JSONDecodeError, TypeError) as exc:
            log.warning("Invalid response from internal brightness control: %s", exc)
            return "I couldn't read the internal display brightness level.", False
        if not isinstance(response, dict):
            log.warning("Internal brightness control returned an unexpected response: %r", response)
            return "I couldn't read the internal display brightness level.", False
        if not response.get("supported"):
            log.info("Internal display brightness control is unsupported: %s", response.get("error", "no compatible display"))
            return "Brightness control isn't supported for the internal display on this device.", False
        if response.get("error"):
            error = str(response["error"])[:160]
            log.warning("Internal brightness adjustment failed: %s", error)
            return f"I couldn't change the internal display brightness: {error}", False

        new_level = response.get("brightness")
        if not isinstance(new_level, int) or not 0 <= new_level <= 100:
            log.warning("Internal brightness control returned an invalid level: %r", new_level)
            return "I couldn't confirm the internal display brightness level.", False
        return f"Brightness is now {new_level}%.", True

    # --------------------------------------------------------------- volume
    @staticmethod
    def _volume_intent(flat: str) -> str | None:
        if "volume" not in flat:
            return None

        for match in re.finditer(r"(?<![\d.-])(\d{1,3})(?![\d.-])", flat):
            try:
                value = int(match.group(1))
            except ValueError:
                continue
            if 0 <= value <= 100:
                return f"set:{value}"

        words = set(flat.split())
        if words & {"increase", "up", "raise", "louder", "badhao"}:
            return "up"
        if words & {"decrease", "down", "lower", "quieter", "kam", "ghatao"}:
            return "down"

        if flat in {
            "volume up", "turn volume up", "turn up the volume", "turn the volume up",
            "increase volume", "increase the volume", "raise volume", "raise the volume",
            "louder", "volume high", "volume badhao", "awaz badhao", "volume up karo",
        }:
            return "up"
        if flat in {
            "volume down", "turn volume down", "turn down the volume", "turn the volume down",
            "decrease volume", "decrease the volume", "lower volume", "lower the volume",
            "reduce volume", "reduce the volume", "quieter", "volume low", "volume kam karo",
            "awaz kam karo", "volume down karo",
        }:
            return "down"
        if flat in {"mute", "mute volume", "mute audio", "mute the volume", "mute sound", "mute the sound"}:
            return "mute"
        if flat in {"unmute", "unmute audio", "unmute the volume", "unmute sound", "unmute the sound"}:
            return "unmute"
        return None

    # --------------------------------------------------------------- media
    @staticmethod
    def _media_intent(flat: str) -> str | None:
        commands = {
            "play": {"play", "play music", "gaana chalao", "gana chalao", "music chalao"},
            "pause": {"pause", "pause music", "pause the music", "gaana pause karo", "music pause karo"},
            "play_pause": {"play pause", "toggle play pause", "chalao roko"},
            "next": {"next song", "next track", "agla gaana", "agla gana", "agle gaane", "agla track"},
            "previous": {
                "previous song",
                "previous track",
                "pichla gaana",
                "pichla gana",
                "pichhla gaana",
                "pichhla gana",
                "pichla track",
                "pichhla track",
            },
            "stop": {"stop music", "stop the music", "music stop", "music band karo", "gaana band karo"},
        }
        return next((action for action, phrases in commands.items() if flat in phrases), None)

    def _media(self, action: str) -> tuple[str, bool]:
        virtual_keys = {
            "play": 0xB3,
            "pause": 0xB3,
            "play_pause": 0xB3,
            "next": 0xB0,
            "previous": 0xB1,
            "stop": 0xB2,
        }
        virtual_key = virtual_keys.get(action)
        if virtual_key is None:
            return "I didn't understand that media command.", False
        try:
            self._press_media_key(virtual_key)
        except (AttributeError, OSError) as exc:
            log.warning("Could not send Windows media key %s: %s", action, exc)
            return "Windows media controls are unavailable.", False
        labels = {
            "play": "Play",
            "pause": "Pause",
            "play_pause": "Play or pause",
            "next": "Next track",
            "previous": "Previous track",
            "stop": "Stop music",
        }
        return f"{labels[action]}.", True

    # --------------------------------------------------------- type / click / keys
    @staticmethod
    def _type_intent(text: str) -> str | None:
        match = re.match(r"^(?:type|type\s+out|type\s+text)\s+(.+)$", text, flags=re.IGNORECASE)
        if not match:
            return None
        payload = match.group(1).strip()
        if not payload or payload.lower().startswith(("of ", "in ")):
            return None
        return payload

    @staticmethod
    def _click_intent(flat: str) -> str | None:
        mapping = {
            "click": "left",
            "left click": "left",
            "single click": "left",
            "click here": "left",
            "click mouse": "left",
            "right click": "right",
            "double click": "double",
        }
        return mapping.get(flat)

    @staticmethod
    def _keys_intent(flat: str) -> list[str] | None:
        match = re.fullmatch(r"(?:press|hit|tap)(?:\s+key)?\s+(.+)", flat)
        if not match:
            return None
        tokens = match.group(1).split()
        if not tokens:
            return None
        if all(LocalCommandHandler._key_vk(tok) is not None for tok in tokens):
            return tokens
        return None

    @staticmethod
    def _key_vk(token: str) -> int | None:
        token = token.lower()
        special = {
            "ctrl": 0x11, "control": 0x11, "alt": 0x12, "shift": 0x10,
            "win": 0x5B, "windows": 0x5B, "enter": 0x0D, "return": 0x0D,
            "space": 0x20, "tab": 0x09, "esc": 0x1B, "escape": 0x1B,
            "backspace": 0x08, "delete": 0x2E, "del": 0x2E,
            "up": 0x26, "down": 0x28, "left": 0x25, "right": 0x27,
            "home": 0x24, "end": 0x23, "pageup": 0x21, "pagedown": 0x22,
        }
        if token in special:
            return special[token]
        if len(token) == 1 and ("a" <= token <= "z" or "0" <= token <= "9"):
            return ord(token.upper())
        if re.fullmatch(r"f(?:[1-9]|1[0-2])", token):
            return 0x70 + int(token[1:]) - 1
        return None

    @staticmethod
    def _type_text(text: str) -> tuple[str, bool]:
        if os.name != "nt":
            return "Typing is only supported on Windows.", False
        try:
            user32 = ctypes.windll.user32
            typed = 0
            for ch in text:
                if ch == "\n":
                    vk, shift = 0x0D, False
                else:
                    scan = user32.VkKeyScanW(ord(ch))
                    if scan == -1:
                        continue
                    vk = scan & 0xFF
                    shift = bool((scan >> 8) & 1)
                if shift:
                    user32.keybd_event(0x10, 0, 0, 0)
                user32.keybd_event(vk, 0, 0, 0)
                user32.keybd_event(vk, 0, 0x0002, 0)
                if shift:
                    user32.keybd_event(0x10, 0, 0x0002, 0)
                typed += 1
        except Exception as exc:  # noqa: BLE001
            return f"I couldn't type that: {LocalCommandHandler._short_error(exc)}", False
        return f"Typed {typed} characters.", True

    @staticmethod
    def _click(kind: str) -> tuple[str, bool]:
        if os.name != "nt":
            return "Clicking is only supported on Windows.", False
        try:
            user32 = ctypes.windll.user32
            flags = {
                "left": (0x0002, 0x0004),
                "right": (0x0008, 0x0010),
                "double": (0x0002, 0x0004),
            }.get(kind)
            if flags is None:
                return "I didn't understand that click command.", False
            repeats = 2 if kind == "double" else 1
            for _ in range(repeats):
                user32.mouse_event(flags[0], 0, 0, 0, 0)
                user32.mouse_event(flags[1], 0, 0, 0, 0)
        except Exception as exc:  # noqa: BLE001
            return f"I couldn't click: {LocalCommandHandler._short_error(exc)}", False
        return ("Double clicked." if kind == "double" else f"{kind.capitalize()} clicked."), True

    @classmethod
    def _press_keys(cls, tokens: Sequence[str]) -> tuple[str, bool]:
        if os.name != "nt":
            return "Key presses are only supported on Windows.", False
        vks = [cls._key_vk(tok) for tok in tokens]
        if not vks or any(vk is None for vk in vks):
            return "I didn't understand those keys.", False
        try:
            user32 = ctypes.windll.user32
            for vk in vks:
                user32.keybd_event(vk, 0, 0, 0)
            for vk in reversed(vks):
                user32.keybd_event(vk, 0, 0x0002, 0)
        except Exception as exc:  # noqa: BLE001
            return f"I couldn't press those keys: {LocalCommandHandler._short_error(exc)}", False
        return f"Pressed {' '.join(tokens)}.", True

    # --------------------------------------------------------------- timer
    @staticmethod
    def _timer_intent(flat: str) -> tuple[str, int | None, str | None] | None:
        if flat in {
            "cancel timer",
            "cancel the timer",
            "stop timer",
            "stop the timer",
            "timer cancel",
            "timer cancel karo",
            "timer ko cancel karo",
            "timer band karo",
            "timer rok do",
            "timer hatao",
        }:
            return "cancel", None, None
        if flat in {
            "how much time left",
            "how much time is left",
            "how much time remains",
            "how much time is left on the timer",
            "how much time left on timer",
            "time left on timer",
            "time remaining",
            "timer me kitna time bacha hai",
            "timer mein kitna time bacha hai",
            "timer me kitna time baaki hai",
            "timer mein kitna time baaki hai",
            "kitna time bacha hai",
            "kitna waqt baaki hai",
        }:
            return "remaining", None, None

        unit = r"(seconds?|secs?|sec|minutes?|mins?|min|hours?|hrs?|hr|ghanta|ghante|ghanto)"
        patterns = (
            rf"^set(?: a)? timer for (\d+)\s+{unit}$",
            rf"^timer for (\d+)\s+{unit}$",
            rf"^(\d+)\s+{unit} ka timer(?: (?:lagao|laga do|set karo))?$",
            rf"^timer (\d+)\s+{unit}(?: ke liye)? (?:lagao|laga do|set karo)$",
            rf"^(\d+)\s+{unit} ke liye timer (?:lagao|laga do|set karo)$",
        )
        for pattern in patterns:
            match = re.fullmatch(pattern, flat)
            if not match:
                continue
            try:
                amount = int(match.group(1))
            except ValueError:
                amount = 0
            raw_unit = match.group(2)
            if raw_unit in {"second", "seconds", "sec", "secs"}:
                multiplier, unit_name = 1, "second"
            elif raw_unit in {"minute", "minutes", "min", "mins"}:
                multiplier, unit_name = 60, "minute"
            else:
                multiplier, unit_name = 3600, "hour"
            label = f"{amount} {unit_name}{'' if amount == 1 else 's'}"
            return "set", amount * multiplier, label
        return None

    def _set_timer(self, duration_seconds: int, duration_label: str) -> tuple[str, bool]:
        if duration_seconds <= 0:
            return "Timer duration must be greater than zero.", False

        cancel_event = threading.Event()
        deadline = time.monotonic() + duration_seconds
        with self._timer_lock:
            replaced = self._timer_cancel_event is not None
            if self._timer_cancel_event is not None:
                self._timer_cancel_event.set()
            self._timer_cancel_event = cancel_event
            self._timer_deadline = deadline
            worker = threading.Thread(
                target=self._wait_for_timer,
                args=(deadline, cancel_event),
                name="ellie-timer",
                daemon=True,
            )
            try:
                worker.start()
            except Exception:
                self._timer_cancel_event = None
                self._timer_deadline = None
                cancel_event.set()
                raise

        if replaced:
            return f"Replaced the previous timer. New timer set for {duration_label}.", True
        return f"Timer set for {duration_label}.", True

    def _wait_for_timer(self, deadline: float, cancel_event: threading.Event) -> None:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            if cancel_event.wait(min(remaining, 60.0)):
                return

        with self._timer_lock:
            if self._timer_cancel_event is not cancel_event:
                return
            self._timer_cancel_event = None
            self._timer_deadline = None

        if self._on_timer_done is None:
            log.warning("Timer completed without an assistant notification callback.")
            return
        try:
            self._on_timer_done()
        except Exception:
            log.exception("Could not queue the timer completion announcement.")

    def _cancel_timer(self) -> CommandResult:
        with self._timer_lock:
            cancel_event = self._timer_cancel_event
            self._timer_cancel_event = None
            self._timer_deadline = None
        if cancel_event is None:
            return CommandResult(True, "There is no active timer.", True, "timer_cancel")
        cancel_event.set()
        return CommandResult(True, "Timer cancelled.", True, "timer_cancel")

    def _timer_time_left(self) -> CommandResult:
        with self._timer_lock:
            deadline = self._timer_deadline
        if deadline is None:
            return CommandResult(True, "There is no active timer.", True, "timer_remaining")

        remaining = max(0, math.ceil(deadline - time.monotonic()))
        if remaining == 0:
            return CommandResult(True, "The timer has finished.", True, "timer_remaining")
        hours, remainder = divmod(remaining, 3600)
        minutes, seconds = divmod(remainder, 60)
        parts = []
        if hours:
            parts.append(f"{hours} hour{'s' if hours != 1 else ''}")
        if minutes:
            parts.append(f"{minutes} minute{'s' if minutes != 1 else ''}")
        if seconds:
            parts.append(f"{seconds} second{'s' if seconds != 1 else ''}")
        return CommandResult(True, f"About {' and '.join(parts)} left.", True, "timer_remaining")

    @staticmethod
    def _press_media_key(vk: int, presses: int = 1) -> None:
        user32 = ctypes.windll.user32
        KEYEVENTF_EXTENDEDKEY = 0x0001
        KEYEVENTF_KEYUP = 0x0002
        for _ in range(max(1, presses)):
            user32.keybd_event(vk, 0, KEYEVENTF_EXTENDEDKEY, 0)
            user32.keybd_event(vk, 0, KEYEVENTF_EXTENDEDKEY | KEYEVENTF_KEYUP, 0)

    def _volume(self, action: str, value: int | None = None) -> tuple[str, bool]:
        VK_VOLUME_MUTE = 0xAD
        VK_VOLUME_DOWN = 0xAE
        VK_VOLUME_UP = 0xAF
        if action == "up":
            self._press_media_key(VK_VOLUME_UP, 5)
            return "Volume up.", True
        if action == "down":
            self._press_media_key(VK_VOLUME_DOWN, 5)
            return "Volume down.", True
        if action == "set":
            if value is None or not 0 <= value <= 100:
                return "Volume must be between 0 and 100 percent.", False
            self._press_media_key(VK_VOLUME_DOWN, 50)
            if value > 0:
                presses = max(1, round(value / 2))
                self._press_media_key(VK_VOLUME_UP, presses)
            return f"Volume set to about {value}%.", True
        if action == "mute":
            if self._muted:
                return "Already muted.", True
            self._press_media_key(VK_VOLUME_MUTE)
            self._muted = True
            return "Muted.", True
        if action == "unmute":
            if not self._muted:
                return "Sound is already on.", True
            self._press_media_key(VK_VOLUME_MUTE)
            self._muted = False
            return "Unmuted.", True
        return "I didn't understand that volume command.", False

    # --------------------------------------------------------------- screenshot
    def _screenshot(self) -> tuple[str, bool]:
        from PIL import ImageGrab  # lazy import keeps startup fast

        self.screenshot_dir.mkdir(parents=True, exist_ok=True)
        path = self.screenshot_dir / f"screenshot_{dt.datetime.now():%Y%m%d_%H%M%S}.png"
        try:
            image = ImageGrab.grab(all_screens=True)
        except Exception:
            image = ImageGrab.grab()
        image.save(path, "PNG")
        print(f"[Ellie] Screenshot saved to {path}")
        return "Screenshot saved.", True

    # --------------------------------------------------------------- search
    @staticmethod
    def _youtube_query(text: str) -> str | None:
        patterns = (
            r"^(?:search|find|look\s+up|browse)\s+(?:on\s+)?youtube\s+(?:for\s+)?(.+)$",
            r"^youtube\s+(?:search\s+)?(?:for\s+)?(.+)$",
            r"^(?:search|find|look\s+up)\s+(?:for\s+)?(.+?)\s+on\s+youtube$",
            r"^play\s+(.+?)\s+on\s+youtube$",
        )
        for pattern in patterns:
            query = _extract_query(pattern, text)
            if query:
                return query
        return None

    @staticmethod
    def _google_query(text: str) -> str | None:
        patterns = (
            r"^(?:search|find|look\s+up)\s+(?:on\s+)?google\s+(?:for\s+)?(.+)$",
            r"^google\s+(?:search\s+)?(?:for\s+)?(.+)$",
            r"^search\s+(?:for\s+)?(.+?)\s+on\s+google$",
            r"^search\s+(?:for\s+)?(.+)$",
            r"^look\s+up\s+(.+)$",
        )
        for pattern in patterns:
            query = _extract_query(pattern, text)
            if query:
                return query
        return None

    def _search(self, engine: str, query: str) -> tuple[str, bool]:
        from urllib.parse import quote_plus

        if engine == "youtube":
            url = "https://www.youtube.com/results?search_query=" + quote_plus(query)
            label = "YouTube"
        else:
            url = "https://www.google.com/search?q=" + quote_plus(query)
            label = "Google"
        opened = webbrowser.open(url, new=2)
        if not opened:
            return f"I couldn't open a browser to search {label}.", False
        return f"Searching {label} for {query}.", True

    # ------------------------------------------------------- open / close parse
    @staticmethod
    def _match_target(text: str, *, close: bool) -> str | None:
        if close:
            patterns = (
                r"^(?:close|quit|exit|kill)\s+(?:the\s+)?(.+)$",
                r"^shut\s+down\s+(?:the\s+)?(.+)$",
                r"^shut\s+(?:the\s+)?(.+?)\s+down$",
            )
        else:
            patterns = (r"^(?:open|launch|start|run)\s+(?:the\s+)?(.+)$",)
        for pattern in patterns:
            match = re.match(pattern, text, flags=re.IGNORECASE)
            if not match:
                continue
            target = match.group(1)
            target = target.strip().strip(" .,!?:;\"'")
            # Drop a trailing "app / application / program / window".
            target = re.sub(r"\s+(?:app|application|program|window)$", "", target, flags=re.IGNORECASE)
            target = target.strip().strip(" .,!?:;\"'")
            if target:
                return target
        return None

    @staticmethod
    def _match_delete_target(text: str) -> str | None:
        match = re.match(r"^(?:delete|remove)\s+(?:the\s+)?(.+)$", text, flags=re.IGNORECASE)
        if not match:
            return None
        target = match.group(1).strip().strip(" .,!?:;\"'")
        return target or None

    # -------------------------------------------------------------- resolution
    def resolve_app(self, query: str) -> ResolvedApp | None:
        q_norm = normalize_app_name(query)
        if not q_norm:
            return None
        alias_key = APP_MISHEAR_ALIASES.get(q_norm)
        if alias_key in COMMON_APPS:
            spec = COMMON_APPS[alias_key]
            resolved = ResolvedApp(spec.display_name, common=spec, score=1.0, source="alias")
            self._log_app_match(query, resolved, 1.0)
            return resolved

        self.start_menu.maybe_refresh()
        discovered = list(self.start_menu.entries)

        # Exact name match always wins at score 1.0, before any fuzzy scoring.
        for key, norms in self._common_norms.items():
            if q_norm in norms:
                spec = COMMON_APPS[key]
                resolved = ResolvedApp(spec.display_name, common=spec, score=1.0, source="common")
                self._log_app_match(query, resolved, 1.0)
                return resolved
        for entry in discovered:
            if entry.normalized == q_norm or _base_app_name(entry.normalized) == q_norm:
                resolved = ResolvedApp(entry.display_name, shortcut=entry, score=1.0, source=entry.source)
                self._log_app_match(query, resolved, 1.0)
                return resolved

        best_score = 0.0
        best: ResolvedApp | None = None
        tie_break = 0

        # Common apps (hardcoded paths + aliases).
        for key, norms in self._common_norms.items():
            spec = COMMON_APPS[key]
            local_best = max(_score_app(q_norm, cand) for cand in norms)
            score = min(1.0, local_best + 0.02) if local_best >= config.HIGH_CONFIDENCE_MATCH else local_best
            if score > best_score + 1e-9 or (abs(score - best_score) <= 1e-9 and score >= config.HIGH_CONFIDENCE_MATCH and tie_break < 2):
                best_score, best, tie_break = score, ResolvedApp(spec.display_name, common=spec, score=score, source="common"), 2

        # Discovered apps: Get-StartApps, Start Menu, Desktop, taskbar pinned.
        for entry in discovered:
            score = _score_app(q_norm, entry.normalized)
            if score > best_score + 1e-9 or (abs(score - best_score) <= 1e-9 and score >= config.HIGH_CONFIDENCE_MATCH and tie_break < 1):
                best_score, best, tie_break = score, ResolvedApp(entry.display_name, shortcut=entry, score=score, source=entry.source), 1

        if best is not None and best_score >= config.HIGH_CONFIDENCE_MATCH:
            best.score = best_score
            self._log_app_match(query, best, best_score)
            return best
        self._log_app_match(query, None, best_score)
        return None

    def _log_app_match(self, query: str, resolved: ResolvedApp | None, score: float) -> None:
        if resolved is None:
            log.info(
                "App match: transcript=%r query=%r matched=None source=- score=%.3f",
                self._raw_transcript,
                query,
                score,
            )
            return
        log.info(
            "App match: transcript=%r query=%r matched=%r source=%s score=%.3f",
            self._raw_transcript,
            query,
            resolved.display_name,
            resolved.source or "common",
            score,
        )

    # -------------------------------------------------------------------- open
    def _vram_reason_for(self, target: str, resolved: ResolvedApp) -> str | None:
        """Return a VRAM-holder reason if launching this app needs the GPU."""
        parts = [normalize_app_name(target), normalize_app_name(resolved.display_name)]
        if resolved.common is not None:
            parts.append(normalize_app_name(resolved.common.key.replace("_", " ")))
        haystack = " ".join(p for p in parts if p)
        if not haystack:
            return None
        padded = f" {haystack} "
        for keyword in getattr(config, "XTTS_VRAM_HEAVY_APPS", ()) or ():
            kw = normalize_app_name(keyword)
            if kw and f" {kw} " in padded:
                slug = re.sub(r"[^a-z0-9]+", "_", kw).strip("_") or "app"
                return f"app:{slug}"
        return None

    def _matching_app_pids(self, resolved: ResolvedApp, target: str) -> set[int]:
        """Running PIDs that look like this app (used to track a VRAM handoff)."""
        if psutil is None:
            return set()
        patterns = tuple(
            p.lower() for p in (resolved.common.process_patterns if resolved.common is not None else ())
        )
        tokens = self._meaningful_tokens(target) | self._meaningful_tokens(resolved.display_name)
        compact_tokens = {t for t in (_compact(tok) for tok in tokens) if len(t) >= 4}
        found: set[int] = set()
        for proc in self._iter_processes():
            try:
                pname = (proc.info.get("name") or "").lower()
            except Exception:
                continue
            if not pname or proc.pid <= 4 or proc.pid == os.getpid():
                continue
            if patterns and any(fnmatch.fnmatch(pname, pat) for pat in patterns):
                found.add(proc.pid)
                continue
            stem = _compact(Path(pname).stem)
            if any(tok in stem for tok in compact_tokens):
                found.add(proc.pid)
        return found

    def _watch_vram_app(
        self, reason: str, resolved: ResolvedApp, target: str, before_pids: set[int]
    ) -> None:
        """Release the VRAM hold once the launched app/game exits."""
        callback = self._on_vram_released
        if callback is None:
            return

        def _release_once() -> None:
            try:
                callback(reason)
            except Exception:  # noqa: BLE001
                log.debug("VRAM release hook failed for %s", reason, exc_info=True)

        def _worker() -> None:
            if psutil is None:
                time.sleep(30.0)
                _release_once()
                return
            appeared: set[int] = set()
            deadline = time.monotonic() + 20.0
            while time.monotonic() < deadline:
                current = self._matching_app_pids(resolved, target)
                appeared = current - before_pids
                if appeared:
                    break
                time.sleep(0.4)
            if not appeared:
                log.info("VRAM handoff for %s: launched process not detected; releasing.", reason)
                _release_once()
                return
            log.info("VRAM handoff for %s: tracking %d process(es) until exit.", reason, len(appeared))
            while True:
                current = self._matching_app_pids(resolved, target)
                if not (current & appeared):
                    break
                time.sleep(1.0)
            log.info("VRAM handoff for %s: app exited; releasing VRAM.", reason)
            _release_once()

        threading.Thread(target=_worker, name="ellie-vram-app-watch", daemon=True).start()

    def _open_app(self, target: str) -> tuple[str, bool]:
        resolved = self.resolve_app(target)
        if resolved is None:
            return f"I couldn't find an app called {target}.", False

        vram_reason = self._vram_reason_for(target, resolved)
        if vram_reason is not None:
            before_pids = self._matching_app_pids(resolved, target)
            if self._on_vram_needed is not None:
                try:
                    self._on_vram_needed(vram_reason)
                except Exception:  # noqa: BLE001
                    log.debug("VRAM acquire hook failed for %s", vram_reason, exc_info=True)
            try:
                if resolved.common is not None:
                    self._launch_common(resolved.common)
                elif resolved.shortcut is not None:
                    self._launch_shortcut(resolved.shortcut)
                else:  # pragma: no cover - defensive
                    raise RuntimeError(f"No launch target for {resolved.display_name}")
            except Exception:
                if self._on_vram_released is not None:
                    try:
                        self._on_vram_released(vram_reason)
                    except Exception:  # noqa: BLE001
                        log.debug("VRAM release hook failed for %s", vram_reason, exc_info=True)
                raise
            self._watch_vram_app(vram_reason, resolved, target, before_pids)
            return f"Opening {resolved.display_name}.", True

        if resolved.common is not None:
            self._launch_common(resolved.common)
        elif resolved.shortcut is not None:
            self._launch_shortcut(resolved.shortcut)
        else:  # pragma: no cover - defensive
            return f"I couldn't find an app called {target}.", False
        return f"Opening {resolved.display_name}.", True

    @staticmethod
    def _startfile(target: str) -> None:
        os.startfile(target)  # type: ignore[attr-defined]  # Windows only

    def _launch_shortcut(self, shortcut: ShortcutEntry) -> None:
        if shortcut.app_id:
            try:
                subprocess.Popen(
                    ["explorer.exe", f"shell:AppsFolder\\{shortcut.app_id}"],
                    close_fds=True,
                )
            except OSError as exc:
                raise RuntimeError(f"Windows could not launch the app ({exc})") from exc
            return
        if shortcut.path is None:
            raise RuntimeError(f"No launch target for {shortcut.display_name}")
        try:
            self._startfile(str(shortcut.path))
        except OSError as exc:
            raise RuntimeError(f"Windows could not open the shortcut ({exc})") from exc

    def _launch_common(self, spec: AppSpec) -> None:
        # 1) Known executable locations.
        for raw in spec.paths:
            expanded = os.path.expandvars(raw)
            candidate: Path | None = None
            if os.path.isabs(expanded):
                if os.path.exists(expanded):
                    candidate = Path(expanded)
            else:
                found = shutil.which(expanded)
                if found:
                    candidate = Path(found)
            if candidate is not None:
                self._startfile(str(candidate))
                return
            if raw.lower() == "calc.exe":
                # Shell:AppsFolder alias - works even if calc.exe is not on PATH.
                try:
                    subprocess.Popen(["calc.exe"], close_fds=True)
                    return
                except OSError:
                    pass

        # 2) Godot is usually a portable zip with no installer/shortcut.
        if spec.locate_godot:
            shortcut = self.start_menu.find_named(spec.shortcut_names)
            if shortcut is not None:
                self._launch_shortcut(shortcut)
                return
            exe = self._locate_godot()
            if exe is not None:
                subprocess.Popen([str(exe)], cwd=str(exe.parent))
                return

        # 3) Matching Start Menu shortcut (also covers Store / PWA installs).
        shortcut = self.start_menu.find_named(spec.shortcut_names) if spec.shortcut_names else None
        if shortcut is not None:
            self._launch_shortcut(shortcut)
            return

        # 4) URI handler (Settings etc.).
        if spec.uri and spec.uri != "notepad.exe":
            try:
                self._startfile(spec.uri)
                return
            except OSError:
                pass

        # 5) Web fallback (Spotify Web, YouTube Music).
        if spec.url:
            if webbrowser.open(spec.url, new=2):
                return
            raise RuntimeError("no browser was available for the web fallback")

        raise RuntimeError(f"{spec.display_name} does not seem to be installed")

    def _locate_godot(self) -> Path | None:
        if self._godot_searched:
            return self._godot_cache
        self._godot_searched = True

        def _pick(paths: Iterable[Path]) -> Path | None:
            options = [p for p in paths if p.is_file() and "console" not in p.name.lower()]
            if not options:
                options = [p for p in paths if p.is_file()]
            if not options:
                return None
            options.sort(key=lambda p: p.stat().st_mtime, reverse=True)
            return options[0]

        # PATH first.
        for name in ("godot.exe", "godot4.exe", "godot"):
            found = shutil.which(name)
            if found and "console" not in Path(found).name.lower():
                self._godot_cache = Path(found)
                return self._godot_cache

        search_roots = [
            Path.home() / "Downloads",
            Path.home() / "Desktop",
            Path.home() / "Godot",
            Path(os.environ.get("LOCALAPPDATA", "")) / "Programs",
            Path(os.environ.get("PROGRAMFILES", "")) / "Godot",
            Path(os.environ.get("PROGRAMFILES(X86)", "")) / "Godot",
            config.BASE_DIR,
        ]
        for root in search_roots:
            if not str(root) or not root.exists():
                continue
            direct: list[Path] = []
            nested: list[Path] = []
            try:
                # Direct children and one level down (e.g. Downloads/Godot_v4/Godot.exe).
                for child in root.iterdir():
                    if child.is_file() and child.name.lower().startswith("godot") and child.suffix.lower() == ".exe":
                        direct.append(child)
                    elif child.is_dir() and "godot" in child.name.lower():
                        nested.extend(p for p in child.rglob("*.exe") if p.name.lower().startswith("godot"))
                    elif root.name.lower() in {"downloads", "desktop"} and child.is_dir():
                        # Extracted zip folders: inspect one level, cheap and bounded.
                        try:
                            nested.extend(p for p in child.glob("Godot*/*.exe"))
                            nested.extend(p for p in child.glob("Godot*.exe"))
                        except OSError:
                            pass
            except OSError:
                continue
            picked = _pick([*direct, *nested])
            if picked is not None:
                self._godot_cache = picked
                return picked
        return None

    # ------------------------------------------------------------------- close
    def _close_app(self, target: str) -> tuple[str, bool]:
        if psutil is None:
            return "Closing apps needs the psutil package. Please install requirements.", False

        resolved = self.resolve_app(target)
        if resolved is None:
            return f"I couldn't find an app called {target}.", False
        name = resolved.display_name

        protected = {os.getpid()}
        try:
            protected.add(os.getppid())
        except Exception:
            pass

        windows = self._visible_windows()
        signaled = 0

        if resolved.common is not None and resolved.common.process_patterns:
            patterns = tuple(p.lower() for p in resolved.common.process_patterns)
            matched = []
            for proc in self._iter_processes():
                try:
                    pname = (proc.info.get("name") or "").lower()
                except Exception:
                    continue
                if proc.pid in protected or proc.pid <= 4:
                    continue
                if any(fnmatch.fnmatch(pname, pat) for pat in patterns):
                    matched.append(proc)
            if not matched:
                return f"{name} doesn't seem to be running.", True

            pids = {p.pid for p in matched}
            only_explorer = patterns == ("explorer.exe",)
            for hwnd, title, pid, cls in windows:
                if pid not in pids or pid in protected:
                    continue
                if only_explorer and cls != "CabinetWClass":
                    # Never post WM_CLOSE to the desktop/taskbar (Progman etc.).
                    continue
                if cls in {"Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd"}:
                    continue
                if self._post_close(hwnd):
                    signaled += 1

            if signaled:
                return f"Closed {name}.", True

            # No visible window (tray/background app): terminate if safe.
            if not resolved.common.safe_to_terminate:
                return f"{name} has no open folder windows to close.", True
            terminated = self._terminate(matched, protected)
            if terminated:
                return f"Closed {name}.", True
            return f"I couldn't close {name}. It may be running as administrator.", False

        # Shortcut-only app: close windows whose title or process matches.
        q_tokens = self._meaningful_tokens(target)
        title_windows = [
            (hwnd, title, pid, cls)
            for hwnd, title, pid, cls in windows
            if pid not in protected and cls not in {"Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd"}
            and self._title_matches(title, q_tokens, resolved.shortcut)
        ]
        for hwnd, _title, _pid, _cls in title_windows:
            if self._post_close(hwnd):
                signaled += 1
        if signaled:
            return f"Closed {name}.", True

        # Process-name fallback for shortcut-only apps without a matching title.
        compact_q = _compact(target)
        candidates = []
        if compact_q:
            for proc in self._iter_processes():
                if proc.pid in protected or proc.pid <= 4:
                    continue
                try:
                    pname = (proc.info.get("name") or "").lower()
                except Exception:
                    continue
                stem = Path(pname).stem
                if stem == compact_q or _compact(stem) == compact_q:
                    candidates.append(proc)
        if candidates and self._terminate(candidates, protected):
            return f"Closed {name}.", True
        return f"{name} doesn't seem to be running.", True

    @staticmethod
    def _meaningful_tokens(text: str) -> set[str]:
        return {
            tok for tok in normalize_app_name(text).split()
            if len(tok) >= 3 and tok not in _GENERIC_VENDOR_WORDS
        }

    def _title_matches(self, title: str, q_tokens: set[str], shortcut: ShortcutEntry | None) -> bool:
        title_norm = normalize_app_name(title)
        if not title_norm:
            return False
        title_tokens = set(title_norm.split())
        if q_tokens & title_tokens:
            return True
        if shortcut is not None:
            # "Microsoft Word" shortcut should match a window titled "report.docx - Word".
            sc_tokens = self._meaningful_tokens(shortcut.display_name) - {"microsoft"}
            if sc_tokens & title_tokens:
                return True
        return False

    # ----------------------------------------------------------- Win32 helpers
    @staticmethod
    def _iter_processes():
        try:
            return list(psutil.process_iter(["pid", "name"]))
        except Exception:
            return []

    @staticmethod
    def _terminate(procs: Sequence, protected: set[int]) -> bool:
        killed = False
        for proc in procs:
            try:
                if proc.pid in protected or proc.pid <= 4:
                    continue
                if not proc.is_running():
                    killed = True
                    continue
                proc.terminate()
                killed = True
            except Exception:
                continue
        if killed:
            try:
                psutil.wait_procs(list(procs), timeout=1.5)
            except Exception:
                pass
        return killed

    @staticmethod
    def _visible_windows() -> list[tuple[int, str, int, str]]:
        """Return (hwnd, title, pid, class_name) for visible titled windows."""
        if os.name != "nt":
            return []
        try:
            from ctypes import wintypes

            user32 = ctypes.windll.user32
            EnumWindowsProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
            user32.IsWindowVisible.argtypes = [wintypes.HWND]
            user32.IsWindowVisible.restype = wintypes.BOOL
            user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
            user32.GetWindowTextLengthW.restype = ctypes.c_int
            user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
            user32.GetWindowTextW.restype = ctypes.c_int
            user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
            user32.GetWindowThreadProcessId.restype = wintypes.DWORD
            user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
            user32.GetClassNameW.restype = ctypes.c_int

            results: list[tuple[int, str, int, str]] = []

            def callback(hwnd, _lparam):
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
                    pid = wintypes.DWORD(0)
                    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                    cls_buf = ctypes.create_unicode_buffer(256)
                    user32.GetClassNameW(hwnd, cls_buf, 256)
                    results.append((int(hwnd), title, int(pid.value), cls_buf.value))
                except Exception:
                    pass
                return True

            user32.EnumWindows(EnumWindowsProc(callback), 0)
            return results
        except Exception:
            return []

    @staticmethod
    def _post_close(hwnd: int) -> bool:
        try:
            WM_CLOSE = 0x0010
            return bool(ctypes.windll.user32.PostMessageW(hwnd, WM_CLOSE, 0, 0))
        except Exception:
            return False


# ---------------------------------------------------------------------------
# Small debugging helper: python local_commands.py "open notepad"
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    import json
    import sys

    handler = LocalCommandHandler()
    for arg in sys.argv[1:]:
        result = handler.handle(arg)
        print(json.dumps({"input": arg, "handled": result.handled, "message": result.message, "action": result.action}, ensure_ascii=False))
