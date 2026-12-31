#!/usr/bin/env python3
"""Build particle points for Ellie's particle-face portrait.

Reads assets/ellie_face.png (or --input), crops to the top 70% so the face
fills the portrait instead of shoulders/lower hair, resizes to width 200 while
keeping aspect ratio, and converts to grayscale (inverting automatically for
light backgrounds so the subject is bright on a dark panel).

Gamma ``b = b ** 1.8`` is followed by region tone mapping: the central face
ellipse gets a +0.25 mid-tone lift (b 0.25-0.6) and x3 sampling weight, while
outer hair highlights above b 0.8 are compressed to 0.55-0.75 and weighted x0.5.
Edge-neighbourhood pixels keep a 2x boost so eyes, nose, mouth, and hair edges
stay crisp. Sampling is brightness-weighted without replacement, up to 18000
points, written as normalized [{x, y, b}] JSON.
"""

from __future__ import annotations

import argparse
import json
import math
import random
import sys
from pathlib import Path

from PIL import Image

DEFAULT_WIDTH = 200
DEFAULT_THRESHOLD = 35
DEFAULT_MAX_POINTS = 18000
DEFAULT_SEED = 1337
DEFAULT_GAMMA = 1.8
DEFAULT_EDGE_BOOST = 2.0
DEFAULT_EDGE_THRESHOLD = 150

# Face framing: keep only the top 70% of the portrait so shoulders and the
# lower hair mass are removed, then favor the central face ellipse.
FACE_CROP_TOP_FRACTION = 0.70
FACE_ELLIPSE_CENTER_X = 0.50
FACE_ELLIPSE_CENTER_Y = 0.65
FACE_ELLIPSE_RADIUS_X = 0.30
FACE_ELLIPSE_RADIUS_Y = 0.34
FACE_WEIGHT = 3.0
HAIR_WEIGHT = 0.5
HAIR_HIGHLIGHT_START = 0.80
HAIR_HIGHLIGHT_MIN = 0.55
HAIR_HIGHLIGHT_MAX = 0.75
FACE_MIDTONE_MIN = 0.25
FACE_MIDTONE_MAX = 0.60
FACE_MIDTONE_LIFT = 0.25


def _in_face_ellipse(x: int, y: int, width: int, height: int) -> bool:
    nx = x / max(1, width - 1)
    ny = y / max(1, height - 1)
    dx = (nx - FACE_ELLIPSE_CENTER_X) / FACE_ELLIPSE_RADIUS_X
    dy = (ny - FACE_ELLIPSE_CENTER_Y) / FACE_ELLIPSE_RADIUS_Y
    return dx * dx + dy * dy <= 1.0


def _tone_map_brightness(b: float, *, in_face: bool) -> float:
    """Keep the face brightest: dim hair highlights and lift face midtones."""
    if in_face:
        if FACE_MIDTONE_MIN <= b <= FACE_MIDTONE_MAX:
            return min(1.0, b + FACE_MIDTONE_LIFT)
        return b
    if b > HAIR_HIGHLIGHT_START:
        # Compress b > 0.8 into the 0.55-0.75 range so white hair frames the
        # face instead of overpowering it.
        t = min(1.0, (b - HAIR_HIGHLIGHT_START) / (1.0 - HAIR_HIGHLIGHT_START))
        return HAIR_HIGHLIGHT_MIN + t * (HAIR_HIGHLIGHT_MAX - HAIR_HIGHLIGHT_MIN)
    return b


def _edge_mask(pixels, width: int, height: int, threshold: int) -> list[list[bool]]:
    """Sobel edge detector followed by a 1-pixel dilation (edge neighbourhood)."""
    gradient = [[0.0] * width for _ in range(height)]
    for y in range(height):
        y0 = max(0, y - 1)
        y2 = min(height - 1, y + 1)
        for x in range(width):
            x0 = max(0, x - 1)
            x2 = min(width - 1, x + 1)
            gx = (
                -pixels[x0, y0] + pixels[x2, y0]
                - 2 * pixels[x0, y] + 2 * pixels[x2, y]
                - pixels[x0, y2] + pixels[x2, y2]
            )
            gy = (
                -pixels[x0, y0] - 2 * pixels[x, y0] - pixels[x2, y0]
                + pixels[x0, y2] + 2 * pixels[x, y2] + pixels[x2, y2]
            )
            gradient[y][x] = math.hypot(gx, gy)
    mask = [[False] * width for _ in range(height)]
    for y in range(height):
        for x in range(width):
            is_edge = gradient[y][x] >= threshold
            if not is_edge:
                continue
            for dy in (-1, 0, 1):
                ny = y + dy
                if ny < 0 or ny >= height:
                    continue
                for dx in (-1, 0, 1):
                    nx = x + dx
                    if 0 <= nx < width:
                        mask[ny][nx] = True
    return mask


def build_points(
    input_path: Path,
    output_path: Path,
    *,
    width: int = DEFAULT_WIDTH,
    threshold: int = DEFAULT_THRESHOLD,
    max_points: int = DEFAULT_MAX_POINTS,
    seed: int = DEFAULT_SEED,
    gamma: float = DEFAULT_GAMMA,
    edge_boost: float = DEFAULT_EDGE_BOOST,
    edge_threshold: int = DEFAULT_EDGE_THRESHOLD,
) -> dict[str, object]:
    if not input_path.is_file():
        raise FileNotFoundError(
            f"Portrait image not found: {input_path}\n"
            f"Drop your image at: {input_path.resolve()}\n"
            "Then run: python tools/make_particle_points.py"
        )

    image = Image.open(input_path).convert("L")
    original_size = image.size
    # Crop tighter to the face: keep only the top 70% so shoulders and the
    # lower hair mass do not dominate the particle portrait.
    crop_height = max(1, round(image.height * FACE_CROP_TOP_FRACTION))
    image = image.crop((0, 0, image.width, crop_height))
    if width > 0 and image.width != width:
        height = max(1, round(image.height * width / image.width))
        image = image.resize((width, height), Image.Resampling.LANCZOS)

    pixel_width, pixel_height = image.size
    border = []
    for x in range(pixel_width):
        border.append(image.getpixel((x, 0)))
        border.append(image.getpixel((x, pixel_height - 1)))
    for y in range(pixel_height):
        border.append(image.getpixel((0, y)))
        border.append(image.getpixel((pixel_width - 1, y)))
    border_mean = sum(border) / max(1, len(border))

    inverted = border_mean > 127
    if inverted:
        image = Image.eval(image, lambda value: 255 - value)

    pixels = image.load()
    edge_mask = _edge_mask(pixels, pixel_width, pixel_height, edge_threshold)

    # Candidates: every pixel brighter than the threshold. Sampling weights
    # favor the face ellipse (x3) over outer hair (x0.5); brightness weighting
    # (Efraimidis-Spirakis keys without replacement) and the x2 edge boost keep
    # eyes, nose, mouth, and hair edges crisp.
    candidates: list[tuple[float, int, int, float, bool]] = []
    rng = random.Random(seed)
    edge_candidates = 0
    for y in range(pixel_height):
        for x in range(pixel_width):
            raw = int(pixels[x, y])
            if raw <= threshold:
                continue
            in_face = _in_face_ellipse(x, y, pixel_width, pixel_height)
            b = _tone_map_brightness(
                (raw / 255.0) ** gamma, in_face=in_face
            )
            weight = max(b, 1e-6) * (FACE_WEIGHT if in_face else HAIR_WEIGHT)
            if edge_mask[y][x]:
                weight *= edge_boost
                edge_candidates += 1
            # Efraimidis-Spirakis weighted sampling without replacement:
            # larger key = more likely to be kept.
            key = rng.random() ** (1.0 / weight)
            candidates.append((key, x, y, b, in_face))

    total_bright = len(candidates)
    if total_bright > max_points:
        candidates.sort(key=lambda item: item[0], reverse=True)
        candidates = candidates[:max_points]

    max_x = max(1, pixel_width - 1)
    max_y = max(1, pixel_height - 1)
    # Keep the original (deterministic) spatial order for compact JSON.
    chosen = sorted(candidates, key=lambda item: (item[2], item[1]))
    points = [
        {
            "x": round(x / max_x, 5),
            "y": round(y / max_y, 5),
            "b": round(b, 4),
        }
        for _key, x, y, b, _in_face in chosen
    ]
    face_points = sum(1 for _key, _x, _y, _b, in_face in chosen if in_face)
    hair_points = len(points) - face_points
    face_percent = (100.0 * face_points / len(points)) if points else 0.0
    hair_percent = (100.0 * hair_points / len(points)) if points else 0.0

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(
        json.dumps(points, separators=(",", ":")) + "\n", encoding="utf-8"
    )
    return {
        "input": str(input_path),
        "output": str(output_path),
        "original_size": original_size,
        "processed_size": (pixel_width, pixel_height),
        "inverted": inverted,
        "border_mean": round(border_mean, 2),
        "bright_pixels": total_bright,
        "edge_candidates": edge_candidates,
        "points": len(points),
        "face_points": face_points,
        "hair_points": hair_points,
        "face_percent": round(face_percent, 2),
        "hair_percent": round(hair_percent, 2),
        "gamma": gamma,
    }


def main(argv: list[str] | None = None) -> int:
    repo_root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--input",
        type=Path,
        default=repo_root / "assets" / "ellie_face.png",
        help="Source portrait image (default: assets/ellie_face.png)",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=repo_root / "assets" / "ellie_points.json",
        help="Output points JSON (default: assets/ellie_points.json)",
    )
    parser.add_argument("--width", type=int, default=DEFAULT_WIDTH)
    parser.add_argument("--threshold", type=int, default=DEFAULT_THRESHOLD)
    parser.add_argument("--max-points", type=int, default=DEFAULT_MAX_POINTS)
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    parser.add_argument("--gamma", type=float, default=DEFAULT_GAMMA)
    parser.add_argument("--edge-boost", type=float, default=DEFAULT_EDGE_BOOST)
    parser.add_argument("--edge-threshold", type=int, default=DEFAULT_EDGE_THRESHOLD)
    args = parser.parse_args(argv)

    try:
        summary = build_points(
            args.input,
            args.output,
            width=max(1, args.width),
            threshold=max(0, min(254, args.threshold)),
            max_points=max(1, args.max_points),
            seed=args.seed,
            gamma=max(0.1, args.gamma),
            edge_boost=max(1.0, args.edge_boost),
            edge_threshold=max(1, args.edge_threshold),
        )
    except FileNotFoundError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except Exception as exc:  # pragma: no cover - CLI guard
        print(f"Could not build particle points: {exc}", file=sys.stderr)
        return 1

    print(
        "Wrote {points} points from {bright_pixels} bright pixels "
        "({edge_candidates} edge-neighbourhood, gamma={gamma}) "
        "(resized {processed_size}, inverted={inverted}) to {output}\n"
        "Face ellipse: {face_points} points ({face_percent}%) | "
        "hair/outer: {hair_points} points ({hair_percent}%)".format(**summary)
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
