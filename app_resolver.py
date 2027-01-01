"""Systematic installed-app enumeration and single-resolution pipeline.

Sources: Get-StartApps, Start Menu shortcuts, registry App Paths, PATH.
Classes: packaged (UWP), win32_exe, shell_folder, protocol_handler.
Resolution order: exact StartApps -> fuzzy StartApps -> shell folders ->
Start Menu shortcuts -> App Paths -> PATH. Known specs remain the caller's
final fallback.
"""

from __future__ import annotations

import difflib
import json
import os
import re
import shutil
import subprocess
import time
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

PACKAGED = "packaged"
WIN32 = "win32_exe"
SHELL = "shell_folder"
PROTOCOL = "protocol_handler"

SHELL_FOLDERS: dict[str, tuple[str, str, str]] = {
    "recycle bin": ("Recycle Bin", "shell:RecycleBinFolder", SHELL),
    "recycle": ("Recycle Bin", "shell:RecycleBinFolder", SHELL),
    "recycle bin folder": ("Recycle Bin", "shell:RecycleBinFolder", SHELL),
    "bin": ("Recycle Bin", "shell:RecycleBinFolder", SHELL),
    "trash": ("Recycle Bin", "shell:RecycleBinFolder", SHELL),
    "this pc": ("This PC", "shell:MyComputerFolder", SHELL),
    "my computer": ("This PC", "shell:MyComputerFolder", SHELL),
    "computer": ("This PC", "shell:MyComputerFolder", SHELL),
    "downloads": ("Downloads", "shell:Downloads", SHELL),
    "downloads folder": ("Downloads", "shell:Downloads", SHELL),
    "documents": ("Documents", "shell:Personal", SHELL),
    "document": ("Documents", "shell:Personal", SHELL),
    "my documents": ("Documents", "shell:Personal", SHELL),
    "desktop": ("Desktop", "shell:Desktop", SHELL),
    "pictures": ("Pictures", "shell:Pictures", SHELL),
    "photos": ("Pictures", "shell:Pictures", SHELL),
    "music": ("Music", "shell:MyMusic", SHELL),
    "videos": ("Videos", "shell:MyVideo", SHELL),
    "settings": ("Settings", "ms-settings:", PROTOCOL),
    "windows settings": ("Settings", "ms-settings:", PROTOCOL),
    "system settings": ("Settings", "ms-settings:", PROTOCOL),
    "control panel": ("Control Panel", "shell:ControlPanelFolder", SHELL),
    "controlpanel": ("Control Panel", "shell:ControlPanelFolder", SHELL),
}

_VERSION_SUFFIX_RE = re.compile(
    r"(?:\s+v?\d+(?:\.\d+)+|\s+v\d+(?:\s+\d+)*|\s+\d+(?:\s+\d+)+)$"
)
_CACHE: dict[str, object] = {}
_CACHE_AT: dict[str, float] = {}
CACHE_TTL_SECONDS = 300.0


def clear_cache() -> None:
    _CACHE.clear()
    _CACHE_AT.clear()


def clear_start_apps_cache() -> None:
    """Clear only cached Get-StartApps enumerations (explicit refresh)."""
    for key in ("_start_apps", "_raw_start_apps"):
        _CACHE.pop(key, None)
        _CACHE_AT.pop(key, None)


def _cache_get(key: str):
    if key not in _CACHE:
        return None
    age = time.monotonic() - _CACHE_AT.get(key, 0.0)
    if age > CACHE_TTL_SECONDS:
        _CACHE.pop(key, None)
        _CACHE_AT.pop(key, None)
        return None
    return list(_CACHE[key])  # type: ignore[arg-type]


def _cache_set(key: str, value) -> None:
    _CACHE[key] = value
    _CACHE_AT[key] = time.monotonic()


def refresh_all() -> dict[str, dict[str, int]]:
    """Force-clear all app caches and rebuild enumeration counts."""
    clear_cache()
    return classify_counts()


@dataclass(frozen=True)
class ResolvedTarget:
    display_name: str
    normalized: str
    compact: str
    source: str
    kind: str
    launch_target: str
    path: Path | None = None
    app_id: str | None = None
    score: float = 1.0


def normalize(name: str) -> str:
    s = unicodedata.normalize("NFKC", name or "").lower().replace("&", " and ")
    s = re.sub(r"[^\w\s+#]", " ", s, flags=re.UNICODE).replace("_", " ")
    return re.sub(r"\s+", " ", s).strip()


def compact(name: str) -> str:
    return re.sub(r"\s+", "", normalize(name))


def _base(normalized: str) -> str:
    return _VERSION_SUFFIX_RE.sub("", normalized).strip() or normalized


def classify_app_id(app_id: str) -> str:
    value = (app_id or "").strip()
    low = value.lower()
    if not value:
        return PROTOCOL
    if "!" in value:
        return PACKAGED
    if "://" in low or low.startswith(("ms-settings:", "calculator:", "mailto:")):
        return PROTOCOL
    return WIN32


def shortcut_target(path: Path) -> str:
    return WIN32 if path.suffix.lower() == ".lnk" else PROTOCOL


def _score(query_norm: str, query_compact: str, name: str, name_compact: str) -> float:
    if not query_norm or not name:
        return 0.0
    if query_norm == name or query_compact == name_compact:
        return 1.0
    if query_norm == _base(name):
        return 1.0
    q_tokens = [t for t in query_norm.split() if t]
    n_tokens = [t for t in name.split() if t]
    best = max(
        difflib.SequenceMatcher(None, query_norm, name).ratio(),
        difflib.SequenceMatcher(None, query_compact, name_compact).ratio(),
    )
    if q_tokens and set(q_tokens).issubset(set(n_tokens)):
        best = max(best, 0.84 + 0.13 * (sum(map(len, q_tokens)) / max(1, sum(map(len, n_tokens)))))
    if n_tokens and set(n_tokens).issubset(set(q_tokens)):
        best = max(best, 0.83 + 0.13 * (sum(map(len, n_tokens)) / max(1, sum(map(len, q_tokens)))))
    return min(best, 1.0)


def _query_forms(query: str) -> tuple[str, str]:
    q = normalize(query)
    return q, compact(q)


def query_start_apps() -> list[tuple[str, str]]:
    cached = _cache_get("_start_apps")
    if cached is not None:
        return cached
    if os.name != "nt":
        return []
    script = (
        "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8; "
        "Get-StartApps | Select-Object Name,AppID | ConvertTo-Json -Compress"
    )
    try:
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=20, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception:
        return []
    raw = (proc.stdout or "").lstrip("\ufeff").strip()
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except Exception:
        return []
    if isinstance(data, dict):
        data = [data]
    results = [
        (" ".join(str(item.get("Name") or "").split()), str(item.get("AppID") or "").strip())
        for item in data
        if isinstance(item, dict) and item.get("Name") and item.get("AppID")
    ]
    _cache_set("_start_apps", results)
    return results


def default_shortcut_roots() -> list[Path]:
    roots: list[Path] = []
    seen: set[Path] = set()

    def add(path: Path) -> None:
        if path not in seen:
            seen.add(path)
            roots.append(path)

    appdata = os.environ.get("APPDATA")
    programdata = os.environ.get("PROGRAMDATA")
    if appdata:
        add(Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs")
    if programdata:
        add(Path(programdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs")
    home = Path.home()
    add(home / "Desktop")
    for env_name in ("OneDrive", "OneDriveConsumer", "OneDriveCommercial"):
        value = os.environ.get(env_name)
        if value:
            add(Path(value) / "Desktop")
    public = os.environ.get("PUBLIC")
    if public:
        add(Path(public) / "Desktop")
    return roots


def enumerate_shortcuts(roots: Iterable[Path] | None = None) -> list[ResolvedTarget]:
    cache_key = None if roots is not None else "_shortcuts"
    if cache_key:
        cached = _cache_get(cache_key)
        if cached is not None:
            return cached
    results: list[ResolvedTarget] = []
    for root in (list(roots) if roots is not None else default_shortcut_roots()):
        if not root.exists():
            continue
        try:
            for dirpath, dirnames, filenames in os.walk(root):
                dirnames[:] = [d for d in dirnames if d.lower() != "startup"]
                for filename in filenames:
                    if not filename.lower().endswith((".lnk", ".url")):
                        continue
                    path = Path(dirpath) / filename
                    display = path.stem.strip()
                    if not display:
                        continue
                    norm = normalize(display)
                    kind = shortcut_target(path)
                    results.append(
                        ResolvedTarget(
                            display, norm, compact(norm), "start_menu", kind,
                            str(path), path=path,
                        )
                    )
        except OSError:
            continue
    if cache_key:
        _cache_set(cache_key, results)
    return results


def enumerate_app_paths() -> list[ResolvedTarget]:
    cached = _cache_get("_app_paths")
    if cached is not None:
        return cached
    if os.name != "nt":
        return []
    results: list[ResolvedTarget] = []
    seen: set[str] = set()
    try:
        import winreg  # type: ignore
    except Exception:
        return []
    for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
        for view in (0, getattr(winreg, "KEY_WOW64_64KEY", 0)):
            keypath = r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths"
            try:
                root = winreg.OpenKey(hive, keypath, 0, winreg.KEY_READ | view)
            except OSError:
                continue
            with root:
                index = 0
                while True:
                    try:
                        exe_name = winreg.EnumKey(root, index)
                    except OSError:
                        break
                    index += 1
                    try:
                        with winreg.OpenKey(root, exe_name) as app_key:
                            value, _kind = winreg.QueryValueEx(app_key, "")
                    except OSError:
                        continue
                    exe_path = Path(os.path.expandvars(str(value).strip().strip('"')))
                    if not exe_path.is_file():
                        continue
                    display = exe_path.stem or Path(exe_name).stem
                    key = display.lower()
                    if key in seen:
                        continue
                    seen.add(key)
                    norm = normalize(display)
                    results.append(
                        ResolvedTarget(
                            display, norm, compact(norm), "app_paths", WIN32,
                            str(exe_path), path=exe_path,
                        )
                    )
    _cache_set("_app_paths", results)
    return results


def enumerate_path_apps() -> list[ResolvedTarget]:
    cached = _cache_get("_path_apps")
    if cached is not None:
        return cached
    results: list[ResolvedTarget] = []
    seen: set[str] = set()
    for raw in os.environ.get("PATH", "").split(os.pathsep):
        directory = raw.strip().strip('"')
        if not directory or not os.path.isdir(directory):
            continue
        try:
            for entry in os.scandir(directory):
                if not entry.is_file() or not entry.name.lower().endswith(".exe"):
                    continue
                key = entry.name.lower()
                if key in seen:
                    continue
                seen.add(key)
                display = Path(entry.name).stem
                norm = normalize(display)
                results.append(
                    ResolvedTarget(
                        display, norm, compact(norm), "path", WIN32,
                        entry.path, path=Path(entry.path),
                    )
                )
        except OSError:
            continue
    _cache_set("_path_apps", results)
    return results


def _best(entries: Iterable[ResolvedTarget], query: str, threshold: float) -> ResolvedTarget | None:
    q_norm, q_compact = _query_forms(query)
    if not q_norm:
        return None
    best: ResolvedTarget | None = None
    best_score = 0.0
    for indexed in entries:
        score = _score(q_norm, q_compact, indexed.normalized, indexed.compact)
        if score > best_score + 1e-9:
            best = indexed
            best_score = score
    if best is not None and best_score >= threshold:
        return ResolvedTarget(
            best.display_name, best.normalized, best.compact, best.source,
            best.kind, best.launch_target, best.path, best.app_id, best_score,
        )
    return None


def _exact(entries: Iterable[ResolvedTarget], query: str) -> ResolvedTarget | None:
    q_norm, q_compact = _query_forms(query)
    for entry in entries:
        if entry.normalized == q_norm or entry.compact == q_compact or _base(entry.normalized) == q_norm:
            return entry
    return None


def resolve_shell_folder(query: str) -> ResolvedTarget | None:
    q_norm, q_compact = _query_forms(query)
    for alias, (display, target, kind) in SHELL_FOLDERS.items():
        if alias == q_norm or compact(alias) == q_compact:
            norm = normalize(display)
            return ResolvedTarget(display, norm, compact(norm), "shell_folder", kind, target)
    best: tuple[float, str] | None = None
    for alias in SHELL_FOLDERS:
        score = difflib.SequenceMatcher(None, q_norm, alias).ratio()
        if score >= 0.86 and (best is None or score > best[0]):
            best = (score, alias)
    if best is not None:
        display, target, kind = SHELL_FOLDERS[best[1]]
        norm = normalize(display)
        return ResolvedTarget(display, norm, compact(norm), "shell_folder", kind, target, score=best[0])
    return None


def _from_index_entry(entry) -> ResolvedTarget:
    app_id = getattr(entry, "app_id", None)
    path = getattr(entry, "path", None)
    if getattr(entry, "source", "") == "start_apps" and app_id:
        kind = classify_app_id(app_id)
        launch = (
            f"shell:AppsFolder\\{app_id}" if kind in (PACKAGED, WIN32) else app_id
        )
        return ResolvedTarget(
            entry.display_name, entry.normalized, entry.compact, "start_apps",
            kind, launch, path=None, app_id=app_id,
        )
    if path is not None:
        kind = shortcut_target(Path(path))
        return ResolvedTarget(
            entry.display_name, entry.normalized, entry.compact,
            getattr(entry, "source", "start_menu"), kind, str(path),
            path=Path(path), app_id=app_id,
        )
    # Unknown custom StartApps-like entry without path.
    return ResolvedTarget(
        entry.display_name, entry.normalized, entry.compact,
        getattr(entry, "source", "start_menu"), WIN32, str(app_id or entry.display_name),
        app_id=app_id,
    )


def resolve(query: str, start_menu=None, *, include_system: bool = True) -> ResolvedTarget | None:
    entries = [_from_index_entry(e) for e in (start_menu.entries if start_menu is not None else [])]
    start_apps = [e for e in entries if e.source == "start_apps"]
    if include_system and start_menu is not None and not getattr(start_menu, "_custom_roots", False):
        start_apps = _raw_start_apps()
    shortcuts = [e for e in entries if e.source != "start_apps"]

    # 1 exact StartApps
    hit = _exact(start_apps, query)
    if hit is not None:
        return hit
    # 2 fuzzy StartApps
    hit = _best(start_apps, query, 0.72)
    if hit is not None:
        return hit
    # 3 shell folder map
    hit = resolve_shell_folder(query)
    if hit is not None:
        return hit
    # 4 Start Menu shortcuts (Win32/protocol entries)
    hit = _exact(shortcuts, query)
    if hit is not None:
        return hit
    hit = _best(shortcuts, query, 0.76)
    if hit is not None:
        return hit
    if include_system:
        # 5 registry App Paths
        app_paths = enumerate_app_paths()
        hit = _exact(app_paths, query)
        if hit is not None:
            return hit
        hit = _best(app_paths, query, 0.78)
        if hit is not None:
            return hit
        # 6 PATH executables
        path_apps = enumerate_path_apps()
        hit = _exact(path_apps, query)
        if hit is not None:
            return hit
        hit = _best(path_apps, query, 0.82)
        if hit is not None:
            return hit
    return None


def classify_counts() -> dict[str, dict[str, int]]:
    """Counts per source and class for reporting (no windows opened)."""
    counts: dict[str, dict[str, int]] = {}

    def bump(source: str, kind: str, n: int = 1) -> None:
        counts.setdefault(source, {})
        counts[source][kind] = counts[source].get(kind, 0) + n

    for _name, app_id in query_start_apps():
        bump("start_apps", classify_app_id(app_id))
    for entry in enumerate_shortcuts():
        bump("start_menu_shortcuts", entry.kind)
    for entry in enumerate_app_paths():
        bump("app_paths", entry.kind)
    for entry in enumerate_path_apps():
        bump("path", entry.kind)
    for _alias, (_display, _target, kind) in SHELL_FOLDERS.items():
        pass
    shell_unique = {}
    for _alias, (display, target, kind) in SHELL_FOLDERS.items():
        shell_unique[display] = kind
    for kind in shell_unique.values():
        bump("shell_folders", kind)
    return counts


def _raw_start_apps() -> list[ResolvedTarget]:
    cached = _cache_get("_raw_start_apps")
    if cached is not None:
        return cached
    results: list[ResolvedTarget] = []
    for name, app_id in query_start_apps():
        kind = classify_app_id(app_id)
        launch = f"shell:AppsFolder\\{app_id}" if kind in (PACKAGED, WIN32) else app_id
        norm = normalize(name)
        results.append(
            ResolvedTarget(
                " ".join(name.split()), norm, compact(norm), "start_apps",
                kind, launch, app_id=app_id,
            )
        )
    _cache_set("_raw_start_apps", results)
    return results


def batch_test_start_apps(start_menu, *, include_system: bool = True) -> tuple[int, list[str]]:
    """Resolve every Get-StartApps entry without launching anything."""
    if include_system and start_menu is not None and not getattr(start_menu, "_custom_roots", False):
        entries = _raw_start_apps()
    else:
        entries = [
            _from_index_entry(e)
            for e in start_menu.entries
            if getattr(e, "source", "") == "start_apps"
        ]
    unresolved: list[str] = []
    for entry in entries:
        result = resolve(entry.display_name, start_menu, include_system=include_system)
        if result is None or not (result.launch_target or result.app_id or result.path):
            unresolved.append(entry.display_name)
    return len(entries), unresolved
