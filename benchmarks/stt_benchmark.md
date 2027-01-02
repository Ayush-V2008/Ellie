# STT Benchmark: Whisper base vs TinyASR

CPU-only (VRAM expected 0); same clips through both backends.

| Backend | Model | WER | Accuracy | Avg latency (ms) | Peak RAM (MiB) | VRAM (MiB) | Errors | Fallbacks | Load (s) |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|
| whisper | base | 0.94% | 99.06% | 666.6 | 337.9 | 0.00 | 0 | 0 | 1.49 |
| tinyasr | en-es-it-pt | 3.77% | 96.23% | 348.8 | 136.3 | 0.00 | 0 | 0 | 0.48 |

WER is corpus word error rate after lowercase/punctuation/hyphen/single-digit normalization; accuracy = max(0, 1 - WER). Latency is per-clip time-to-final after model load and one warm-up pass.

- `whisper` VRAM check: 0.0 MiB (nvidia-smi compute-apps query: worker pid not listed (0 MiB VRAM)); partials supported: False.
- `tinyasr` VRAM check: 0.0 MiB (nvidia-smi compute-apps query: worker pid not listed (0 MiB VRAM)); partials supported: True.

## Per-clip results

### whisper

| Clip | Category | Latency (ms) | WER | Transcript |
|---|---|---:|---:|---|
| wake_hey_ellie | wake | 575.6 | 0.500 | Ellie, |
| wake_are_you_there | wake | 636.9 | 0.000 | Hey Ellie, are you there? |
| cmd_open_brave | command | 557.1 | 0.000 | Open Brave. |
| cmd_open_vscode | command | 691.7 | 0.000 | Open Visual Studio Code |
| cmd_search_weather | command | 773.8 | 0.000 | Search for the weather in London. |
| cmd_search_youtube | command | 600.7 | 0.000 | Search YouTube for relaxing music. |
| cmd_type_hello | command | 583.1 | 0.000 | Type Hello World. |
| cmd_screenshot | command | 578.5 | 0.000 | Take a screenshot. |
| cmd_volume_down | command | 622.1 | 0.000 | Turn the volume down. |
| cmd_timer_5min | command | 656.6 | 0.000 | Set a timer for 5 minutes. |
| cmd_lock_pc | command | 579.4 | 0.000 | Lock the PC. |
| cmd_open_notepad | command | 612.9 | 0.000 | Open Notepad. |
| chat_how_are_you | chat | 715.0 | 0.000 | Hey Ellie, how are you doing today? |
| chat_cold_outside | chat | 826.7 | 0.000 | It is really cold outside, so I think I will stay home and study. |
| chat_finished_refactor | chat | 845.9 | 0.000 | I finished my back-end refactor, and I am really proud of it. |
| chat_tired_tonight | chat | 748.1 | 0.000 | I am feeling tired tonight. Can we just talk for a little while? |
| chat_next_project | chat | 706.4 | 0.000 | What do you think I should work on next? |
| chat_capital_france | chat | 688.6 | 0.000 | What is the capital of France? |

### tinyasr

| Clip | Category | Latency (ms) | WER | Transcript |
|---|---|---:|---:|---|
| wake_hey_ellie | wake | 192.1 | 0.000 | Hey Ellie! |
| wake_are_you_there | wake | 324.3 | 0.000 | Hey Ellie, are you there? |
| cmd_open_brave | command | 193.2 | 0.000 | Open Brave. |
| cmd_open_vscode | command | 312.5 | 0.500 | OpenVisual Studio Code. |
| cmd_search_weather | command | 314.1 | 0.000 | Search for the weather in London. |
| cmd_search_youtube | command | 368.6 | 0.000 | Search YouTube for relaxing music. |
| cmd_type_hello | command | 218.3 | 0.667 | Typello world. |
| cmd_screenshot | command | 224.7 | 0.000 | Take a screenshot. |
| cmd_volume_down | command | 263.3 | 0.000 | Turn the volume down. |
| cmd_timer_5min | command | 305.5 | 0.000 | Set a timer for five minutes. |
| cmd_lock_pc | command | 203.2 | 0.000 | Lock the PC. |
| cmd_open_notepad | command | 207.7 | 0.000 | Open notepad. |
| chat_how_are_you | chat | 378.2 | 0.000 | Hey Ellie, how are you doing today? |
| chat_cold_outside | chat | 738.5 | 0.000 | It is really cold outside, so I think I will stay home and study. |
| chat_finished_refactor | chat | 655.0 | 0.000 | I finished my back-end refactor, and I am really proud of it. |
| chat_tired_tonight | chat | 737.3 | 0.000 | I am feeling tired tonight, can we just talk for a little while? |
| chat_next_project | chat | 350.3 | 0.000 | What do you think I should work on next? |
| chat_capital_france | chat | 291.8 | 0.000 | What is the capital of France? |
