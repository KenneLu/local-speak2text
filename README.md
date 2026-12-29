# local-speak2text

**English** | [简体中文](README.zh-CN.md)

Local, offline speech-to-text dictation for Windows. Hold a hotkey, speak, text lands at your cursor. Multi-engine ASR (SenseVoice / x-asr-zipformer / Whisper / Qwen3-ASR / FireRedASR2-CTC & AED / Fun-ASR-Nano / Paraformer) with ONNX metadata auto-detection and bundled Silero neural VAD, 100% on-device.

A tiny Windows tray tool: by default, hold **Right-Ctrl** and speak — a floating window shows the text live; release and it is typed into whatever window you are in. **Left-Ctrl+Space** toggles continuous mode (both hotkeys and debounce timings are customizable via Tray > **Hotkey settings...**, with built-in mistouch and release-bounce protection). Audio never leaves the machine. Only one instance runs at a time: starting it again never shows an error dialog, it just asks the running instance to remind you with a tray balloon.

## Install

1. Download `local-speak2text-<version>-windows-x64.zip` from [Releases](../../releases) and unpack it anywhere.
2. Run `local-speak2text.exe` (it lives in the tray). Models default to `%LOCALAPPDATA%\local-speak2text\asr-modules\` and `llm-modules\` (decoupled from the install folder so auto-updates never touch them). To store models on another drive like `D:\`, use Tray > **Migrate model folders...** anytime, then click Tray > **Copy AI one-click model setup prompt** to let an AI assistant inspect your hardware, propose 1–3 options for confirmation, download, and self-test them (or drop models manually; see [Models](#models)).

## Hotkeys

Default hotkeys below can be customized, cleared (disabled), or reset to defaults anytime via tray right-click > **Hotkey settings...** with immediate hot reload (existing `config.json` files without the new keys automatically keep the defaults):

| Key (default) | Action |
|---|---|
| Hold Right-Ctrl (`rctrl`) | A non-activating floating window appears; text streams in live. Release to type into the current window (with mistouch delay and release-bounce grace) |
| Left-Ctrl+Space (`lctrl+space`) | Toggle continuous mode: speak and text keeps flowing. Press again to finish and type (does not hijack `Ctrl+Shift+Space` or other combos) |
| Esc | Cancel the current utterance (nothing is typed; reserved globally) |

Tray menu (right-click the icon): **Guide**, **Speech models (ASR) ▸** (auto-detected radio list with cached score badges, **Recognition language (Chinese-first) ▸**, refresh, choose/open folder), **Semantic polish (LLM) ▸** (enable toggle with top-level `(On)` indicator, multi-GGUF radio list with size & score badges, refresh, choose/open folder), **Model Benchmark Center...** (single unified 4-tab window for My Voice Library, ASR + LLM Combo, ASR & LLM benchmarks), **Edit hotwords...**, **Copy AI one-click model setup prompt** (unified accuracy-first ASR + multi-tier LLM hardware-aware wizard), **Open log folder**, **Migrate model folders...** (safely move ASR & LLM folders to another drive with live progress bar & full SHA-256 verification), **Microphone gain (0 dB) ▸** (privacy-first zero-recording auto-calibration wizard + 11 fine 3 dB pre-VAD steps from `-6 dB` to `+24 dB`), **Hotkey settings...**, **Start with Windows**, **Language** (中文/English), check for updates, quit.

## Models

By default, speech models live under `%LOCALAPPDATA%\local-speak2text\asr-modules\` (open via Tray > **Speech models (ASR) ▸ Open speech model folder**, or move to another drive via **Migrate model folders...**). Drop a model folder inside — the type is auto-detected from file layout and zero-dependency ONNX `metadata_props` inspection (preventing loader mismatches), no config change needed:

| Files in the folder | Detected as | Built-in punct / ITN | Native `hotwords.txt` |
|---|---|---|---|
| `model*.onnx` + `tokens.txt` (`sense_voice` metadata) | SenseVoice | Punct + ITN | No |
| `encoder*.onnx` + `decoder*.onnx` + `joiner*.onnx` + `tokens.txt` | Zipformer Transducer (`x-asr-zipformer`) | Punct (model-dependent) | Yes (`modified_beam_search`) |
| `*encoder*.onnx` + `*decoder*.onnx` + `*tokens*.txt` (Whisper metadata) | Whisper (e.g. `whisper-large-v3-turbo`) | Partial (>28s auto-chunked) | No |
| `conv_frontend*.onnx` + `encoder*.onnx` + `decoder*.onnx` + `tokenizer/` | Qwen3-ASR | Punct | Yes |
| `model*.onnx` + `tokens.txt` (`fire-red-asr-2-ctc` metadata) | FireRedASR2-CTC | Optional sibling CT-Transformer | No |
| `model*.onnx` + `tokens.txt` (`paraformer` metadata) | Paraformer | Optional sibling CT-Transformer | No |
| `encoder*.onnx` + `decoder*.onnx` + `tokens.txt` | FireRedASR2-AED | No | No |
| `encoder_adaptor*.onnx` + `llm*.onnx` + `embedding*.onnx` + tokenizer dir | Fun-ASR-Nano | Punct + ITN | Yes |

Ready-made int8 packages: [sherpa-onnx ASR releases](https://github.com/k2-fsa/sherpa-onnx/releases/tag/asr-models) and [punctuation releases](https://github.com/k2-fsa/sherpa-onnx/releases/tag/punctuation-models). Or click **Copy AI one-click model setup prompt** in the tray — the interactive prompt guides an AI assistant to inspect your CPU/RAM/GPU first, compare architecture routes (plain ASR vs Fast/Balanced/High-Quality LLM tiers vs GPU offload), propose 1–3 choices with estimates, wait for your confirmation before downloading, and run an isolated self-test.

Tray > **Model Benchmark Center...** opens a non-topmost 4-tab unified Benchmark Center (remembering your last visited tab); all results persist to `bench-cache.json` and appear as compact score badges right beside each model in **Speech models (ASR) ▸** and **Semantic polish (LLM) ▸** (`My 90%`, `Fld 90%`, `22/24`):
- **My Voice Library**: 6 read-only built-in general presets (quiet desk & vocal fry, bilingual CN/EN tech terms, spoken numbered lists, fillers & self-correction, questions & everyday dialogue, 20–60s long monologue) — record directly or click **Copy as custom** to edit, plus unlimited custom clips; separates verbatim clips (`ASR+Combo`) from deliberate-mistake/list clips (`Combo only`, never penalizing pure ASR scores), with per-clip `▶ Play`, re-record, delete, and strict local-only privacy;
- **ASR + LLM Combo**: shares one canonical voice-decode cache (`asr_voice_decodes`) with the ASR single benchmark — automatically reusing decoded clips in 0ms and projecting verbatim voice scores back into the ASR `My Voice` column and tray `My XX%` badges (with an optional `Re-run ASR` toggle); displays clear `✓No-Reply` / `⚠Replies(x/4)` / `(Stale)` health badges (validated against the active prompt version) with hover tooltips, final accuracy, numbered-list formatting, and 3-line diffs (`Expected / Raw ASR / Final`) with keep-open one-click combo switching;
- **ASR & LLM single benchmarks**: built-in generalized **v2.1.0 field-stress suite** (8 cases, ~81s, 75% field stress covering desk speech, CN/EN tech terms, vocal fry, mixed cadence, and long noisy speech) and 24-case spoken LLM suite reuse valid cache automatically, add a dedicated `My Voice` column and per-case `▶ Play` buttons, support fast `Test my voice only` / `Test uncached models`, and keep the window open after switching models so you can test feel immediately.

Historical reference measured on the dev machine (Intel Core i7-10700, 8 pure-CPU threads, v2.0.0 8-case field-stress baseline, 80.8s total, ranked descending by **Field Accuracy**; built-in suite is now generalized v2.1.0 — verify locally):

| Model (`int8`) | Disk | Load | RTF | Wait / 10s | **Field % (6)** | Overall % (8) | Punct % | Notes |
|---|---|---|---|---|---|---|---|---|
| **x-asr-zipformer-zh-en-punct** | 167.9 MB | 2.1s | **0.025** | **0.2s** | **92.9%** | **94.1%** | **88.4%** | **#1 field accuracy leader**: tiny & instant, tops noise/vocal-fry/fast/long stress with native punct & hotwords |
| **Paraformer-zh** | 213.0 MB | 1.2s | **0.018** | **0.2s** | **90.3%** | **91.9%** | 0.0% | **Mandarin noise powerhouse**: 97% quiet noise & 98% fast speech; no punct (pairs great with LLM polish); weaker on English tech terms |
| **SenseVoice-Small (`zh`)** | 228.5 MB | 1.2s | **0.023** | **0.2s** | **88.8%** | **90.7%** | **88.2%** | **Shipped default**: built-in punct & ITN; default `zh` preserves CN/EN while preventing `auto` LID flips |
| SenseVoice-Small (`auto`) | 228.5 MB | 1.2s | 0.023 | 0.2s | 88.8% | 90.7% | 86.7% | Prone to English LID collapse on quiet/vocal-fry voice; no longer default |
| FireRedASR2-CTC (+ CT-Transformer) | 817.9 MB | 1.6s | 0.255 | 2.5s | 87.5% | 89.5% | 78.4% | Solid Mandarin noise resilience; weaker on English tech words (71%) |
| Qwen3-ASR-0.6B | 941.3 MB | 3.6s | 0.214 | 2.1s | 86.9% | 89.0% | 82.9% | 100% on clean speech, but prone to hallucinations on quiet/noisy mixed speech (59% slow CN/EN); ~1.86 GB RAM |
| FireRedASR2-AED | 1177.5 MB | 3.4s | 0.445 | 4.5s | 69.1% | 74.2% | 0.0% | Strong on quiet noise (97%) & fast speech (100%), but no punct, slow on long utterances, sensitive to heavy muffled fry |
| Whisper-Large-v3-Turbo (`zh`) | 988.7 MB | 1.8s | 0.561 | 5.6s | 37.9% | 47.6% | 5.0% | 100% on clean speech, but `sherpa-onnx` greedy decode loops & drifts to Traditional Chinese under noise (best for clean English/multilingual) |
| Fun-ASR-Nano-2512 (`2025-12-30`) | 971.5 MB | 4.9s | — | — | 0.0% | 0.0% | 7.7% | Upstream Windows `u8u8` int8 empty/repeat bug on `sherpa-onnx 2.0.4`; avoid this int8 build |

\* Every working model scored `100.0%` on both clean baseline cases, confirming symmetric numeral normalization removed the legacy -9% non-ITN penalty; ranking reflects true noise, vocal-fry, speech-rate, and pause robustness. RTF = decode time ÷ audio duration (lower is faster).

## Offline Semantic Polish (Optional)

Open Tray > **Semantic polish (LLM) ▸** to toggle and manage a fully local, loopback-only (`127.0.0.1`) `llama-server` subprocess that cleans spoken fillers (`呃/额/嗯/那个`), fixes contextual homophones & technical terms, formats natural lists when appropriate, and applies your `hotwords.txt` across **every** ASR model (including `SenseVoice` and `FireRedASR2-CTC`):

1. Use Tray > **Copy AI one-click model setup prompt** (which inspects your CPU/RAM/GPU first, compares plain ASR vs Fast/Balanced/High-Quality LLM tiers vs GPU offload, and asks for confirmation before downloading) — or click Tray > **Semantic polish (LLM) ▸ Open semantic model folder** (defaults to `%LOCALAPPDATA%\local-speak2text\llm-modules\`, movable via **Migrate model folders...**) and manually unpack Windows x64 CPU/CUDA/Vulkan `llama-server.exe` together with **all companion DLLs** (from [ggml-org/llama.cpp releases](https://github.com/ggml-org/llama.cpp/releases)) plus 1–3 `Q4_K_M` `.gguf` models (e.g. `Qwen3.5-2B-Q4_K_M.gguf` balanced default, `0.8B` fast, or `4B` high-quality from Hugging Face or ModelScope).
2. From **Semantic polish (LLM) ▸**, enable the toggle and switch between multiple `.gguf` models (with file sizes & cached score badges; auto-reloads on switch when enabled), or open Tray > **Model Benchmark Center...** to run the built-in 24-case spoken LLM benchmark and end-to-end ASR + LLM real-voice combo benchmark (live progress, ETA, cancel, background mode, failed cases pinned first, keep-open one-click switching). During speech, live preview appears in light gray (`#8A9199`) and committed raw ASR appears in blue-gray (`#4A6572`); on finish, the full utterance is merged and polished in one natural global pass (`#1F1F1F`) so cross-clause context and isolated fillers are handled cleanly. Saving `hotwords.txt` automatically reloads on the next dictation with zero restart.
3. Safety guardrails, dynamic long-utterance timeout & GPU option: `llama-server` runs inside a Win32 Job Object (`KILL_ON_JOB_CLOSE`), authenticates via environment variable `LLAMA_API_KEY` only, supports optional GPU offloading via `semantic_n_gpu_layers` (`0` = pure CPU default, `-1` = offload all layers with automatic CPU fallback on startup failure), and enforces 4-layer anti-thinking & output validation (lossless fallback to raw ASR on timeout, `length` truncation, or auto-degrade). Utterances longer than 50 characters automatically scale both request and finish timeouts linearly (up to +55s), the overlay shows the character count with `Esc to cancel`, releasing or tapping hotkeys during finishing/polishing never interrupts processing, `Esc` still aborts in-flight SSE requests in milliseconds, and `GetForegroundWindow()` is checked before pasting — if you switched windows while polishing, text is copied to the clipboard with a tray notice instead of auto-pasting into the wrong window.

Measured on the dev machine (Intel Core i7-10700, pure CPU 8 threads, `-c 4096`, upgraded multi-scenario dictation prompt & 24-case suite enforcing question marks, multiline lists, and anti-refusal/anti-translation):

| Local LLM (`Q4_K_M`) | Size | Boot | 30-char P50 / P95 | No Auto-Reply | 24-Case Pass\* | Tier & Notes |
|---|---|---|---|---|---|---|
| **Qwen3.5-0.8B-Q4_K_M** | 507.8 MB | 1.2s | **0.51s / 0.74s** | **4/4** | 22/24 (91.7%) | **Fast (<1s)**: 100% real-clip list formatting; occasional missed question marks |
| **Qwen3-1.7B-Q4_K_M** | 1223.0 MB | 1.3s | **1.11s / 1.64s** | **4/4** | **24/24 (100%)** | **High-Fidelity Compact (~1–1.6s)**: 100% list formatting & faithful long-monologue preservation |
| **Qwen3.5-2B-Q4_K_M** | 1221.5 MB | 1.6s | **1.04s / 1.64s** | **4/4** | **23/24 (95.8%)** | **Balanced default**: gate PASS; 100% list formatting & bilingual question marks |
| **Qwen3.5-4B-Q4_K_M** | 2614.0 MB | 2.6s | 2.37s / 3.55s | **4/4** | **24/24 (100%)** | **High-Quality (~2.3–3.6s)**: gate PASS; passes lists, question marks & homophones (<0.5s with GPU) |

\* All four locally benchmarked models run 100% offline with zero `<think>` leakage; utterances over 50 characters scale timeout dynamically (up to +55s over the `8.0s` / `10.0s` base) while `Esc` cancels immediately. **High-spec discrete GPU reference (VRAM estimates only, not locally benchmarked on pure CPU)**: 8GB+ VRAM can consider `7B/8B-Q4_K_M` (~5 GB), 12GB+ `14B-Q4_K_M` (~9 GB), or 24GB+ `32B-Q4_K_M` (~20 GB) with `semantic_n_gpu_layers: -1` — verify with the local 24-case and combo benchmarks.

## Configuration and data

Everything the app writes lives in `%LOCALAPPDATA%\local-speak2text\`, never in the folder you unpacked:

```text
asr-modules\     default ASR model folder (movable to any drive via Tray > Migrate model folders...)
llm-modules\     default offline LLM & llama-server folder (movable via Migrate model folders...)
config.json      settings (model root folders, language, hotkey tuning, VAD settings)
hotwords.txt     custom phrases (one per line, # comments; editable via Tray > Edit hotwords...)
bench-cache.json persisted benchmark cache (powers cache reuse & compact tray score badges)
bench-suite\     versioned offline benchmark WAV cache (auto-generated & differentially updated)
custom-bench\    personal voice library (`cases.json` + `*.wav`, created only when you record; never uploaded, clearable in one click)
logs\          rotating app log and per-recognition timing metrics (transcript text omitted by default)
logs\crash\    per-incident crash logs (keeps latest 10; falls back to %TEMP%\local-speak2text\crash\ when unwritable)
```

Key settings: `asr_models_dir` / `llm_models_dir` (custom ASR/LLM model root folders; default to `%LOCALAPPDATA%\local-speak2text\{asr-modules,llm-modules}` and best changed via Tray > **Migrate model folders...** with streaming progress & SHA-256 verification), `language` (UI language `zh` / `en` / `auto`), `asr_language` (ASR language hint, defaults to `zh` to preserve CN/EN while preventing `SenseVoice auto` LID flips; options `auto` / `en` / `yue` / `ja` / `ko`), `mic_gain_db` (pre-VAD microphone gain `-6..+24` dB in fine 3 dB steps with `0.85` soft-knee limiter, default `0`, backward-compatible with `-10..+30`; also auto-calibratable via Tray > **Microphone gain ▸ Auto-calibrate microphone gain...** with zero recording), `vad_engine` (segmentation backend; defaults to bundled neural `silero`, with `ten` and `rms` fallback), `vad_threshold` (Silero voice threshold, default `0.35`), `min_silence_seconds` (pause split threshold; new installs default to `0.95` to accommodate natural thinking pauses while existing `config.json` values remain untouched), `vad_onset_padding_seconds` (first-segment onset pre-roll, default `0.3`), `semantic_polish` (optional local LLM semantic polish, default `false`), `semantic_model_path` / `semantic_n_gpu_layers` (`0` CPU default, `-1` offload all layers with CPU fallback) / `semantic_threads` / `semantic_seg_timeout_seconds` (default `10.0`) / `semantic_finish_timeout_seconds` (default `8.0`), `update_repo` (`owner/repo`, enables update checks), `num_threads` (ONNX threads — 8 measured fastest on a 16-thread CPU), `model_dir`, `hotkey_hold` (default `rctrl`), `hotkey_toggle` (default `lctrl+space`), `hold_tap_ms` (mistouch tap delay, default `150` ms, `0..500`, `0` disables), `hold_release_debounce_ms` (release-bounce grace window, default `200` ms, `0..500`, `0` disables). Point `LOCAL_SPEAK2TEXT_CONFIG` at a config file for tests/portable use; `LOCAL_SPEAK2TEXT_DATA_DIR` redirects the whole data root (tests/CI must use it so they never share files with a running tray instance).

## Updating

Use **Check for updates** in the tray menu. A new release downloads with SHA-256 verification and replaces the app when you quit the tray. Your settings and default model folders live in `%LOCALAPPDATA%\local-speak2text\` (or whichever drive you migrated them to), and `app_params.py` declares `UPDATE_PRESERVE_DIRS = ("asr-modules", "llm-modules")` so even legacy models kept inside the install folder survive updates untouched without duplicate backups.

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
