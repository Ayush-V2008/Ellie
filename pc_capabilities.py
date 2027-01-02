"""Single capability registry for Ellie's PC-control actions.

Every entry declares its name, trigger phrases, tier, handler and confirm
text. Voice and typed chat both reach these entries through the same
LocalCommandHandler.handle path; subclasses only add execution helpers.
"""

from __future__ import annotations

import json
import logging
import re
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import config

log = logging.getLogger("pc_actions")

ACTION_LOG_PATH = Path(config.BASE_DIR) / "data" / "action_log.jsonl"
_log_lock = threading.Lock()

SAFE = "safe"
CONFIRM = "confirm"
DANGEROUS = "dangerous"

# Power actions always require their explicit confirmation phrase, but they do
# not depend on the PC Control gate being ON.
POWER_GATE_EXEMPT_KEYS = frozenset(
    {"shutdown_pc", "restart_pc", "lock_pc", "sleep_pc"}
)


def gate_exempt(key: str) -> bool:
    return key in POWER_GATE_EXEMPT_KEYS

GENERIC_YES = frozenset(
    {"yes", "yeah", "yep", "sure", "confirm", "do it", "yes please", "ok", "okay"}
)
GENERIC_NO = frozenset(
    {"no", "nope", "cancel", "stop", "dont", "do not", "never mind", "nevermind"}
)


@dataclass(frozen=True)
class ActionCapability:
    key: str
    name: str
    tier: str
    handler: str
    confirm_text: str
    phrases: tuple[str, ...]
    match: Callable[[Any, str, str], Any]
    confirm_phrases: tuple[str, ...] = ()
    cancel_text: str = "Okay, cancelled."
    description: str = ""


def _flat(text: str) -> str:
    cleaned = re.sub(r"[^\w\s]+", " ", (text or "").lower())
    return " ".join(cleaned.split())


def canonical_control_flat(flat: str) -> str:
    """Normalize common STT near-misses for power/control phrases."""
    value = " ".join((flat or "").lower().split())
    value = re.sub(r"^(?:and|in|um|uh)\s+form\b", "confirm", value)
    value = re.sub(r"\b(?:set|sit|sat|shot|shoot|shed)\s+down\b", "shutdown", value)
    value = re.sub(r"\bshut\s+down\b", "shutdown", value)
    value = re.sub(r"\bconfirm\s+shut\s*down\b", "confirm shutdown", value)
    value = re.sub(r"\b(?:re|we)\s+start\b", "restart", value)
    return " ".join(value.split())


def _website(handler, text, flat):
    import pc_actions

    url = pc_actions.parse_website(text)
    return (url, url) if url is not None else None


def _refresh_apps(handler, text, flat):
    if flat in {"refresh apps", "refresh app list", "reload apps", "reload app list"}:
        return ()
    return None


def _scroll(handler, text, flat):
    import pc_actions

    parsed = pc_actions.parse_scroll(text)
    return parsed if parsed is not None else None


def _switch(handler, text, flat):
    import pc_actions

    target = pc_actions.parse_switch(text)
    return (target,) if target is not None else None


_BATTERY_RE = re.compile(
    r"(?:what(?:s| is)?(?: my| the)? battery(?: percentage| level| percent| status)?|"
    r"battery(?: percentage| level| percent| status| check)?|"
    r"how much battery(?: is left| left)?|check battery)"
)
_LOCK_RE = re.compile(r"(?:lock(?: my| the)? (?:pc|computer|screen|laptop|windows)|lock pc|lock screen)")
_SHUTDOWN_RE = re.compile(
    r"(?:shut\s*down(?:\s+(?:(?:the|my|this)\s+)?(?:pc|computer|laptop|system|windows))?|"
    r"(?:power\s+off|turn\s+off)\s+(?:(?:the|my|this)\s+)?(?:pc|computer|laptop|system|windows))"
)
_RESTART_RE = re.compile(r"(?:(?:restart|reboot)(?:\s+(?:(?:the|my|this)\s+)?(?:pc|computer|laptop|system|windows))?)")
_SLEEP_RE = re.compile(
    r"(?:go\s+to\s+sleep|sleep(?:\s+(?:(?:the|my|this)\s+)?(?:pc|computer|laptop|system|windows))?|"
    r"put\s+(?:(?:the|my|this)\s+)?(?:pc|computer|laptop|system|windows)\s+to\s+sleep)"
)
_HIBERNATE_RE = re.compile(
    r"(?:hibernate(?:\s+(?:(?:the|my|this)\s+)?(?:pc|computer|laptop|system|windows))?)"
)
_POWER_SAVER_RE = re.compile(
    r"(?:(?:turn\s+on|enable|activate|switch\s+to|start)\s+(?:the\s+)?)?"
    r"(?:power|battery)\s+saver(?:\s+mode)?(?:\s+on)?"
)
_SCREENSHOT_PHRASES = frozenset(
    {
        "screenshot", "screen shot", "take screenshot", "take a screenshot",
        "click screenshot", "click a screenshot", "take screenshot of screen",
        "take a screenshot of the screen", "capture screen", "capture the screen",
        "capture screenshot", "capture a screenshot", "grab screenshot",
    }
)
_PERMANENT_DELETE_RE = re.compile(
    r"^(?:(?:permanently|permanent|force|forcibly|hard|shift)\s+delete(?:\s+(?:the\s+)?(.+))?|"
    r"delete\s+(?:the\s+)?(.+?)\s+(?:permanently|permanent|forever|for good)|"
    r"(?:permanently|permanent|force|forcibly|hard|shift)\s+(?:remove|erase)(?:\s+(?:the\s+)?(.+))?|"
    r"(?:remove|erase)\s+(?:the\s+)?(.+?)\s+(?:permanently|permanent|forever|for good))\s*$"
)


def _battery(handler, text, flat):
    return () if _BATTERY_RE.fullmatch(flat) else None


def _lock(handler, text, flat):
    return () if _LOCK_RE.fullmatch(flat) else None


def _shutdown(handler, text, flat):
    return () if _SHUTDOWN_RE.fullmatch(canonical_control_flat(flat)) else None


def _restart(handler, text, flat):
    return () if _RESTART_RE.fullmatch(canonical_control_flat(flat)) else None


def _sleep(handler, text, flat):
    return ("sleep",) if _SLEEP_RE.fullmatch(canonical_control_flat(flat)) else None


def _hibernate(handler, text, flat):
    return ("hibernate",) if _HIBERNATE_RE.fullmatch(canonical_control_flat(flat)) else None


def _power_saver(handler, text, flat):
    return () if _POWER_SAVER_RE.fullmatch(flat) else None


def _brightness(handler, text, flat):
    intent = handler._brightness_intent(flat)
    return (intent[0], intent[1]) if intent is not None else None


def _volume(handler, text, flat):
    intent = handler._volume_intent(flat)
    if not intent:
        return None
    if intent.startswith("set:"):
        try:
            value = int(intent.split(":", 1)[1])
        except ValueError:
            value = None
        return ("set", value)
    return (intent, None)


def _media(handler, text, flat):
    intent = handler._media_intent(flat)
    return (intent,) if intent is not None else None


def _type(handler, text, flat):
    payload = handler._type_intent(text)
    return (payload,) if payload is not None else None


def _click(handler, text, flat):
    intent = handler._click_intent(flat)
    return (intent,) if intent is not None else None


def _keys(handler, text, flat):
    tokens = handler._keys_intent(flat)
    return (tokens,) if tokens is not None else None


def _screenshot(handler, text, flat):
    return () if flat in _SCREENSHOT_PHRASES else None


def _youtube(handler, text, flat):
    query = handler._youtube_query(text)
    return ("youtube", query) if query is not None else None


def _google(handler, text, flat):
    query = handler._google_query(text)
    return ("google", query) if query is not None else None


def _permanent_delete(handler, text, flat):
    match = _PERMANENT_DELETE_RE.match(flat)
    if not match:
        return None
    target = next((group for group in match.groups() if group), "") or "that"
    return (target.strip(),)


def _close(handler, text, flat):
    target = handler._match_target(text, close=True)
    return (target,) if target is not None else None


def _kill(handler, text, flat):
    target = handler._match_kill_target(text)
    return (target,) if target is not None else None


def _delete(handler, text, flat):
    target = handler._match_delete_target(text)
    return (target,) if target is not None else None


def _open(handler, text, flat):
    target = handler._match_target(text, close=False)
    return (target,) if target is not None else None


def _move_mouse(handler, text, flat):
    import pc_actions

    parsed = pc_actions.parse_move_mouse(text)
    return parsed if parsed is not None else None


def _open_site(handler, text, flat):
    import pc_actions

    url = pc_actions.parse_open_site(text)
    return (url,) if url is not None else None


def _terminal_type(handler, text, flat):
    import pc_actions

    parsed = pc_actions.parse_terminal_type(text)
    return parsed if parsed is not None else None


def _hotkey(handler, text, flat):
    import pc_actions

    combo = pc_actions.parse_hotkey(text)
    return (combo,) if combo is not None else None


def _input_scroll(handler, text, flat):
    import pc_actions

    amount = pc_actions.parse_input_scroll(text)
    return (amount,) if amount is not None else None


def _engine_search(handler, text, flat):
    import pc_actions

    parsed = pc_actions.parse_engine_search(text)
    return parsed if parsed is not None else None


def _mouse_click(handler, text, flat):
    import pc_actions

    button = pc_actions.parse_mouse_click(text)
    return (button,) if button is not None else None


REGISTRY: tuple[ActionCapability, ...] = (
    ActionCapability("refresh_apps", "refresh apps", SAFE, "_refresh_apps",
                     "", ("refresh apps", "reload apps"), _refresh_apps),
    ActionCapability("move_mouse", "move mouse", SAFE, "input_control.move_mouse",
                     "", ("move mouse to 1 1",), _move_mouse),
    ActionCapability("open_site", "open site", SAFE, "browser_control.open_url",
                     "", ("open site example.com",), _open_site),
    ActionCapability("open_website", "open website", SAFE, "pc_actions._open_url",
                     "", ("open website github", "visit example.com"), _website),
    ActionCapability("input_scroll", "scroll notches", SAFE, "input_control.scroll",
                     "", ("scroll 5", "scroll down 3"), _input_scroll),
    ActionCapability("scroll", "scroll", SAFE, "pc_actions._scroll",
                     "", ("scroll down",), _scroll),
    ActionCapability("switch_window", "switch window / alt-tab", SAFE, "pc_actions._switch_window",
                     "", ("switch to notepad", "alt tab"), _switch),
    ActionCapability("battery", "battery status", SAFE, "_battery_status",
                     "", ("battery status",), _battery),
    ActionCapability("lock_pc", "lock PC", DANGEROUS, "_lock_pc",
                     "Lock the PC now? Say 'confirm lock' to proceed, or no to cancel.",
                     ("lock pc",), _lock,
                     confirm_phrases=("confirm lock", "yes lock", "lock confirmed"),
                     cancel_text="Okay, lock cancelled."),
    ActionCapability("shutdown_pc", "shut down PC", DANGEROUS, "_shutdown_pc",
                     "Shut down the PC now? Say 'confirm shutdown' to proceed, or no to cancel.",
                     ("shut down the pc",), _shutdown,
                     confirm_phrases=("confirm shutdown", "yes shut down", "yes shutdown",
                                      "shutdown confirmed", "confirm shut down"),
                     cancel_text="Okay, shutdown cancelled."),
    ActionCapability("restart_pc", "restart PC", DANGEROUS, "_restart_pc",
                     "Restart the PC now? Say 'confirm restart' to proceed, or no to cancel.",
                     ("restart the pc",), _restart,
                     confirm_phrases=("confirm restart", "yes restart", "yes reboot",
                                      "restart confirmed", "confirm reboot"),
                     cancel_text="Okay, restart cancelled."),
    ActionCapability("sleep_pc", "sleep PC", DANGEROUS, "_sleep_pc",
                     "Put the PC to sleep now? Say 'confirm sleep' to proceed, or no to cancel.",
                     ("sleep pc",), _sleep,
                     confirm_phrases=("confirm sleep", "yes sleep", "sleep confirmed", "confirm suspend"),
                     cancel_text="Okay, staying awake."),
    ActionCapability("hibernate_pc", "hibernate PC", DANGEROUS, "_sleep_pc",
                     "Hibernate the PC now? Say 'confirm hibernate' to proceed, or no to cancel.",
                     ("hibernate pc",), _hibernate,
                     confirm_phrases=("confirm hibernate", "yes hibernate", "hibernate confirmed"),
                     cancel_text="Okay, staying awake."),
    ActionCapability("power_saver", "power saver mode", SAFE, "_power_saver",
                     "", ("power saver",), _power_saver),
    ActionCapability("brightness", "brightness up/down/set", SAFE, "_brightness",
                     "", ("brightness up",), _brightness),
    ActionCapability("volume", "volume up/down/set/mute", SAFE, "_volume",
                     "", ("volume up",), _volume),
    ActionCapability("media", "media controls", SAFE, "_media",
                     "", ("next track",), _media),
    ActionCapability("terminal_type", "terminal type", CONFIRM,
                     "terminal_control.type_in_terminal",
                     "Type '{target}' in the terminal? It is typed visibly and not executed; "
                     "say yes to confirm or no to cancel.",
                     ("type dir in cmd",), _terminal_type,
                     cancel_text="Okay, I won't type that in the terminal."),
    ActionCapability("type", "type text", SAFE, "_type_text",
                     "", ("type hello",), _type),
    ActionCapability("mouse_click", "click button", CONFIRM,
                     "input_control.click",
                     "Click the {target} mouse button? Say yes to confirm or no to cancel.",
                     ("click left button",), _mouse_click,
                     cancel_text="Okay, I won't click."),
    ActionCapability("click", "mouse click", SAFE, "_click",
                     "", ("click",), _click),
    ActionCapability("hotkey", "hotkey", CONFIRM,
                     "input_control.press_hotkey",
                     "Press the hotkey '{target}'? Say yes to confirm or no to cancel.",
                     ("hotkey ctrl s",), _hotkey,
                     cancel_text="Okay, I won't press that hotkey."),
    ActionCapability("keys", "press keyboard keys", SAFE, "_press_keys",
                     "", ("press enter",), _keys),
    ActionCapability("screenshot", "take a screenshot", SAFE, "_screenshot",
                     "", ("take a screenshot",), _screenshot),
    ActionCapability("search_engine", "web search", SAFE,
                     "browser_control.search_site",
                     "", ("brave cats",), _engine_search),
    ActionCapability("search_youtube", "search YouTube", SAFE, "_search",
                     "", ("search youtube for cats",), _youtube),
    ActionCapability("search_google", "search Google", SAFE, "_search",
                     "", ("search google for cats",), _google),
    ActionCapability("delete_permanent", "permanent delete refusal", SAFE, "_refuse_permanent_delete",
                     "", ("permanently delete temp.txt",), _permanent_delete),
    ActionCapability("close_app", "close app", SAFE, "_close_app",
                     "", ("close notepad",), _close),
    ActionCapability("kill_app", "kill app", CONFIRM, "_kill_app",
                     "Force-kill {target} and its process tree? Unsaved work may be lost. Say yes to confirm or no to cancel.",
                     ("kill notepad",), _kill, cancel_text="Okay, I won't force-kill it."),
    ActionCapability("delete", "delete file", CONFIRM, "_delete_target",
                     "Move {target} to the Recycle Bin? Say yes to confirm or no to cancel.",
                     ("delete temp.txt",), _delete, cancel_text="Okay, nothing deleted."),
    ActionCapability("open_app", "open app", SAFE, "_open_app",
                     "", ("open notepad", "open brave"), _open),
)

_BY_KEY = {cap.key: cap for cap in REGISTRY}


def get(key: str) -> ActionCapability | None:
    return _BY_KEY.get(key)


def match_action(handler, text: str, flat: str) -> tuple[ActionCapability, tuple] | None:
    for capability in REGISTRY:
        payload = capability.match(handler, text, flat)
        if payload is not None:
            return capability, tuple(payload)
    return None


def confirm_text_for(capability: ActionCapability, payload: tuple) -> str:
    target = ""
    for item in payload:
        if isinstance(item, str) and item:
            target = item
            break
    return capability.confirm_text.replace("{target}", target or "that")


def target_for(payload: tuple) -> str:
    for item in payload:
        if isinstance(item, str) and item:
            return item
    return ""


def log_action(
    phrase: str,
    action: str,
    tier: str,
    result: str,
    *,
    target: str = "",
    detail: str = "",
) -> None:
    """Append one action record to data/action_log.jsonl and Python logging."""
    log.info(
        "ACTION name=%s target=%r result=%s tier=%s phrase=%r",
        action,
        target,
        result,
        tier,
        phrase,
    )
    entry = {
        "time": datetime.now(timezone.utc).isoformat(),
        "phrase": phrase,
        "action": action,
        "tier": tier,
        "result": result,
    }
    if target:
        entry["target"] = target
    if detail:
        entry["detail"] = str(detail)[:500]
    try:
        ACTION_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(entry, ensure_ascii=False) + "\n"
        with _log_lock:
            with ACTION_LOG_PATH.open("a", encoding="utf-8", newline="\n") as fh:
                fh.write(line)
    except Exception as exc:  # noqa: BLE001 - logging must never break an action
        log.warning("ACTION_LOG write failed path=%s error=%s", ACTION_LOG_PATH, exc)
