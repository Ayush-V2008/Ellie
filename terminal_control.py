"""Visible terminal typing for Ellie (Stage 2).

Commands are typed into a freshly opened ``cmd`` or PowerShell window as
visible text.  Ellie never presses Enter here, so nothing is executed.  A
dangerous-command blocklist refuses requests outright even if the caller
skips the normal confirmation flow.
"""

from __future__ import annotations

import logging
import os
import re
import subprocess
import time
import unicodedata

import command_builder
import input_control

log = logging.getLogger(__name__)

VALID_TARGETS = frozenset({"cmd", "powershell"})
_TARGET_ALIASES = {
    "cmd": "cmd",
    "cmd.exe": "cmd",
    "command prompt": "cmd",
    "commandprompt": "cmd",
    "powershell": "powershell",
    "powershell.exe": "powershell",
    "power shell": "powershell",
    "ps": "powershell",
    "pwsh": "powershell",
}
_EXTRA_DANGEROUS_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\b(?:del|erase)\b", re.IGNORECASE), "file deletion (del/erase)"),
    (re.compile(r"\b(?:rd|rmdir)\b", re.IGNORECASE), "directory removal (rd/rmdir)"),
    (re.compile(r"\brm\s+", re.IGNORECASE), "file removal (rm)"),
    (re.compile(r"\bremove-item\b", re.IGNORECASE), "PowerShell Remove-Item"),
    (re.compile(r"\b(?:format|diskpart)\b", re.IGNORECASE), "disk formatting"),
    (re.compile(r"\b(?:shutdown|restart|logoff|reboot)\b", re.IGNORECASE), "system power control"),
    (re.compile(r"\btaskkill\b", re.IGNORECASE), "process termination (taskkill)"),
    (re.compile(r"\breg(?:\.exe)?\s+(?:delete|add)\b", re.IGNORECASE), "registry modification"),
    (re.compile(r"\bbcdedit\b", re.IGNORECASE), "boot configuration edit"),
    (re.compile(r"\b(?:vssadmin|wbadmin)\b", re.IGNORECASE), "backup/shadow copy modification"),
    (re.compile(r"\bcipher\s+/w\b", re.IGNORECASE), "disk wiping (cipher /w)"),
    (re.compile(r"\b(?:takeown|icacls|cacls)\b", re.IGNORECASE), "permission/ownership change"),
    (re.compile(r"\b(?:net\s+user|net\s+localgroup)\b", re.IGNORECASE), "account modification"),
    (re.compile(r"\bschtasks\b", re.IGNORECASE), "scheduled task modification"),
    (re.compile(r"\bsc(?:\.exe)?\s+(?:delete|config|stop)\b", re.IGNORECASE), "service modification"),
    (re.compile(r"\b(?:invoke-expression|iex)\b", re.IGNORECASE), "dynamic PowerShell execution"),
    (re.compile(r"\b(?:set-executionpolicy|clear-disk|format-volume)\b", re.IGNORECASE), "system policy/disk change"),
    (re.compile(r"\bnetsh\b.*\bfirewall\b", re.IGNORECASE), "firewall modification"),
    (re.compile(r"\b(?:powershell|pwsh)(?:\.exe)?\b.*\s-(?:enc|encodedcommand)\b", re.IGNORECASE),
     "encoded PowerShell execution"),
)


def normalize_target(target: str) -> str | None:
    key = " ".join(str(target or "").strip().lower().replace("_", " ").split())
    return _TARGET_ALIASES.get(key)


def dangerous_reason(command: str) -> str | None:
    """Return a short reason when ``command`` hits the dangerous blocklist."""
    text = str(command or "").strip()
    if not text:
        return None
    reason = command_builder.dangerous_reason(text)
    if reason:
        return reason
    for pattern, label in _EXTRA_DANGEROUS_PATTERNS:
        if pattern.search(text):
            return label
    return None


def is_dangerous_command(command: str) -> bool:
    return dangerous_reason(command) is not None


def _has_control_chars(text: str) -> bool:
    return any(unicodedata.category(ch) == "Cc" for ch in text)


def _launch_and_focus(target: str) -> tuple[bool, str]:
    """Open a new terminal window and focus it.  Patchable in tests."""
    if os.name != "nt":
        return False, "Terminal typing is only supported on Windows."
    executable = "cmd.exe" if target == "cmd" else "powershell.exe"
    flags = getattr(subprocess, "CREATE_NEW_CONSOLE", 0)
    try:
        subprocess.Popen([executable], creationflags=flags)
    except Exception as exc:  # noqa: BLE001
        return False, f"I couldn't open {executable}: {exc}"
    try:
        time.sleep(0.5)
        import pc_actions

        windows = pc_actions._list_windows()
        marker = "cmd" if target == "cmd" else "powershell"
        candidates = [
            hwnd
            for hwnd, title, proc in windows
            if marker in (proc or "").lower() or marker in (title or "").lower()
        ]
        if candidates:
            pc_actions._focus_window(candidates[-1])
    except Exception:  # noqa: BLE001
        log.debug("Could not focus the new terminal window", exc_info=True)
    return True, ""


def type_in_terminal(command: str, target: str = "cmd") -> tuple[str, bool]:
    """Open/focus a terminal and type ``command`` as visible text (no Enter)."""
    text = str(command or "").strip()
    if not text:
        return "There is no command to type.", False
    if len(text) > input_control.MAX_TEXT_LENGTH:
        return f"Command is too long to type (maximum {input_control.MAX_TEXT_LENGTH} characters).", False
    if _has_control_chars(text):
        return "I won't type control characters or newlines into a terminal.", False
    reason = dangerous_reason(text)
    if reason is not None:
        log.warning("TERMINAL_DANGEROUS_REFUSED reason=%s", reason)
        return f"I won't type that command: it matches my dangerous blocklist ({reason}).", False
    resolved = normalize_target(target)
    if resolved is None:
        return "Terminal target must be cmd or powershell.", False
    ok, error = _launch_and_focus(resolved)
    if not ok:
        return error, False
    typed_message, typed_ok = input_control.type_text(text)
    if not typed_ok:
        return typed_message, False
    label = "Command Prompt" if resolved == "cmd" else "PowerShell"
    log.info("TERMINAL_TYPED target=%s chars=%d enter=false", resolved, len(text))
    return (
        f"Typed the command in {label} without pressing Enter: {text}",
        True,
    )
