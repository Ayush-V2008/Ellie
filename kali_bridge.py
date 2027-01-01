"""Safe WSL Kali bridge for Ellie's command builder.

Only ``safe`` tier commands run automatically.  ``confirm`` commands return a
preview and require an explicit ``confirmed=True`` call (after the user says
yes / "confirm run").  ``dangerous`` commands, and anything matching the
command_builder blocklist, never run.

Every execution attempt (run / blocked / awaiting confirmation / unavailable)
is appended to ``data/action_log.jsonl``.
"""

from __future__ import annotations

import json
import logging
import re
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import command_builder
import config

log = logging.getLogger(__name__)

DEFAULT_WSL_DISTRO = "kali-linux"
ACTION_LOG_PATH = Path(config.BASE_DIR) / "data" / "action_log.jsonl"

_log_lock = threading.Lock()

_KALI_NAME_RE = re.compile(r"(?im)^\s*\*?\s*(kali[\w.-]*)")


def preview_text(command: str) -> str:
    """Exact confirmation prompt used by the assistant."""
    return (
        f"I can run: {command}. Say yes or 'confirm run' to execute, or no to cancel."
    )


def _as_text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, (bytes, bytearray)):
        raw = bytes(value)
        if b"\x00" in raw:
            try:
                return raw.decode("utf-16-le", errors="replace").replace("\x00", "")
            except Exception:  # noqa: BLE001 - decode fallback below
                pass
        return raw.decode("utf-8", errors="replace")
    return str(value)


def _find_kali_distro(listing_text: str) -> str | None:
    match = _KALI_NAME_RE.search(listing_text or "")
    if match:
        return match.group(1)
    if DEFAULT_WSL_DISTRO in (listing_text or "").lower():
        return DEFAULT_WSL_DISTRO
    return None


def detect_kali(distro: str = DEFAULT_WSL_DISTRO, timeout: float = 10.0) -> bool:
    """Return True when WSL lists Kali and ``wsl -d <kali> -- echo ok`` works."""
    try:
        listing = subprocess.run(
            ["wsl", "-l", "-v"],
            capture_output=True,
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError):
        return False

    if getattr(listing, "returncode", 1) not in (0, None):
        return False
    listing_text = _as_text(getattr(listing, "stdout", "")) + _as_text(
        getattr(listing, "stderr", "")
    )
    found = _find_kali_distro(listing_text)
    if not found:
        return False
    target_distro = distro if distro else found
    if "kali" not in target_distro.lower():
        target_distro = found

    try:
        probe = subprocess.run(
            ["wsl", "-d", target_distro, "--", "echo", "ok"],
            capture_output=True,
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    if getattr(probe, "returncode", 1) != 0:
        return False
    probe_text = (
        _as_text(getattr(probe, "stdout", "")) + _as_text(getattr(probe, "stderr", ""))
    )
    return "ok" in probe_text.lower()


def _log_entry(entry: dict) -> None:
    payload = {
        "time": datetime.now(timezone.utc).isoformat(),
        "action": "kali_command",
        **entry,
    }
    log.info(
        "KALI_COMMAND command=%r target=%r tier=%s result=%s returncode=%s",
        entry.get("command"),
        entry.get("target"),
        entry.get("tier"),
        entry.get("result"),
        entry.get("returncode"),
    )
    try:
        path = Path(ACTION_LOG_PATH)
        path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(payload, ensure_ascii=False) + "\n"
        with _log_lock:
            with path.open("a", encoding="utf-8", newline="\n") as fh:
                fh.write(line)
    except Exception as exc:  # noqa: BLE001 - logging must never break a command
        log.warning("KALI_LOG write failed path=%s error=%s", ACTION_LOG_PATH, exc)


def run_command(
    command: str,
    tier: str = command_builder.SAFE,
    target: str = "",
    timeout: int = 30,
    *,
    confirmed: bool = False,
    distro: str = DEFAULT_WSL_DISTRO,
) -> dict:
    """Run (or preview/block) *command* in WSL Kali and return a result dict."""
    cmd = str(command or "").strip()
    tier_name = str(tier or command_builder.SAFE).strip().lower()
    target_text = str(target or "")
    preview = preview_text(cmd) if cmd else ""

    def make_result(**overrides) -> dict:
        base = {
            "command": cmd,
            "tier": tier_name,
            "target": target_text,
            "executed": False,
            "ok": False,
            "allowed": True,
            "requires_confirmation": False,
            "returncode": None,
            "stdout": "",
            "stderr": "",
            "timed_out": False,
            "preview": preview,
            "reason": "",
            "duration_ms": 0,
        }
        base.update(overrides)
        return base

    if not cmd:
        reason = "no command given"
        _log_entry(
            {
                "command": cmd,
                "tier": tier_name,
                "target": target_text,
                "result": "error",
                "reason": reason,
            }
        )
        return make_result(allowed=False, reason=reason)

    danger = command_builder.dangerous_reason(cmd)
    if danger or tier_name == command_builder.DANGEROUS:
        reason = (
            f"blocked dangerous command ({danger})"
            if danger
            else "dangerous tier commands are never executed"
        )
        _log_entry(
            {
                "command": cmd,
                "tier": tier_name,
                "target": target_text,
                "result": "blocked",
                "reason": reason,
            }
        )
        return make_result(allowed=False, reason=reason)

    if tier_name not in {command_builder.SAFE, command_builder.CONFIRM}:
        reason = f"unknown tier {tier_name!r}; refusing to execute"
        _log_entry(
            {
                "command": cmd,
                "tier": tier_name,
                "target": target_text,
                "result": "blocked",
                "reason": reason,
            }
        )
        return make_result(allowed=False, reason=reason)

    if tier_name == command_builder.CONFIRM and not confirmed:
        _log_entry(
            {
                "command": cmd,
                "tier": tier_name,
                "target": target_text,
                "result": "confirm_pending",
            }
        )
        return make_result(requires_confirmation=True, reason="confirmation required")

    if not detect_kali(distro):
        reason = f"WSL Kali ({distro}) is not available"
        _log_entry(
            {
                "command": cmd,
                "tier": tier_name,
                "target": target_text,
                "result": "unavailable",
                "reason": reason,
            }
        )
        return make_result(reason=reason)

    args = ["wsl", "-d", distro, "--", "bash", "-lc", cmd]
    started = time.perf_counter()
    stdout = ""
    stderr = ""
    returncode: int | None = None
    timed_out = False
    executed = False

    try:
        proc = subprocess.run(args, capture_output=True, timeout=timeout)
        executed = True
        returncode = getattr(proc, "returncode", None)
        stdout = _as_text(getattr(proc, "stdout", ""))
        stderr = _as_text(getattr(proc, "stderr", ""))
    except subprocess.TimeoutExpired as exc:
        executed = True
        timed_out = True
        stdout = _as_text(getattr(exc, "stdout", ""))
        stderr = _as_text(getattr(exc, "stderr", ""))
    except (OSError, subprocess.SubprocessError) as exc:
        executed = False
        stderr = str(exc)
    duration_ms = int((time.perf_counter() - started) * 1000)

    if timed_out:
        result_name = "timeout"
        ok = False
        reason = f"command timed out after {timeout} seconds"
    elif not executed:
        result_name = "error"
        ok = False
        reason = stderr or "failed to start WSL Kali"
    elif returncode == 0:
        result_name = "ok"
        ok = True
        reason = ""
    else:
        result_name = "failed"
        ok = False
        reason = stderr.strip() or f"exit code {returncode}"

    _log_entry(
        {
            "command": cmd,
            "tier": tier_name,
            "target": target_text,
            "result": result_name,
            "returncode": returncode,
            "timed_out": timed_out,
            "duration_ms": duration_ms,
            "stdout": stdout[:1000],
            "stderr": stderr[:1000],
            "reason": reason,
        }
    )
    return make_result(
        executed=executed,
        ok=ok,
        returncode=returncode,
        stdout=stdout,
        stderr=stderr,
        timed_out=timed_out,
        reason=reason,
        duration_ms=duration_ms,
    )
