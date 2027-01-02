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
import app_resolver
import pc_capabilities

log = logging.getLogger(__name__)

_LAUNCH_REQUESTED = object()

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
_INTERNAL_REPLY_NOTE_RE = re.compile(
    r"\s*Process match used the exact-name heuristic \(no AppID mapping\)\.\s*",
    re.IGNORECASE,
)


def strip_internal_reply_notes(message: str) -> str:
    """Remove internal diagnostics from a user-facing reply (logs keep them)."""
    return _INTERNAL_REPLY_NOTE_RE.sub(" ", str(message or "")).strip()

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
    """Return (Name, AppID) pairs via the shared cached resolver enumeration."""
    try:
        return list(app_resolver.query_start_apps())
    except Exception as exc:
        log.warning("Get-StartApps discovery failed: %s", exc)
        return []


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

    def refresh(self, *, clear_start_apps_cache: bool = True) -> None:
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
            if clear_start_apps_cache:
                app_resolver.clear_start_apps_cache()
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

# Known packaged AUMID package-name prefixes -> real process executable names.
_KNOWN_AUMID_PROCESS_NAMES: dict[str, tuple[str, ...]] = {
    "windows.immersivecontrolpanel": ("systemsettings.exe",),
    "microsoft.windowscalculator": ("calculatorapp.exe", "calculator.exe", "calc.exe"),
    "microsoft.windowsnotepad": ("notepad.exe",),
    "microsoft.windows.photos": ("photos.exe", "microsoft.photos.exe"),
    "microsoft.windowsstore": ("winstore.app.exe",),
    "microsoft.windows.camera": ("windowscamera.exe",),
    "microsoft.windows.terminal": ("windowsterminal.exe", "openconsole.exe"),
    "5319275a.whatsappdesktop": ("whatsapp.exe", "whatsapp.root.exe"),
}

# Explicit Win32 prototypes for focus / process lookup calls (64-bit HWND safe).
_WIN32_FOCUS_USER32_PROTOTYPES: dict[str, tuple[list, object]] = {
    "IsWindow": ([ctypes.c_void_p], ctypes.c_int),
    "ShowWindow": ([ctypes.c_void_p, ctypes.c_int], ctypes.c_int),
    "SetForegroundWindow": ([ctypes.c_void_p], ctypes.c_int),
    "GetForegroundWindow": ([], ctypes.c_void_p),
    "GetWindowThreadProcessId": ([ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)], ctypes.c_ulong),
    "AttachThreadInput": ([ctypes.c_ulong, ctypes.c_ulong, ctypes.c_int], ctypes.c_int),
    "AllowSetForegroundWindow": ([ctypes.c_ulong], ctypes.c_int),
    "BringWindowToTop": ([ctypes.c_void_p], ctypes.c_int),
}
_WIN32_FOCUS_KERNEL32_PROTOTYPES: dict[str, tuple[list, object]] = {
    "GetCurrentThreadId": ([], ctypes.c_ulong),
    "OpenProcess": ([ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong], ctypes.c_void_p),
    "CloseHandle": ([ctypes.c_void_p], ctypes.c_int),
    "GetApplicationUserModelId": (
        [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong), ctypes.c_wchar_p],
        ctypes.c_long,
    ),
}


def _apply_win32_prototypes(dll, specs: dict[str, tuple[list, object]]) -> None:
    for name, (argtypes, restype) in specs.items():
        try:
            func = getattr(dll, name)
            func.argtypes = argtypes
            func.restype = restype
        except Exception:
            continue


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
    kind: str = ""
    launch_target: str = ""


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
        self._pending_action: tuple | None = None
        self._pending_kill_snapshot: dict | None = None
        self._active_kill_pids: tuple[int, ...] | None = None
        self._active_kill_phrase: str = ""
        self._active_kill_source: str = "voice"
        self._godot_cache: Path | None = None
        self._godot_searched = False
        self._on_timer_done = on_timer_done
        self._last_window_match_ambiguous: list[int] = []
        self._appid_process_cache: dict[str, tuple[str, ...]] = {}
        self._last_pid_match_heuristic = False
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

        pending_result = self._resolve_pending_action(flat, raw, source)
        if pending_result is not None:
            return pending_result

        matched = pc_capabilities.match_action(self, text, flat)
        if matched is not None:
            capability, payload = matched
            target = pc_capabilities.target_for(payload)
            if (
                capability.tier != pc_capabilities.SAFE
                and not pc_capabilities.gate_exempt(capability.key)
                and not self._control_enabled()
            ):
                self._log_action_event(
                    raw, capability.key, capability.tier, "blocked", target=target
                )
                return self._blocked(capability.key)
            if capability.key == "terminal_type" and payload:
                import terminal_control

                danger_reason = terminal_control.dangerous_reason(payload[0])
                if danger_reason:
                    self._log_action_event(
                        raw,
                        capability.key,
                        pc_capabilities.DANGEROUS,
                        "refused",
                        target=target,
                        detail=danger_reason,
                    )
                    return CommandResult(
                        True,
                        "I won't type that command: it matches my dangerous blocklist "
                        f"({danger_reason}).",
                        False,
                        "terminal_type_refused",
                    )
            if capability.key == "hotkey" and payload:
                import input_control

                normalized, hotkey_error = input_control.normalize_hotkey(payload[0])
                if normalized is None:
                    self._log_action_event(
                        raw,
                        capability.key,
                        pc_capabilities.DANGEROUS,
                        "refused",
                        target=target,
                        detail=hotkey_error,
                    )
                    return CommandResult(
                        True,
                        f"I won't press that hotkey: {hotkey_error}",
                        False,
                        "hotkey_refused",
                    )
            if capability.tier == pc_capabilities.SAFE:
                return self._execute_capability(capability, payload, raw, source)
            prompt_text = pc_capabilities.confirm_text_for(capability, payload)
            if capability.key == "kill_app":
                status, plan_message, plan_pids, plan_summary = self._kill_candidates(target)
                if status != "ok":
                    self._log_action_event(
                        raw,
                        capability.key,
                        capability.tier,
                        "failed",
                        target=target,
                        detail=plan_message,
                    )
                    return CommandResult(True, plan_message, status == "none", capability.key)
                self._pending_kill_snapshot = self._make_kill_snapshot(target, plan_pids)
                tree_text = ", ".join(self._pending_kill_snapshot["tree"]) or plan_summary
                prompt_text = (
                    f"Force-kill {target} and its process tree ({tree_text})? "
                    f"Unsaved work may be lost. Say yes or 'confirm kill {target}' to confirm, "
                    f"or no to cancel. Matched: {plan_summary}."
                )
            self._set_pending_action(capability, payload, raw, source)
            self._log_action_event(
                raw,
                capability.key,
                capability.tier,
                "confirm_prompt",
                target=target,
            )
            return CommandResult(
                True,
                prompt_text,
                True,
                f"{capability.key}_confirm",
            )

        # --- non-PC local tools (ungated info and gated timer) --------------
        if self._is_time_question(flat):
            return self._time_result()
        if self._is_day_question(flat):
            return self._day_result()
        if self._is_date_question(flat):
            return self._date_result()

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

        return CommandResult(False)

    def _log_action_event(
        self, phrase: str, action: str, tier: str, result: str, *, target: str = "", detail: str = ""
    ) -> None:
        pc_capabilities.log_action(
            phrase, action, tier, result, target=target, detail=detail
        )

    def _refresh_apps(self) -> tuple[str, bool]:
        app_resolver.clear_cache()
        self._appid_process_cache.clear()
        try:
            self.start_menu.refresh(clear_start_apps_cache=False)
        except Exception as exc:  # noqa: BLE001
            log.warning("App index refresh failed: %s", exc)
        counts = app_resolver.classify_counts()

        def total(source: str) -> int:
            return sum((counts.get(source) or {}).values())

        return (
            "App list refreshed: "
            f"{total('start_apps')} StartApps, "
            f"{total('start_menu_shortcuts')} shortcuts, "
            f"{total('app_paths')} App Paths, "
            f"{total('path')} PATH executables, "
            f"{total('shell_folders')} shell folders.",
            True,
        )

    def _set_pending_action(
        self,
        capability: "pc_capabilities.ActionCapability",
        payload: tuple,
        phrase: str,
        source: str,
    ) -> None:
        self._pending_action = (capability, payload, phrase, source)
        if capability.key == "lock_pc":
            self._pending_lock_confirm = True
        elif capability.key == "shutdown_pc":
            self._pending_shutdown_confirm = True
        elif capability.key == "restart_pc":
            self._pending_restart_confirm = True
        elif capability.key == "close_app" and payload:
            self._pending_close_confirm = str(payload[0])
        elif capability.key == "delete" and payload:
            self._pending_delete_confirm = str(payload[0])

    def _resolve_pending_action(
        self, flat: str, raw: str, source: str
    ) -> CommandResult | None:
        pending = getattr(self, "_pending_action", None)
        if pending is None:
            return None
        capability, payload, phrase, _pending_source = pending
        canonical = pc_capabilities.canonical_control_flat(flat)
        allowed = set(
            pc_capabilities.GENERIC_YES
            if capability.tier == pc_capabilities.CONFIRM
            else {
                pc_capabilities.canonical_control_flat(phrase_item)
                for phrase_item in capability.confirm_phrases
            }
        )
        if capability.key == "kill_app" and payload:
            allowed.add(
                pc_capabilities.canonical_control_flat(f"confirm kill {payload[0]}")
            )
        if canonical in allowed:
            if capability.key == "kill_app":
                return self._confirm_pending_kill(
                    capability, payload, phrase, _pending_source
                )
            self._clear_pending_confirmations()
            return self._execute_capability(capability, payload, phrase, source)
        if canonical in pc_capabilities.GENERIC_NO:
            self._clear_pending_confirmations()
            self._log_action_event(
                phrase,
                capability.key,
                capability.tier,
                "cancelled",
                target=pc_capabilities.target_for(payload),
                detail=raw,
            )
            return CommandResult(True, capability.cancel_text, True, f"{capability.key}_cancelled")
        if (
            capability.tier == pc_capabilities.DANGEROUS
            and canonical in (set(pc_capabilities.GENERIC_YES) | {"confirm"})
        ):
            # Keep the pending request alive until the explicit phrase is used.
            phrase_example = capability.confirm_phrases[0] if capability.confirm_phrases else "confirm"
            self._log_action_event(
                phrase,
                capability.key,
                capability.tier,
                "confirm_rejected",
                target=pc_capabilities.target_for(payload),
                detail=raw,
            )
            return CommandResult(
                True,
                f"Not yet. Say '{phrase_example}' to {capability.name}, or no to cancel.",
                True,
                f"{capability.key}_confirm",
            )
        # An unrelated utterance must not silently discard a pending confirmation.
        return None

    def _resolve_capability_handler(self, handler_name: str):
        if "." in handler_name:
            import importlib

            module_name, attribute = handler_name.rsplit(".", 1)
            return getattr(importlib.import_module(module_name), attribute)
        return getattr(self, handler_name)

    def _execute_capability(
        self,
        capability: "pc_capabilities.ActionCapability",
        payload: tuple,
        phrase: str,
        source: str,
    ) -> CommandResult:
        target = pc_capabilities.target_for(payload)
        if (
            capability.tier != pc_capabilities.SAFE
            and not pc_capabilities.gate_exempt(capability.key)
            and not self._control_enabled()
        ):
            self._log_action_event(
                phrase, capability.key, capability.tier, "blocked", target=target
            )
            return self._blocked(capability.key)
        try:
            func = self._resolve_capability_handler(capability.handler)
            raw_message, success = func(*payload)
        except Exception as exc:  # local commands must never crash Ellie
            detail = self._short_error(exc)
            self._log_action_event(
                phrase, capability.key, capability.tier, "failed", target=target, detail=detail
            )
            return CommandResult(
                True,
                f"{capability.key.replace('_', ' ')} failed: {detail}",
                False,
                capability.key,
            )
        result = "ok" if success else "failed"
        self._log_action_event(
            phrase,
            capability.key,
            capability.tier,
            result,
            target=target,
            detail=str(raw_message or "")[:300],
        )
        return CommandResult(
            True,
            strip_internal_reply_notes(raw_message),
            bool(success),
            capability.key,
        )


    def _confirm_pending_kill(
        self,
        capability: "pc_capabilities.ActionCapability",
        payload: tuple,
        phrase: str,
        source: str,
    ) -> CommandResult:
        target = str(payload[0]) if payload else ""
        snapshot = self._pending_kill_snapshot
        status, message, pids, summary = self._kill_candidates(target)
        if status != "ok":
            self._clear_pending_confirmations()
            self._log_action_event(
                phrase,
                capability.key,
                capability.tier,
                "failed",
                target=target,
                detail=message,
            )
            return CommandResult(True, message, status == "none", capability.key)
        current_pids = tuple(sorted(int(p) for p in pids))
        if snapshot is not None and current_pids != snapshot.get("pids"):
            self._pending_kill_snapshot = self._make_kill_snapshot(target, current_pids)
            self._set_pending_action(capability, payload, phrase, source)
            self._log_action_event(
                phrase,
                capability.key,
                capability.tier,
                "confirm_rejected",
                target=target,
                detail="matched PIDs changed; re-prompted",
            )
            tree_text = ", ".join(self._pending_kill_snapshot["tree"]) or summary
            return CommandResult(
                True,
                f"The processes for {target} changed since I asked ({summary}). Nothing was killed. "
                f"Force-kill {target} and its process tree ({tree_text})? "
                f"Say yes or 'confirm kill {target}' to confirm, or no to cancel.",
                True,
                f"{capability.key}_confirm",
            )
        self._clear_pending_confirmations()
        if snapshot is not None:
            self._active_kill_pids = tuple(snapshot.get("pids") or ())
        self._active_kill_phrase = phrase
        self._active_kill_source = source
        return self._execute_capability(capability, payload, phrase, source)

    def _clear_pending_confirmations(self) -> None:
        self._pending_action = None
        self._pending_lock_confirm = False
        self._pending_shutdown_confirm = False
        self._pending_restart_confirm = False
        self._pending_close_confirm = None
        self._pending_delete_confirm = None
        self._pending_kill_snapshot = None
        self._active_kill_pids = None
        self._active_kill_phrase = ""
        self._active_kill_source = "voice"

    @staticmethod
    def _blocked(action: str) -> CommandResult:
        log.warning("CONTROL_BLOCKED action=%s", action)
        return CommandResult(True, CONTROL_BLOCKED_REPLY, False, action)

    @classmethod
    def _blocked_if_off(cls, action: str) -> CommandResult | None:
        if control_state.is_enabled():
            return None
        return cls._blocked(action)

    @staticmethod
    def _control_enabled() -> bool:
        return control_state.is_enabled()

    def _run(self, action: str, func) -> CommandResult:
        if not self._control_enabled():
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
        return LocalCommandHandler._run_shutdown_command(["shutdown", "/s", "/t", "0"], "shut down")

    @staticmethod
    def _restart_pc() -> tuple[str, bool]:
        if os.name != "nt":
            return "Restarting is only supported on Windows.", False
        return LocalCommandHandler._run_shutdown_command(["shutdown", "/r", "/t", "0"], "restart")

    @staticmethod
    def _run_shutdown_command(args: Sequence[str], label: str) -> tuple[str, bool]:
        try:
            proc = subprocess.run(
                list(args),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
                check=False,
                close_fds=True,
            )
        except FileNotFoundError:
            return f"Could not {label} the PC: Windows shutdown.exe was not found.", False
        except subprocess.TimeoutExpired:
            return f"Could not {label} the PC: the shutdown command timed out.", False
        except OSError as exc:
            return (
                f"Could not {label} the PC: {LocalCommandHandler._short_error(exc)}",
                False,
            )
        if proc.returncode == 0:
            return (f"Shutting down the PC." if label == "shut down" else "Restarting the PC."), True
        detail = (proc.stderr or proc.stdout or "").strip().replace("\n", " ")
        if not detail:
            detail = "no error text"
        return (
            f"Windows refused to {label} the PC: {detail[:220]} (exit code {proc.returncode}).",
            False,
        )

    @staticmethod
    def _sleep_pc(action: str = "sleep") -> tuple[str, bool]:
        if os.name != "nt":
            return "Sleep is only supported on Windows.", False
        hibernate = str(action).lower() == "hibernate"
        label = "hibernate" if hibernate else "sleep"
        try:
            ok = bool(ctypes.windll.powrprof.SetSuspendState(1 if hibernate else 0, 0, 0))
        except Exception as exc:  # noqa: BLE001
            return f"Could not put the PC to {label}: {LocalCommandHandler._short_error(exc)}", False
        if not ok:
            return f"Windows refused the request to {label} the PC.", False
        return (f"Hibernating the PC.", True) if hibernate else ("Putting the PC to sleep.", True)

    @staticmethod
    def _refuse_permanent_delete(target: str) -> tuple[str, bool]:
        return (
            f"I don't do permanent deletes, Ayush — {target} stays right where it is. "
            "Say 'delete' without the permanent part and I'll move it to the Recycle Bin instead.",
            False,
        )

    @staticmethod
    def _resolve_user_path(target: str) -> Path | None:
        raw = (target or "").strip().strip("\"'")
        if not raw:
            return None
        location = None
        location_match = re.search(
            r"\s+(?:from|on|in)\s+(?:the\s+)?(desktop|documents|downloads|pictures|videos|music)\s*$",
            raw,
            re.IGNORECASE,
        )
        if location_match:
            location = location_match.group(1).lower()
            raw = raw[: location_match.start()].strip().strip("\"'")
            if not raw:
                return None
        expanded = Path(os.path.expandvars(os.path.expanduser(raw)))
        candidates: list[Path] = []
        if expanded.is_absolute():
            candidates.append(expanded)
        else:
            candidates.append(Path.cwd() / expanded)
            home = Path.home()
            folder = {
                "desktop": "Desktop",
                "documents": "Documents",
                "downloads": "Downloads",
                "pictures": "Pictures",
                "videos": "Videos",
                "music": "Music",
            }.get(location)
            if folder:
                bases = [home / folder, home / "OneDrive" / folder]
            else:
                bases = [
                    home / "Desktop",
                    home / "OneDrive" / "Desktop",
                    home / "Documents",
                    home / "OneDrive" / "Documents",
                    home / "Downloads",
                    home / "Pictures",
                    home / "Videos",
                    home / "Music",
                ]
            candidates.extend(base / expanded for base in bases)
        for candidate in candidates:
            try:
                if candidate.exists():
                    return candidate.resolve()
            except OSError:
                continue
        return None

    @staticmethod
    def _send_to_recycle_bin(path: Path) -> None:
        """Move a file/folder to the Windows Recycle Bin; never permanent delete."""
        if os.name != "nt":
            raise OSError("The Recycle Bin is only available on Windows.")
        path = Path(path)
        if path.parent == path or not path.name:
            raise OSError("Refusing to touch a drive root.")
        try:
            drive_type = ctypes.windll.kernel32.GetDriveTypeW(str(path.anchor))
        except Exception:
            drive_type = 0
        # Recycle Bin only reliably exists on fixed/removable local volumes.
        if drive_type not in (2, 3):
            raise OSError("This location doesn't support the Recycle Bin, so I won't delete permanently.")
        from ctypes import wintypes

        class _ShFileOpStructW(ctypes.Structure):
            _fields_ = [
                ("hwnd", wintypes.HWND),
                ("wFunc", wintypes.UINT),
                ("pFrom", wintypes.LPCWSTR),
                ("pTo", wintypes.LPCWSTR),
                ("fFlags", ctypes.c_ushort),
                ("fAnyOperationsAborted", wintypes.BOOL),
                ("hNameMappings", ctypes.c_void_p),
                ("lpszProgressTitle", wintypes.LPCWSTR),
            ]

        FO_DELETE = 3
        FOF_SILENT = 0x0004
        FOF_NOCONFIRMATION = 0x0010
        FOF_ALLOWUNDO = 0x0040
        FOF_NOERRORUI = 0x0400
        operation = _ShFileOpStructW()
        operation.hwnd = None
        operation.wFunc = FO_DELETE
        operation.pFrom = str(path) + "\0"
        operation.pTo = None
        operation.fFlags = FOF_ALLOWUNDO | FOF_NOCONFIRMATION | FOF_SILENT | FOF_NOERRORUI
        shell32 = ctypes.windll.shell32
        shell32.SHFileOperationW.argtypes = [ctypes.POINTER(_ShFileOpStructW)]
        shell32.SHFileOperationW.restype = ctypes.c_int
        result = shell32.SHFileOperationW(ctypes.byref(operation))
        if result != 0:
            raise OSError(f"Windows Recycle Bin error {result}")
        if operation.fAnyOperationsAborted:
            raise OSError("Windows cancelled the Recycle Bin move.")

    def _delete_target(self, target: str) -> tuple[str, bool]:
        path = self._resolve_user_path(target)
        if path is None:
            return f"I couldn't find {target}, so nothing was deleted.", False
        try:
            self._send_to_recycle_bin(path)
        except OSError as exc:
            return (
                f"I couldn't move {path.name} to the Recycle Bin: {self._short_error(exc)}. "
                "Nothing was deleted permanently.",
                False,
            )
        if path.exists():
            return (
                f"I asked Windows to move {path.name} to the Recycle Bin, but it's still there. "
                "Nothing was permanently deleted.",
                False,
            )
        return f"Moved {path.name} to the Recycle Bin.", True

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
            if flat in {"mute", "mute audio", "mute sound", "mute the sound"}:
                return "mute"
            if flat in {"unmute", "unmute audio", "unmute sound", "unmute the sound"}:
                return "unmute"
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
        elif self._is_plain_default_search():
            import browser_control

            return browser_control.search_site(query, "default")
        else:
            url = "https://www.google.com/search?q=" + quote_plus(query)
            label = "Google"
        opened = webbrowser.open(url, new=2)
        if not opened:
            return f"I couldn't open a browser to search {label}.", False
        return f"Searching {label} for {query}.", True

    def _is_plain_default_search(self) -> bool:
        """True when the current utterance is a plain ``search <query>``."""
        import pc_actions

        raw = self._raw_transcript
        if pc_actions.parse_plain_search(raw) is None:
            return False
        return pc_actions.parse_engine_search(raw) is None

    # ------------------------------------------------------- open / close parse
    @staticmethod
    def _match_target(text: str, *, close: bool) -> str | None:
        if close:
            patterns = (
                r"^(?:close|quit|exit)\s+(?:the\s+)?(.+)$",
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
    def _match_kill_target(text: str) -> str | None:
        match = re.match(
            r"^(?:kill|force[-\s]*(?:close|quit|kill)|terminate)\s+(?:the\s+)?(.+)$",
            text,
            flags=re.IGNORECASE,
        )
        if not match:
            return None
        target = match.group(1).strip().strip(" .,!?:;\"'")
        target = re.sub(r"\s+(?:app|application|program|window)$", "", target, flags=re.IGNORECASE)
        target = target.strip().strip(" .,!?:;\"'")
        return target or None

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
        include_system = not getattr(self.start_menu, "_custom_roots", False)
        target = app_resolver.resolve(query, self.start_menu, include_system=include_system)
        if target is not None:
            shortcut = None
            if target.app_id or target.path is not None:
                shortcut = ShortcutEntry(
                    target.display_name,
                    normalize_app_name(target.display_name),
                    _compact(target.display_name),
                    target.path,
                    target.source,
                    target.app_id,
                )
            resolved = ResolvedApp(
                target.display_name,
                shortcut=shortcut,
                score=target.score,
                source=target.source,
                kind=target.kind,
                launch_target=target.launch_target,
            )
            self._log_app_match(query, resolved, target.score)
            return resolved

        # Final fallback: known app specs and Whisper mishear aliases.
        alias_key = APP_MISHEAR_ALIASES.get(q_norm)
        if alias_key in COMMON_APPS:
            spec = COMMON_APPS[alias_key]
            resolved = ResolvedApp(spec.display_name, common=spec, score=1.0, source="alias")
            self._log_app_match(query, resolved, 1.0)
            return resolved
        for key, norms in self._common_norms.items():
            if q_norm in norms:
                spec = COMMON_APPS[key]
                resolved = ResolvedApp(spec.display_name, common=spec, score=1.0, source="common")
                self._log_app_match(query, resolved, 1.0)
                return resolved
        best_score = 0.0
        best: ResolvedApp | None = None
        for key, norms in self._common_norms.items():
            spec = COMMON_APPS[key]
            local_best = max(_score_app(q_norm, cand) for cand in norms)
            score = min(1.0, local_best + 0.02) if local_best >= config.HIGH_CONFIDENCE_MATCH else local_best
            if score > best_score + 1e-9:
                best_score, best = score, ResolvedApp(spec.display_name, common=spec, score=score, source="common")
        if best is not None and best_score >= config.HIGH_CONFIDENCE_MATCH:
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

    @staticmethod
    def _resolved_app_id(resolved: ResolvedApp) -> str:
        shortcut = resolved.shortcut
        if shortcut is not None and shortcut.app_id:
            return str(shortcut.app_id).strip()
        return ""

    @staticmethod
    def _aumid_package_parts(app_id: str) -> tuple[str, str] | None:
        value = (app_id or "").strip().lower()
        if "!" not in value:
            return None
        family = value.split("!", 1)[0].strip()
        if not family:
            return None
        if "_" in family:
            package_name, publisher = family.rsplit("_", 1)
        else:
            package_name, publisher = family, ""
        return (package_name, publisher) if package_name else None

    def _app_id_process_names(self, app_id: str) -> tuple[str, ...]:
        raw = (app_id or "").strip()
        if not raw:
            return ()
        cache_key = raw.lower()
        if cache_key in self._appid_process_cache:
            return self._appid_process_cache[cache_key]
        names: list[str] = []
        if "!" in raw:
            parts = self._aumid_package_parts(raw)
            if parts is not None:
                names.extend(self._package_manifest_process_names(raw))
                names.extend(_KNOWN_AUMID_PROCESS_NAMES.get(parts[0], ()))
        else:
            low = raw.lower()
            if low.endswith(".exe"):
                names.append(Path(low.replace("\\", "/")).name)
            elif "\\" in raw or "/" in raw or os.path.exists(raw):
                if low.endswith(".exe"):
                    names.append(Path(raw.replace("\\", "/")).name)
            else:
                for candidate in (raw, raw + ".exe"):
                    found = shutil.which(candidate)
                    if found and found.lower().endswith(".exe"):
                        names.append(Path(found).name.lower())
                        break
                if not names:
                    names.extend(self._lookup_app_path_exe(raw))
        result = tuple(dict.fromkeys(n.lower() for n in names if n))
        self._appid_process_cache[cache_key] = result
        return result

    @staticmethod
    def _lookup_app_path_exe(app_id: str) -> tuple[str, ...]:
        if os.name != "nt":
            return ()
        try:
            import winreg  # type: ignore
        except Exception:
            return ()
        base = app_id if app_id.lower().endswith(".exe") else app_id + ".exe"
        for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
            try:
                with winreg.OpenKey(
                    hive,
                    rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{base}",
                ) as key:
                    value, _kind = winreg.QueryValueEx(key, "")
            except OSError:
                continue
            exe = Path(os.path.expandvars(str(value).strip().strip('"')))
            if exe.name.lower().endswith(".exe"):
                return (exe.name.lower(),)
        return ()

    @staticmethod
    def _package_manifest_process_names(app_id: str) -> tuple[str, ...]:
        """Read installed package manifest metadata for AUMID -> executable names."""
        if os.name != "nt" or "!" not in app_id:
            return ()
        family = app_id.split("!", 1)[0].strip().lower()
        if not family:
            return ()
        try:
            import winreg  # type: ignore
            import xml.etree.ElementTree as ET
        except Exception:
            return ()
        base = r"Software\Microsoft\Windows\CurrentVersion\AppModel\Repository\Packages"
        for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
            subkeys: list[str] = []
            try:
                with winreg.OpenKey(hive, base) as key:
                    index = 0
                    while True:
                        try:
                            subkeys.append(winreg.EnumKey(key, index))
                            index += 1
                        except OSError:
                            break
            except OSError:
                continue
            for subkey in subkeys:
                if not subkey.lower().startswith(family + "_"):
                    continue
                try:
                    with winreg.OpenKey(hive, base + "\\" + subkey) as pkg:
                        root, _kind = winreg.QueryValueEx(pkg, "PackageRootFolder")
                except OSError:
                    continue
                manifest = Path(str(root)) / "AppxManifest.xml"
                try:
                    tree = ET.parse(manifest)
                except Exception:
                    continue
                names: list[str] = []
                for elem in tree.iter():
                    tag = str(elem.tag).rsplit("}", 1)[-1]
                    if tag != "Application":
                        continue
                    exe = str(elem.attrib.get("Executable") or "").strip()
                    if exe.lower().endswith(".exe"):
                        names.append(Path(exe.replace("\\", "/")).name.lower())
                if names:
                    return tuple(dict.fromkeys(names))
        return ()

    @staticmethod
    def _proc_exe_lower(proc) -> str:
        try:
            exe = proc.exe()
        except Exception:
            exe = ""
        if not exe:
            info = getattr(proc, "info", None) or {}
            exe = str(info.get("exe") or "")
        return str(exe).lower().replace("/", "\\")

    def _proc_matches_aumid(self, proc, parts: tuple[str, str]) -> bool:
        package_name, publisher = parts
        exe = self._proc_exe_lower(proc)
        if not exe:
            return False
        return package_name in exe and (not publisher or publisher in exe)

    @staticmethod
    def _process_aumid(pid: int) -> str:
        """Return the Application User Model ID for a process, or empty string."""
        if os.name != "nt":
            return ""
        try:
            pid = int(pid)
        except Exception:
            return ""
        if pid <= 4:
            return ""
        try:
            kernel32 = ctypes.windll.kernel32
            _apply_win32_prototypes(kernel32, _WIN32_FOCUS_KERNEL32_PROTOTYPES)
            handle = kernel32.OpenProcess(0x1000, False, pid)
            if not handle:
                return ""
            try:
                buf = ctypes.create_unicode_buffer(1024)
                length = ctypes.c_ulong(1024)
                result = kernel32.GetApplicationUserModelId(
                    handle, ctypes.byref(length), buf
                )
                if result != 0:
                    return ""
                return buf.value.strip().lower()
            finally:
                try:
                    kernel32.CloseHandle(handle)
                except Exception:
                    pass
        except Exception:
            return ""

    def _process_aumid_matches(self, pid: int, resolved: ResolvedApp) -> bool:
        app_id = self._resolved_app_id(resolved).strip().lower()
        if not app_id:
            return False
        aumid = self._process_aumid(pid)
        if not aumid:
            return False
        if aumid == app_id:
            return True
        parts = self._aumid_package_parts(app_id)
        return parts is not None and self._aumid_package_parts(aumid) == parts

    @staticmethod
    def _application_frame_child_pid(hwnd: int) -> int | None:
        """Find the real app child window process hosted by ApplicationFrameHost."""
        if os.name != "nt":
            return None
        try:
            from ctypes import wintypes

            user32 = ctypes.windll.user32
            user32.GetWindowThreadProcessId.argtypes = [
                wintypes.HWND,
                ctypes.POINTER(wintypes.DWORD),
            ]
            user32.GetWindowThreadProcessId.restype = wintypes.DWORD
            host_pid = wintypes.DWORD(0)
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(host_pid))
            EnumChildProc = ctypes.WINFUNCTYPE(
                wintypes.BOOL, wintypes.HWND, wintypes.LPARAM
            )
            found: list[int] = []

            def callback(child, _lparam):
                pid = wintypes.DWORD(0)
                user32.GetWindowThreadProcessId(child, ctypes.byref(pid))
                value = int(pid.value)
                if value > 4 and value != int(host_pid.value):
                    found.append(value)
                    return False
                return True

            user32.EnumChildWindows(hwnd, EnumChildProc(callback), 0)
            return found[0] if found else None
        except Exception:
            return None

    def _resolve_window_owner(
        self,
        hwnd: int,
        pid: int,
        cls: str,
        proc_names: dict[int, str] | None = None,
    ) -> tuple[int, str, bool]:
        """Map Arc/AFH-hosted UWP windows to their real child app process when possible."""
        names = proc_names or {}
        try:
            host_pid = int(pid)
        except Exception:
            return 0, "", False
        pname = (names.get(host_pid) or "").lower()
        frame_hosted = (
            cls in ("ApplicationFrameHost", "ApplicationFrameWindow")
            or pname == self._FRAME_HOST_EXE
        )
        if not frame_hosted:
            if not pname and psutil is not None:
                try:
                    pname = (psutil.Process(host_pid).name() or "").lower()
                except Exception:
                    pname = ""
            return host_pid, pname, False
        child = self._application_frame_child_pid(hwnd)
        if child is None:
            return 0, "", True
        try:
            child_pid = int(child)
        except Exception:
            return 0, "", True
        if child_pid <= 4 or child_pid == host_pid:
            return 0, "", True
        child_name = (names.get(child_pid) or "").lower()
        if not child_name and psutil is not None:
            try:
                child_name = (psutil.Process(child_pid).name() or "").lower()
            except Exception:
                child_name = ""
        if child_name == self._FRAME_HOST_EXE:
            return 0, "", True
        return child_pid, child_name, True

    def _aumid_pids_for(self, resolved: ResolvedApp) -> set[int]:
        parts = self._aumid_package_parts(self._resolved_app_id(resolved))
        if parts is None or psutil is None:
            return set()
        found: set[int] = set()
        for proc in self._iter_processes():
            try:
                pid = int(proc.pid)
            except Exception:
                continue
            if pid <= 4 or pid == os.getpid():
                continue
            if self._proc_matches_aumid(proc, parts):
                found.add(pid)
        return found

    def _matching_app_pids(self, resolved: ResolvedApp, target: str) -> set[int]:
        """Running PIDs that look like this app (used to track a VRAM handoff)."""
        if psutil is None:
            return set()
        patterns = self._expected_process_patterns(resolved)
        app_id = self._resolved_app_id(resolved)
        aumid_parts = self._aumid_package_parts(app_id)
        heuristic_fallback = not patterns and aumid_parts is None
        self._last_pid_match_heuristic = heuristic_fallback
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
            if pname == "applicationframehost.exe":
                continue
            if patterns and any(fnmatch.fnmatch(pname, pat) for pat in patterns):
                found.add(proc.pid)
                continue
            if aumid_parts is not None and self._proc_matches_aumid(proc, aumid_parts):
                found.add(proc.pid)
                continue
            if heuristic_fallback:
                stem = _compact(Path(pname).stem)
                if stem in compact_tokens:
                    found.add(proc.pid)
        return found

    def _process_mapping_available(self, resolved: ResolvedApp) -> bool:
        return bool(self._expected_process_patterns(resolved)) or (
            self._aumid_package_parts(self._resolved_app_id(resolved)) is not None
        )

    def _heuristic_note(self, resolved: ResolvedApp) -> str:
        if self._process_mapping_available(resolved):
            return ""
        return " Process match used the exact-name heuristic (no AppID mapping)."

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

    def _ambiguous_window_summary(
        self, hwnds: Sequence[int], *, max_items: int = 3, max_len: int = 60
    ) -> str:
        if not hwnds:
            return ""
        try:
            windows = self._visible_windows()
        except Exception:
            return ""
        by_hwnd = {int(h): (title or "").strip() for h, title, _p, _c in windows}
        labels: list[str] = []
        for hwnd in hwnds:
            title = by_hwnd.get(int(hwnd), "")
            if not title:
                continue
            if len(title) > max_len:
                title = title[: max_len - 3].rstrip() + "..."
            labels.append(f"'{title}'")
            if len(labels) >= max_items:
                break
        return ", ".join(labels)

    def _open_app(self, target: str) -> tuple[str, bool]:
        resolved = self.resolve_app(target)
        if resolved is None:
            return f"I couldn't find an app called {target}.", False
        before_pids = self._matching_app_pids(resolved, target) if psutil is not None else set()
        self._last_window_match_ambiguous = []
        before_hwnds = set(self._matching_windows_for(resolved, target))
        if before_hwnds:
            hwnd = self._pick_focus_hwnd(list(before_hwnds))
            if hwnd is not None and self._focus_window(hwnd):
                return (
                    f"{resolved.display_name} is already running. Focused its window.",
                    True,
                )
            return (
                f"{resolved.display_name} is already running, but I couldn't bring "
                "its window to the front.",
                True,
            )
        if self._last_window_match_ambiguous:
            candidates = self._ambiguous_window_summary(
                self._last_window_match_ambiguous
            )
            candidate_note = (
                f" Possible windows: {candidates}." if candidates else ""
            )
            return (
                f"I found a window that might be {resolved.display_name}, but I can't "
                f"confirm it belongs to the same app, so I didn't open a duplicate."
                f"{candidate_note}",
                False,
            )
        handle = None

        vram_reason = self._vram_reason_for(target, resolved)
        if vram_reason is not None:
            if self._on_vram_needed is not None:
                try:
                    self._on_vram_needed(vram_reason)
                except Exception:  # noqa: BLE001
                    log.debug("VRAM acquire hook failed for %s", vram_reason, exc_info=True)
            try:
                handle = self._launch_resolved(resolved)
            except Exception:
                if self._on_vram_released is not None:
                    try:
                        self._on_vram_released(vram_reason)
                    except Exception:  # noqa: BLE001
                        log.debug("VRAM release hook failed for %s", vram_reason, exc_info=True)
                raise
            self._watch_vram_app(vram_reason, resolved, target, before_pids)
            return self._open_verification(
                resolved, target, handle, before_pids, before_hwnds=before_hwnds
            )

        handle = self._launch_resolved(resolved)
        return self._open_verification(
            resolved, target, handle, before_pids, before_hwnds=before_hwnds
        )

    _FRAME_HOST_EXE = "applicationframehost.exe"
    _SHELL_WINDOW_CLASSES = {
        "Progman",
        "WorkerW",
        "Shell_TrayWnd",
        "Shell_SecondaryTrayWnd",
    }
    _GENERIC_WINDOW_TOKENS = _GENERIC_VENDOR_WORDS | {
        "app", "application", "browser", "player", "editor", "manager",
        "center", "store", "hub", "tool", "helper", "client", "viewer",
        "reader", "media", "video", "audio", "settings", "control",
    }

    def _expected_process_patterns(self, resolved: ResolvedApp) -> tuple[str, ...]:
        patterns: list[str] = []
        if resolved.common is not None:
            patterns.extend(p.lower() for p in resolved.common.process_patterns)
        shortcut = resolved.shortcut
        if shortcut is not None and shortcut.path is not None:
            path_low = str(shortcut.path).lower()
            if path_low.endswith(".exe"):
                patterns.append(Path(shortcut.path).name.lower())
        launch_low = str(resolved.launch_target or "").lower()
        if launch_low.endswith(".exe"):
            patterns.append(Path(launch_low).name.lower())
        patterns.extend(self._app_id_process_names(self._resolved_app_id(resolved)))
        return tuple(dict.fromkeys(p for p in patterns if p))

    @classmethod
    def _is_generic_window_target(cls, display_norm: str) -> bool:
        tokens = [tok for tok in display_norm.split() if tok]
        return bool(tokens) and all(tok in cls._GENERIC_WINDOW_TOKENS for tok in tokens)

    @staticmethod
    def _title_match_strength(
        title_norm: str, display_norm: str, tokens: set[str]
    ) -> str | None:
        if not title_norm or not display_norm:
            return None
        if title_norm == display_norm or f" {display_norm} " in f" {title_norm} ":
            return "phrase"
        if tokens and tokens <= set(title_norm.split()):
            return "full_token"
        return None

    def _matching_windows_for(self, resolved: ResolvedApp, target: str) -> list[int]:
        display_norm = normalize_app_name(resolved.display_name)
        tokens = self._meaningful_tokens(target) | self._meaningful_tokens(
            resolved.display_name
        )
        pids = self._matching_app_pids(resolved, target) if psutil is not None else set()
        patterns = self._expected_process_patterns(resolved)
        aumid_pids = self._aumid_pids_for(resolved)
        exact_names = {p for p in patterns if "*" not in p and "?" not in p}
        wildcard_patterns = tuple(p for p in patterns if "*" in p or "?" in p)
        compact_tokens = {c for c in (_compact(tok) for tok in tokens) if len(c) >= 4}
        proc_names: dict[int, str] = {}
        for proc in self._iter_processes():
            try:
                proc_names[int(proc.pid)] = (proc.info.get("name") or "").lower()
            except Exception:
                continue
        generic = self._is_generic_window_target(display_norm)
        known_spec = resolved.common is not None
        single_token = len(tokens) <= 1
        matches: list[int] = []
        ambiguous: list[int] = []
        for hwnd, title, raw_pid, cls in self._visible_windows():
            if cls in self._SHELL_WINDOW_CLASSES:
                continue
            pid, pname, frame_hosted = self._resolve_window_owner(
                hwnd, raw_pid, cls, proc_names
            )
            title_norm = normalize_app_name(title)
            strength = self._title_match_strength(title_norm, display_norm, tokens)
            if frame_hosted and not pid:
                # Unconfirmed AFH-hosted window: never claim an ownership match.
                if strength is not None and not (generic and strength != "phrase"):
                    ambiguous.append(hwnd)
                continue
            if pid <= 0:
                continue
            process_match = False
            if pid in aumid_pids:
                process_match = True
            elif self._process_aumid_matches(pid, resolved):
                process_match = True
            elif pname:
                if pname in exact_names:
                    process_match = True
                elif wildcard_patterns and any(
                    fnmatch.fnmatch(pname, pat) for pat in wildcard_patterns
                ):
                    process_match = True
                elif not patterns and pid in pids:
                    stem = _compact(Path(pname).stem)
                    process_match = bool(stem and stem in compact_tokens)
            elif pid in pids and not patterns:
                process_match = True
            if process_match:
                matches.append(hwnd)
                continue
            if strength is None:
                continue
            if generic:
                if strength == "phrase" or (known_spec and strength == "full_token"):
                    matches.append(hwnd)
                continue
            if single_token and not known_spec:
                stem = _compact(Path(pname).stem) if pname else ""
                process_confirmed = bool(
                    stem and stem in compact_tokens
                ) or pname in exact_names
                if process_confirmed:
                    matches.append(hwnd)
                else:
                    ambiguous.append(hwnd)
                continue
            matches.append(hwnd)
        self._last_window_match_ambiguous = ambiguous
        return matches

    def _pick_focus_hwnd(self, hwnds: list[int]) -> int | None:
        ordered = [int(h) for h in hwnds]
        if not ordered:
            return None
        if len(ordered) == 1 or psutil is None:
            return ordered[0]
        pid_by_hwnd: dict[int, int] = {}
        for hwnd, _title, pid, _cls in self._visible_windows():
            pid_by_hwnd[int(hwnd)] = int(pid)
        best = ordered[0]
        best_created = -1.0
        found_any = False
        for hwnd in ordered:
            pid = pid_by_hwnd.get(hwnd)
            if pid is None:
                continue
            try:
                created = float(psutil.Process(pid).create_time())
            except Exception:
                continue
            found_any = True
            if created > best_created:
                best_created = created
                best = hwnd
        return best if found_any else ordered[0]

    @staticmethod
    def _focus_window(hwnd: int, *, retries: int = 2) -> bool:
        if os.name != "nt":
            return False
        try:
            user32 = ctypes.windll.user32
            kernel32 = ctypes.windll.kernel32
            _apply_win32_prototypes(user32, _WIN32_FOCUS_USER32_PROTOTYPES)
            _apply_win32_prototypes(kernel32, _WIN32_FOCUS_KERNEL32_PROTOTYPES)
            if not user32.IsWindow(hwnd):
                return False
        except Exception:
            return False
        try:
            user32.ShowWindow(hwnd, 9)  # SW_RESTORE
            if user32.SetForegroundWindow(hwnd):
                return True
        except Exception:
            pass
        for _attempt in range(max(1, retries)):
            try:
                current_tid = int(kernel32.GetCurrentThreadId())
                fg_hwnd = user32.GetForegroundWindow()
                fg_tid = 0
                if fg_hwnd:
                    buf = ctypes.c_ulong(0)
                    fg_tid = int(user32.GetWindowThreadProcessId(fg_hwnd, ctypes.byref(buf)))
                target_buf = ctypes.c_ulong(0)
                target_tid = int(user32.GetWindowThreadProcessId(hwnd, ctypes.byref(target_buf)))
                attached: list[int] = []
                for tid in (fg_tid, target_tid):
                    if tid and tid != current_tid and tid not in attached:
                        try:
                            if user32.AttachThreadInput(current_tid, tid, True):
                                attached.append(tid)
                        except Exception:
                            pass
                try:
                    try:
                        user32.AllowSetForegroundWindow(0xFFFFFFFF)
                    except Exception:
                        pass
                    user32.ShowWindow(hwnd, 6)  # SW_MINIMIZE
                    user32.ShowWindow(hwnd, 9)  # SW_RESTORE
                    if user32.SetForegroundWindow(hwnd):
                        return True
                    try:
                        if int(user32.GetForegroundWindow()) == int(hwnd):
                            return True
                    except Exception:
                        pass
                    try:
                        if user32.BringWindowToTop(hwnd) and int(user32.GetForegroundWindow()) == int(hwnd):
                            return True
                    except Exception:
                        pass
                finally:
                    for tid in attached:
                        try:
                            user32.AttachThreadInput(current_tid, tid, False)
                        except Exception:
                            pass
            except Exception:
                continue
        return False

    def _launch_resolved(self, resolved: ResolvedApp):
        if resolved.common is not None:
            return self._launch_common(resolved.common)
        shortcut = resolved.shortcut
        app_id = shortcut.app_id if shortcut is not None else None
        path = shortcut.path if shortcut is not None else None
        kind = resolved.kind or app_resolver.WIN32
        if kind in (app_resolver.PACKAGED, app_resolver.WIN32) and app_id and (
            path is None or kind == app_resolver.PACKAGED
        ):
            subprocess.Popen(
                ["explorer.exe", f"shell:AppsFolder\\{app_id}"], close_fds=True
            )
            return _LAUNCH_REQUESTED
        if kind == app_resolver.SHELL:
            target = resolved.launch_target or app_id or ""
            if not target:
                raise RuntimeError(f"No shell target for {resolved.display_name}")
            subprocess.Popen(["explorer.exe", target], close_fds=True)
            return _LAUNCH_REQUESTED
        if kind == app_resolver.PROTOCOL:
            target = resolved.launch_target or app_id or ""
            if not target:
                raise RuntimeError(f"No protocol target for {resolved.display_name}")
            self._startfile(target)
            return _LAUNCH_REQUESTED
        if path is not None:
            self._startfile(str(path))
            return _LAUNCH_REQUESTED
        if app_id:
            subprocess.Popen(
                ["explorer.exe", f"shell:AppsFolder\\{app_id}"], close_fds=True
            )
            return _LAUNCH_REQUESTED
        if resolved.launch_target:
            self._startfile(resolved.launch_target)
            return _LAUNCH_REQUESTED
        raise RuntimeError(f"No launch target for {resolved.display_name}")

    def _verification_title_matches(
        self,
        resolved: ResolvedApp,
        target: str,
        title_norm: str,
        *,
        pid: int = 0,
        pname: str = "",
        patterns: tuple[str, ...] = (),
        aumid_pids: set[int] | None = None,
        matching_pids: set[int] | None = None,
        allow_title_only: bool = False,
    ) -> bool:
        display_norm = normalize_app_name(resolved.display_name)
        tokens = self._meaningful_tokens(target) | self._meaningful_tokens(
            resolved.display_name
        )
        strength = self._title_match_strength(title_norm, display_norm, tokens)
        if strength is None:
            return False
        generic = self._is_generic_window_target(display_norm)
        if generic and strength != "phrase":
            return False
        known_spec = resolved.common is not None
        single_token = len(tokens) <= 1
        if not single_token or known_spec:
            return True
        if allow_title_only:
            return title_norm == display_norm
        if pid and (
            pid in (aumid_pids or set())
            or pid in (matching_pids or set())
            or self._process_aumid_matches(pid, resolved)
        ):
            return True
        if pname:
            exact = {p for p in patterns if "*" not in p and "?" not in p}
            if pname in exact or any(fnmatch.fnmatch(pname, pat) for pat in patterns):
                return True
            stem = _compact(Path(pname).stem)
            compact_tokens = {
                c for c in (_compact(tok) for tok in tokens) if len(c) >= 4
            }
            if stem and stem in compact_tokens:
                return True
        return False

    def _open_verification(
        self,
        resolved: ResolvedApp,
        target: str,
        handle,
        before_pids: set[int],
        *,
        before_hwnds: set[int] | None = None,
    ) -> tuple[str, bool]:
        # Mocked/unknown launch helpers do not expose a real launch signal.
        if handle is not _LAUNCH_REQUESTED and not isinstance(handle, subprocess.Popen):
            return f"Opening {resolved.display_name}.", True
        if resolved.kind == app_resolver.SHELL:
            deadline = time.monotonic() + 8.0
            while time.monotonic() < deadline:
                for hwnd, title, _pid, _cls in self._visible_windows():
                    if before_hwnds and hwnd in before_hwnds:
                        continue
                    title_norm = normalize_app_name(title)
                    if self._verification_title_matches(
                        resolved,
                        target,
                        title_norm,
                        allow_title_only=True,
                    ):
                        return f"Opened {resolved.display_name}.", True
                time.sleep(0.2)
            return (
                f"I tried to open {resolved.display_name}, but no window appeared.",
                False,
            )
        deadline = time.monotonic() + 8.0
        seen_pids: set[int] = set()
        patterns = self._expected_process_patterns(resolved)
        while time.monotonic() < deadline:
            current: set[int] = set()
            aumid_pids: set[int] = set()
            new_pids: set[int] = set()
            if psutil is not None:
                current = self._matching_app_pids(resolved, target)
                aumid_pids = self._aumid_pids_for(resolved)
                new_pids = current - before_pids
                seen_pids.update(new_pids)
                if new_pids:
                    for hwnd, _title, raw_pid, cls in self._visible_windows():
                        if before_hwnds and hwnd in before_hwnds:
                            continue
                        pid, _pname, _hosted = self._resolve_window_owner(
                            hwnd, raw_pid, cls
                        )
                        if pid and pid in new_pids:
                            return (
                                f"Opened {resolved.display_name}.{self._heuristic_note(resolved)}",
                                True,
                            )
            for hwnd, title, raw_pid, cls in self._visible_windows():
                if before_hwnds and hwnd in before_hwnds:
                    continue
                pid, pname, frame_hosted = self._resolve_window_owner(
                    hwnd, raw_pid, cls
                )
                if frame_hosted and not pid:
                    continue
                title_norm = normalize_app_name(title)
                if self._verification_title_matches(
                    resolved,
                    target,
                    title_norm,
                    pid=pid,
                    pname=pname,
                    patterns=patterns,
                    aumid_pids=aumid_pids,
                    matching_pids=current,
                ):
                    return (
                        f"Opened {resolved.display_name}.{self._heuristic_note(resolved)}",
                        True,
                    )
            if psutil is not None and seen_pids and not current:
                return (
                    f"{resolved.display_name} started but exited before opening a window.",
                    False,
                )
            if isinstance(handle, subprocess.Popen) and handle.poll() is not None:
                if not seen_pids:
                    return (
                        f"{resolved.display_name} exited before opening a window "
                        f"(exit code {handle.returncode}).",
                        False,
                    )
            time.sleep(0.2)
        if seen_pids:
            return (
                f"{resolved.display_name} started but no window appeared within 8 seconds.",
                False,
            )
        return (
            f"I tried to open {resolved.display_name}, but no process or window appeared.",
            False,
        )

    @staticmethod
    def _startfile(target: str) -> None:
        os.startfile(target)  # type: ignore[attr-defined]  # Windows only

    def _launch_shortcut(self, shortcut: ShortcutEntry):
        if shortcut.app_id:
            try:
                subprocess.Popen(
                    ["explorer.exe", f"shell:AppsFolder\\{shortcut.app_id}"],
                    close_fds=True,
                )
            except OSError as exc:
                raise RuntimeError(f"Windows could not launch the app ({exc})") from exc
            return _LAUNCH_REQUESTED
        if shortcut.path is None:
            raise RuntimeError(f"No launch target for {shortcut.display_name}")
        try:
            self._startfile(str(shortcut.path))
        except OSError as exc:
            raise RuntimeError(f"Windows could not open the shortcut ({exc})") from exc
        return _LAUNCH_REQUESTED

    def _launch_common(self, spec: AppSpec):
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
                return _LAUNCH_REQUESTED
            if raw.lower() == "calc.exe":
                # Shell:AppsFolder alias - works even if calc.exe is not on PATH.
                try:
                    self._startfile("calc.exe")
                    return _LAUNCH_REQUESTED
                except OSError:
                    pass

        # 2) Godot is usually a portable zip with no installer/shortcut.
        if spec.locate_godot:
            shortcut = self.start_menu.find_named(spec.shortcut_names)
            if shortcut is not None:
                return self._launch_shortcut(shortcut)
            exe = self._locate_godot()
            if exe is not None:
                self._startfile(str(exe))
                return _LAUNCH_REQUESTED

        # 3) Matching Start Menu shortcut (also covers Store / PWA installs).
        shortcut = self.start_menu.find_named(spec.shortcut_names) if spec.shortcut_names else None
        if shortcut is not None:
            return self._launch_shortcut(shortcut)

        # 4) URI handler (Settings etc.).
        if spec.uri and spec.uri != "notepad.exe":
            try:
                self._startfile(spec.uri)
                return _LAUNCH_REQUESTED
            except OSError:
                pass

        # 5) Web fallback (Spotify Web, YouTube Music).
        if spec.url:
            if webbrowser.open(spec.url, new=2):
                return _LAUNCH_REQUESTED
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
    _CLOSE_GRACE_SECONDS = 3.0

    def _protected_pids(self) -> set[int]:
        protected = {os.getpid()}
        try:
            protected.add(os.getppid())
        except Exception:
            pass
        if psutil is not None:
            try:
                for parent in psutil.Process(os.getpid()).parents():
                    protected.add(parent.pid)
            except Exception:
                pass
        return protected

    @staticmethod
    def _pid_alive(proc) -> bool:
        try:
            if not proc.is_running():
                return False
            status = proc.status() if hasattr(proc, "status") else "running"
            return str(status).lower() != "zombie"
        except Exception:
            return False

    def _collect_tree(self, roots: Sequence, protected: set[int]) -> list:
        by_pid: dict[int, object] = {}
        for proc in roots:
            try:
                pid = int(proc.pid)
            except Exception:
                continue
            if pid <= 4 or pid in protected:
                continue
            by_pid[pid] = proc
            try:
                for child in proc.children(recursive=True):
                    if child.pid > 4 and child.pid not in protected:
                        by_pid[child.pid] = child
            except Exception:
                continue
        return list(by_pid.values())

    def _force_terminate_tree(self, procs: Sequence, protected: set[int]) -> bool:
        ordered = list(reversed(procs))
        for proc in ordered:
            try:
                if getattr(proc, "pid", 0) in protected:
                    continue
                if self._pid_alive(proc):
                    proc.terminate()
            except Exception:
                continue
        survivors = [p for p in procs if self._pid_alive(p)]
        if survivors and psutil is not None:
            try:
                _gone, survivors = psutil.wait_procs(survivors, timeout=1.5)
            except Exception:
                pass
        for proc in survivors:
            try:
                if self._pid_alive(proc):
                    proc.kill()
            except Exception:
                continue
        if survivors and psutil is not None:
            try:
                psutil.wait_procs(survivors, timeout=1.0)
            except Exception:
                pass
        return not any(self._pid_alive(proc) for proc in procs)

    @staticmethod
    def _is_hwnd_visible(hwnd: int) -> bool:
        try:
            return bool(ctypes.windll.user32.IsWindowVisible(hwnd))
        except Exception:
            return False

    def _close_app(self, target: str) -> tuple[str, bool]:
        """Graceful close only: WM_CLOSE, wait, verify; never force-kills."""
        if psutil is None:
            return "Closing apps needs the psutil package. Please install requirements.", False

        resolved = self.resolve_app(target)
        if resolved is None:
            return f"I couldn't find an app called {target}.", False
        name = resolved.display_name
        protected = self._protected_pids()
        windows = self._visible_windows()

        if resolved.kind == app_resolver.SHELL:
            display_norm = normalize_app_name(name)
            matches = [
                hwnd
                for hwnd, title, pid, cls in windows
                if cls not in {"Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd"}
                and (
                    normalize_app_name(title) == display_norm
                    or (display_norm and display_norm in normalize_app_name(title))
                )
            ]
            if not matches:
                return f"{name} isn't open right now.", True
            for hwnd in matches:
                self._post_close(hwnd)
            deadline = time.monotonic() + self._CLOSE_GRACE_SECONDS
            while time.monotonic() < deadline:
                if not any(self._is_hwnd_visible(hwnd) for hwnd in matches):
                    return f"Closed {name}.", True
                time.sleep(0.1)
            return (
                f"I couldn't close {name} gracefully; its window is still open.",
                False,
            )

        roots: list = []
        hwnds: list[int] = []
        only_explorer = False
        root_pids: set[int] = set()

        if resolved.common is not None and resolved.common.process_patterns:
            patterns = tuple(p.lower() for p in resolved.common.process_patterns)
            for proc in self._iter_processes():
                try:
                    pname = (proc.info.get("name") or "").lower()
                except Exception:
                    continue
                if proc.pid in protected or proc.pid <= 4:
                    continue
                if any(fnmatch.fnmatch(pname, pat) for pat in patterns):
                    roots.append(proc)
                    root_pids.add(proc.pid)
            only_explorer = patterns == ("explorer.exe",)
            for hwnd, _title, pid, cls in windows:
                if pid not in root_pids or pid in protected:
                    continue
                if only_explorer and cls != "CabinetWClass":
                    continue
                if cls in {"Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd"}:
                    continue
                hwnds.append(hwnd)
            if not roots:
                return f"{name} doesn't seem to be running.", True
        else:
            q_tokens = self._meaningful_tokens(target) | self._meaningful_tokens(name)
            title_windows = [
                (hwnd, title, pid)
                for hwnd, title, pid, cls in windows
                if pid not in protected
                and cls not in {"Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd"}
                and self._title_matches(title, q_tokens, resolved.shortcut)
            ]
            for hwnd, _title, pid in title_windows:
                hwnds.append(hwnd)
                root_pids.add(pid)
            compact_q = _compact(target)
            exe_stem = ""
            if resolved.shortcut is not None and resolved.shortcut.path is not None:
                exe_stem = _compact(resolved.shortcut.path.stem)
            for proc in self._iter_processes():
                if proc.pid in protected or proc.pid <= 4:
                    continue
                if proc.pid in root_pids:
                    roots.append(proc)
                    continue
                try:
                    pname = (proc.info.get("name") or "").lower()
                except Exception:
                    continue
                stem = _compact(Path(pname).stem)
                if stem and (stem == compact_q or (exe_stem and stem == exe_stem)):
                    roots.append(proc)
                    root_pids.add(proc.pid)
            if not roots and not hwnds:
                return f"{name} doesn't seem to be running.", True

        if only_explorer:
            signaled = sum(1 for hwnd in hwnds if self._post_close(hwnd))
            if signaled:
                return f"Closed {name}.", True
            if not hwnds:
                return f"{name} has no open folder windows to close.", True
            return f"I couldn't close {name}'s folder windows.", False

        signaled = 0
        for hwnd in hwnds:
            if self._post_close(hwnd):
                signaled += 1

        deadline = time.monotonic() + self._CLOSE_GRACE_SECONDS
        while time.monotonic() < deadline:
            if roots and not any(self._pid_alive(proc) for proc in roots):
                return f"Closed {name}.", True
            if not roots and not any(
                self._pid_alive(psutil.Process(pid)) for pid in root_pids
            ):
                return f"Closed {name}.", True
            if hwnds and signaled and not any(self._is_hwnd_visible(hwnd) for hwnd in hwnds):
                return f"Closed {name}.", True
            time.sleep(0.1)

        return (
            f"I couldn't close {name} gracefully; it's still running. "
            f"Say 'kill {target}' if you want me to force it.",
            False,
        )

    def _kill_candidates(self, target: str) -> tuple[str, str, list[int], str]:
        """Return (status, message, pids, summary) using exact name matches."""
        if psutil is None:
            return ("error", "Killing apps needs the psutil package. Please install requirements.", [], "")
        resolved = self.resolve_app(target)
        if resolved is None:
            return ("error", f"I couldn't find an app called {target}.", [], "")
        if resolved.kind == app_resolver.SHELL:
            return (
                "error",
                f"{resolved.display_name} is a shell folder, not an app process; there's nothing to kill.",
                [],
                "",
            )
        name = resolved.display_name
        protected = self._protected_pids()
        expected_names: set[str] = set()
        expected_compacts: set[str] = set()

        def expect(raw: str) -> None:
            low = (raw or "").strip().lower()
            if not low:
                return
            expected_names.add(low)
            if not low.endswith(".exe"):
                expected_names.add(low + ".exe")
            expected_compacts.add(_compact(Path(low).stem))

        for pattern in self._expected_process_patterns(resolved):
            if "*" not in pattern and "?" not in pattern:
                expect(pattern)
        if resolved.shortcut is not None and resolved.shortcut.path is not None:
            expect(resolved.shortcut.path.name)
        expect(target)
        expect(name)

        names_by_pid: dict[int, str] = {}
        proc_names: dict[int, str] = {}
        for proc in self._iter_processes():
            try:
                pname = (proc.info.get("name") or "")
            except Exception:
                continue
            if proc.pid in protected or proc.pid <= 4 or not pname:
                continue
            proc_names[int(proc.pid)] = pname
            low = pname.lower()
            stem = _compact(Path(low).stem)
            if low in expected_names or stem in expected_compacts:
                names_by_pid[proc.pid] = pname

        aumid_pids = self._aumid_pids_for(resolved)
        for pid in aumid_pids:
            if pid in protected or pid <= 4 or pid in names_by_pid:
                continue
            pname = proc_names.get(pid)
            if not pname:
                try:
                    pname = psutil.Process(pid).name()
                except Exception:
                    continue
            if (pname or "").lower() == self._FRAME_HOST_EXE:
                continue
            names_by_pid[pid] = pname or f"PID {pid}"

        display_norm = normalize_app_name(name)
        tokens = self._meaningful_tokens(target) | self._meaningful_tokens(name)
        compact_tokens = {c for c in (_compact(tok) for tok in tokens) if len(c) >= 4}
        generic = self._is_generic_window_target(display_norm)
        known_spec = resolved.common is not None
        single_token = len(tokens) <= 1
        for hwnd, title, raw_pid, cls in self._visible_windows():
            if cls in self._SHELL_WINDOW_CLASSES:
                continue
            pid, pname, frame_hosted = self._resolve_window_owner(
                hwnd, raw_pid, cls, proc_names
            )
            if frame_hosted and not pid:
                continue
            if pid <= 4 or pid in protected or pid in names_by_pid:
                continue
            if not pname:
                try:
                    pname = (psutil.Process(pid).name() or "").lower()
                except Exception:
                    continue
            if pname == self._FRAME_HOST_EXE:
                continue
            title_norm = normalize_app_name(title)
            strength = self._title_match_strength(title_norm, display_norm, tokens)
            if strength is None:
                continue
            if generic:
                qualifies = strength == "phrase"
            elif single_token and not known_spec:
                stem = _compact(Path((pname or "").lower()).stem)
                qualifies = bool(
                    (stem and stem in compact_tokens)
                    or (pname or "").lower() in expected_names
                    or (stem and stem in expected_compacts)
                    or pid in aumid_pids
                    or self._process_aumid_matches(pid, resolved)
                )
            else:
                qualifies = True
            if not qualifies:
                continue
            names_by_pid.setdefault(pid, pname or f"PID {pid}")

        if not names_by_pid:
            return ("none", f"{name} doesn't seem to be running.", [], "")
        grouped: dict[str, list[int]] = {}
        for pid, pname in names_by_pid.items():
            grouped.setdefault(pname, []).append(pid)
        summary = "; ".join(
            f"{pname} (PIDs {', '.join(str(p) for p in sorted(pids))})"
            for pname, pids in sorted(grouped.items())
        )
        if len(grouped) > 1:
            return (
                "ambiguous",
                f"I found multiple possible processes for {name}: {summary}. "
                "Please use the exact app name so I don't kill the wrong thing.",
                [],
                summary,
            )
        all_pids = sorted(names_by_pid)
        if len(all_pids) > 20:
            return (
                "ambiguous",
                f"{name} matches too many processes ({len(all_pids)}): {summary[:200]}. "
                "Refusing to kill that many at once.",
                [],
                summary,
            )
        return ("ok", "", all_pids, summary)

    def _kill_tree_snapshot(self, pids: Sequence[int]) -> tuple[str, ...]:
        labels: dict[int, str] = {}
        roots = []
        protected = self._protected_pids()
        for raw_pid in pids:
            try:
                pid = int(raw_pid)
            except Exception:
                continue
            labels[pid] = f"PID {pid}"
            if psutil is None:
                continue
            try:
                roots.append(psutil.Process(pid))
            except Exception:
                continue
        if roots and psutil is not None:
            for proc in self._collect_tree(roots, protected):
                try:
                    pid = int(proc.pid)
                except Exception:
                    continue
                name = ""
                try:
                    name = proc.name()
                except Exception:
                    info = getattr(proc, "info", None) or {}
                    name = info.get("name") or ""
                labels[pid] = f"{name} (PID {pid})" if name else f"PID {pid}"
        return tuple(labels[pid] for pid in sorted(labels))

    def _make_kill_snapshot(self, target: str, pids: Sequence[int]) -> dict:
        return {
            "target": normalize_app_name(target),
            "pids": tuple(sorted(int(p) for p in pids)),
            "tree": self._kill_tree_snapshot(pids),
        }

    def _kill_app(self, target: str) -> tuple[str, bool]:
        """Force-kill an app's process tree after explicit confirmation."""
        expected_pids = self._active_kill_pids
        pending_phrase = self._active_kill_phrase or f"kill {target}"
        pending_source = self._active_kill_source or "voice"
        self._active_kill_pids = None
        self._active_kill_phrase = ""
        self._active_kill_source = "voice"
        status, message, pids, summary = self._kill_candidates(target)
        if status != "ok":
            return message, status == "none"
        if expected_pids is not None and tuple(sorted(int(p) for p in pids)) != tuple(expected_pids):
            snapshot = self._make_kill_snapshot(target, pids)
            self._pending_kill_snapshot = snapshot
            capability = pc_capabilities.get("kill_app")
            if capability is not None:
                self._set_pending_action(capability, (target,), pending_phrase, pending_source)
            tree_text = ", ".join(snapshot["tree"]) or summary
            return (
                f"The processes for {target} changed before I could kill them; nothing was killed. "
                f"Force-kill {target} and its process tree ({tree_text})? "
                f"Say yes or 'confirm kill {target}' to confirm, or no to cancel.",
                False,
            )
        resolved = self.resolve_app(target)
        name = resolved.display_name if resolved is not None else target
        protected = self._protected_pids()
        roots = []
        for pid in pids:
            try:
                roots.append(psutil.Process(pid))
            except Exception:
                continue
        tree = self._collect_tree(roots, protected)
        if not tree:
            return f"{name} doesn't seem to be running.", True
        self._force_terminate_tree(tree, protected)
        if any(self._pid_alive(proc) for proc in tree):
            return (
                f"I couldn't kill {name}; it may be running as administrator.",
                False,
            )
        return f"Force-killed {name} and its process tree.", True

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
