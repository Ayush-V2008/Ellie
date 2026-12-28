# Ellie — Piper Voice Fine-Tune Handoff (Phase 2)

**Status (2026-12-28 17:32): PIPER REJECTED — training STOPPED and NOT to be resumed or retrained.** The fine-tuned voice sounded robotic/dead and lost Ellie's personality. Training was stopped at epoch ~135 after the epoch 100 milestone; the watchdog and training processes are stopped. **Everything under `training/piper/` is preserved as-is (do not delete, move, or clean up)** — dataset, logs, checkpoints, and `training/piper/run/milestones/epoch_0100/` (ckpt, ONNX, ONNX config, 3 listening WAVs, report).

**Current voice direction:** XTTS H1 stays the current live voice (voice routing/GUI unchanged) until a replacement passes listening evaluation. Next experiment to try: **Qwen3-TTS 0.6B Base zero-shot** using `voice_samples\clone_refs` references **004, 010, 013, 018, 022** (not installed/started yet). Piper is rejected; nothing below is a recommendation to continue it — the rest of this file is historical record only.

For historical details see `training/piper/README.md`.

## Kill incident + watchdog (2026-12-28)

- Culprit: the user manually killed python in Task Manager thinking it was Ellie. No arbitration bug; `tts.py`/`model_control.py` unchanged.
- `version_2/checkpoints/last.ckpt` was left incomplete (full 845,890,896 bytes but no zip EOCD, tail zeros -> `BadZipFile`). Quarantined as `last.ckpt.corrupt-20261228-153550`. All 5 top-k checkpoints load (`epoch=45-val_mel=0.3917.ckpt` is the latest valid; epoch=45/global_step=4048, 784 tensors, 2 optimizer states, no nonfinite).
- Resumed from `version_2/checkpoints/epoch=45-val_mel=0.3917.ckpt` (not warmstart; Piper skips warmstart on resume). New run is `lightning_logs/version_3/`; epochs 46-50 completed in the first 7 min, `version_3/checkpoints/last.ckpt` (15:58:03) is structurally valid. Old run logs archived as `train_run1_stdout.log` / `train_run1_stderr.log`.
- XTTS worker (PIDs 3352/13172) was stopped at 15:50 to free the 2.1 GB VRAM it held while Ellie was open; Ellie's pythonw stayed alive (Edge TTS fallback). GPU baseline back to ~103 MiB, training uses ~3.4 GiB / 4096 MiB.
- Copying the venv launcher to `training/piper/python_ellie_training.exe` does not work (fails "failed to locate pyvenv.cfg", exit 106; even with a pyvenv bridge torch is missing and it spawns base `python.exe` as a child), so the copy was removed. Fallback in use: real `.venv_piper\Scripts\python.exe` + console title **ELLIE TRAINING DO NOT KILL** (set by `training/piper/run/training_run_cmd.cmd` and `SetConsoleTitleW` in `train_ellie.py`).
- Epoch-27 export (before resume): `training/piper/run/exports/epoch27_ckpt/` — `ellie-epoch0027.onnx` (from `epoch=27-val_mel=0.3898.ckpt`), `.onnx.json`, `line_1..3.wav` (3.16 / 2.72 / 3.75 s), `report.json`.
- Watchdog: `.venv\Scripts\python.exe -u training\piper\watchdog.py --start --initial-ckpt <ckpt> --interval 60 --max-restarts 3 --max-epochs 500` (launched detached via WMI `Win32_Process.Create`). It only monitors/relaunches training; it never kills anything and never starts Ellie/XTTS. Log: `training/piper/run/watchdog.log` (one sample line per 60 s: alive, PID, epoch, val_mel, GPU util/mem, last.ckpt time/age, log age, restarts, status). PID dead + completed < 500 -> auto-resume from newest valid `last.ckpt` (zip-validated; falls back to newest valid top-k if incomplete), up to 3 restarts; exit code goes to `train_exitcode.txt` + `watchdog.log`. Log stale >300 s while PID alive -> `status=STALE`, no kill. Best-effort pieces: epoch is parsed from `Epoch N: 100%` in `train_stdout.log`; `val_mel` shown is the newest top-k filename (watchdog) / TB scalar (reports). Note the watchdog instance launched at 15:51:12 runs the pre-fix script, so its sample lines have the timestamp twice and report the venv launcher PID (20532, parent of the real training PID 17592); `watchdog.py` on disk is fixed for future restarts/launches.

## What exists now

| Item | Path / value |
|---|---|
| Training venv | `.venv_piper` — Python 3.13.9, torch 2.8.0+cu128 (CUDA True, 12.8), lightning 2.6.6, piper-tts 1.9.2 `[train]`, numpy 2.5.5, librosa 0.11.0, onnxruntime 1.32.0 |
| GPU | NVIDIA GeForce RTX 3050 Laptop GPU, 4095.5 MiB |
| Dataset | `training/dataset/metadata.csv` + `wavs/` — 299 clips, 20.41 min, 22050 Hz mono |
| Preprocessed cache | `training/piper/run/cache/` (299 × phonemes/audio/spec; 0 missing; 55 ids used, max id 144) |
| Splits | train 265 / val 29 / test 5 (`training/piper/run/split_seed20261227.json`) |
| Voice config | `training/piper/run/ellie-medium.json` (166-entry phoneme map, superset of Lessac; inference noise_scale 0.667, length_scale 1.0, noise_w 0.8) |
| Base checkpoint | `training/piper/base/en_US-lessac-medium.ckpt` (806.7 MiB, epoch 2164, step 1355540, sha256 `ab7e5b8d…79a1cd`) |
| Warmstart file | `training/piper/base/en_US-lessac-medium.warmstart.ckpt` (268.9 MiB, state_dict-only; Windows-safe repack) |
| Full-run config | `training/piper/train_config.yaml` — **max_epochs 500**, bf16-mixed, batch 6, seed 20261227 |
| Smoke config | `training/piper/smoke_config.yaml` — 25 batches / 50 Lightning steps / 1 epoch |
| Wrapper | `training/piper/train_ellie.py` — upstream trainer + checkpoint interval + milestone callback |
| Milestone exporter | `training/piper/export_milestone.py` + `training/piper/test_lines.txt` |
| Existing smoke run | `training/piper/run/lightning_logs/version_0` (and `version_1` = resume check) |

Local Windows-specific fixes baked into the setup:
- `piper-tts` 1.9.2 wheel lacks compiled `monotonic_align`; built `core.cp313-win_amd64.pyd` from upstream `core.pyx` with Cython + MSYS2 UCRT64 gcc. Rebuild script: `training/piper/build_monotonic_align.ps1`.
- Original HF checkpoint cannot be loaded with `torch.load(weights_only=False)` on Windows (`PosixPath` error). Use the repacked `.warmstart.ckpt` for `--model.warmstart_ckpt`; the original is left untouched. Resume uses Piper's `weights_only=True` path and works with `last.ckpt`.

## Decisions locked for the full run

- **Fine-tune, not scratch:** Lessac medium epoch 2164 is warmstarted (784 parameters copied, 0 skipped); optimizer and LR schedule start fresh.
- **max_epochs = 500.** Lightning derives `gamma = 0.05^(1/500) ≈ 0.99403`, annealing LR to 5% by epoch 500 (≈55% at 100, 30% at 200, 17% at 300, 9% at 400). 500 × 45 batches = 22,500 optimizer iterations / 45,000 Lightning steps. (The 2,000-epoch Piper recipe is for scratch/long runs and is intentionally not used.)
- **bf16-mixed, batch 6.** Probes: fp32 b8 = 3931 MiB, bf16 b10 = 3947 MiB, bf16 b8 = 3507 MiB, fp32 b4 = 3251 MiB, **bf16 b6 = 3149 MiB peak** (≈947 MiB headroom). Smoke GPU util peak 96%, no OOM.
- **`last.ckpt` every 5 epochs** (`ELLIE_LAST_CKPT_EVERY`, default 5); top-5 `val_mel` and optional `val_mos` unchanged. `last.ckpt` is an 807 MB write that intermittently takes 5–40 s on this disk; saving it every epoch wastes time.
- **`mos_metric: none`** — no UTMOS torch.hub download; validation still logs `val_mel`, `val_vocoder_mel` and 5 TensorBoard audio clips.
- **Milestones at epochs 100, 200, 300, 500** (1-based, after validation): lightweight export checkpoint + ONNX + same 3 listening-test lines, generated on CPU in a subprocess so training keeps the GPU. See below.

## Smoke test result (verified)

Command (already run, exit 0):

```powershell
$env:PYTHONIOENCODING="utf-8"; $env:ELLIE_LAST_CKPT_EVERY="1"
.\.venv_piper\Scripts\python.exe training\piper\train_ellie.py fit --config training\piper\smoke_config.yaml
```

- Wall 48.3 s: 25 batches in 14.6 s (0.59 s/batch), validation/test audio 1.8 s, two 806.7 MiB checkpoint saves 24.3 s.
- Peak VRAM 3149 MiB, GPU util peak 96%, **no OOM**.
- Finite loss logging on all 25 iterations: `loss_g` 66.5 → 53.1, `loss_d` 5.73 → 1.60, `train_mel` 0.727 → 0.607, `train_kl` 12.45 → 4.45, `train_dur` 2.15 → 1.37, `train_fm` 16.42 → 15.85.
- Validation: `val_mel` 0.58184, `val_vocoder_mel` 0.60164, `val_loss` 49.02; TensorBoard audio tags `val/00..04`.
- Checkpoints: `last.ckpt` + `epoch=0-val_mel=0.5818.ckpt`, each 784 tensors / 2 optimizer states, `epoch=0 global_step=50`.
- Resume check: resumed smoke `last.ckpt` with `--trainer.max_epochs 2 --limit_train_batches 2`; restored all states, `last.ckpt` reached `epoch=1 global_step=54`, `iters` continued 25–26. For real resumes keep `max_epochs=500`.
- Known benign warnings: Lightning/piper FutureWarnings, `weight_norm` deprecation, dataloader `num_workers` suggestion, vocab-overlap `~0 vocoder passes` warning from the 1-epoch smoke (full 500-epoch run gives ~45 passes).

## Milestone checkpoint / ONNX / listening test

Automatic in `train_ellie.py` via `MilestoneExportCallback`. Output directory per milestone:
`training/piper/run/milestones/epoch_0100/` (then `epoch_0200`, `epoch_0300`, `epoch_0500`):

- `ellie-epochXXXX.ckpt` — lightweight export checkpoint (~269 MiB, state_dict + hyper_parameters; not for optimizer resume — use `last.ckpt` for that)
- `ellie-epochXXXX.onnx` (~60.6 MiB, piper_tts exporter, opset 15, dynamic axes)
- `ellie-epochXXXX.onnx.json` — copy of `ellie-medium.json`
- `line_1.wav`, `line_2.wav`, `line_3.wav` — same 3 lines synthesized through the exported ONNX on CPU (22050 Hz mono PCM16) with `noise_scale=0.667`, `length_scale=1.0`, `noise_w=0.8`
- `report.json` — status, hashes, sizes, ONNX I/O, durations, synth timings; `milestone.log`

Test lines (`training/piper/test_lines.txt`, identical to `scripts/xtts_clone_test.py` `TEST_LINES`):

1. Good morning. You slept late again, did you not?
2. That boss fight took you nine tries. Nine.
3. Fine, five more minutes. Then I am opening your books myself.

Behavior/verification:
- Checkpoint is written by the callback, then `export_milestone.py` runs in a CPU-only subprocess (`CUDA_VISIBLE_DEVICES=""`) — zero added GPU VRAM. Milestone cost measured: **15.5 s** (save 269 MiB + export ~11–13 s + synth ~1–1.6 s).
- Self-tested end-to-end with a 1-epoch smoke + `ELLIE_MILESTONE_EPOCHS=1`: exit 0, milestone ok, ONNX 60,567,050 bytes, WAVs 2.95 / 2.68 / 3.61 s. Standalone export of the official smoke `last.ckpt` also passed.
- A milestone export failure is logged to `milestone.log`/`report.json` and does **not** stop training.
- On resume, milestones with a complete `"status": "ok"` report are skipped. Override epochs with `ELLIE_MILESTONE_EPOCHS` (e.g. `1` for self-test; empty disables).
- `TracerWarning`/`Constant folding` messages from `torch.onnx.export` are expected upstream export noise.
- Manual export of any checkpoint later: `export_milestone.py --checkpoint <ckpt> --output-dir <dir> --epoch <label>` (see `training/piper/README.md`).

## Full run (when instructed)

```powershell
$env:PYTHONIOENCODING="utf-8"
.\.venv_piper\Scripts\python.exe training\piper\train_ellie.py fit --config training\piper\train_config.yaml
```

Resume after interruption (keep `max_epochs=500` so LR gamma is unchanged):

```powershell
.\.venv_piper\Scripts\python.exe training\piper\train_ellie.py fit --config training\piper\train_config.yaml `
  --ckpt_path training/piper/run/lightning_logs/version_<N>/checkpoints/last.ckpt
```

- Run from repo root, with XTTS/Ellie stopped (GPU free, ~145 MiB baseline). Set `PYTHONIOENCODING="utf-8"`; logs can be redirected to `training/piper/run/train_stdout.log` / `train_stderr.log` (ignored).
- Output: `training/piper/run/lightning_logs/version_<N>/` (TensorBoard + checkpoints) and `training/piper/run/milestones/`. `version_0`/`version_1` are smoke artifacts; full run will pick the next version unless `default_root_dir` is changed.
- **ETA:** ≈3.9 h pure compute (500 epochs × ~28.4 s: 45 batches × 0.59 s + ~1.8 s val/audio) + checkpoint I/O (last 100 saves × ~5–12 s, top-k on improving epochs, 4 milestones ~1 min) → **≈4.1–4.5 h typical; plan ~4.5 h**, up to ~5 h if disk slows. Earlier 2000-epoch 17–23 h estimate is obsolete.
- Disk: ~63 GB free before the run; full run needs roughly 5–8 GB for checkpoints/logs/milestones.

## Next steps (after user says go)

1. Launch the full 500-epoch command; monitor `nvidia-smi` / TensorBoard.
2. Listen to `milestones/epoch_0100/line_1..3.wav`, then 200/300/500, comparing with `voice_samples/clone_test_1..3.wav` and Lessac base; these are the selection checkpoints.
3. Pick the best sounding checkpoint/ONNX; optionally export final ONNX via `export_milestone.py`; listen for artifacts before any integration.
4. Integration into Ellie's live TTS pipeline is a separate later phase (not started here). Keep `voice_samples/`, existing XTTS path, and `tts.py` untouched for now.

## Git

- Phase 1 dataset commit `64304e8`; codebase snapshot `2bd0b00`; sample backup `0b0869d`.
- Phase 2 scripts/config/docs are committed in the next commit (no push). Ignored: `.venv_piper/`, `training/piper/base/*.ckpt`, `training/piper/run/cache/`, `lightning_logs/`, `milestones/`, smoke logs.
