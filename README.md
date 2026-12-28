# local-speak2text

**English** | [简体中文](README.zh-CN.md)

Local, offline speech-to-text dictation for Windows. Hold a hotkey, speak, text lands at your cursor. Multi-engine ASR (SenseVoice / x-asr-zipformer / Qwen3-ASR / FireRedASR2-CTC & AED / Fun-ASR-Nano / Paraformer) with ONNX metadata auto-detection and bundled Silero neural VAD, 100% on-device.

A tiny Windows tray tool: by default, hold **Right-Ctrl** and speak — a floating window shows the text live; release and it is typed into whatever window you are in. **Left-Ctrl+Space** toggles continuous mode (both hotkeys and debounce timings are customizable via Tray > **Hotkey settings...**, with built-in mistouch and release-bounce protection). Audio never leaves the machine. Only one instance runs at a time: starting it again never shows an error dialog, it just asks the running instance to remind you with a tray balloon.

## Install

1. Download `local-speak2text-<version>-windows-x64.zip` from [Releases](../../releases) and unpack it anywhere.
2. Download 1–3 ASR models (see [Models](#models)) into an `asr-modules\` folder — or click Tray > **Copy AI one-click model setup prompt** and let an AI assistant check your hardware, recommend options for your confirmation, download, and self-test them.
3. Run `local-speak2text.exe`. It lives in the tray.

## Hotkeys

Default hotkeys below can be customized, cleared (disabled), or reset to defaults anytime via tray right-click > **Hotkey settings...** with immediate hot reload (existing `config.json` files without the new keys automatically keep the defaults):

| Key (default) | Action |
|---|---|
| Hold Right-Ctrl (`rctrl`) | A non-activating floating window appears; text streams in live. Release to type into the current window (with mistouch delay and release-bounce grace) |
| Left-Ctrl+Space (`lctrl+space`) | Toggle continuous mode: speak and text keeps flowing. Press again to finish and type (does not hijack `Ctrl+Shift+Space` or other combos) |
| Esc | Cancel the current utterance (nothing is typed; reserved globally) |

Tray menu (right-click the icon): **Guide**, **Speech models (ASR) ▸** (auto-detected radio list, refresh, choose/open folder, **Benchmark speech models**), **Semantic polish (LLM) ▸** (enable toggle with top-level `(On)` indicator, multi-GGUF radio list with sizes, refresh, choose/open folder, **Benchmark semantic models**), **Edit hotwords...**, **Copy AI one-click model setup prompt** (unified ASR + multi-tier LLM hardware-aware wizard), **Open log folder**, **Microphone gain (0 dB) ▸** (privacy-first zero-recording auto-calibration wizard + 9 manual pre-VAD steps from `-10 dB` to `+30 dB`), **Hotkey settings...**, **Start with Windows**, **Language** (中文/English), check for updates, quit.

## Models

Drop a model folder under `asr-modules\` next to the exe — the type is auto-detected from file layout and zero-dependency ONNX `metadata_props` inspection (preventing loader mismatches), no config change needed:

| Files in the folder | Detected as | Built-in punct / ITN | Native `hotwords.txt` |
|---|---|---|---|
| `model*.onnx` + `tokens.txt` (`sense_voice` metadata) | SenseVoice | Punct + ITN | No |
| `encoder*.onnx` + `decoder*.onnx` + `joiner*.onnx` + `tokens.txt` | Zipformer Transducer (`x-asr-zipformer`) | Punct (model-dependent) | Yes (`modified_beam_search`) |
| `conv_frontend*.onnx` + `encoder*.onnx` + `decoder*.onnx` + `tokenizer/` | Qwen3-ASR | Punct | Yes |
| `model*.onnx` + `tokens.txt` (`fire-red-asr-2-ctc` metadata) | FireRedASR2-CTC | Optional sibling CT-Transformer | No |
| `model*.onnx` + `tokens.txt` (`paraformer` metadata) | Paraformer | Optional sibling CT-Transformer | No |
| `encoder*.onnx` + `decoder*.onnx` + `tokens.txt` | FireRedASR2-AED | No | No |
| `encoder_adaptor*.onnx` + `llm*.onnx` + `embedding*.onnx` + tokenizer dir | Fun-ASR-Nano | Punct + ITN | Yes |

Ready-made int8 packages: [sherpa-onnx ASR releases](https://github.com/k2-fsa/sherpa-onnx/releases/tag/asr-models) and [punctuation releases](https://github.com/k2-fsa/sherpa-onnx/releases/tag/punctuation-models). Or click **Copy AI one-click model setup prompt** in the tray — the interactive prompt guides an AI assistant to inspect your CPU/RAM/GPU first, compare architecture routes (plain ASR vs Fast/Balanced/High-Quality LLM tiers vs GPU offload), propose 1–3 choices with estimates, wait for your confirmation before downloading, and run an isolated self-test.

**Benchmark speech models** (Tray > **Speech models (ASR) ▸**) synthesizes and version-caches a built-in 6-case (~50.6s) offline standard test suite via Windows `System.Speech` (zero external network/deps; differential version updates), shows live progress and rolling ETA (closing the window cancels the background worker immediately; **Run in background** hides it and auto-opens results when done), and reports plain-language speed tiers + RTF, mixed CN/EN Match %, separate Punct %, per-case red-highlighted diff breakdown, two-tier recommendations, and a one-click model switch button.

Measured on the dev machine (Intel Core i7-10700, 8 CPU threads, 6-case standard suite v1.0.0, 50.56s total):

| Model | Disk | Load | RAM+ | RTF (short/long) | Match % | Punct % | Notes |
|---|---|---|---|---|---|---|---|
| **SenseVoice-Small int8** | 228.5 MB | 1.31s | +347 MB | **0.024 / 0.023** | **99.5%** | **92.5%** | Default daily pick; built-in punct & number/date ITN |
| **x-asr-zipformer-zh-en-punct int8** (greedy) | 167.9 MB | 2.17s | +394 MB | **0.028 / 0.024** | 89.7%\* | 88.7% | Ultra-fast & tiny; 92.3–100% on the 5 non-ITN cases (slight acronym spacing) |
| **x-asr-zipformer-zh-en-punct int8** (beam+hotwords) | 167.9 MB | 2.07s | +395 MB | 0.040 / 0.040 | 90.5%\* | 88.7% | 100% on all 5 non-ITN cases; native hotwords fix `VS Code` / `GitHub` |
| Qwen3-ASR-0.6B int8 | 941.3 MB | 4.08s | +1858 MB | 0.209 / 0.239 | 90.5%\* | 84.1% | 100% on all 5 non-ITN cases even without hotwords; high RAM |
| FireRedASR2-CTC + CT-Transformer int8 | 817.9 MB | 1.77s | +975 MB | 0.252 / 0.244 | 88.3%\* | 80.5% | Non-autoregressive CN; weaker on English tech words (88.0%) |
| FireRedASR2-AED int8 | 1177.5 MB | 3.97s | +1557 MB | 0.416 / 0.526 | 89.6%\* | 0.0% | No punctuation; slow on long speech |
| Fun-ASR-Nano-2512 int8 (`2025-12-30`) | 971.5 MB | 4.81s | +1189 MB | — | 0.0% | 4.8% | Upstream Windows `u8u8` int8 empty/repeat bug on `sherpa-onnx 2.0.4`; avoid this int8 build |

\* Models without built-in ITN output Chinese numerals (`二零二六年`) on case `03_itn_numbers`, lowering total Match % by ~9 percentage points; `x-asr-zipformer (beam+hotwords)` and `Qwen3-ASR-0.6B` both score 100% across the other 5 cases. RTF = processing time ÷ audio duration (below 1.0 keeps up with speech; lower is faster).

## Offline Semantic Polish (Optional)

Open Tray > **Semantic polish (LLM) ▸** to toggle and manage a fully local, loopback-only (`127.0.0.1`) `llama-server` subprocess that cleans spoken fillers (`呃/额/嗯/那个`), fixes contextual homophones & technical terms, formats natural lists when appropriate, and applies your `hotwords.txt` across **every** ASR model (including `SenseVoice` and `FireRedASR2-CTC`):

1. Use Tray > **Copy AI one-click model setup prompt** (which inspects your CPU/RAM/GPU first, compares plain ASR vs Fast/Balanced/High-Quality LLM tiers vs GPU offload, and asks for confirmation before downloading) — or manually unpack Windows x64 CPU/CUDA/Vulkan `llama-server.exe` together with **all companion DLLs** (from [ggml-org/llama.cpp releases](https://github.com/ggml-org/llama.cpp/releases)) plus 1–3 `Q4_K_M` `.gguf` models (e.g. `Qwen3.5-2B-Q4_K_M.gguf` balanced default, `0.8B` fast, or `4B` high-quality from Hugging Face or ModelScope) inside `llm-modules\` next to `local-speak2text.exe`.
2. From **Semantic polish (LLM) ▸**, enable the toggle, pick between multiple `.gguf` models (shows file size; auto-reloads on switch when enabled), or run **Benchmark semantic models** to test every local `.gguf` on the built-in 24-case spoken guardrail & context suite (live progress, ETA, cancel, background mode, failed cases pinned in red, one-click switch/enable). During speech, live preview appears in light gray (`#8A9199`) and committed raw ASR appears in blue-gray (`#4A6572`); on finish, the full utterance is merged and polished in one natural global pass (`#1F1F1F`) so cross-clause context and isolated fillers are handled cleanly. Saving `hotwords.txt` automatically reloads on the next dictation with zero restart.
3. Safety guardrails & GPU option: `llama-server` runs inside a Win32 Job Object (`KILL_ON_JOB_CLOSE`), authenticates via environment variable `LLAMA_API_KEY` only, supports optional GPU offloading via `semantic_n_gpu_layers` (`0` = pure CPU default, `-1` = offload all layers with automatic CPU fallback on startup failure), enforces 4-layer anti-thinking & output validation (lossless fallback to raw ASR on timeout, `length` truncation, or auto-degrade), cancels in-flight SSE requests on `Esc` in milliseconds (with an `Esc to cancel` hint shown in the overlay header during both recognizing and polishing), and checks `GetForegroundWindow()` before pasting — if you switched windows while polishing, text is copied to the clipboard with a tray notice instead of auto-pasting into the wrong window.

Measured on the dev machine (Intel Core i7-10700, pure CPU 8 threads, `-c 4096`, 24-case spoken guardrail & context suite, static prefix KV cache hit on every request):

| Local LLM (`Q4_K_M`) | Size | Boot | 30-char P50 / P95 | Speed | `cache_n` | Anti-Answer | 24-Case Pass\* | Tier & Notes |
|---|---|---|---|---|---|---|---|---|
| **Qwen3.5-0.8B-Q4_K_M** | 507.8 MB | 1.13s | **0.46s / 0.68s** | **43.5 tok/s** | 355 | 2/4 | 18/24 (75.0%) | **Fast (<1s)**: ultra-light filler cleanup & phonetic fixes; occasional word drops |
| Qwen3-1.7B-Q4_K_M | 1223.0 MB | 1.32s | 0.87s / 1.10s | 24.5 tok/s | 375 | 4/4 | 20/24 (83.3%) | Reference baseline; slipped on self-correction & phonetic homophones |
| **Qwen3.5-2B-Q4_K_M** | 1221.5 MB | 1.48s | **0.94s / 1.34s** | 21.6 tok/s | 355 | **4/4** | **22/24 (91.7%)** | **Balanced default**: gate PASS; fast ~1s feel, natural lists & phonetic fixes |
| Qwen2.5-3B-Instruct-Q4_K_M | 2007.4 MB | 1.93s | 1.45s / 1.97s | 14.6 tok/s | 375 | 3/4 | 21/24 (87.5%) | Reference baseline; slower than 2B with lower pass rate |
| **Qwen3.5-4B-Q4_K_M** | 2614.0 MB | 2.49s | 2.12s / 3.31s | 9.9 tok/s | 355 | **4/4** | **23/24 (95.8%)** | **High-Quality (~2–3.5s)**: gate PASS; top fidelity & flow (<0.5s with GPU) |

\* All five models run 100% locally with zero `<think>` leakage; any severe drift, `length` truncation, or timeout (default `8.0s` finish timeout, `Esc` cancels immediately) losslessly falls back to the raw ASR transcript.

## Configuration and data

Everything the app writes lives in `%LOCALAPPDATA%\local-speak2text\`, never in the folder you unpacked:

```text
config.json    settings (model folder, language, hotkey tuning, VAD settings)
hotwords.txt   custom phrases (one per line, # comments; editable via Tray > Edit hotwords...)
bench-suite\   versioned offline benchmark WAV cache (auto-generated & differentially updated)
logs\          rotating app log and per-recognition timing metrics (transcript text omitted by default)
logs\crash\    per-incident crash logs (keeps latest 10; falls back to %TEMP%\local-speak2text\crash\ when unwritable)
```

Key settings: `language` (UI language `zh` / `en` / `auto`), `asr_language` (ASR language hint `auto` / `zh` / `en` / `yue` / `ja` / `ko`), `mic_gain_db` (pre-VAD microphone gain `-10..+30` dB in 5 dB steps with `0.85` soft-knee limiter, default `0`; also auto-calibratable via Tray > **Microphone gain ▸ Auto-calibrate microphone gain...** with zero recording), `vad_engine` (segmentation backend; defaults to bundled neural `silero`, with `ten` and `rms` fallback), `vad_threshold` (Silero voice threshold, default `0.35`), `min_silence_seconds` (pause split threshold, default `0.7`), `vad_onset_padding_seconds` (first-segment onset pre-roll, default `0.3`), `semantic_polish` (optional local LLM semantic polish, default `false`), `semantic_model_path` / `semantic_n_gpu_layers` (`0` CPU default, `-1` offload all layers with CPU fallback) / `semantic_threads` / `semantic_seg_timeout_seconds` (default `10.0`) / `semantic_finish_timeout_seconds` (default `8.0`), `update_repo` (`owner/repo`, enables update checks), `num_threads` (ONNX threads — 8 measured fastest on a 16-thread CPU), `model_dir`, `hotkey_hold` (default `rctrl`), `hotkey_toggle` (default `lctrl+space`), `hold_tap_ms` (mistouch tap delay, default `150` ms, `0..500`, `0` disables), `hold_release_debounce_ms` (release-bounce grace window, default `200` ms, `0..500`, `0` disables). Point `LOCAL_SPEAK2TEXT_CONFIG` at a config file for tests/portable use; `LOCAL_SPEAK2TEXT_DATA_DIR` redirects the whole data root (tests/CI must use it so they never share files with a running tray instance).

## Updating

Use **Check for updates** in the tray menu. A new release downloads with SHA-256 verification and replaces the app when you quit the tray; your settings live in `%LOCALAPPDATA%` and survive untouched.

## Troubleshooting

- **"Cannot open microphone"**: another app is holding the mic (remote-desktop tools often do). Close it and retry.
- **Text did not appear**: typing uses clipboard + Ctrl+V; a few apps (games, elevated windows) block paste.
- **Starting it twice**: the second launch does not show an error dialog. It quietly asks the running instance to raise a tray balloon ("already running") and exits. If you never see the balloon, look for the existing icon in the notification area.
- **"Could not create the system tray icon" / no tray icon**: the app was probably launched from a restricted terminal, a sandbox or a remote session. Instead of a traceback it shows a readable message (with a copyable detail block), writes that detail to `%LOCALAPPDATA%\local-speak2text\logs\crash\` (falling back to `%TEMP%\local-speak2text\crash\` if the data folder is unwritable), and exits with code 2. Start it by double-clicking the exe in File Explorer; if it still fails, restart Explorer or the computer.
- **Crash / other startup failure**: check `%LOCALAPPDATA%\local-speak2text\logs\crash\` and `%LOCALAPPDATA%\local-speak2text\logs\` (see the tray-icon bullet for the restricted-environment fallback).

## Development

```bat
build.bat            :: gates (compile, i18n, pipeline selftest) + icon + package + frozen smoke, then start it
build.bat norun nopause  :: unattended, used by CI
release.bat          :: tag v<version> and push; CI builds and publishes the zip
```

The version lives in `src/app_params.py` (`VERSION`) — the single source of truth for the app, the release folder, and the git tag; pushing a `v*` tag is what publishes a release. Shared mechanism lives in `src/template/` (a git submodule borrow pinned to `diy-tool-kit`); tool-specific parameters (including `VERSION`, `COLOR_IDLE`/`COLOR_RECORDING` and the icon drawing function) live in the tool-owned card `src/app_params.py`; tool code stays in `src/main.py` / `pipeline.py`. `local-speak2text.exe --quit` asks a running instance to exit without going through the confirm dialog. Icons are code-generated (`icons.py`), no art assets. The UI is bilingual (`i18n.py`). See [CHANGELOG.md](CHANGELOG.md).

## License

[MIT](LICENSE) © 2026 KenneLu
