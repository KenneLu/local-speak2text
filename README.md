# local-speak2text

**English** | [简体中文](README.zh-CN.md)

Local, offline speech-to-text dictation for Windows. Hold a hotkey, speak, text lands at your cursor. Multi-engine ASR (Qwen3 / SenseVoice / FireRedASR / Paraformer) with auto-detection, 100% on-device.

A tiny Windows tray tool: by default, hold **Right-Ctrl** and speak — a floating window shows the text live; release and it is typed into whatever window you are in. **Left-Ctrl+Space** toggles continuous mode (both hotkeys and debounce timings are customizable via Tray > **Hotkey settings...**, with built-in mistouch and release-bounce protection). Audio never leaves the machine. Only one instance runs at a time: starting it again never shows an error dialog, it just asks the running instance to remind you with a tray balloon.

## Install

1. Download `local-speak2text-<version>-windows-x64.zip` from [Releases](../../releases) and unpack it anywhere.
2. Download an ASR model (see [Models](#models)) into an `asr-modules\` folder - or use your own. The default model is SenseVoice-Small (int8) when present.
3. Run `local-speak2text.exe`. It lives in the tray.

## Hotkeys

Default hotkeys below can be customized, cleared (disabled), or reset to defaults anytime via tray right-click > **Hotkey settings...** with immediate hot reload (existing `config.json` files without the new keys automatically keep the defaults):

| Key (default) | Action |
|---|---|
| Hold Right-Ctrl (`rctrl`) | A non-activating floating window appears; text streams in live. Release to type into the current window (with mistouch delay and release-bounce grace) |
| Left-Ctrl+Space (`lctrl+space`) | Toggle continuous mode: speak and text keeps flowing. Press again to finish and type (does not hijack `Ctrl+Shift+Space` or other combos) |
| Esc | Cancel the current utterance (nothing is typed; reserved globally) |

Tray menu (right-click the icon): autostart, auto gain, **Hotkey settings...**, **choose model folder**, **Language** (中文/English), **Guide**, **Copy model-setup instructions**, **Benchmark models**, check for updates, quit.

## Models

Drop a model folder under `asr-modules\` next to the exe — the type is auto-detected from the file layout, no config change needed:

| Files in the folder | Detected as |
|---|---|
| `conv_frontend.onnx` + `encoder*.onnx` + `tokenizer/` | Qwen3-ASR |
| `model.int8.onnx` + `tokens.txt` | SenseVoice / Paraformer |
| `encoder.int8.onnx` + `decoder.int8.onnx` + `tokens.txt` | FireRedASR |

Ready-made int8 packages: [sherpa-onnx releases](https://github.com/k2-fsa/sherpa-onnx/releases/tag/asr-models). Or click **Copy model-setup instructions** in the tray and hand the prompt to an AI assistant — it covers the per-type file checklist and where to download.

**Benchmark models** (tray menu) runs a real recognition speed test on every model and prints RTF per model with a plain-language verdict and a recommendation.

Measured on the dev machine (16.6 s clip, CPU-only):

| Model | Decode | RTF | Verdict |
|---|---|---|---|
| SenseVoice-Small int8 | **0.43s** | **0.026** | default choice, built-in punctuation |
| Qwen3-ASR-0.6B int8 | 3.23s | 0.194 | baseline |
| FireRedASR2-AED int8 | 27.66s | 1.662 | too slow on CPU (more accurate, but unusable here) |

RTF = processing time ÷ audio duration. Below 1.0 keeps up with your speech; lower is faster.

## Configuration and data

Everything the app writes lives in `%LOCALAPPDATA%\local-speak2text\`, never in the folder you unpacked:

```text
config.json    settings (model folder, language, hotkey tuning)
logs\          rotating app log and per-recognition timing metrics (transcript text omitted by default)
logs\crash\    per-incident crash logs (keeps latest 10; falls back to %TEMP%\local-speak2text\crash\ when unwritable)
```

Key settings: `language` (UI language `zh` / `en` / `auto`), `asr_language` (ASR language hint `auto` / `zh` / `en` / `yue` / `ja` / `ko`), `vad_engine` (segmentation backend; defaults to bundled neural `silero`, with `ten` and `rms` fallback), `min_silence_seconds` (pause split threshold, default `0.7`), `vad_onset_padding_seconds` (first-segment onset pre-roll, default `0.3`), `update_repo` (`owner/repo`, enables update checks), `num_threads` (ONNX threads — 8 measured fastest on a 16-thread CPU), `model_dir`, `hotkey_hold` (default `rctrl`), `hotkey_toggle` (default `lctrl+space`), `hold_tap_ms` (mistouch tap delay, default `150` ms, `0..500`, `0` disables), `hold_release_debounce_ms` (release-bounce grace window, default `200` ms, `0..500`, `0` disables). Point `LOCAL_SPEAK2TEXT_CONFIG` at a config file for tests/portable use; `LOCAL_SPEAK2TEXT_DATA_DIR` redirects the whole data root (tests/CI must use it so they never share files with a running tray instance).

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
