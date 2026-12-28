"""Preprocess the Ellie Phase 1 dataset for Piper medium training.

Runs the same VitsDataModule.prepare_data()/setup() that ``piper_tts.train fit``
uses, caches phonemes/audio/mels under training/piper/run/cache, writes the voice
config, then verifies every clip and records the seeded split.
"""

from __future__ import annotations

import csv
import json
import statistics
import sys
import time
from pathlib import Path

import lightning as L
import torch

from piper_tts.phoneme_ids import DEFAULT_PHONEME_ID_MAP
from piper_tts.train.vits.dataset import VitsDataModule
from piper_tts.train.vits.utils import get_cache_id

ROOT = Path(__file__).resolve().parents[2]
CSV_PATH = ROOT / "training" / "dataset" / "metadata.csv"
AUDIO_DIR = ROOT / "training" / "dataset" / "wavs"
RUN_DIR = ROOT / "training" / "piper" / "run"
CACHE_DIR = RUN_DIR / "cache"
VOICE_CONFIG = RUN_DIR / "ellie-medium.json"
BASE_CONFIG = ROOT / "training" / "piper" / "base" / "en_US-lessac-medium.config.json"
REPORT_PATH = RUN_DIR / "preprocess_report.json"
SPLIT_PATH = RUN_DIR / "split_seed20261227.json"

VOICE_NAME = "ellie"
ESPEAK_VOICE = "en-us"
SAMPLE_RATE = 22050
NUM_SYMBOLS = 256
NUM_SPEAKERS = 1
VALIDATION_SPLIT = 0.1
NUM_TEST_EXAMPLES = 5
BATCH_SIZE = 8  # only recorded in split/manifest; DataLoader batching is set by train config
NUM_WORKERS = 0
LENGTH_BUCKETING = True
SEED = 20261227


def main() -> int:
    t0 = time.time()
    L.seed_everything(SEED, workers=True)

    # ---- source metadata checks -------------------------------------------
    rows: list[tuple[str, str]] = []
    with CSV_PATH.open("r", encoding="utf-8", newline="") as f:
        for row in csv.reader(f, delimiter="|"):
            if not row:
                continue
            if len(row) != 2:
                raise SystemExit(f"Bad metadata row ({len(row)} cols): {row!r}")
            rows.append((row[0], row[1]))

    missing_wavs = [utt for utt, _ in rows if not (AUDIO_DIR / utt).is_file()]
    print(f"metadata rows: {len(rows)}  missing wavs: {len(missing_wavs)}")
    if missing_wavs:
        print("MISSING:", missing_wavs[:20])
        return 1

    # ---- run the real Piper preprocessing --------------------------------
    dm = VitsDataModule(
        csv_path=CSV_PATH,
        audio_dir=AUDIO_DIR,
        cache_dir=CACHE_DIR,
        espeak_voice=ESPEAK_VOICE,
        config_path=VOICE_CONFIG,
        voice_name=VOICE_NAME,
        sample_rate=SAMPLE_RATE,
        num_symbols=NUM_SYMBOLS,
        num_speakers=NUM_SPEAKERS,
        batch_size=BATCH_SIZE,
        validation_split=VALIDATION_SPLIT,
        num_test_examples=NUM_TEST_EXAMPLES,
        num_workers=NUM_WORKERS,
        length_bucketing=LENGTH_BUCKETING,
    )
    print(f"preprocessing into {CACHE_DIR} ...", flush=True)
    t_prep = time.time()
    dm.prepare_data()
    print(f"prepare_data done in {time.time() - t_prep:.1f}s", flush=True)

    # ---- verify cache -----------------------------------------------------
    problems: list[str] = []
    durations: list[float] = []
    phoneme_counts: list[int] = []
    id_counts: list[int] = []
    used_phoneme_ids: set[int] = set()
    rows_meta: list[dict] = []
    for row_number, (utt, text) in enumerate(rows, start=1):
        cache_id = get_cache_id(row_number, text)
        paths = {
            "text": CACHE_DIR / f"{cache_id}.txt",
            "phonemes_txt": CACHE_DIR / f"{cache_id}.phonemes.txt",
            "phonemes_pt": CACHE_DIR / f"{cache_id}.phonemes.pt",
            "audio_pt": CACHE_DIR / f"{cache_id}.audio.pt",
            "spec_pt": CACHE_DIR / f"{cache_id}.spec.pt",
        }
        absent = [k for k, p in paths.items() if not p.is_file()]
        if absent:
            problems.append(f"{utt}: missing cache files {absent}")
            continue

        ph_text = paths["phonemes_txt"].read_text(encoding="utf-8").strip()
        if not ph_text:
            problems.append(f"{utt}: empty phoneme text")

        ids = torch.load(paths["phonemes_pt"], weights_only=True)
        if ids.ndim != 1 or ids.numel() == 0:
            problems.append(f"{utt}: bad phoneme ids shape {tuple(ids.shape)}")
        max_id = int(ids.max())
        if max_id >= NUM_SYMBOLS or int(ids.min()) < 0:
            problems.append(f"{utt}: phoneme id out of range [{int(ids.min())}, {max_id}]")
        used_phoneme_ids.update(int(x) for x in ids.unique().tolist())

        audio = torch.load(paths["audio_pt"], weights_only=True)
        spec = torch.load(paths["spec_pt"], weights_only=True)
        if audio.ndim != 1 or audio.numel() == 0:
            problems.append(f"{utt}: bad audio tensor shape {tuple(audio.shape)}")
        secs = audio.numel() / SAMPLE_RATE
        if secs < 0.5 or secs > 30:
            problems.append(f"{utt}: suspicious duration {secs:.2f}s")
        # spectrogram_torch pads (n_fft - hop)/2 each side and uses center=False:
        # frames = (L + 2*384 - 1024) // 256 + 1 = L // 256
        expected_frames = audio.numel() // 256
        if spec.shape != (513, expected_frames):
            problems.append(
                f"{utt}: spec shape {tuple(spec.shape)} != expected (513, {expected_frames})"
            )
        if not torch.isfinite(audio).all() or not torch.isfinite(spec).all():
            problems.append(f"{utt}: non-finite audio/spec values")

        durations.append(secs)
        phoneme_counts.append(len(ph_text))
        id_counts.append(int(ids.numel()))
        rows_meta.append(
            {
                "row": row_number,
                "wav": utt,
                "cache_id": cache_id,
                "seconds": round(secs, 3),
                "phonemes": ph_text,
                "phoneme_chars": len(ph_text),
                "phoneme_ids": int(ids.numel()),
                "max_id": max_id,
                "spec_shape": list(spec.shape),
            }
        )

    # per-file-type cache totals
    cache_counts = {
        ext: len(list(CACHE_DIR.glob(f"*{ext}"))) for ext in (".txt", ".phonemes.txt", ".phonemes.pt", ".audio.pt", ".spec.pt")
    }

    # ---- config / phoneme map --------------------------------------------
    assert dm.piper_config is not None
    generated_config = json.loads(VOICE_CONFIG.read_text(encoding="utf-8"))
    base_config = json.loads(BASE_CONFIG.read_text(encoding="utf-8"))
    gen_map = generated_config["phoneme_id_map"]
    base_map = base_config["phoneme_id_map"]
    map_same = gen_map == base_map
    default_map_same = {k: v for k, v in DEFAULT_PHONEME_ID_MAP.items()} == gen_map
    # The 1.9.2 default espeak map keeps every base id and appends new IPA symbols
    # (ids 154-165, rows that exist but were untrained in the Lessac checkpoint).
    map_superset_of_base = set(base_map) <= set(gen_map) and all(gen_map.get(k) == v for k, v in base_map.items())
    added_symbols = sorted(set(gen_map) - set(base_map))
    new_symbols_used = sorted(
        k
        for k in added_symbols
        if any({int(x) for x in gen_map[k]}.intersection(used_phoneme_ids))
    )
    if not default_map_same:
        problems.append("generated phoneme_id_map differs from piper_tts default")
    if not map_superset_of_base:
        problems.append("generated phoneme_id_map is not a superset of the base en_US-lessac-medium map")
    phoneme_counts_cfg = generated_config.get("phoneme_counts", {})
    if not phoneme_counts_cfg:
        problems.append("config has no phoneme_counts")

    # ---- split (seeded at module level) ----------------------------------
    dm.setup("fit")
    assert dm.train_dataset is not None and dm.val_dataset is not None and dm.test_dataset is not None

    def rows_for(ds) -> list[int]:
        return [int(i) for i in ds.indices]

    train_idx = rows_for(dm.train_dataset)
    val_idx = rows_for(dm.val_dataset)
    test_idx = rows_for(dm.test_dataset)

    split = {
        "seed": SEED,
        "note": "Reference split drawn by the preprocess script; the fit run re-draws with the same seed after model init.",
        "train": [{"row": i + 1, "wav": rows[i][0], "text": rows[i][1]} for i in train_idx],
        "val": [{"row": i + 1, "wav": rows[i][0], "text": rows[i][1]} for i in val_idx],
        "test": [{"row": i + 1, "wav": rows[i][0], "text": rows[i][1]} for i in test_idx],
    }
    SPLIT_PATH.write_text(json.dumps(split, ensure_ascii=False, indent=2), encoding="utf-8")

    all_ids = set(train_idx) | set(val_idx) | set(test_idx)
    if len(train_idx) + len(val_idx) + len(test_idx) != len(rows) or len(all_ids) != len(rows):
        problems.append("split is not a disjoint partition of all rows")
    if set(train_idx) & set(val_idx) or set(train_idx) & set(test_idx) or set(val_idx) & set(test_idx):
        problems.append("split overlaps between train/val/test")

    # ---- report -----------------------------------------------------------
    report = {
        "dataset": {
            "csv": str(CSV_PATH.relative_to(ROOT)),
            "audio_dir": str(AUDIO_DIR.relative_to(ROOT)),
            "rows": len(rows),
            "missing_wavs": missing_wavs,
            "seconds_total": round(sum(durations), 3),
            "seconds_min": round(min(durations), 3),
            "seconds_median": round(statistics.median(durations), 3),
            "seconds_max": round(max(durations), 3),
            "phoneme_chars_total": sum(phoneme_counts),
            "phoneme_ids_total": sum(id_counts),
            "unique_phoneme_ids_used": len(used_phoneme_ids),
            "max_phoneme_id_used": max(used_phoneme_ids) if used_phoneme_ids else None,
            "spec_shape_sample": rows_meta[0]["spec_shape"] if rows_meta else None,
        },
        "cache": {
            "dir": str(CACHE_DIR.relative_to(ROOT)),
            "counts": cache_counts,
            "seconds": round(time.time() - t_prep, 1),
        },
        "config": {
            "path": str(VOICE_CONFIG.relative_to(ROOT)),
            "phoneme_map_entries": len(gen_map),
            "base_phoneme_map_entries": len(base_map),
            "phoneme_map_matches_base": map_same,
            "phoneme_map_superset_of_base": map_superset_of_base,
            "phoneme_map_matches_default": default_map_same,
            "phoneme_map_symbols_added_vs_base": added_symbols,
            "phoneme_map_added_symbols_used_in_dataset": new_symbols_used,
            "phoneme_counts_entries": len(phoneme_counts_cfg),
            "espeak": generated_config.get("espeak"),
            "sample_rate": generated_config.get("audio", {}).get("sample_rate"),
            "inference": generated_config.get("inference"),
            "piper_version": generated_config.get("piper_version"),
        },
        "split": {
            "seed": SEED,
            "validation_split": VALIDATION_SPLIT,
            "num_test_examples": NUM_TEST_EXAMPLES,
            "train": len(train_idx),
            "val": len(val_idx),
            "test": len(test_idx),
            "manifest": str(SPLIT_PATH.relative_to(ROOT)),
        },
        "problems": problems,
        "samples": rows_meta[:3],
        "elapsed_seconds": round(time.time() - t0, 1),
    }
    REPORT_PATH.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"cache files: {cache_counts}")
    print(f"clips: {len(rows)}  total audio: {sum(durations)/60:.2f} min  ({min(durations):.2f}-{max(durations):.2f}s, median {statistics.median(durations):.2f}s)")
    print(f"phoneme chars total: {sum(phoneme_counts)}  phoneme-id tokens total: {sum(id_counts)}  unique ids: {len(used_phoneme_ids)}")
    print(
        f"phoneme map entries: {len(gen_map)} (base {len(base_map)}, superset: {map_superset_of_base}, "
        f"matches default: {default_map_same})  phoneme_counts entries: {len(phoneme_counts_cfg)}"
    )
    print(f"max phoneme id used: {max(used_phoneme_ids)}  added-vs-base symbols used: {new_symbols_used}")
    print(f"split: train={len(train_idx)} val={len(val_idx)} test={len(test_idx)}  -> {SPLIT_PATH.relative_to(ROOT)}")
    print(f"problems: {len(problems)}")
    for p in problems[:20]:
        print("  PROBLEM:", p)
    print(f"report: {REPORT_PATH.relative_to(ROOT)}  elapsed {time.time() - t0:.1f}s")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
