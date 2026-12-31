"""Mood-tagged registry of procedural art scenes and their parameter ranges.

The WPF renderer implements the actual scenes; this module decides which scene
suits Ellie's current mood and randomizes its parameters. No LLM involved.
"""

from __future__ import annotations

import random
from typing import Any

SCENES: dict[str, dict[str, Any]] = {
    "bouquet": {
        "moods": ("happy", "excited", "proud", "mischievous"),
        "params": {
            "roses": {"type": "int", "min": 6, "max": 9, "default": 9},
            "palette": {"type": "int", "min": 0, "max": 2, "default": 0},
            "ribbon": {"type": "int", "min": 0, "max": 2, "default": 0},
            "speed": {"type": "float", "min": 0.75, "max": 1.35, "default": 1.0},
        },
        "mood_params": {},
        "lines": {
            "happy": "I'm feeling bright and happy, so I grew you a bouquet.",
            "excited": "I'm excited and bursting with energy, so here's a bouquet!",
            "proud": "I'm feeling proud, so I made you something pretty: a bouquet.",
            "mischievous": "I'm in a mischievous mood, so I tucked a little bouquet together for you.",
        },
        "default_line": "Here's a bouquet, growing just for you.",
        "comfort_line": "You seem a little worn down, so I picked a bouquet to brighten things up.",
    },
    "galaxy": {
        "moods": ("sleepy", "lonely", "excited", "bored"),
        "params": {
            "palette": {"type": "int", "min": 0, "max": 2, "default": 0},
            "speed": {"type": "float", "min": 0.6, "max": 1.8, "default": 1.0},
            "tilt": {"type": "float", "min": -0.45, "max": 0.45, "default": 0.0},
        },
        "mood_params": {
            "sleepy": {"speed": (0.55, 0.9), "palette": (0, 1)},
            "lonely": {"speed": (0.7, 1.1), "palette": (1, 2)},
            "excited": {"speed": (1.25, 1.8), "palette": (1, 2)},
            "bored": {"speed": (0.9, 1.3), "palette": (0, 2)},
        },
        "lines": {
            "sleepy": "I'm sleepy, so I'm drifting into a quiet galaxy.",
            "lonely": "I'm feeling a little lonely, so I made a galaxy to keep me company.",
            "excited": "I'm too excited to sit still, so here's a fast, bright galaxy!",
            "bored": "I'm bored, so I spun up a galaxy to get lost in.",
        },
        "default_line": "Here's a galaxy, spinning just for you.",
        "comfort_line": "You seem worn down, so I made you a slow, soothing galaxy.",
    },
    "tree": {
        "moods": ("sad", "lonely", "happy"),
        "params": {
            "bloom": {"type": "float", "min": 0.0, "max": 1.0, "default": 0.4},
            "palette": {"type": "int", "min": 0, "max": 2, "default": 0},
            "speed": {"type": "float", "min": 0.7, "max": 1.4, "default": 1.0},
        },
        "mood_params": {
            "sad": {"bloom": (0.0, 0.25), "palette": (0, 1)},
            "lonely": {"bloom": (0.0, 0.3), "palette": (0, 1)},
            "happy": {"bloom": (0.7, 1.0), "palette": (2, 2)},
        },
        "lines": {
            "sad": "I'm a bit sad, so I grew a tree and let its leaves fall.",
            "lonely": "I'm feeling lonely, so I made a tree to keep me company.",
            "happy": "I'm feeling happy, so I grew a tree in full bloom.",
        },
        "default_line": "Here's a tree, growing just for you.",
        "comfort_line": "You seem a little low, so I grew a blooming tree to cheer us both up.",
    },
    "heart": {
        "moods": ("happy", "proud", "affection"),
        "params": {
            "palette": {"type": "int", "min": 0, "max": 2, "default": 0},
            "pulse": {"type": "float", "min": 0.5, "max": 1.5, "default": 1.0},
            "speed": {"type": "float", "min": 0.7, "max": 1.5, "default": 1.0},
        },
        "mood_params": {
            "happy": {"palette": (0, 2), "pulse": (0.9, 1.3)},
            "proud": {"palette": (0, 1), "pulse": (0.8, 1.2)},
        },
        "lines": {
            "happy": "I'm feeling happy, so I made you a heart.",
            "proud": "I'm feeling proud, so here's a heart to match.",
            "affection": "I'm feeling affectionate, so I made you a heart.",
        },
        "default_line": "Here's a heart, just for you.",
        "comfort_line": "You seem a little worn down, so I made you a warm little heart.",
    },
    "rain": {
        "moods": ("sad", "lonely", "bored", "sleepy"),
        "params": {
            "intensity": {"type": "float", "min": 0.5, "max": 1.5, "default": 1.0},
            "palette": {"type": "int", "min": 0, "max": 1, "default": 0},
            "speed": {"type": "float", "min": 0.7, "max": 1.4, "default": 1.0},
        },
        "mood_params": {
            "sleepy": {"intensity": (0.5, 1.0), "speed": (0.7, 1.0)},
            "sad": {"intensity": (0.8, 1.3), "speed": (0.8, 1.2)},
            "lonely": {"intensity": (0.7, 1.2), "speed": (0.8, 1.2)},
            "bored": {"intensity": (1.0, 1.5), "speed": (1.0, 1.4)},
        },
        "lines": {
            "sad": "I'm feeling a little sad, so let's watch the rain together.",
            "lonely": "I'm feeling lonely, so I made it rain to keep me company.",
            "bored": "I'm bored, so I made it rain and I'm watching the drops.",
            "sleepy": "I'm sleepy, so here's soft rain to drift off to.",
        },
        "default_line": "Here's some rain, falling just for you.",
        "comfort_line": "You seem a little tired, so I put on some gentle rain for you.",
    },
}

SCENE_ORDER = ("bouquet", "galaxy", "tree", "heart", "rain")
COMFORT_SCENES = ("tree", "heart")
DIRECT_SCENE_WORDS = {
    "bouquet": "bouquet",
    "flowers": "bouquet",
    "galaxy": "galaxy",
    "tree": "tree",
    "heart": "heart",
    "rain": "rain",
}


def is_known(name: str | None) -> bool:
    return bool(name) and str(name).strip().lower() in SCENES


def scenes_for_mood(label: str) -> list[str]:
    return [name for name in SCENE_ORDER if label in SCENES[name]["moods"]]


def choose_scene(
    label: str,
    rng: random.Random,
    *,
    last_scene: str | None = None,
    comfort: bool = False,
) -> str:
    if comfort:
        candidates = [name for name in COMFORT_SCENES if name != last_scene]
        if not candidates:
            candidates = list(COMFORT_SCENES)
        return rng.choice(candidates)
    candidates = scenes_for_mood(label)
    if not candidates:
        candidates = list(SCENE_ORDER)
    if last_scene in candidates and len(candidates) > 1:
        candidates = [name for name in candidates if name != last_scene]
    return rng.choice(candidates)


def randomize_params(
    name: str,
    rng: random.Random,
    overrides: dict[str, tuple[float, float]] | None = None,
) -> dict[str, int | float]:
    spec = SCENES[name]
    params: dict[str, int | float] = {}
    for param_name, param_spec in spec["params"].items():
        low, high = param_spec["min"], param_spec["max"]
        if overrides and param_name in overrides:
            low, high = overrides[param_name]
        if param_spec.get("type") == "int":
            params[param_name] = rng.randint(int(round(low)), int(round(high)))
        else:
            value = rng.uniform(float(low), float(high))
            params[param_name] = round(value, 3)
    return params


def params_for(
    name: str,
    label: str,
    rng: random.Random,
    *,
    comfort: bool = False,
    overrides: dict[str, tuple[float, float]] | None = None,
) -> dict[str, int | float]:
    spec = SCENES[name]
    mood_overrides = dict(spec.get("mood_params", {}).get(label, {}))
    if comfort:
        if name == "tree":
            mood_overrides["bloom"] = (0.75, 1.0)
            mood_overrides["palette"] = (2, 2)
        elif name == "heart":
            mood_overrides["pulse"] = (0.8, 1.1)
            mood_overrides["palette"] = (0, 2)
        elif name == "galaxy":
            mood_overrides["speed"] = (0.55, 0.85)
    if overrides:
        mood_overrides.update(overrides)
    return randomize_params(name, rng, mood_overrides)


def default_params(name: str) -> dict[str, int | float]:
    return {key: spec["default"] for key, spec in SCENES[name]["params"].items()}


def display_name(name: str, params: dict[str, Any] | None = None) -> str:
    if name == "tree":
        bloom = float((params or {}).get("bloom", 0.4))
        return "a blooming tree" if bloom >= 0.6 else "a tree with falling leaves"
    return {
        "bouquet": "a bouquet",
        "galaxy": "a galaxy",
        "heart": "a heart",
        "rain": "some rain",
    }.get(name, name)


def line_for(
    name: str,
    label: str,
    *,
    comfort: bool = False,
    params: dict[str, Any] | None = None,
    rng: random.Random | None = None,
) -> str:
    spec = SCENES[name]
    if comfort:
        return str(spec.get("comfort_line") or spec.get("default_line"))
    if label == "affection" and name == "heart":
        return str(spec["lines"]["affection"])
    lines = spec.get("lines", {})
    if label in lines:
        return str(lines[label])
    if label == "happy" and name == "tree":
        choices = [str(lines["happy"])]
        if rng is not None:
            return rng.choice(choices)
        return choices[0]
    return str(spec.get("default_line") or f"Here's {display_name(name, params)}.")
