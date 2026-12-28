"""Generate crisp ICO icons for Ellie (active & paused states)."""

from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw

OUT_DIR = Path(__file__).resolve().parent.parent / "assets"
SIZES = [(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)]


def _render_icon(bg: str, ring: str, core: str, glow: str) -> Image.Image:
    size = 512
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    # Rounded dark badge background
    pad = 24
    draw.ellipse((pad, pad, size - pad, size - pad), fill=bg)

    # Subtle outer glow ring
    ring_pad = 64
    draw.ellipse((ring_pad, ring_pad, size - ring_pad, size - ring_pad), outline=glow, width=28)

    # Crisp accent ring
    draw.ellipse((ring_pad + 18, ring_pad + 18, size - ring_pad - 18, size - ring_pad - 18), outline=ring, width=22)

    # Center dot
    core_pad = 176
    draw.ellipse((core_pad, core_pad, size - core_pad, size - core_pad), fill=core)

    return img


def _render_paused_icon() -> Image.Image:
    size = 512
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    pad = 24
    draw.ellipse((pad, pad, size - pad, size - pad), fill="#141a22")

    ring_pad = 82
    draw.ellipse((ring_pad, ring_pad, size - ring_pad, size - ring_pad), outline="#6e7b8b", width=22)

    # Pause bars
    bar_w = 46
    bar_h = 160
    top = (size - bar_h) // 2
    gap = 42
    cx = size // 2
    draw.rounded_rectangle((cx - gap // 2 - bar_w, top, cx - gap // 2, top + bar_h), radius=18, fill="#9aa7b6")
    draw.rounded_rectangle((cx + gap // 2, top, cx + gap // 2 + bar_w, top + bar_h), radius=18, fill="#9aa7b6")

    return img


def main() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)

    active = _render_icon(
        bg="#0b0f14",
        ring="#3ddc97",
        core="#3ddc97",
        glow=(61, 220, 151, 90),
    )
    active.save(OUT_DIR / "ellie.ico", format="ICO", sizes=SIZES)

    paused = _render_paused_icon()
    paused.save(OUT_DIR / "ellie_paused.ico", format="ICO", sizes=SIZES)

    print(f"Generated icons in {OUT_DIR}")


if __name__ == "__main__":
    main()
