# local-speak2text

[English](README.md) | **简体中文**

Windows 上的本地离线语音转文字听写工具：按住热键说话，松手文字就落在光标处。多引擎 ASR（Qwen3 / SenseVoice / FireRedASR / Paraformer）自动识别，全程本机运行。

一个小巧的 Windows 托盘工具：默认按住**右 Ctrl** 说话——浮窗里实时出字，松手后文字自动键入你正在用的窗口；默认**左 Ctrl+空格** 切换持续模式（均可在托盘「快捷键设置…」中自由修改，并内置轻碰防误触与松手瞬断续录）。语音不离开本机。同一时间只运行一个实例：再次启动不会弹出报错框，只会请常驻实例弹一个托盘气泡提醒你。

## 安装

1. 从 [Releases](../../releases) 下载 `local-speak2text-<版本>-windows-x64.zip`，解压到任意目录。
2. 下载一个 ASR 模型（见[模型](#模型)），放到 `asr-modules\` 文件夹——或者用你自己的模型。默认加载 SenseVoice-Small（int8）。
3. 运行 `local-speak2text.exe`，它在托盘常驻。

## 热键

默认热键如下，均可在托盘右键 → **快捷键设置…** 中自定义、点击「清除」设为无快捷键或「恢复默认」一键还原并即时生效（老版本 `config.json` 缺省新键时自动沿用默认热键）：

| 按键（默认） | 行为 |
|---|---|
| 按住右 Ctrl（`rctrl`） | 浮窗无焦点出现，说话实时出字；松手后文字键入当前窗口（内置轻碰防误触与松手瞬断续录宽限） |
| 左 Ctrl+空格（`lctrl+space`） | 切换持续模式：一直说话一直出字；再按一次结束并键入（不劫持 `Ctrl+Shift+Space` 等其他组合键） |
| Esc | 取消本次内容（不键入，保留为全局取消键） |

托盘菜单（右键图标）：开机自启、自动增益、**快捷键设置…**、**选择模型目录**、**Language 语言**（中英切换）、**使用指引**、**复制添加模型方式（交给 AI 执行）**、**检测模型性能**、检查更新/立即更新、退出。

## 模型

把模型文件夹放进 `asr-modules\` 下——按目录内文件布局自动识别类型，无需改配置：

| 目录内文件 | 识别为 |
|---|---|
| `conv_frontend.onnx` + `encoder*.onnx` + `tokenizer/` | Qwen3-ASR |
| `model.int8.onnx` + `tokens.txt` | SenseVoice / Paraformer |
| `encoder.int8.onnx` + `decoder.int8.onnx` + `tokens.txt` | FireRedASR |

现成的 int8 包：[sherpa-onnx releases](https://github.com/k2-fsa/sherpa-onnx/releases/tag/asr-models)。或者点托盘里的**复制添加模型方式（交给 AI 执行）**，把提示词交给 AI 助手代办——里面含各类型文件核对清单和下载地址。

托盘里的**检测模型性能**会对 `asr-modules\` 下每个模型做真实识别测速，输出各模型 RTF、通俗结论和推荐。

开发机实测（16.6 秒音频，纯 CPU）：

| 模型 | 解码耗时 | RTF | 结论 |
|---|---|---|---|
| SenseVoice-Small int8 | **0.43s** | **0.026** | 默认之选，自带标点 |
| Qwen3-ASR-0.6B int8 | 3.23s | 0.194 | 基准 |
| FireRedASR2-AED int8 | 27.66s | 1.662 | CPU 上太慢（更准，但本机不可用） |

RTF（实时率）= 处理耗时 ÷ 音频时长。低于 1.0 表示跟得上说话速度，越小越快。

## 配置与数据

工具写入的一切都在 `%LOCALAPPDATA%\local-speak2text\`，不在解压目录里：

```text
config.json    设置（模型目录、语言、热键调优）
logs\          滚动运行日志与识别耗时指标（默认不记录口述全文）
logs\crash\    崩溃日志（每次独立文件，保留最近 10 份；不可写时兜底至 %TEMP%\local-speak2text\crash\）
```

常用配置：`language`（界面语言 `zh` / `en` / `auto`）、`asr_language`（识别语言提示 `auto` / `zh` / `en` / `yue` / `ja` / `ko`）、`vad_engine`（断句后端，默认内置神经 VAD `silero`，预留 `ten` 与 `rms` 兜底）、`min_silence_seconds`（停顿断句秒数，默认 `0.7`）、`vad_onset_padding_seconds`（首段起音回填秒数，默认 `0.3`）、`update_repo`（`用户名/仓库名`，填了才启用更新检查）、`num_threads`（ONNX 线程数——实测 16 线程 CPU 上 8 最快）、`model_dir`、`hotkey_hold`（默认 `rctrl`）、`hotkey_toggle`（默认 `lctrl+space`）、`hold_tap_ms`（按住轻碰防误触延迟，默认 `150` 毫秒，`0～500`，`0` 为关闭）、`hold_release_debounce_ms`（松手瞬断续录宽限，默认 `200` 毫秒，`0～500`，`0` 为关闭）。测试/便携模式可用环境变量 `LOCAL_SPEAK2TEXT_CONFIG` 指定配置文件；`LOCAL_SPEAK2TEXT_DATA_DIR` 重定向整个数据根（测试/CI 必须用它，绝不能与常驻托盘实例共享任何落盘文件）。

## 更新

托盘菜单里的**检查更新**。新版本下载时带 SHA-256 校验，退出托盘时原地替换应用；你的配置在 `%LOCALAPPDATA%`，更新全程不动。

## 常见问题

- **提示"无法打开麦克风"**：麦克风被其他程序占用（远程桌面工具常这样）。关掉占用程序再试。
- **文字没进去**：键入走"剪贴板 + Ctrl+V"；个别应用（游戏、管理员权限窗口）会拦截粘贴。
- **重复启动**：第二次启动不会弹出报错框——它会静默地请常驻实例弹一个"已在运行"托盘气泡，然后自己退出。如果没看到气泡，请看任务栏右下角通知区域里已有的图标。
- **提示「无法创建系统托盘图标」/ 托盘未出现**：通常是从受限终端、沙箱或远程会话启动导致的。程序会弹出可读说明（含可复制的详情），将详情写入 `%LOCALAPPDATA%\local-speak2text\logs\crash\`（数据目录不可写时兜底写入 `%TEMP%\local-speak2text\crash\`），并以退出码 2 结束。请从 Windows 文件资源管理器双击 exe 启动；若仍失败，请重启资源管理器或电脑。
- **闪退 / 其他启动失败**：查看 `%LOCALAPPDATA%\local-speak2text\logs\crash\` 和 `%LOCALAPPDATA%\local-speak2text\logs\`。

## 开发

```bat
build.bat            :: 门禁（编译、i18n、流水线自测）+ 图标 + 打包 + 冻结冒烟，完成后启动
build.bat norun nopause  :: 无人值守，CI 用
release.bat          :: 打 v版本 tag 并推送；CI 构建并发布 zip
```

版本号在 `src/app_params.py`（`VERSION`）——应用、发布目录、git tag 的单一事实源；推 `v*` tag 即触发发版。共用机制件在 `src/template/`（钉住 `diy-tool-kit` 的 git submodule 借条）；工具差异参数（含 `VERSION`、`COLOR_IDLE`/`COLOR_RECORDING` 与图标绘制函数）住在工具自持的参数卡 `src/app_params.py`，工具自身逻辑留在 `src/main.py` / `pipeline.py`。`local-speak2text.exe --quit` 可让运行中的实例退出（不弹确认框）。图标由代码生成（`icons.py`），无需美术素材。界面中英双语（`i18n.py`）。变更记录见 [CHANGELOG.md](CHANGELOG.md)。

## 许可

[MIT](LICENSE) © 2026 KenneLu
