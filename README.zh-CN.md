# local-speak2text

[English](README.md) | **简体中文**

Windows 上的本地离线语音转文字听写工具：按住热键说话，松手文字就落在光标处。多引擎 ASR（SenseVoice / x-asr-zipformer / Qwen3-ASR / FireRedASR2-CTC 与 AED / Fun-ASR-Nano / Paraformer）通过 ONNX 元数据自动识别，内置 Silero 神经 VAD 断句，全程本机运行。

一个小巧的 Windows 托盘工具：默认按住**右 Ctrl** 说话——浮窗里实时出字，松手后文字自动键入你正在用的窗口；默认**左 Ctrl+空格** 切换持续模式（均可在托盘「快捷键设置…」中自由修改、清除或恢复默认，并内置轻碰防误触与松手瞬断续录）。语音不离开本机。同一时间只运行一个实例：再次启动不会弹出报错框，只会请常驻实例弹一个托盘气泡提醒你。

## 安装

1. 从 [Releases](../../releases) 下载 `local-speak2text-<版本>-windows-x64.zip`，解压到任意目录。
2. 下载 1～3 个 ASR 模型（见[模型](#模型)）放到 `asr-modules\` 文件夹——或者直接点托盘右键 → **复制 AI 一键导入模型提示词**，让 AI 助手先摸底你的电脑性能并给出 1～3 个优选方案，经你确认后自动下载并完成自测。
3. 运行 `local-speak2text.exe`，它在托盘常驻。

## 热键

默认热键如下，均可在托盘右键 → **快捷键设置…** 中自定义、点击「清除」设为无快捷键或「恢复默认」一键还原并即时生效（老版本 `config.json` 缺省新键时自动沿用默认热键）：

| 按键（默认） | 行为 |
|---|---|
| 按住右 Ctrl（`rctrl`） | 浮窗无焦点出现，说话实时出字；松手后文字键入当前窗口（内置轻碰防误触与松手瞬断续录宽限） |
| 左 Ctrl+空格（`lctrl+space`） | 切换持续模式：一直说话一直出字；再按一次结束并键入（不劫持 `Ctrl+Shift+Space` 等其他组合键） |
| Esc | 取消本次内容（不键入，保留为全局取消键） |

托盘菜单（右键图标）：**使用指引**、**语音模型 ▸**（自动检测级联单选列表、后台无卡顿切换、刷新/选目录/打开目录、**检测语音模型性能**）、**语义整理 ▸**（顶部状态可见的开关、多 `.gguf` 体积列表单选、刷新/选文件/打开目录、**检测语义模型性能**）、**编辑热词表…**、**复制 AI 一键导入模型提示词**（一体化 ASR + 多档 LLM 硬件向导）、**打开日志目录**、**麦克风增益 (0 dB) ▸**（隐私零录音自动校准向导 + `-10 dB` 到 `+30 dB` 共 9 档前置增益）、**快捷键设置…**、**开机自启**、**English / 中文**、检查更新/立即更新、退出。

## 模型

把模型文件夹放进 `asr-modules\` 下——按文件布局与零依赖 ONNX `metadata_props` 元数据自动识别（加载前拦截错配），无需改配置：

| 目录内文件 | 识别为 | 自带标点 / ITN | 原生 `hotwords.txt` |
|---|---|---|---|
| `model*.onnx` + `tokens.txt`（`sense_voice` 元数据） | SenseVoice | 标点 + 数字 ITN | 否 |
| `encoder*.onnx` + `decoder*.onnx` + `joiner*.onnx` + `tokens.txt` | Zipformer Transducer（`x-asr-zipformer`） | 自带标点 | 是（自动 `modified_beam_search`） |
| `conv_frontend*.onnx` + `encoder*.onnx` + `decoder*.onnx` + `tokenizer/` | Qwen3-ASR | 自带标点 | 是 |
| `model*.onnx` + `tokens.txt`（`fire-red-asr-2-ctc` 元数据） | FireRedASR2-CTC | 可旁配 CT-Transformer | 否 |
| `model*.onnx` + `tokens.txt`（`paraformer` 元数据） | Paraformer | 可旁配 CT-Transformer | 否 |
| `encoder*.onnx` + `decoder*.onnx` + `tokens.txt` | FireRedASR2-AED | 无 | 否 |
| `encoder_adaptor*.onnx` + `llm*.onnx` + `embedding*.onnx` + tokenizer 目录 | Fun-ASR-Nano | 标点 + ITN | 是 |

现成的 int8 包：[sherpa-onnx ASR 发布页](https://github.com/k2-fsa/sherpa-onnx/releases/tag/asr-models) 与 [标点模型发布页](https://github.com/k2-fsa/sherpa-onnx/releases/tag/punctuation-models)。更推荐直接点托盘里的**复制 AI 一键导入模型提示词**交给 AI 助手——提示词强制要求先摸底本机 CPU/内存/显卡与目录、先分析架构路线（纯 ASR / 纯 CPU 快·均衡·高质多档 LLM / 独显加速）并列出 1～3 个主流方案与估算性能、**暂停等你确认**后再下载，导入完成后自动做一遍隔离自测汇报。

托盘 **语音模型 ▸ 检测语音模型性能** 采用内置 6 类版本化离线标准测试集（调用 Windows `System.Speech` 程序化生成并做版本差分缓存，总计约 50.6 秒，零外网、零新增依赖），支持进度条与动态预计剩余时间（关闭进度窗即协作中止后台线程；点「后台运行」切至后台并在完成后自动弹窗），输出通俗速度档位（含 RTF）、中英混读参考匹配度、独立标点完整度、主从逐条红字差异对比、两档推荐与一键切换按钮。

开发机同机实测（Intel Core i7-10700，纯 CPU 8 线程，标准测试集 v1.0.0 共 6 类 50.56 秒）：

| 模型 | 磁盘体量 | 加载 | 内存增量 | RTF（短/长） | 参考匹配度 | 标点完整度 | 实测评价 |
|---|---|---|---|---|---|---|---|
| **SenseVoice-Small int8** | 228.5 MB | 1.31s | +347 MB | **0.024 / 0.023** | **99.5%** | **92.5%** | 默认综合首选，极快且自带标点与数字日期 ITN |
| **x-asr-zipformer-zh-en-punct int8**（贪心） | 167.9 MB | 2.17s | +394 MB | **0.028 / 0.024** | 89.7%\* | 88.7% | 极轻极快，除 ITN 外其余 5 类 92.3%～100%（中英缩写略拆字母） |
| **x-asr-zipformer-zh-en-punct int8**（束搜索+热词） | 167.9 MB | 2.07s | +395 MB | 0.040 / 0.040 | 90.5%\* | 88.7% | 除 ITN 外 5 类全 100%；原生热词精准修正 `VS Code`/`GitHub` |
| Qwen3-ASR-0.6B int8 | 941.3 MB | 4.08s | +1858 MB | 0.209 / 0.239 | 90.5%\* | 84.1% | 裸测除 ITN 外 5 类即全 100%，但内存占用约 1.86 GB |
| FireRedASR2-CTC + CT-Transformer int8 | 817.9 MB | 1.77s | +975 MB | 0.252 / 0.244 | 88.3%\* | 80.5% | 非自回归中文可用，英文技术词偏弱（88.0%），需兄弟目录旁配标点模型 |
| FireRedASR2-AED int8 | 1177.5 MB | 3.97s | +1557 MB | 0.416 / 0.526 | 89.6%\* | 0.0% | 无标点且长句耗时高，不建议日常主力 |
| Fun-ASR-Nano-2512 int8（`2025-12-30`） | 971.5 MB | 4.81s | +1189 MB | — | 0.0% | 4.8% | Windows `sherpa-onnx 2.0.4` 下存在上游 `u8u8` 量化空输出/复读缺陷，暂避开该 int8 包 |

\* 不带原生 ITN 的模型在 `03_itn_numbers` 输出中文数字（如「二零二六年」），综合匹配度因此低约 9 个百分点；其中 `x-asr-zipformer（束搜索+热词）` 与 `Qwen3-ASR-0.6B` 其余 5 类均达 100%。RTF（实时率）= 处理耗时 ÷ 音频时长，低于 1.0 表示跟得上说话速度，越小越快。

## 离线语义整理（可选）

在托盘右键展开 **语义整理 ▸**，即可启用并管理仅监听本地回环（`127.0.0.1`）的托管 `llama-server` 子进程，在不上传任何数据的前提下自动删口癖（呃/额/嗯/那个）、结合整段上下文做谐音纠偏与自然列点，并统一消费 `hotwords.txt` 对**所有** ASR 模型（包括 `SenseVoice`、`FireRedASR2-CTC`）生效：

1. 推荐直接点击托盘 **复制 AI 一键导入模型提示词**（AI 会先摸底 CPU/内存/显卡，分析推荐纯 ASR 还是快/均衡/高质多档 LLM 路线并等你确认后再下载）——或手动将 Windows x64 CPU/CUDA/Vulkan 版 `llama-server.exe` 及压缩包内**全部配套 DLL**（取自 [ggml-org/llama.cpp 发布页](https://github.com/ggml-org/llama.cpp/releases)）与 1～3 个 `Q4_K_M` `.gguf` 模型（纯 CPU 均衡推荐 `Qwen3.5-2B-Q4_K_M.gguf`，极速可选 `0.8B`，追求更高书面质量或独显可选 `4B`，可从 ModelScope 或 Hugging Face 获取）放进程序同级的 `llm-modules\` 目录；
2. 在 **语义整理 ▸** 子菜单中可开关启用、单选切换多个 `.gguf` 模型（标注体积，开启态下自动后台热重启），或点击 **检测语义模型性能** 对本地所有 `.gguf` 运行内置 24 题口语综合评测（支持进度/ETA/取消/后台运行、未通过用例置顶红字对比与一键选用）。录音期间实时预览呈浅灰（`#8A9199`）、已识别原文呈蓝灰（`#4A6572`）；松手或结束时整段合并一次送 LLM 做自然全局整理（转纯黑 `#1F1F1F`），彻底避免按 0.7 秒切碎导致的孤立口癖残留与前后文不联想；修改保存 `hotwords.txt` 后下次听写自动热加载生效，无需重启；
3. 安全护栏与 GPU 加速：子进程绑定 Win32 Job Object（主进程异常退出由内核原子回收零孤儿），仅经环境变量 `LLAMA_API_KEY` 传递随机鉴权令牌，支持通过 `config.json` 的 `semantic_n_gpu_layers` 启用 GPU 卸载（默认 `0` 纯 CPU，`-1` 全层卸载且异常自动回落纯 CPU），具备四重防思考与输出守卫（超时、`length` 截断或异常降级 100% 无损回退 ASR 原文），按 `Esc` 毫秒级打断在途 SSE 连接（识别中与整理中左上角均显示「按 Esc 取消」），并在粘贴前核对 `GetForegroundWindow()`——若整理期间切换了前台窗口，自动改走仅复制剪贴板并弹气泡提醒，杜绝误贴到聊天框或终端。

开发机纯 CPU 实测（Intel Core i7-10700，8 线程，`-c 4096`，24 条口语综合防幻觉与上下文纠偏测试集，静态前缀 KV 缓存全命中）：

| 本地模型（`Q4_K_M`） | 体积 | 冷启动 | 30 字 P50 / P95 | 吞吐 | `cache_n` | 防聊天 | 24 题通过\* | 定位与实测评价 |
|---|---|---|---|---|---|---|---|---|
| **Qwen3.5-0.8B-Q4_K_M** | 507.8 MB | 1.13s | **0.46s / 0.68s** | **43.5 tok/s** | 355 | 2/4 | 18/24（75.0%） | **极速轻量档（<1s）**：去口癖与谐音纠偏极快，超小参数偶有省词 |
| Qwen3-1.7B-Q4_K_M | 1223.0 MB | 1.32s | 0.87s / 1.10s | 24.5 tok/s | 375 | 4/4 | 20/24（83.3%） | 对照基线：自纠与谐音纠偏偏弱 |
| **Qwen3.5-2B-Q4_K_M** | 1221.5 MB | 1.48s | **0.94s / 1.34s** | 21.6 tok/s | 355 | **4/4** | **22/24（91.7%）** | **均衡主力档（默认首选）**：门控 PASS，~1s 体验、自然列点与谐音纠偏兼优 |
| Qwen2.5-3B-Instruct-Q4_K_M | 2007.4 MB | 1.93s | 1.45s / 1.97s | 14.6 tok/s | 375 | 3/4 | 21/24（87.5%） | 对照基线：体量与耗时高于 2B 而通过率反低 |
| **Qwen3.5-4B-Q4_K_M** | 2614.0 MB | 2.49s | 2.12s / 3.31s | 9.9 tok/s | 355 | **4/4** | **23/24（95.8%）** | **高质强整理档（~2～3.5s）**：门控 PASS，忠实度与书面化最高（独显 <0.5s） |

\* 五款模型均全程离线零 `<think>` 泄漏；凡触发思考泄漏、大幅扩写/截断、`length` 截断或收尾超时（默认 `8.0s`，随时按 `Esc` 毫秒取消）均自动无损回退 ASR 原文。

## 配置与数据

工具写入的一切都在 `%LOCALAPPDATA%\local-speak2text\`，不在解压目录里：

```text
config.json    设置（模型目录、语言、热键调优、VAD 参数）
hotwords.txt   热词表（每行一个词条，# 注释；托盘「编辑热词表…」一键打开）
bench-suite\   程序化版本差分离线评测集缓存（按版本自动跳过/增量重生成）
logs\          滚动运行日志与识别耗时指标（默认不记录口述全文）
logs\crash\    崩溃日志（每次独立文件，保留最近 10 份；不可写时兜底至 %TEMP%\local-speak2text\crash\）
```

常用配置：`language`（界面语言 `zh` / `en` / `auto`）、`asr_language`（识别语言提示 `auto` / `zh` / `en` / `yue` / `ja` / `ko`）、`mic_gain_db`（前置麦克风 dB 增益 `-10～+30` dB，步进 5 dB，带 `0.85` 连续软膝限幅，默认 `0`；亦可通过托盘「麦克风增益 ▸ 自动校准麦克风增益…」零录音自动匹配）、`vad_engine`（断句后端，默认内置神经 VAD `silero`，预留 `ten` 与 `rms` 兜底）、`vad_threshold`（Silero 语音激活阈值，默认 `0.35`）、`min_silence_seconds`（停顿断句秒数，默认 `0.7`）、`vad_onset_padding_seconds`（首段起音回填秒数，默认 `0.3`）、`semantic_polish`（离线语义整理开关，默认 `false`）、`semantic_model_path` / `semantic_n_gpu_layers`（GPU 层数卸载，默认 `0` 纯 CPU，`-1` 全层卸载并失败自动回落纯 CPU）/ `semantic_threads` / `semantic_seg_timeout_seconds`（默认 `10.0`）/ `semantic_finish_timeout_seconds`（默认 `8.0`）、`update_repo`（`用户名/仓库名`，填了才启用更新检查）、`num_threads`（ONNX 线程数——实测 16 线程 CPU 上 8 最快）、`model_dir`、`hotkey_hold`（默认 `rctrl`）、`hotkey_toggle`（默认 `lctrl+space`）、`hold_tap_ms`（按住轻碰防误触延迟，默认 `150` 毫秒，`0～500`，`0` 为关闭）、`hold_release_debounce_ms`（松手瞬断续录宽限，默认 `200` 毫秒，`0～500`，`0` 为关闭）。测试/便携模式可用环境变量 `LOCAL_SPEAK2TEXT_CONFIG` 指定配置文件；`LOCAL_SPEAK2TEXT_DATA_DIR` 重定向整个数据根（测试/CI 必须用它，绝不能与常驻托盘实例共享任何落盘文件）。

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
