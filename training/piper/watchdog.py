"""Detached watchdog for the Ellie Piper fine-tune.

Every --interval seconds (default 60) this writes ONE line to
training/piper/run/watchdog.log with:
  - training PID / alive
  - GPU utilisation and memory (nvidia-smi)
  - last completed epoch parsed from train_stdout.log ("Epoch N: 100%")
  - latest valid top-k val_mel seen in checkpoint names
  - last.ckpt mtime / age (or the newest checkpoint dir's last.ckpt)
  - log age, restart count and status (OK / STALE / EXIT / RESTART / DONE ...)

If the training process dies before --max-epochs completed epochs it logs the
exit code and auto-resumes (up to --max-restarts times) from the newest valid
checkpoint, preferring last.ckpt and falling back to the newest top-k
checkpoint when last.ckpt is missing or an incomplete zip (e.g. the process was
killed mid-write). last.ckpt is validated as a zip archive (central directory)
before use.

Safety rules (deliberately): this script NEVER kills or terminates any process
and NEVER starts Ellie or the XTTS worker. A stale log while the PID is alive is
reported as STALE only. The training process is launched by this script through
a small .cmd wrapper that sets the console title "ELLIE TRAINING DO NOT KILL"
and appends stdout/stderr to training/piper/run/train_stdout.log /
train_stderr.log; the wrapper's exit code is written to train_exitcode.txt and
watchdog.log.

Run (detached from any terminal/agent) with:
    python training/piper/watchdog.py --start --initial-ckpt <ckpt>
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import time
import traceback
import zipfile
from datetime import datetime
from pathlib import Path

try:
    import psutil
except Exception:  # pragma: no cover - optional; only used for PID helpers
    psutil = None

ROOT = Path(__file__).resolve().parent.parent.parent
DEFAULT_RUN_DIR = ROOT / "training" / "piper" / "run"
DEFAULT_PYTHON = ROOT / ".venv_piper" / "Scripts" / "python.exe"
DEFAULT_CONFIG = ROOT / "training" / "piper" / "train_config.yaml"
CONSOLE_TITLE = "ELLIE TRAINING DO NOT KILL"
_EPOCH_DONE_RE = re.compile(rb"Epoch\s+(\d+):\s+100%")
_TOPK_RE = re.compile(r"^epoch=(\d+)-val_mel=([0-9.]+)\.ckpt$")


def _ts() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _log(message: str) -> None:
    print(f"{_ts()} {message}", flush=True)


class Watchdog:
    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.run_dir = Path(args.run_dir).resolve()
        self.python = Path(args.python).resolve()
        self.config = Path(args.config).resolve()
        self.stdout_log = self.run_dir / "train_stdout.log"
        self.stderr_log = self.run_dir / "train_stderr.log"
        self.watchdog_log = self.run_dir / "watchdog.log"
        self.pid_file = self.run_dir / "train_pid.txt"
        self.exitcode_file = self.run_dir / "train_exitcode.txt"
        self.wrapper = self.run_dir / "training_run_cmd.cmd"
        self.logs_dir = self.run_dir / "lightning_logs"
        self.interval = max(5, int(args.interval))
        self.max_restarts = max(0, int(args.max_restarts))
        self.max_epochs = int(args.max_epochs) if args.max_epochs else None
        self.stale_seconds = max(30, int(args.stale_seconds))
        self.restarts = 0
        self.run_number = 0
        self.proc: subprocess.Popen | None = None
        self.training_pid: int | None = None
        self.launch_time = 0.0
        self.current_ckpt: Path | None = None

    # ------------------------------------------------------------------ io
    def event(self, message: str) -> None:
        """Write an event line to watchdog.log (and stdout for console runs)."""
        line = f"{_ts()} {message}"
        try:
            self.watchdog_log.parent.mkdir(parents=True, exist_ok=True)
            with self.watchdog_log.open("a", encoding="utf-8") as handle:
                handle.write(line + "\n")
        except OSError:
            pass
        print(line, flush=True)

    # ------------------------------------------------------------ monitoring
    @staticmethod
    def pid_alive(pid: int | None) -> bool:
        if not pid or pid <= 0:
            return False
        if psutil is None:
            return False
        try:
            proc = psutil.Process(pid)
            return proc.is_running() and proc.status() != psutil.STATUS_ZOMBIE
        except Exception:
            return False

    @staticmethod
    def _cmdline(pid: int) -> str:
        if psutil is None:
            return ""
        try:
            return " ".join(psutil.Process(pid).cmdline())
        except Exception:
            return ""

    def _find_training_pid(self) -> int | None:
        """PID of the train_ellie.py process: train_pid.txt, else wrapper children."""
        try:
            pid = int(self.pid_file.read_text(encoding="utf-8").strip())
            if self.pid_file.stat().st_mtime >= self.launch_time - 2 and self.pid_alive(pid):
                if "train_ellie.py" in self._cmdline(pid):
                    return pid
        except (OSError, ValueError):
            pass
        if psutil is not None and self.proc is not None and self.proc.poll() is None:
            try:
                for child in psutil.Process(self.proc.pid).children(recursive=True):
                    cmd = " ".join(child.cmdline()).lower()
                    if "train_ellie.py" in cmd:
                        return child.pid
            except Exception:
                pass
        return None

    def _gpu(self) -> tuple[int | None, int | None, int | None]:
        try:
            out = subprocess.check_output(
                [
                    "nvidia-smi",
                    "--query-gpu=utilization.gpu,memory.used,memory.total",
                    "--format=csv,noheader,nounits",
                ],
                encoding="utf-8",
                stderr=subprocess.DEVNULL,
                timeout=6,
            )
            first = out.strip().splitlines()[0]
            util, used, total = (int(float(part.strip())) for part in first.split(","))
            return util, used, total
        except Exception:
            return None, None, None

    def completed_epochs(self) -> int | None:
        """Number of fully completed epochs (1-based count) from train_stdout.log."""
        try:
            data = self.stdout_log.read_bytes()
        except OSError:
            return None
        matches = _EPOCH_DONE_RE.findall(data)
        if not matches:
            return None
        return max(int(value) for value in matches) + 1

    def _version_dirs(self) -> list[Path]:
        found: list[tuple[int, Path]] = []
        try:
            children = list(self.logs_dir.glob("version_*"))
        except OSError:
            return []
        for path in children:
            try:
                number = int(path.name.split("_", 1)[1])
            except (IndexError, ValueError):
                continue
            found.append((number, path))
        return [path for _, path in sorted(found, reverse=True)]

    @staticmethod
    def is_valid_ckpt(path: Path) -> bool:
        """Cheap structural check: complete zip archive with a central directory."""
        try:
            if not path.is_file() or path.stat().st_size < 1024 * 1024:
                return False
            size = path.stat().st_size
            with path.open("rb") as handle:
                if handle.read(4) != b"PK\x03\x04":
                    return False
                handle.seek(max(0, size - 66000))
                if b"PK\x05\x06" not in handle.read():
                    return False
            with zipfile.ZipFile(path) as archive:
                names = archive.namelist()
            return any(name.endswith("data.pkl") for name in names)
        except Exception:
            return False

    def newest_ckpt_info(self) -> tuple[str | None, float | None, str | None]:
        """Return (last.ckpt path if any, last.ckpt mtime, newest valid top-k val_mel)."""
        last_path: Path | None = None
        last_mtime: float | None = None
        best_topk: tuple[float, str] | None = None
        for vdir in self._version_dirs():
            cdir = vdir / "checkpoints"
            if not cdir.is_dir():
                continue
            last = cdir / "last.ckpt"
            if last_path is None and last.is_file():
                last_path = last
                last_mtime = last.stat().st_mtime
            for ckpt in cdir.glob("epoch=*-val_mel=*.ckpt"):
                match = _TOPK_RE.match(ckpt.name)
                if not match:
                    continue
                mtime = ckpt.stat().st_mtime
                if best_topk is None or mtime > best_topk[0]:
                    best_topk = (mtime, match.group(2))
        return (str(last_path) if last_path else None, last_mtime, best_topk[1] if best_topk else None)

    def find_resume_checkpoint(self) -> tuple[Path | None, str]:
        """Newest usable checkpoint: valid last.ckpt first, then newest valid top-k."""
        for vdir in self._version_dirs():
            cdir = vdir / "checkpoints"
            if not cdir.is_dir():
                continue
            last = cdir / "last.ckpt"
            if last.is_file():
                if self.is_valid_ckpt(last):
                    return last, "last.ckpt"
                self.event(f"resume-check last.ckpt INVALID/INCOMPLETE ignored path={last}")
            topks = sorted(
                cdir.glob("epoch=*-val_mel=*.ckpt"),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            for candidate in topks:
                if self.is_valid_ckpt(candidate):
                    return candidate, "topk-fallback"
                self.event(f"resume-check topk INVALID ignored path={candidate}")
        return None, "none"

    # -------------------------------------------------------------- launching
    def _write_wrapper(self) -> None:
        args = [
            f'"{self.python}"',
            "-u",
            f'"{ROOT / "training" / "piper" / "train_ellie.py"}"',
            "fit",
            "--config",
            f'"{self.config}"',
            "--ckpt_path",
            f'"{self.current_ckpt}"',
        ]
        script = "\r\n".join(
            [
                "@echo off",
                f"title {CONSOLE_TITLE}",
                f'cd /d "{ROOT}"',
                'set "PYTHONIOENCODING=utf-8"',
                f'set "ELLIE_TRAIN_PID_FILE={self.pid_file}"',
                " ".join(args) + f' >> "{self.stdout_log}" 2>> "{self.stderr_log}"',
                "exit /b %ERRORLEVEL%",
                "",
            ]
        )
        self.run_dir.mkdir(parents=True, exist_ok=True)
        tmp = self.wrapper.with_suffix(".cmd.tmp")
        tmp.write_text(script, encoding="utf-8", newline="")
        os.replace(tmp, self.wrapper)

    def _append_run_header(self, ckpt: Path) -> None:
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        header = (
            f"\n=== ELLIE TRAINING run={self.run_number} started={stamp} "
            f"python={self.python} ckpt={ckpt} pid_file={self.pid_file} ===\n"
        )
        for path in (self.stdout_log, self.stderr_log):
            try:
                with path.open("a", encoding="utf-8") as handle:
                    handle.write(header)
            except OSError:
                pass

    def launch(self, ckpt: Path) -> None:
        self.current_ckpt = ckpt
        self.run_number += 1
        self._append_run_header(ckpt)
        self._write_wrapper()
        creationflags = 0
        if os.name == "nt":
            creationflags = getattr(subprocess, "CREATE_NEW_CONSOLE", 0) | getattr(
                subprocess, "CREATE_NEW_PROCESS_GROUP", 0
            )
        comspec = os.environ.get("COMSPEC", "cmd.exe")
        self.launch_time = time.time()
        self.proc = subprocess.Popen(
            [comspec, "/d", "/c", str(self.wrapper)],
            cwd=str(ROOT),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=creationflags,
            close_fds=True,
        )
        self.training_pid = None
        self.event(
            f"LAUNCH run={self.run_number} wrapper_pid={self.proc.pid} python={self.python.name} "
            f"ckpt={ckpt} title=\"{CONSOLE_TITLE}\""
        )
        # Give train_ellie.py time to import torch/lightning and write its PID file.
        # Prefer the PID file (the real training process); only fall back to the
        # wrapper's child tree (which may be the venv launcher) after a grace period.
        grace_deadline = time.time() + 25
        deadline = time.time() + 40
        while time.time() < deadline and self.proc.poll() is None:
            try:
                pid = int(self.pid_file.read_text(encoding="utf-8").strip())
                fresh = self.pid_file.stat().st_mtime >= self.launch_time - 2
            except (OSError, ValueError):
                pid, fresh = 0, False
            if fresh and self.pid_alive(pid) and "train_ellie.py" in self._cmdline(pid):
                self.training_pid = pid
                break
            if time.time() >= grace_deadline:
                pid = self._find_training_pid()
                if pid:
                    self.training_pid = pid
                    break
            time.sleep(0.5)
        if self.training_pid:
            self.event(f"TRAIN_PID run={self.run_number} pid={self.training_pid} exe={self.python.name}")
        else:
            self.event(f"TRAIN_PID run={self.run_number} pid=UNKNOWN (pid file not found yet)")

    # ------------------------------------------------------------------- loop
    def sample_line(self) -> tuple[str, bool, int | None, bool]:
        alive = self.proc is not None and self.proc.poll() is None
        if alive:
            # Refresh from train_pid.txt so the line reports the real training
            # process rather than the cmd/venv-launcher wrapper.
            found = self._find_training_pid()
            if found and found != self.training_pid:
                self.training_pid = found
        pid = self.training_pid if self.training_pid else (self.proc.pid if self.proc else None)
        pid_ok = self.pid_alive(self.training_pid) if self.training_pid else False
        util, mem_used, mem_total = self._gpu()
        completed = self.completed_epochs()
        _, last_mtime, val_mel = self.newest_ckpt_info()
        try:
            log_age = time.time() - self.stdout_log.stat().st_mtime
        except OSError:
            log_age = None
        stale = bool(alive and log_age is not None and log_age > self.stale_seconds)
        if not alive:
            status = "EXIT"
        elif stale:
            status = "STALE"
        else:
            status = "OK"
        now = datetime.now()
        last_time = datetime.fromtimestamp(last_mtime).strftime("%H:%M:%S") if last_mtime else "NA"
        age = f"{now.timestamp() - last_mtime:.0f}s" if last_mtime else "NA"
        line = (
            f"alive={int(alive)} pid={pid} pid_alive={int(pid_ok)} "
            f"epoch={completed if completed is not None else 'NA'} "
            f"val_mel={val_mel or 'NA'} "
            f"gpu_util={util if util is not None else 'NA'}% "
            f"gpu_mem={mem_used if mem_used is not None else 'NA'}/{mem_total if mem_total is not None else 'NA'}MiB "
            f"last_ckpt={last_time} last_ckpt_age={age} "
            f"log_age={'NA' if log_age is None else f'{log_age:.0f}s'} "
            f"restarts={self.restarts}/{self.max_restarts} status={status}"
        )
        return line, alive, completed, stale

    def run(self) -> int:
        pid = os.getpid()
        (self.run_dir / "watchdog_pid.txt").write_text(f"{pid}\n", encoding="utf-8")
        initial = Path(self.args.initial_ckpt).resolve()
        if not self.is_valid_ckpt(initial):
            self.event(f"FATAL initial checkpoint is not a complete zip: {initial}")
            return 2
        self.event(
            f"WATCHDOG start pid={pid} interval={self.interval}s max_restarts={self.max_restarts} "
            f"max_epochs={self.max_epochs} stale_after={self.stale_seconds}s python={self.python} "
            f"initial_ckpt={initial}"
        )
        self.launch(initial)
        while True:
            time.sleep(self.interval)
            if self.proc is None:
                break
            line, alive, completed, stale = self.sample_line()
            self.event(line)
            if alive:
                continue
            returncode = self.proc.wait()
            finished = bool(self.max_epochs is not None and completed is not None and completed >= self.max_epochs)
            try:
                self.exitcode_file.write_text(
                    f"exit_code={returncode} run={self.run_number} finished={_ts()} "
                    f"completed_epochs={completed} training_pid={self.training_pid}\n",
                    encoding="utf-8",
                )
            except OSError:
                pass
            self.event(
                f"EXIT run={self.run_number} exit_code={returncode} completed_epochs={completed if completed is not None else 'NA'}"
            )
            if finished:
                self.event(f"DONE completed_epochs={completed} >= max_epochs={self.max_epochs}; watchdog exiting")
                return 0
            if self.restarts >= self.max_restarts:
                self.event(
                    f"RESTART_LIMIT reached {self.restarts}/{self.max_restarts} with completed_epochs="
                    f"{completed if completed is not None else 'NA'} < {self.max_epochs}; watchdog exiting"
                )
                return 1
            ckpt, source = self.find_resume_checkpoint()
            if ckpt is None:
                self.event("NO_CHECKPOINT found to resume from; watchdog exiting")
                return 1
            self.restarts += 1
            self.event(
                f"RESTART {self.restarts}/{self.max_restarts} reason=exit_code_{returncode} "
                f"source={source} ckpt={ckpt}"
            )
            self.launch(ckpt)
            self.event(f"RESTARTED new_wrapper_pid={self.proc.pid} training_pid={self.training_pid} ckpt={ckpt}")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Ellie Piper training watchdog (never kills, never starts Ellie)")
    parser.add_argument("--start", action="store_true", help="launch training (required)")
    parser.add_argument("--python", default=str(DEFAULT_PYTHON))
    parser.add_argument("--config", default=str(DEFAULT_CONFIG))
    parser.add_argument("--run-dir", default=str(DEFAULT_RUN_DIR))
    parser.add_argument("--initial-ckpt", required=True, help="checkpoint for the first launch")
    parser.add_argument("--interval", type=int, default=60)
    parser.add_argument("--max-restarts", type=int, default=3)
    parser.add_argument("--max-epochs", type=int, default=500)
    parser.add_argument("--stale-seconds", type=int, default=300)
    args = parser.parse_args(argv)
    if not args.start:
        parser.error("--start is required")
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    watchdog = Watchdog(args)
    try:
        return watchdog.run()
    except Exception:  # noqa: BLE001 - surface fatal errors in watchdog.log
        watchdog.event(f"FATAL {type(e).__name__}: {sys.exc_info()[1]}")
        watchdog.event("TRACEBACK " + traceback.format_exc().replace("\n", " | "))
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
