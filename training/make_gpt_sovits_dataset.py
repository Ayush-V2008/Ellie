"""Generate a short GPT-SoVITS first-test dataset with Ellie's XTTS voice.

Uses the locked H1 XTTS v2 recipe in ``voice_samples/voice_config.json``
(24 kHz mono PCM_16 output, runtime reference order 004,010,013,018,022,
temperature 0.55, seed 20261227) through the existing resident
``.venv_xtts`` worker.
No GPT-SoVITS runtime, weights, or training are installed or downloaded here.

Outputs under ``training/gpt_sovits_dataset/`` (audio WAVs are gitignored):
    wavs/clip_001.wav ...      24 kHz mono 16-bit PCM, trimmed/normalized
    dataset.list               wavs/clip_001.wav|Exact transcript text
    metadata.json              counts, duration, voice source, validation
"""

from __future__ import annotations

import argparse
import array
import datetime as dt
import json
import math
import os
import re
import sys
import time
import wave
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
TRAIN_DIR = Path(__file__).resolve().parent
DEFAULT_LINES = TRAIN_DIR / "gpt_sovits_lines.txt"
DEFAULT_OUTPUT = TRAIN_DIR / "gpt_sovits_dataset"
DEFAULT_CONFIG = ROOT / "voice_samples" / "voice_config.json"

SOURCE_SAMPLE_RATE = 24000
TARGET_SAMPLE_RATE = 24000
TARGET_PEAK = 10.0 ** (-3.0 / 20.0)  # -3 dBFS
ALLOWED_MIN_SECONDS = 2.8
ALLOWED_MAX_SECONDS = 10.2
STRICT_MIN_SECONDS = 3.0
STRICT_MAX_SECONDS = 10.0
MIN_CLIPS = 40
MAX_CLIPS = 60
SYNTH_TIMEOUT_SECONDS = 180.0
MAX_ATTEMPTS = 2
VALID_CATEGORIES = ("caring", "sassy_teasing", "annoyed", "sleepy", "normal_chat")


def load_lines(path: Path) -> list[dict[str, str]]:
    """Read ``category|text`` lines (plain lines default to normal_chat)."""
    lines: list[dict[str, str]] = []
    for raw in Path(path).read_text(encoding="utf-8-sig").splitlines():
        if not raw.strip():
            continue
        if "|" in raw:
            category, text = raw.split("|", 1)
            category = category.strip() or "normal_chat"
            text = text.strip()
        else:
            category, text = "normal_chat", raw.strip()
        if text:
            lines.append({"category": category, "text": text})
    return lines


def read_config(config_path: Path) -> dict:
    cfg = json.loads(Path(config_path).read_text(encoding="utf-8"))
    inference = cfg.get("inference") or {}
    refs = cfg.get("references") or {}
    runtime_refs = None
    runtime_temperature = None
    try:
        import config as ellie_config

        runtime_refs = getattr(ellie_config, "XTTS_REFERENCE_IDS", None)
        runtime_temperature = getattr(ellie_config, "XTTS_TEMPERATURE", None)
    except Exception:  # noqa: BLE001
        pass
    order = [str(r) for r in (runtime_refs or refs.get("order") or [])]
    temperature = float(
        runtime_temperature
        if runtime_temperature is not None
        else inference["temperature"]
    )
    return {
        "cfg": cfg,
        "model": (cfg.get("model") or {}).get("name") or "tts_models/multilingual/multi-dataset/xtts_v2",
        "label": cfg.get("label"),
        "refs": order,
        "temperature": temperature,
        "seed": int(cfg.get("seed", inference.get("torch_manual_seed", 20261227))),
        "language": str(cfg.get("language") or "en"),
        "refs_dir": ROOT / "voice_samples" / "clone_refs",
    }


def trim_and_normalize(data, sample_rate: int) -> "np.ndarray":
    import numpy as np

    audio = np.asarray(data, dtype=np.float32).reshape(-1)
    if audio.size == 0:
        raise ValueError("empty audio")
    peak = float(np.max(np.abs(audio)))
    if peak <= 0.0:
        raise ValueError("silent audio")
    threshold = max(peak * 0.02, 1e-4)
    active = np.flatnonzero(np.abs(audio) >= threshold)
    if active.size:
        pad = int(0.05 * sample_rate)
        start = max(0, int(active[0]) - pad)
        end = min(audio.size, int(active[-1]) + 1 + pad)
        audio = audio[start:end]
    peak = float(np.max(np.abs(audio)))
    if peak <= 0.0:
        raise ValueError("silent audio after trim")
    return (audio * (TARGET_PEAK / peak)).astype(np.float32)


def process_audio(raw_path: Path, out_path: Path) -> float:
    import soundfile as sf

    data, sr = sf.read(str(raw_path), dtype="float32", always_2d=False)
    if sr != SOURCE_SAMPLE_RATE:
        raise ValueError(f"unexpected source sample rate {sr}")
    audio = trim_and_normalize(data, sr)
    duration = audio.size / TARGET_SAMPLE_RATE
    tmp = out_path.with_name(out_path.stem + ".tmp.wav")
    sf.write(str(tmp), audio, TARGET_SAMPLE_RATE, subtype="PCM_16", format="WAV")
    os.replace(str(tmp), str(out_path))
    return duration


def _validate_wav(path: Path) -> tuple[dict | None, list[str]]:
    errors: list[str] = []
    detail: dict = {}
    if not path.is_file():
        return None, [f"missing wav: {path}"]
    if path.stat().st_size <= 44:
        return None, [f"wav too small: {path}"]
    try:
        with wave.open(str(path), "rb") as wf:
            channels = wf.getnchannels()
            width = wf.getsampwidth()
            rate = wf.getframerate()
            frames = wf.getnframes()
            comp = wf.getcomptype()
            raw = wf.readframes(frames)
    except Exception as exc:  # noqa: BLE001
        return None, [f"unreadable wav {path}: {type(exc).__name__}: {exc}"]
    detail = {
        "channels": channels,
        "sample_width_bytes": width,
        "sample_rate_hz": rate,
        "frames": frames,
        "duration_seconds": round(frames / rate, 3) if rate else 0.0,
    }
    if comp != "NONE":
        errors.append(f"not PCM wav: {path}")
    if channels != 1:
        errors.append(f"not mono ({channels} channels): {path}")
    if width != 2:
        errors.append(f"not 16-bit PCM (sample width {width} bytes): {path}")
    if rate not in (16000, 24000):
        errors.append(f"unsupported sample rate {rate} Hz: {path}")
    if frames <= 0 or not raw:
        errors.append(f"wav has no frames: {path}")
    else:
        samples = array.array("h")
        samples.frombytes(raw[: len(raw) - (len(raw) % 2)])
        if sys.byteorder == "big":
            samples.byteswap()
        if not samples or max(abs(s) for s in samples) == 0:
            errors.append(f"wav is silent: {path}")
    return detail, errors


def validate_dataset(
    dataset_dir: Path,
    *,
    min_duration: float = ALLOWED_MIN_SECONDS,
    max_duration: float = ALLOWED_MAX_SECONDS,
    min_clips: int = 1,
    max_clips: int | None = None,
) -> dict:
    """Validate dataset.list, referenced WAVs, and orphan WAVs."""
    dataset_dir = Path(dataset_dir)
    list_path = dataset_dir / "dataset.list"
    wav_dir = dataset_dir / "wavs"
    errors: list[str] = []
    warnings: list[str] = []
    clips: list[dict] = []
    seen_paths: set[str] = set()
    referenced_files: set[Path] = set()

    rows: list[tuple[str, str]] = []
    if not list_path.is_file():
        errors.append(f"missing dataset.list: {list_path}")
    else:
        for line_no, raw in enumerate(list_path.read_text(encoding="utf-8").splitlines(), start=1):
            if not raw.strip():
                continue
            if "|" not in raw:
                errors.append(f"dataset.list line {line_no}: missing '|' separator")
                continue
            rel, transcript = raw.split("|", 1)
            rel = rel.strip()
            transcript = transcript.strip()
            if not rel:
                errors.append(f"dataset.list line {line_no}: empty wav path")
                continue
            if not transcript:
                errors.append(f"dataset.list line {line_no}: empty transcript for {rel}")
                continue
            if rel in seen_paths:
                errors.append(f"dataset.list line {line_no}: duplicate wav {rel}")
                continue
            seen_paths.add(rel)
            rows.append((rel, transcript))

    if not rows:
        errors.append("dataset.list contains no usable rows")

    total_duration = 0.0
    rates: set[int] = set()
    for index, (rel, transcript) in enumerate(rows, start=1):
        wav_path = dataset_dir / rel
        try:
            wav_path.resolve().relative_to(dataset_dir.resolve())
        except Exception:
            errors.append(f"wav path escapes dataset folder: {rel}")
            continue
        referenced_files.add(wav_path.resolve())
        detail, wav_errors = _validate_wav(wav_path)
        errors.extend(wav_errors)
        if detail is None:
            clips.append({"index": index, "wav": rel, "text": transcript, "valid": False})
            continue
        duration = float(detail["duration_seconds"])
        if duration < min_duration:
            errors.append(f"wav too short ({duration:.3f}s < {min_duration:.2f}s): {rel}")
        if duration > max_duration:
            errors.append(f"wav too long ({duration:.3f}s > {max_duration:.2f}s): {rel}")
        if duration < STRICT_MIN_SECONDS or duration > STRICT_MAX_SECONDS:
            warnings.append(
                f"wav outside strict 3-10s bounds ({duration:.3f}s): {rel}"
            )
        rates.add(int(detail["sample_rate_hz"]))
        total_duration += duration
        clips.append(
            {
                "index": index,
                "wav": rel,
                "text": transcript,
                "duration_seconds": duration,
                "sample_rate_hz": detail["sample_rate_hz"],
                "channels": detail["channels"],
                "valid": not wav_errors,
            }
        )

    if len(rows) < min_clips:
        errors.append(f"too few clips: {len(rows)} < {min_clips}")
    if max_clips is not None and len(rows) > max_clips:
        errors.append(f"too many clips: {len(rows)} > {max_clips}")
    if len(rates) > 1:
        errors.append(f"mixed sample rates: {sorted(rates)}")
    if wav_dir.is_dir():
        referenced_norm = {p.resolve() for p in referenced_files}
        for wav in sorted(wav_dir.glob("*.wav")):
            if wav.resolve() not in referenced_norm:
                errors.append(f"orphan wav not listed in dataset.list: wavs/{wav.name}")

    return {
        "ok": not errors,
        "clip_count": len(rows),
        "total_duration_seconds": round(total_duration, 3),
        "total_duration_minutes": round(total_duration / 60.0, 3),
        "sample_rates_hz": sorted(rates),
        "duration_bounds_seconds": {"allowed_min": min_duration, "allowed_max": max_duration},
        "errors": errors,
        "warnings": warnings,
        "clips": clips,
    }


class DatasetSynth:
    """Owns one persistent fp32 XTTS worker for the dataset run."""

    def __init__(self, cfg_info: dict, config_path: Path) -> None:
        self.cfg_info = cfg_info
        self.config_path = config_path
        self.worker = None

    def ensure_worker(self):
        if self.worker is not None:
            return self.worker
        import config
        from tts import _XTTSWorker

        python_exe = Path(config.XTTS_PYTHON)
        script = Path(config.XTTS_WORKER_SCRIPT)
        refs_dir = Path(self.cfg_info["refs_dir"])
        if not python_exe.is_file():
            raise FileNotFoundError(f"XTTS python not found: {python_exe}")
        if not script.is_file():
            raise FileNotFoundError(f"XTTS worker script not found: {script}")
        refs = self.cfg_info["refs"]
        if not refs:
            raise ValueError("voice_config.json has no reference order")
        missing = [
            str(refs_dir / f"ref_{rid}.wav")
            for rid in refs
            if not (refs_dir / f"ref_{rid}.wav").is_file()
        ]
        if missing:
            raise FileNotFoundError(f"missing reference WAVs: {missing}")
        args = [
            "--config", str(self.config_path),
            "--refs", ",".join(refs),
            "--refs-dir", str(refs_dir),
            "--temperature", str(self.cfg_info["temperature"]),
            "--device", "cuda",
        ]
        worker = _XTTSWorker(python_exe, script, args, ROOT)
        t0 = time.perf_counter()
        worker.start(timeout=float(config.XTTS_STARTUP_TIMEOUT_SECONDS))
        info = worker.info
        print(
            f"XTTS worker ready in {time.perf_counter() - t0:.2f}s "
            f"(model_load={info.get('model_load_seconds')}s, "
            f"conditioning={info.get('conditioning_seconds')}s, "
            f"vram_peak={info.get('vram_peak_allocated_mib')} MiB)",
            flush=True,
        )
        self.worker = worker
        return worker

    def synth(self, text: str, raw_path: Path, seed: int) -> dict:
        worker = self.ensure_worker()
        raw_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            return worker.synth(text, raw_path, seed, timeout=SYNTH_TIMEOUT_SECONDS)
        except Exception:
            try:
                worker.close()
            except Exception:  # noqa: BLE001
                pass
            self.worker = None
            raise

    def close(self) -> None:
        if self.worker is not None:
            try:
                self.worker.close()
            except Exception:  # noqa: BLE001
                pass
            self.worker = None


def generate_dataset(
    *,
    config_path: Path,
    lines_path: Path,
    output_dir: Path,
) -> int:
    config_path = Path(config_path).resolve()
    lines_path = Path(lines_path).resolve()
    output_dir = Path(output_dir).resolve()
    wav_dir = output_dir / "wavs"
    work_dir = output_dir / "_work"
    wav_dir.mkdir(parents=True, exist_ok=True)
    work_dir.mkdir(parents=True, exist_ok=True)

    cfg_info = read_config(config_path)
    lines = load_lines(lines_path)
    print(
        f"Loaded {len(lines)} scripted lines from {lines_path}; "
        f"voice recipe={cfg_info['label']} refs={cfg_info['refs']} "
        f"temp={cfg_info['temperature']} seed={cfg_info['seed']}.",
        flush=True,
    )

    # Start a clean dataset run without touching anything outside this folder.
    for stale in list(wav_dir.glob("clip_*.wav")) + list(wav_dir.glob("clip_*.tmp.wav")):
        stale.unlink(missing_ok=True)
    for stale in work_dir.glob("*.wav"):
        stale.unlink(missing_ok=True)

    synth = DatasetSynth(cfg_info, config_path)
    started = time.perf_counter()
    rows: list[tuple[str, str]] = []
    clip_records: list[dict] = []
    failed: list[dict] = []
    skipped: list[dict] = []

    try:
        for idx, item in enumerate(lines, start=1):
            category = item["category"]
            text = item["text"]
            if category not in VALID_CATEGORIES:
                skipped.append({"line": idx, "category": category, "text": text, "reason": "unknown category"})
                print(f"SKIP line {idx}: unknown category {category!r}", flush=True)
                continue
            filename = f"clip_{idx:03d}.wav"
            rel = f"wavs/{filename}"
            final_path = wav_dir / filename
            accepted = False
            last_reason = "unknown"
            for attempt in range(MAX_ATTEMPTS):
                seed = int(cfg_info["seed"]) + attempt
                raw_path = work_dir / f"{final_path.stem}_raw{attempt}.wav"
                raw_path.unlink(missing_ok=True)
                try:
                    result = synth.synth(text, raw_path, seed)
                    duration = process_audio(raw_path, final_path)
                    if not (ALLOWED_MIN_SECONDS <= duration <= ALLOWED_MAX_SECONDS):
                        raise ValueError(
                            f"duration {duration:.2f}s outside "
                            f"{ALLOWED_MIN_SECONDS:.1f}-{ALLOWED_MAX_SECONDS:.1f}s"
                        )
                    rows.append((rel, text))
                    clip_records.append(
                        {
                            "wav": rel,
                            "text": text,
                            "category": category,
                            "duration_seconds": round(duration, 3),
                            "sample_rate_hz": TARGET_SAMPLE_RATE,
                            "seed": seed,
                            "synth_seconds": result.get("seconds"),
                        }
                    )
                    print(
                        f"[{idx:02d}/{len(lines)}] {filename} ok {duration:.2f}s "
                        f"synth={result.get('seconds')}s category={category}",
                        flush=True,
                    )
                    accepted = True
                    break
                except Exception as exc:  # noqa: BLE001
                    last_reason = f"{type(exc).__name__}: {exc}"
                    print(f"[{idx:02d}/{len(lines)}] {filename} attempt {attempt + 1} failed: {last_reason}", flush=True)
                finally:
                    try:
                        raw_path.unlink(missing_ok=True)
                    except OSError:
                        pass
                    if not accepted:
                        try:
                            final_path.unlink(missing_ok=True)
                        except OSError:
                            pass
            if not accepted:
                failed.append(
                    {
                        "line": idx,
                        "wav": rel,
                        "category": category,
                        "text": text,
                        "reason": last_reason,
                    }
                )
        elapsed = time.perf_counter() - started
    finally:
        synth.close()

    list_path = output_dir / "dataset.list"
    tmp_list = list_path.with_name(list_path.name + ".tmp")
    tmp_list.write_text(
        "".join(f"{rel}|{text}\n" for rel, text in rows),
        encoding="utf-8",
        newline="\n",
    )
    os.replace(str(tmp_list), str(list_path))

    validation = validate_dataset(
        output_dir,
        min_clips=MIN_CLIPS,
        max_clips=MAX_CLIPS,
    )
    categories: dict[str, dict] = {}
    for record in clip_records:
        bucket = categories.setdefault(record["category"], {"clips": 0, "duration_seconds": 0.0})
        bucket["clips"] += 1
        bucket["duration_seconds"] = round(bucket["duration_seconds"] + record["duration_seconds"], 3)

    metadata = {
        "dataset": "Ellie GPT-SoVITS first-test dataset",
        "created_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
        "total_clips": len(rows),
        "failed_count": len(failed),
        "skipped_count": len(skipped),
        "total_duration_seconds": validation["total_duration_seconds"],
        "total_duration_minutes": validation["total_duration_minutes"],
        "sample_rate_hz": TARGET_SAMPLE_RATE,
        "channels": 1,
        "sample_format": "PCM_16",
        "voice_source": {
            "label": cfg_info["label"],
            "model": cfg_info["model"],
            "config_path": str(config_path.relative_to(ROOT)) if config_path.is_relative_to(ROOT) else str(config_path),
            "reference_order": cfg_info["refs"],
            "reference_files": [
                f"voice_samples/clone_refs/ref_{rid}.wav" for rid in cfg_info["refs"]
            ],
            "temperature": cfg_info["temperature"],
            "seed": cfg_info["seed"],
            "language": cfg_info["language"],
            "device": "cuda",
            "notes": (
                "Synthesized with Ellie's locked H1 XTTS v2 recipe using the "
                "runtime reference order from config.XTTS_REFERENCE_IDS via the "
                "existing .venv_xtts worker; trimmed and peak-normalized to -3 dBFS."
            ),
        },
        "line_source": str(lines_path.relative_to(ROOT)) if lines_path.is_relative_to(ROOT) else str(lines_path),
        "categories": categories,
        "duration_bounds_seconds": validation["duration_bounds_seconds"],
        "clips": clip_records,
        "failed": failed,
        "skipped": skipped,
        "validation": {
            "ok": validation["ok"],
            "errors": validation["errors"],
            "warnings": validation["warnings"],
        },
        "generation_elapsed_seconds": round(elapsed, 2),
        "generator": "training/make_gpt_sovits_dataset.py",
    }
    metadata_path = output_dir / "metadata.json"
    tmp_meta = metadata_path.with_name(metadata_path.name + ".tmp")
    tmp_meta.write_text(json.dumps(metadata, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(str(tmp_meta), str(metadata_path))

    print("\n=== GPT-SoVITS dataset summary ===", flush=True)
    print(f"output: {output_dir}", flush=True)
    print(f"clips: {len(rows)} (failed={len(failed)}, skipped={len(skipped)})", flush=True)
    print(
        f"duration: {validation['total_duration_seconds']:.2f}s "
        f"({validation['total_duration_minutes']:.2f} min)",
        flush=True,
    )
    print(f"sample rate(s): {validation['sample_rates_hz']} Hz, mono", flush=True)
    print(f"validation ok: {validation['ok']}", flush=True)
    for warning in validation["warnings"]:
        print(f"WARNING: {warning}", flush=True)
    for error in validation["errors"]:
        print(f"ERROR: {error}", flush=True)
    for item in skipped:
        print(f"SKIPPED line {item['line']}: {item['reason']}", flush=True)
    for item in failed:
        print(f"FAILED line {item['line']}: {item['reason']}", flush=True)
    return 0 if validation["ok"] and not failed and not skipped else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="Generate Ellie GPT-SoVITS first-test dataset.")
    parser.add_argument("--config", default=str(DEFAULT_CONFIG))
    parser.add_argument("--lines", default=str(DEFAULT_LINES))
    parser.add_argument("--output", default=str(DEFAULT_OUTPUT))
    args = parser.parse_args()
    return generate_dataset(
        config_path=Path(args.config),
        lines_path=Path(args.lines),
        output_dir=Path(args.output),
    )


if __name__ == "__main__":
    raise SystemExit(main())
