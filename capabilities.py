"""Single-source capability registry for Ellie.

Capabilities are derived at runtime from the *actual* registered local command
handlers and local parsers. Nothing here is an independent hand-maintained list:
every capability disappears automatically if the command/parser behind it is
removed or changed.

The registry is rendered as a compact prompt section so the brain can answer
"can you do X" truthfully: yes + exact trigger phrase, gated + how to enable,
or a plain no.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass

import control_state
import local_commands
import model_control
import pc_actions
import pc_capabilities
import screen_awareness

_CONTROL_BLOCKED_REPLY = local_commands.CONTROL_BLOCKED_REPLY


@dataclass(frozen=True)
class Capability:
    key: str
    name: str
    trigger: str
    gate: str | None = None
    action: str = ""
    tier: str = ""
    confirm_text: str = ""


@dataclass(frozen=True)
class Gate:
    key: str
    name: str
    enable_phrase: str
    disable_phrase: str


class _ProbeStartMenu:
    """Empty Start Menu stand-in so capability probing never scans disk or logs."""

    entries: tuple = ()

    def maybe_refresh(self, max_age_seconds: float = 300.0) -> None:
        return None

    def find_named(self, names) -> None:
        return None


class _ProbeHandler(pc_actions.PCActionCommandHandler):
    """A handler that parses and reports actions without executing side effects."""

    def __init__(self, gate_on: bool) -> None:
        super().__init__(start_menu=_ProbeStartMenu())  # type: ignore[arg-type]
        self._gate_on = gate_on

    @staticmethod
    def _blocked(action: str):  # type: ignore[override]
        return local_commands.CommandResult(True, _CONTROL_BLOCKED_REPLY, False, action)

    def _blocked_if_off(self, action: str):  # type: ignore[override]
        if self._gate_on:
            return None
        return self._blocked(action)

    def _control_enabled(self) -> bool:
        return self._gate_on

    def _run(self, action: str, func):
        if not self._gate_on:
            return self._blocked(action)
        return local_commands.CommandResult(True, "probe", True, action)

    def _tier1(self, name: str, target: str, func):
        if not self._gate_on:
            return self._blocked(name)
        return local_commands.CommandResult(True, "probe", True, name)

    def _execute_capability(self, capability, payload, phrase, source):
        if capability.tier != pc_capabilities.SAFE and not self._gate_on:
            return self._blocked(capability.key)
        return local_commands.CommandResult(True, "probe", True, capability.key)

    def _log_action_event(self, *args, **kwargs):
        return None


def _probe(utterance: str, gate_on: bool) -> local_commands.CommandResult:
    return _ProbeHandler(gate_on).handle(utterance)


# Representative trigger phrases probed against the live handler. Each entry is
# only registered when the actual handler returns a handled result.
_LOCAL_PROBES: tuple[tuple[str, str, str], ...] = (
    ("timer_set", "set a timer", "set timer for 5 minutes"),
    ("timer_cancel", "cancel timer", "cancel timer"),
    ("timer_remaining", "time left on timer", "how much time left"),
    ("time", "time", "what time is it"),
    ("day", "day", "what day is it"),
    ("date", "date", "what is the date"),
)

_SCREEN_ON_CANDIDATES = (
    "start watching",
    "start screen awareness",
    "enable screen awareness",
    "resume watching",
    "watch again",
)
_SCREEN_OFF_CANDIDATES = (
    "stop watching",
    "stop screen awareness",
    "disable screen awareness",
)
_CONTROL_ON_CANDIDATES = ("take control", "control on", "pc control on")
_CONTROL_OFF_CANDIDATES = ("release control", "control off", "pc control off")
_VOICE_EDGE_CANDIDATES = ("switch to edge tts", "use edge tts", "go to edge tts", "switch to edge")
_VOICE_XTTS_CANDIDATES = ("switch to xtts", "use xtts", "come back to xtts", "xtts")
_VOICE_ELLIE_CANDIDATES = ("ellie voice", "use ellie voice", "switch to ellie voice")
_MODE_CANDIDATES = {
    "qwen": ("switch to qwen mode", "use qwen mode", "qwen mode"),
    "gemini": ("switch to gemini mode", "use gemini mode", "gemini mode"),
    "auto": ("switch to auto mode", "use auto mode", "auto mode"),
}


def _validated_phrase(phrases, candidates, validator) -> str | None:
    for phrase in candidates:
        if phrase in phrases and validator(phrase):
            return phrase
    for phrase in sorted(phrases):
        if validator(phrase):
            return phrase
    return None


def _build_gates() -> dict[str, Gate]:
    gates: dict[str, Gate] = {}

    on_phrase = _validated_phrase(
        control_state._CONTROL_ON_PHRASES,
        _CONTROL_ON_CANDIDATES,
        lambda p: control_state.parse_control_command(p) == "enable",
    )
    off_phrase = _validated_phrase(
        control_state._CONTROL_OFF_PHRASES,
        _CONTROL_OFF_CANDIDATES,
        lambda p: control_state.parse_control_command(p) == "disable",
    )
    if on_phrase and off_phrase:
        gates["pc_control"] = Gate("pc_control", "PC control", on_phrase, off_phrase)

    screen_on = next(
        (p for p in _SCREEN_ON_CANDIDATES if screen_awareness.parse_awareness_command(p) is True),
        None,
    )
    screen_off = next(
        (p for p in _SCREEN_OFF_CANDIDATES if screen_awareness.parse_awareness_command(p) is False),
        None,
    )
    if screen_on and screen_off:
        gates["screen_awareness"] = Gate(
            "screen_awareness", "screen awareness", screen_on, screen_off
        )
    return gates


def _local_capabilities(gates: dict[str, Gate]) -> list[Capability]:
    caps: list[Capability] = []
    # Probing must not pollute ACTION logs or emit false CONTROL_BLOCKED warnings.
    original_log_action = pc_actions._log_action
    pc_actions._log_action = lambda *args, **kwargs: None
    original_capability_log_action = pc_capabilities.log_action
    pc_capabilities.log_action = lambda *args, **kwargs: None
    try:
        for spec in pc_capabilities.REGISTRY:
            sample = spec.phrases[0]
            off = _probe(sample, gate_on=False)
            on = _probe(sample, gate_on=True)
            if not on.handled:
                continue
            gated = off.message == _CONTROL_BLOCKED_REPLY and not off.success
            gate = "pc_control" if gated else None
            if gate and gate not in gates:
                continue
            caps.append(
                Capability(
                    key=spec.key,
                    name=spec.name,
                    trigger=sample,
                    gate=gate,
                    action=on.action or spec.key,
                    tier=spec.tier,
                    confirm_text=spec.confirm_text,
                )
            )
        for key, name, sample in _LOCAL_PROBES:
            off = _probe(sample, gate_on=False)
            on = _probe(sample, gate_on=True)
            if not on.handled:
                continue
            gated = off.message == _CONTROL_BLOCKED_REPLY and not off.success
            gate = "pc_control" if gated else None
            if gate and gate not in gates:
                continue
            caps.append(
                Capability(
                    key=key,
                    name=name,
                    trigger=sample,
                    gate=gate,
                    action=on.action or key,
                )
            )
    finally:
        pc_actions._log_action = original_log_action
        pc_capabilities.log_action = original_capability_log_action
    return caps


def _parser_capabilities(gates: dict[str, Gate]) -> list[Capability]:
    caps: list[Capability] = []

    edge_phrase = _validated_phrase(
        model_control._VOICE_EDGE_COMMANDS,
        _VOICE_EDGE_CANDIDATES,
        lambda p: model_control.parse_voice_switch_command(p) == "edge",
    )
    if edge_phrase:
        caps.append(Capability("voice_edge", "voice: Edge TTS", edge_phrase, action="edge"))
    xtts_phrase = _validated_phrase(
        model_control._VOICE_XTTS_COMMANDS,
        _VOICE_XTTS_CANDIDATES,
        lambda p: model_control.parse_voice_switch_command(p) == "xtts",
    )
    if xtts_phrase:
        caps.append(Capability("voice_xtts", "voice: XTTS", xtts_phrase, action="xtts"))
    ellie_phrase = _validated_phrase(
        model_control._VOICE_ELLIE_COMMANDS,
        _VOICE_ELLIE_CANDIDATES,
        lambda p: model_control.parse_voice_switch_command(p) == "ellie_voice",
    )
    if ellie_phrase:
        caps.append(
            Capability("voice_ellie", "voice: Ellie", ellie_phrase, action="ellie_voice")
        )

    for mode, names in _MODE_CANDIDATES.items():
        phrase = next(
            (p for p in names if model_control.parse_mode_command(p) == mode),
            None,
        )
        if phrase:
            caps.append(
                Capability(f"mode_{mode}", f"brain: {mode}", phrase, action=mode)
            )

    # Screen vision and draw/close content live in the assistant orchestrator.
    # Import lazily so this module never creates an import cycle.
    try:
        import assistant  # type: ignore
    except Exception:  # pragma: no cover - only if assistant cannot import
        assistant = None
    if assistant is not None:
        if "screen_awareness" in gates and assistant.is_screen_vision_query("what's on my screen"):
            caps.append(
                Capability(
                    "peek_screen",
                    "look at my screen",
                    "what's on my screen",
                    gate="screen_awareness",
                    action="vision",
                )
            )
        if assistant._DRAW_RE.fullmatch("draw something"):
            caps.append(
                Capability("draw", "draw/sketch", "draw something", action="draw")
            )
        if assistant._CLOSE_CONTENT_RE.fullmatch("close your art"):
            caps.append(
                Capability(
                    "close_content",
                    "close content/art window",
                    "close your art",
                    action="close_content",
                )
            )
        if assistant.is_dismiss_phrase("stop listening"):
            caps.append(
                Capability(
                    "dismiss",
                    "stop follow-up",
                    "stop listening",
                    action="dismiss",
                )
            )
    return caps


_cache_lock = threading.Lock()
_caps_cache: tuple[Capability, ...] | None = None
_gates_cache: dict[str, Gate] | None = None


def clear_cache() -> None:
    """Clear the cached registry (used by tests and after code reloads)."""
    global _caps_cache, _gates_cache
    with _cache_lock:
        _caps_cache = None
        _gates_cache = None


def get_gates(force: bool = False) -> dict[str, Gate]:
    global _gates_cache
    if not force and _gates_cache is not None:
        return dict(_gates_cache)
    with _cache_lock:
        if force or _gates_cache is None:
            _gates_cache = _build_gates()
        return dict(_gates_cache)


def get_capabilities(force: bool = False) -> tuple[Capability, ...]:
    global _caps_cache, _gates_cache
    if not force and _caps_cache is not None:
        return _caps_cache
    with _cache_lock:
        if not force and _caps_cache is not None:
            return _caps_cache
        gates = _gates_cache if _gates_cache is not None else _build_gates()
        _gates_cache = gates
        caps = _local_capabilities(gates) + _parser_capabilities(gates)
        _caps_cache = tuple(caps)
        return _caps_cache


def _gate_is_enabled(key: str) -> bool:
    try:
        if key == "pc_control":
            return bool(control_state.is_enabled())
        if key == "screen_awareness":
            return bool(model_control.get_screen_awareness_enabled())
    except Exception:  # pragma: no cover - broken state file means off
        return False
    return False


def _format_group(caps: list[Capability]) -> str:
    return "; ".join(f'{cap.name}="{cap.trigger}"' for cap in caps)


def prompt_section() -> str:
    """Return the compact, live capability section injected into brain prompts."""
    gates = get_gates()
    caps = get_capabilities()
    lines: list[str] = [
        "CAPABILITIES (live tools):"
    ]
    for key, gate in gates.items():
        state = "ON" if _gate_is_enabled(key) else "OFF"
        lines.append(
            f'{gate.name} gate={state} (user must say exactly "{gate.enable_phrase}" to enable).'
        )
    grouped = {key: [cap for cap in caps if cap.gate == key] for key in gates}
    ungated = [cap for cap in caps if cap.gate is None]
    for key, gate in gates.items():
        group = grouped.get(key) or []
        if group:
            lines.append(f"Needs {gate.name}: {_format_group(group)}.")
    if ungated:
        lines.append(f"Ungated: {_format_group(ungated)}.")
    lines.append(
        'Can-you X rules: listed + gate ON/not needed -> yes + exact quoted trigger phrase; '
        'listed + gate OFF -> say it is off + tell him to say the exact quoted enable phrase; '
        "not listed -> plain no, never promise. Ordinary chat exempt; never claim an unrun action."
    )
    return "\n".join(lines)
