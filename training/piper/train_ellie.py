"""Ellie Piper trainer wrapper.

Same as `python -m piper_tts.train`, with two additions:

1. The always-on `last.ckpt` is written every N epochs (default 5) instead of
   every epoch, so the 4 GB laptop does not spend ~40 s per epoch writing an
   807 MB checkpoint. Top-k `val_mel` checkpoints (and `val_mos` when enabled)
   keep the upstream behaviour. Set ELLIE_LAST_CKPT_EVERY=1 to save `last.ckpt`
   every epoch.
2. At the end of epochs 100, 200, 300 and 500 (1-based; override with
   ELLIE_MILESTONE_EPOCHS, set empty to disable) a MilestoneExportCallback
   writes a lightweight export checkpoint under
   `<default_root_dir>/milestones/epoch_XXXX/`, exports it to ONNX with
   piper_tts's exporter, and synthesizes the same 3 lines from
   training/piper/test_lines.txt through the ONNX model on CPU (subprocess
   with CUDA_VISIBLE_DEVICES=""). Outputs: ellie-epochXXXX.ckpt, .onnx,
   .onnx.json, line_1.wav, line_2.wav, line_3.wav, report.json, milestone.log.
   Export failures are logged/written to report.json and do not stop training.

Run from the repo root:
    .venv_piper\\Scripts\\python.exe training/piper/train_ellie.py fit --config training/piper/train_config.yaml
Resume (use the same max_epochs so the LR schedule matches):
    .venv_piper\\Scripts\\python.exe training/piper/train_ellie.py fit --config training/piper/train_config.yaml ^
        --ckpt_path <path-to-last.ckpt>
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import traceback
from pathlib import Path

import lightning
import piper_tts.train.__main__ as piper_train
import torch
from lightning.pytorch.callbacks import Callback, ModelCheckpoint

_MONITOR = "val_mel"
_ROOT = Path(__file__).resolve().parent.parent.parent
_EXPORT_SCRIPT = _ROOT / "training" / "piper" / "export_milestone.py"
_TEST_LINES = _ROOT / "training" / "piper" / "test_lines.txt"
_VOICE_CONFIG = _ROOT / "training" / "piper" / "run" / "ellie-medium.json"
_DEFAULT_MILESTONE_EPOCHS = "100,200,300,500"


class MilestoneExportCallback(Callback):
    """Checkpoint + ONNX export + 3-line listening test at fixed epochs."""

    def __init__(
        self,
        epochs: list[int],
        export_script: Path = _EXPORT_SCRIPT,
        test_lines: Path = _TEST_LINES,
        voice_config: Path = _VOICE_CONFIG,
    ) -> None:
        super().__init__()
        self.epochs = sorted(set(int(e) for e in epochs if int(e) > 0))
        self.export_script = Path(export_script)
        self.test_lines = Path(test_lines)
        self.voice_config = Path(voice_config)

    def _resolve(self, path: Path | str) -> Path:
        path = Path(path)
        return path if path.is_absolute() else _ROOT / path

    def on_validation_epoch_end(self, trainer, pl_module) -> None:  # type: ignore[override]
        if trainer.sanity_checking:
            return
        epoch = int(trainer.current_epoch) + 1  # 1-based milestone label
        if epoch not in self.epochs:
            return

        base_dir = self._resolve(trainer.default_root_dir)
        epoch_dir = base_dir / "milestones" / f"epoch_{epoch:04d}"
        report_path = epoch_dir / "report.json"
        onnx_path = epoch_dir / f"ellie-epoch{epoch:04d}.onnx"
        wav_paths = [epoch_dir / f"line_{i}.wav" for i in (1, 2, 3)]
        if report_path.is_file() and onnx_path.is_file() and all(p.is_file() for p in wav_paths):
            try:
                if json.loads(report_path.read_text(encoding="utf-8")).get("status") == "ok":
                    return
            except (OSError, ValueError):
                pass

        epoch_dir.mkdir(parents=True, exist_ok=True)
        log_path = epoch_dir / "milestone.log"
        ckpt_path = epoch_dir / f"ellie-epoch{epoch:04d}.ckpt"
        started = time.time()
        try:
            print(
                f"[milestone] epoch {epoch}: writing {ckpt_path.name} and exporting ONNX ...",
                flush=True,
            )
            hparams = dict(pl_module.hparams)
            for key in ("_instantiator", "dataset"):
                hparams.pop(key, None)
            state_dict = {k: v.detach().cpu() for k, v in pl_module.state_dict().items()}
            tmp_ckpt = ckpt_path.with_suffix(".ckpt.tmp")
            torch.save(
                {
                    "state_dict": state_dict,
                    "hyper_parameters": hparams,
                    "pytorch-lightning_version": lightning.__version__,
                    "hparams_name": "kwargs",
                    "epoch": int(trainer.current_epoch),
                    "global_step": int(trainer.global_step),
                },
                tmp_ckpt,
            )
            os.replace(tmp_ckpt, ckpt_path)
            del state_dict

            env = os.environ.copy()
            env["CUDA_VISIBLE_DEVICES"] = ""  # export/synthesis on CPU only
            env["PYTHONIOENCODING"] = "utf-8"
            cmd = [
                sys.executable,
                "-u",
                str(self.export_script),
                "--checkpoint",
                str(ckpt_path),
                "--output-dir",
                str(epoch_dir),
                "--epoch",
                str(epoch),
                "--config",
                str(self.voice_config),
                "--test-lines",
                str(self.test_lines),
            ]
            with log_path.open("a", encoding="utf-8") as log:
                log.write(
                    f"\n=== {time.strftime('%Y-%m-%d %H:%M:%S')} epoch {epoch} "
                    f"global_step={trainer.global_step} ===\n"
                )
                log.write(" ".join(cmd) + "\n")
                log.flush()
                proc = subprocess.run(
                    cmd,
                    cwd=str(_ROOT),
                    env=env,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    check=False,
                )
                log.write(f"exit_code={proc.returncode} elapsed={time.time() - started:.1f}s\n")
            if proc.returncode != 0:
                raise RuntimeError(f"export_milestone.py exited with code {proc.returncode}")
            print(
                f"[milestone] epoch {epoch}: ONNX + 3 test lines written to {epoch_dir} "
                f"({time.time() - started:.1f}s)",
                flush=True,
            )
        except Exception as exc:  # noqa: BLE001 - never kill training over an export
            message = f"{type(exc).__name__}: {exc}"
            print(f"[milestone] epoch {epoch} ERROR (training continues): {message}", file=sys.stderr, flush=True)
            try:
                with log_path.open("a", encoding="utf-8") as log:
                    log.write(f"\nERROR: {message}\n{traceback.format_exc()}\n")
                error_report = epoch_dir / "report.json"
                if not error_report.is_file():
                    error_report.write_text(
                        json.dumps(
                            {
                                "status": "error",
                                "epoch": epoch,
                                "error": message,
                                "traceback": traceback.format_exc(),
                            },
                            indent=2,
                        ),
                        encoding="utf-8",
                    )
            except OSError:
                pass


def _milestone_epochs() -> list[int]:
    raw = os.environ.get("ELLIE_MILESTONE_EPOCHS", _DEFAULT_MILESTONE_EPOCHS)
    return [int(part) for part in raw.split(",") if part.strip()]


def _default_callbacks() -> list:
    every_n_epochs = max(1, int(os.environ.get("ELLIE_LAST_CKPT_EVERY", "5")))
    callbacks: list = [
        ModelCheckpoint(
            monitor=_MONITOR,
            mode="min",
            save_top_k=5,
            save_last=False,
            filename="epoch={epoch}-val_mel={val_mel:.4f}",
            auto_insert_metric_name=False,
        ),
        piper_train._OptionalMetricCheckpoint(
            monitor="val_mos",
            mode="max",
            save_top_k=5,
            save_last=False,
            filename="epoch={epoch}-val_mos={val_mos:.4f}",
            auto_insert_metric_name=False,
        ),
        ModelCheckpoint(
            monitor=None,
            save_top_k=1,
            every_n_epochs=every_n_epochs,
            filename="last",
            enable_version_counter=False,
        ),
    ]
    milestone_epochs = _milestone_epochs()
    if milestone_epochs:
        callbacks.append(MilestoneExportCallback(milestone_epochs))
    return callbacks


def _mark_process() -> None:
    """Make the training process unmistakable on Windows.

    Sets the console title (visible in the taskbar / Task Manager -> Apps) and
    records this process id in training/piper/run/train_pid.txt for watchdog.py.
    Override the pid-file location with ELLIE_TRAIN_PID_FILE.
    """
    if os.name == "nt":
        try:
            import ctypes

            ctypes.windll.kernel32.SetConsoleTitleW("ELLIE TRAINING DO NOT KILL")
        except Exception:  # noqa: BLE001 - title is best-effort only
            pass
    try:
        pid_file = Path(
            os.environ.get("ELLIE_TRAIN_PID_FILE", str(_ROOT / "training" / "piper" / "run" / "train_pid.txt"))
        )
        pid_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = pid_file.with_suffix(".txt.tmp")
        tmp.write_text(f"{os.getpid()}\n", encoding="utf-8")
        os.replace(tmp, pid_file)
    except OSError:
        pass


def main() -> None:
    _mark_process()
    piper_train._default_callbacks = _default_callbacks
    piper_train.main()


if __name__ == "__main__":
    main()
