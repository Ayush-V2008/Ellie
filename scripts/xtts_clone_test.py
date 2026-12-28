"""Zero-shot Ellie voice clone with Coqui XTTS v2 (no training)."""

from __future__ import annotations

import argparse
import json
import os
import time
import traceback
from pathlib import Path

os.environ.setdefault("COQUI_TOS_AGREED", "1")

ROOT = Path(__file__).resolve().parent.parent
REFS_DIR = ROOT / "voice_samples" / "clone_refs"
OUT_DIR = ROOT / "voice_samples"
REPORT_PATH = OUT_DIR / "clone_test_report.json"

# Cleanest samples (Whisper transcript matched manifest), trimmed and peak-normalized.
REF_IDS = ["004", "022", "010", "013", "018"]

TEST_LINES = [
    "Good morning. You slept late again, did you not?",
    "That boss fight took you nine tries. Nine.",
    "Fine, five more minutes. Then I am opening your books myself.",
]


def mi_b(value: float) -> float:
    return round(float(value) / (1024.0 * 1024.0), 1)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--device", default="cuda", choices=["cuda", "cpu"])
    parser.add_argument("--seed", type=int, default=1234)
    parser.add_argument("--gpt-cond-len", type=int, default=6)
    args = parser.parse_args()

    import soundfile as sf
    import torch
    from TTS.api import TTS

    report: dict = {
        "model": "tts_models/multilingual/multi-dataset/xtts_v2",
        "requested_device": args.device,
        "torch": torch.__version__,
        "cuda_available": bool(torch.cuda.is_available()),
        "references": [],
        "lines": [],
        "errors": [],
    }
    if torch.cuda.is_available():
        props = torch.cuda.get_device_properties(0)
        report["gpu"] = props.name
        report["vram_total_mib"] = round(props.total_memory / 1024**2, 1)
        report["vram_free_before_mib"] = round(
            torch.cuda.mem_get_info()[0] / 1024**2, 1
        )

    refs = [REFS_DIR / f"ref_{i}.wav" for i in REF_IDS]
    report["references"] = [p.name for p in refs]
    for p in refs:
        assert p.is_file(), f"missing reference {p}"

    torch.manual_seed(args.seed)
    if args.device == "cuda" and torch.cuda.is_available():
        torch.cuda.manual_seed_all(args.seed)
        torch.cuda.empty_cache()

    load_t0 = time.perf_counter()
    try:
        tts = TTS(
            "tts_models/multilingual/multi-dataset/xtts_v2",
            progress_bar=False,
        ).to(args.device)
        model = tts.synthesizer.tts_model
        model.eval()
    except Exception as exc:  # noqa: BLE001
        report["errors"].append(
            {
                "stage": "model_load",
                "type": type(exc).__name__,
                "message": str(exc),
                "traceback": traceback.format_exc(),
            }
        )
        REPORT_PATH.write_text(json.dumps(report, indent=2), encoding="utf-8")
        raise

    if torch.cuda.is_available():
        torch.cuda.synchronize()
    report["model_load_seconds"] = round(time.perf_counter() - load_t0, 2)

    try:
        cond_t0 = time.perf_counter()
        gpt_cond_latent, speaker_embedding = model.get_conditioning_latents(
            audio_path=[str(p) for p in refs],
            max_ref_length=30,
            gpt_cond_len=args.gpt_cond_len,
            gpt_cond_chunk_len=6,
            sound_norm_refs=False,
        )
        if torch.cuda.is_available():
            torch.cuda.synchronize()
        report["conditioning_seconds"] = round(time.perf_counter() - cond_t0, 2)
        report["gpt_cond_latent_shape"] = list(gpt_cond_latent.shape)
        report["speaker_embedding_shape"] = list(speaker_embedding.shape)
    except Exception as exc:  # noqa: BLE001
        report["errors"].append(
            {
                "stage": "conditioning_latents",
                "type": type(exc).__name__,
                "message": str(exc),
                "traceback": traceback.format_exc(),
            }
        )
        REPORT_PATH.write_text(json.dumps(report, indent=2), encoding="utf-8")
        raise

    for idx, text in enumerate(TEST_LINES, start=1):
        out_path = OUT_DIR / f"clone_test_{idx}.wav"
        entry: dict = {"index": idx, "text": text, "file": out_path.name}
        try:
            if torch.cuda.is_available() and args.device == "cuda":
                torch.cuda.reset_peak_memory_stats()
                torch.cuda.synchronize()
            torch.manual_seed(args.seed + idx)
            if torch.cuda.is_available() and args.device == "cuda":
                torch.cuda.manual_seed_all(args.seed + idx)
            t0 = time.perf_counter()
            with torch.inference_mode():
                out = model.inference(
                    text,
                    language="en",
                    gpt_cond_latent=gpt_cond_latent,
                    speaker_embedding=speaker_embedding,
                    temperature=0.75,
                    length_penalty=1.0,
                    repetition_penalty=10.0,
                    top_k=50,
                    top_p=0.85,
                    speed=1.0,
                    enable_text_splitting=False,
                )
            if torch.cuda.is_available() and args.device == "cuda":
                torch.cuda.synchronize()
            elapsed = time.perf_counter() - t0
            wav = out["wav"]
            sf.write(str(out_path), wav, 24000, subtype="PCM_16")
            entry.update(
                {
                    "status": "ok",
                    "seconds": round(elapsed, 2),
                    "audio_seconds": round(len(wav) / 24000.0, 2),
                }
            )
            if torch.cuda.is_available() and args.device == "cuda":
                entry["vram_peak_allocated_mib"] = mi_b(
                    torch.cuda.max_memory_allocated()
                )
                entry["vram_peak_reserved_mib"] = mi_b(
                    torch.cuda.max_memory_reserved()
                )
                entry["vram_allocated_after_mib"] = mi_b(
                    torch.cuda.memory_allocated()
                )
            print(
                f"LINE {idx} ok seconds={entry['seconds']} "
                f"audio={entry['audio_seconds']}s "
                f"peak_alloc={entry.get('vram_peak_allocated_mib', 'n/a')}MiB "
                f"peak_reserved={entry.get('vram_peak_reserved_mib', 'n/a')}MiB",
                flush=True,
            )
        except Exception as exc:  # noqa: BLE001
            entry.update(
                {
                    "status": "error",
                    "error_type": type(exc).__name__,
                    "error": str(exc),
                    "traceback": traceback.format_exc(),
                }
            )
            report["errors"].append(
                {
                    "stage": f"line_{idx}",
                    "type": type(exc).__name__,
                    "message": str(exc),
                    "traceback": traceback.format_exc(),
                }
            )
            print(f"LINE {idx} ERROR {type(exc).__name__}: {exc}", flush=True)
            report["lines"].append(entry)
            REPORT_PATH.write_text(json.dumps(report, indent=2), encoding="utf-8")
            raise
        report["lines"].append(entry)
        REPORT_PATH.write_text(json.dumps(report, indent=2), encoding="utf-8")

    if torch.cuda.is_available() and args.device == "cuda":
        report["vram_peak_allocated_mib"] = mi_b(torch.cuda.max_memory_allocated())
        report["vram_peak_reserved_mib"] = mi_b(torch.cuda.max_memory_reserved())
    report["status"] = "ok"
    REPORT_PATH.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print("REPORT " + json.dumps(report), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
