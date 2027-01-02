"""Persistent GPT-SoVITS v2Pro worker for Ellie's native voice.

Runs under the isolated ``C:\\EllieVoice\\venv`` interpreter with cwd set to the
GPT-SoVITS checkout. The model is loaded once, then synth requests are served
over stdin/stdout (JSON lines). Stdout is reserved for the protocol; all
third-party output is redirected to stderr.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import traceback
import wave
from pathlib import Path

os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")

# Reserve the real stdout for JSON protocol messages, redirect fd 1 and
# sys.stdout to stderr so GPT-SoVITS prints/tqdm cannot corrupt the protocol.
_PROTO = os.fdopen(os.dup(1), "w", encoding="utf-8", buffering=1, newline="\n")
os.dup2(2, 1)
sys.stdout = sys.stderr
try:
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:  # noqa: BLE001
    pass


def emit(payload: dict) -> None:
    _PROTO.write(json.dumps(payload, ensure_ascii=True, separators=(",", ":")) + "\n")
    _PROTO.flush()


def mib(value: float) -> float:
    return round(float(value) / (1024.0 * 1024.0), 1)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo", required=True)
    parser.add_argument("--sovits", required=True)
    parser.add_argument("--gpt", required=True)
    parser.add_argument("--ref-audio", required=True)
    parser.add_argument("--prompt-text", required=True)
    parser.add_argument("--prompt-lang", default="en")
    parser.add_argument("--text-lang", default="en")
    parser.add_argument("--bert-dir", required=True)
    parser.add_argument("--hubert-dir", required=True)
    parser.add_argument("--device", default="cuda", choices=["cuda", "cpu"])
    parser.add_argument("--is-half", action="store_true")
    parser.add_argument("--top-k", type=int, default=5)
    parser.add_argument("--top-p", type=float, default=1.0)
    parser.add_argument("--temperature", type=float, default=1.0)
    parser.add_argument("--split-method", default="cut5")
    parser.add_argument("--batch-size", type=int, default=1)
    parser.add_argument("--speed-factor", type=float, default=1.0)
    parser.add_argument("--repetition-penalty", type=float, default=1.35)
    parser.add_argument("--no-parallel-infer", action="store_true")
    return parser.parse_args()


def write_wav(path: Path, audio, sample_rate: int) -> None:
    import numpy as np

    arr = np.asarray(audio)
    if arr.ndim > 1:
        arr = arr.reshape(-1)
    if arr.dtype != np.int16:
        arr = (np.clip(arr.astype(np.float32), -1.0, 1.0) * 32767.0).astype(np.int16)
    tmp = path.with_name(path.stem + ".tmp.wav")
    with wave.open(str(tmp), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(int(sample_rate))
        wf.writeframes(arr.tobytes())
    os.replace(str(tmp), str(path))


def main() -> int:
    args = parse_args()
    try:
        repo = Path(args.repo).resolve()
        os.chdir(repo)
        # Proven GPT-SoVITS import pattern: checkout root + GPT_SoVITS on path.
        sys.path.insert(0, str(repo))
        sys.path.insert(0, str(repo / "GPT_SoVITS"))

        for label, value in (
            ("SoVITS checkpoint", args.sovits),
            ("GPT checkpoint", args.gpt),
            ("reference audio", args.ref_audio),
            ("BERT directory", args.bert_dir),
            ("HuBERT directory", args.hubert_dir),
        ):
            if not Path(value).exists():
                raise FileNotFoundError(f"{label} not found: {value}")

        t_import = time.perf_counter()
        import numpy as np  # noqa: F401
        import torch
        from GPT_SoVITS.TTS_infer_pack.TTS import TTS, TTS_Config

        import_seconds = time.perf_counter() - t_import

        if args.device == "cuda" and not torch.cuda.is_available():
            raise RuntimeError("CUDA requested for Ellie voice but torch.cuda.is_available() is False")

        emit(
            {
                "event": "loading",
                "pid": os.getpid(),
                "device": args.device,
                "torch": torch.__version__,
                "import_seconds": round(import_seconds, 2),
            }
        )

        # Upstream TTS_Config lowercases version before a case-sensitive assert,
        # so v2Pro cannot be passed through its dict/YAML constructor. Build the
        # config then set the exact v2Pro fields (including cnhuhbert_base_path).
        cfg = TTS_Config()
        cfg.device = args.device
        cfg.is_half = bool(args.is_half)
        cfg.version = "v2Pro"
        cfg.t2s_weights_path = str(args.gpt)
        cfg.vits_weights_path = str(args.sovits)
        cfg.bert_base_path = str(args.bert_dir)
        cfg.cnhuhbert_base_path = str(args.hubert_dir)
        cfg.languages = cfg.v2_languages
        cfg.update_configs()

        if args.device == "cuda":
            torch.cuda.reset_peak_memory_stats()
        t_load = time.perf_counter()
        tts = TTS(cfg)
        if args.device == "cuda":
            torch.cuda.synchronize()
        load_seconds = time.perf_counter() - t_load

        ready = {
            "event": "ready",
            "pid": os.getpid(),
            "model": "GPT-SoVITS-v2Pro",
            "device": args.device,
            "gpu": torch.cuda.get_device_name(0) if args.device == "cuda" else None,
            "vram_total_mib": (
                round(torch.cuda.get_device_properties(0).total_memory / 1024**2, 1)
                if args.device == "cuda"
                else None
            ),
            "torch": torch.__version__,
            "import_seconds": round(import_seconds, 2),
            "model_load_seconds": round(load_seconds, 2),
            "total_startup_seconds": round(import_seconds + load_seconds, 2),
            "reference": Path(args.ref_audio).name,
            "prompt_lang": args.prompt_lang,
            "text_lang": args.text_lang,
            "temperature": args.temperature,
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
                emit(
                    {
                        "id": req_id,
                        "ok": False,
                        "error_type": "BadRequest",
                        "error": f"unknown command {cmd!r}",
                    }
                )
                continue

            try:
                text = str(req.get("text") or "").strip()
                if not text:
                    raise ValueError("empty text")
                out_path = Path(req["out_path"])
                out_path.parent.mkdir(parents=True, exist_ok=True)

                inputs = {
                    "text": text,
                    "text_lang": args.text_lang,
                    "ref_audio_path": str(args.ref_audio),
                    "prompt_text": args.prompt_text,
                    "prompt_lang": args.prompt_lang,
                    "top_k": int(args.top_k),
                    "top_p": float(args.top_p),
                    "temperature": float(args.temperature),
                    "text_split_method": str(args.split_method),
                    "batch_size": int(args.batch_size),
                    "speed_factor": float(args.speed_factor),
                    "return_fragment": False,
                    "parallel_infer": not bool(args.no_parallel_infer),
                    "repetition_penalty": float(args.repetition_penalty),
                }

                if args.device == "cuda":
                    torch.cuda.reset_peak_memory_stats()
                    torch.cuda.synchronize()
                t0 = time.perf_counter()
                first_yield = None
                result = None
                for sr, audio in tts.run(inputs):
                    if first_yield is None:
                        first_yield = time.perf_counter() - t0
                    result = (int(sr), audio)
                if args.device == "cuda":
                    torch.cuda.synchronize()
                elapsed = time.perf_counter() - t0
                if result is None:
                    raise RuntimeError("GPT-SoVITS returned no audio")
                sr, audio = result
                arr = np.asarray(audio).reshape(-1)
                write_wav(out_path, arr, sr)

                response = {
                    "id": req_id,
                    "ok": True,
                    "path": str(out_path),
                    "seconds": round(elapsed, 3),
                    "first_audio_seconds": round(first_yield if first_yield is not None else elapsed, 3),
                    "audio_seconds": round(arr.size / float(sr), 3),
                    "sample_rate": sr,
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
