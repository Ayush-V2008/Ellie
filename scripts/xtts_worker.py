"""Persistent zero-shot XTTS v2 worker for Ellie.

Runs under the isolated ``.venv_xtts`` interpreter. Loads the XTTS v2 model and
computes the speaker conditioning latents ONCE at startup, then serves synth
requests over stdin/stdout (JSON lines) until shutdown. Stdout is reserved for
the protocol; everything else (library prints, warnings, tracebacks) goes to
stderr so the parent can log it without corrupting the protocol.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import traceback
from pathlib import Path

os.environ.setdefault("COQUI_TOS_AGREED", "1")
os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")

# Reserve the real stdout handle for JSON protocol messages, then point fd 1
# (and sys.stdout) at stderr so third-party prints cannot break the protocol.
_PROTO = os.fdopen(os.dup(1), "w", encoding="utf-8", buffering=1, newline="\n")
os.dup2(2, 1)
sys.stdout = sys.stderr


def emit(payload: dict) -> None:
    _PROTO.write(json.dumps(payload, ensure_ascii=True, separators=(",", ":")) + "\n")
    _PROTO.flush()


def mib(value: float) -> float:
    return round(float(value) / (1024.0 * 1024.0), 1)


def parse_args() -> argparse.Namespace:
    root = Path(__file__).resolve().parent.parent
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", default=str(root / "voice_samples" / "voice_config.json"))
    parser.add_argument("--refs", default="004,010,013,018,022")
    parser.add_argument("--refs-dir", default=str(root / "voice_samples" / "clone_refs"))
    parser.add_argument("--temperature", type=float, default=None)
    parser.add_argument("--device", default="cuda", choices=["cuda", "cpu"])
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    try:
        import numpy as np  # noqa: F401  (ensures torch/numpy consistency early)
        import soundfile as sf
        import torch
        from TTS.api import TTS

        cfg = json.loads(Path(args.config).read_text(encoding="utf-8"))
        inference = dict(cfg.get("inference") or {})
        model_name = str(
            (cfg.get("model") or {}).get("name")
            or "tts_models/multilingual/multi-dataset/xtts_v2"
        )
        temperature = (
            float(args.temperature)
            if args.temperature is not None
            else float(inference["temperature"])
        )
        language = "en"

        ref_ids = [part.strip() for part in str(args.refs).split(",") if part.strip()]
        ref_files = [Path(args.refs_dir) / f"ref_{ref_id}.wav" for ref_id in ref_ids]
        missing = [str(p) for p in ref_files if not p.is_file()]
        if not ref_files or missing:
            raise FileNotFoundError(f"missing XTTS reference WAVs: {missing or ref_files}")

        if args.device == "cuda" and not torch.cuda.is_available():
            raise RuntimeError("CUDA requested for XTTS but torch.cuda.is_available() is False")

        emit({"event": "loading", "pid": os.getpid(), "device": args.device, "torch": torch.__version__})

        t_load = time.perf_counter()
        tts = TTS(model_name, progress_bar=False).to(args.device)
        model = tts.synthesizer.tts_model
        model.eval()
        if args.device == "cuda":
            torch.cuda.synchronize()
        load_seconds = time.perf_counter() - t_load

        t_cond = time.perf_counter()
        with torch.inference_mode():
            gpt_cond_latent, speaker_embedding = model.get_conditioning_latents(
                audio_path=[str(p) for p in ref_files],
                max_ref_length=30,
                gpt_cond_len=int(inference.get("gpt_cond_len", 6)),
                gpt_cond_chunk_len=int(inference.get("gpt_cond_chunk_len", 6)),
                sound_norm_refs=False,
            )
        if args.device == "cuda":
            torch.cuda.synchronize()
        cond_seconds = time.perf_counter() - t_cond

        ready = {
            "event": "ready",
            "pid": os.getpid(),
            "model": model_name,
            "device": args.device,
            "gpu": torch.cuda.get_device_name(0) if args.device == "cuda" else None,
            "vram_total_mib": (
                round(torch.cuda.get_device_properties(0).total_memory / 1024**2, 1)
                if args.device == "cuda"
                else None
            ),
            "torch": torch.__version__,
            "model_load_seconds": round(load_seconds, 2),
            "conditioning_seconds": round(cond_seconds, 2),
            "total_startup_seconds": round(load_seconds + cond_seconds, 2),
            "references": [p.name for p in ref_files],
            "temperature": temperature,
            "language": language,
            "gpt_cond_latent_shape": list(gpt_cond_latent.shape),
            "speaker_embedding_shape": list(speaker_embedding.shape),
        }
        if args.device == "cuda":
            ready["vram_peak_allocated_mib"] = mib(torch.cuda.max_memory_allocated())
            ready["vram_peak_reserved_mib"] = mib(torch.cuda.max_memory_reserved())
        emit(ready)

        for raw_line in sys.stdin:
            line = raw_line.strip()
            if not line:
                continue
            try:
                req = json.loads(line)
            except Exception as exc:  # noqa: BLE001
                emit({"ok": False, "error_type": "BadRequest", "error": f"invalid JSON: {exc}"})
                continue

            cmd = req.get("cmd")
            req_id = req.get("id")
            if cmd == "shutdown":
                emit({"id": req_id, "ok": True, "event": "shutdown"})
                break
            if cmd == "ping":
                emit({"id": req_id, "ok": True, "event": "pong", "pid": os.getpid()})
                continue
            if cmd != "synth":
                emit({"id": req_id, "ok": False, "error_type": "BadRequest", "error": f"unknown command {cmd!r}"})
                continue

            try:
                text = str(req.get("text") or "").strip()
                if not text:
                    raise ValueError("empty text")
                out_path = Path(req["out_path"])
                out_path.parent.mkdir(parents=True, exist_ok=True)
                seed = int(req["seed"])

                if args.device == "cuda":
                    torch.cuda.reset_peak_memory_stats()
                torch.manual_seed(seed)
                if args.device == "cuda":
                    torch.cuda.manual_seed_all(seed)
                    torch.cuda.synchronize()

                t0 = time.perf_counter()
                with torch.inference_mode():
                    out = model.inference(
                        text,
                        language=language,
                        gpt_cond_latent=gpt_cond_latent,
                        speaker_embedding=speaker_embedding,
                        temperature=temperature,
                        length_penalty=float(inference.get("length_penalty", 1.0)),
                        repetition_penalty=float(inference.get("repetition_penalty", 10.0)),
                        top_k=int(inference.get("top_k", 50)),
                        top_p=float(inference.get("top_p", 0.85)),
                        speed=float(inference.get("speed", 1.0)),
                        enable_text_splitting=False,
                    )
                if args.device == "cuda":
                    torch.cuda.synchronize()
                elapsed = time.perf_counter() - t0

                wav = np.asarray(out["wav"], dtype=np.float32)
                tmp_path = out_path.with_name(out_path.stem + ".tmp.wav")
                sf.write(str(tmp_path), wav, 24000, subtype="PCM_16", format="WAV")
                os.replace(str(tmp_path), str(out_path))

                response = {
                    "id": req_id,
                    "ok": True,
                    "path": str(out_path),
                    "seed": seed,
                    "temperature": temperature,
                    "seconds": round(elapsed, 3),
                    "audio_seconds": round(len(wav) / 24000.0, 3),
                    "sample_rate": 24000,
                }
                if args.device == "cuda":
                    response["vram_peak_allocated_mib"] = mib(torch.cuda.max_memory_allocated())
                    response["vram_peak_reserved_mib"] = mib(torch.cuda.max_memory_reserved())
                emit(response)
            except Exception as exc:  # noqa: BLE001
                traceback.print_exc(file=sys.stderr)
                emit(
                    {
                        "id": req_id,
                        "ok": False,
                        "error_type": type(exc).__name__,
                        "error": str(exc),
                        "traceback": traceback.format_exc(),
                    }
                )
    except Exception as exc:  # noqa: BLE001
        traceback.print_exc(file=sys.stderr)
        emit(
            {
                "event": "startup_error",
                "error_type": type(exc).__name__,
                "error": str(exc),
                "traceback": traceback.format_exc(),
            }
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
