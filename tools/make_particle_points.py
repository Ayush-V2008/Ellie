#!/usr/bin/env python3
"""Build particle points for Ellie's particle-face portrait.

Reads assets/ellie_face.png (or --input), resizes to width 200 while keeping
aspect ratio, converts to grayscale (inverting automatically for light
backgrounds so the subject is bright on a dark panel), applies gamma
``b = b ** 1.8`` to each candidate pixel, and samples up to 18000 points with
brightness-weighted sampling. Pixels in the neighbourhood of an edge get a 2x
sampling weight so facial features stay crisp. Writes normalized [{x, y, b}]
JSON.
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

    # Candidates: every pixel brighter than the threshold. Brightness-weighted
    # sampling (Efraimidis-Spirakis keys) replaces plain uniform sampling.
    candidates: list[tuple[float, float, float, int]] = []
    rng = random.Random(seed)
    edge_candidates = 0
    for y in range(pixel_height):
        for x in range(pixel_width):
            raw = int(pixels[x, y])
            if raw <= threshold:
                continue
            b = (raw / 255.0) ** gamma
            weight = max(b, 1e-6)
            is_edge = edge_mask[y][x]
            if is_edge:
                weight *= edge_boost
                edge_candidates += 1
            # Efraimidis-Spirakis weighted sampling without replacement:
            # larger key = more likely to be kept.
            key = rng.random() ** (1.0 / weight)
            candidates.append((key, x, y, raw))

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
            "b": round((raw / 255.0) ** gamma, 4),
        }
        for _key, x, y, raw in chosen
    ]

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
        "(resized {processed_size}, inverted={inverted}) to {output}".format(
            **summary
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
