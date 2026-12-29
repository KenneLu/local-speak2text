# -*- coding: utf-8 -*-
"""识别流水线：录音缓冲 + 神经 VAD 断句（Silero/TEN，自动降级 RMS）+ 多拍实时识别。

与界面/热键解耦，事件通过 sink.put((类型, 参数)) 对外通知：
    ("speech_detected", seg_id)  当前片段首次检出人声（供浮窗即时状态反馈）
    ("live",            seg_id, 文本)  当前片段的最新实时结果
    ("commit",          seg_id, 文本)  某个片段已定稿（断句完成/最终结果）
    ("recognizing",)             松手收尾且存在待解码语音片段
    ("clear_live",)              纯静音或噪声过滤结束前清空残留预览
    ("finish",          是否取消) 整个会话结束，所有文本已提交完
    ("error",           消息)     录音启动失败或识别/VAD 异常
"""
from collections import deque
import gc
import itertools
import json
import logging
import math
import os
import queue
import re
import sys
import threading
import time
from pathlib import Path

import numpy as np
import sherpa_onnx

from template.appconfig import APP_ID
from template.paths import APP_DIR, CONFIG_PATH as _USER_CONFIG_PATH, USER_DATA_DIR, seed_config
import bench_suite as bench_mod
import hotwords as hw_mod
import vad as vad_mod

SAMPLE_RATE = 16000
NUM_THREADS = 8                # ONNX 解码线程数（config.json 可覆盖；实测本机 8 最优）
MAX_NEW_TOKENS = 384          # 单片段最多生成的 token 数（约 40 秒中文）

# VAD 与实时预览参数（配置缺省时的出厂默认值）
FRAME_SECONDS = 0.02          # RMS 兜底每帧 20ms
START_DEBOUNCE = 0.15         # RMS 兜底连续有声去抖时长
SILENCE_END = 0.95            # 静音多久断句（与 MIN_SILENCE_SECONDS 同步）
MAX_SEGMENT_SECONDS = 30.0    # 单片段硬上限（秒）
MIN_SEGMENT = 0.30            # RMS 兜底短于该时长的片段丢弃
FIRST_PARTIAL_INTERVAL = 0.7  # 首拍实时预览间隔（秒，缩短起口盲窗）
PARTIAL_INTERVAL = 1.0        # 后续实时预览基础间隔（秒）
PARTIAL_ADAPTIVE_FACTOR = 2.5 # 常规模型自适应退避倍率（max(1.0, last_decode_s * 2.5)）
SLOW_PARTIAL_THRESHOLD_SEC = 0.8   # 慢模型判定阈值（秒，如 FireRedASR2-AED / Whisper）
SLOW_PARTIAL_ADAPTIVE_FACTOR = 3.5 # 慢模型后续预览退避倍率，避免松手后预览积压
PARTIAL_MIN_AUDIO_SEC = 0.15  # 触发预览的最短语音时长（秒）
WHISPER_CHUNK_SECONDS = 28.0  # Whisper 30s 编码器硬窗口安全分块上限（秒）
SEGMENT_PADDING = 0.15        # RMS 兜底断句前后余量（秒）
VAD_FLOOR = 0.005             # RMS 兜底绝对音量下限

# 神经 VAD 配置项（老配置缺省自动走内置 Silero）
VAD_ENGINE = vad_mod.DEFAULT_VAD_ENGINE
VAD_MODEL_PATH = ""
VAD_THRESHOLD = vad_mod.DEFAULT_VAD_THRESHOLD
MIN_SILENCE_SECONDS = vad_mod.DEFAULT_MIN_SILENCE_SECONDS
MIN_SPEECH_SECONDS = vad_mod.DEFAULT_MIN_SPEECH_SECONDS
VAD_ONSET_PADDING_SECONDS = vad_mod.DEFAULT_VAD_ONSET_PADDING_SECONDS
ASR_LANGUAGE = "zh"
VALID_ASR_LANGUAGES = frozenset({"auto", "zh", "en", "yue", "ja", "ko"})
LANGUAGE_SENSITIVE_MODEL_TYPES = frozenset({"sense_voice", "whisper"})
PUNCT_MODEL_DIR = ""

# 离线语义整理配置（默认关闭，仅在用户勾选托盘开关且 llm-modules 资产完整时启用）
SEMANTIC_POLISH = False
SEMANTIC_SERVER_PATH = ""
SEMANTIC_MODEL_PATH = ""
SEMANTIC_THREADS = 8
SEMANTIC_N_GPU_LAYERS = 0
SEMANTIC_SEG_TIMEOUT = 10.0
SEMANTIC_FINISH_TIMEOUT = 8.0

# 两级 mtime_ns 模型目录枚举缓存（供托盘「语音模型 ▸」高频签名检查零扫盘）
_MODELS_CACHE_LOCK = threading.Lock()
_MODELS_CACHE = {}

# 支持原生解码热词的 ASR 引擎集合（其余如 SenseVoice / FireRedASR2-CTC 留交离线语义整理统一消化）
NATIVE_HOTWORD_MODEL_TYPES = frozenset({"qwen3_asr", "funasr_nano", "zipformer"})
NON_PUNCT_MODEL_TYPES = frozenset({"fire_red_asr_ctc", "paraformer"})

# 麦克风前置 dB 增益（在进入 VAD 与 ASR 前统一放大/衰减 + 0.85 连续软膝限幅防削波；3 dB 精细步长 11 档）
MIC_GAIN_DB_OPTIONS = (-6, -3, 0, 3, 6, 9, 12, 15, 18, 21, 24)
MIC_GAIN_DB = 0
DEFAULT_FINISH_TAIL_DRAIN_SECONDS = 0.15

# 历史 AGC 常量保留仅作向后兼容，运行时不再在 ASR 前二次 20x 放大
AUTO_GAIN_TARGET_RMS = 0.08
AUTO_GAIN_MAX = 20.0

BASE_DIR = str(APP_DIR)
CONFIG_PATH = str(_USER_CONFIG_PATH)
DEFAULT_ASR_MODELS_DIR = os.path.join(str(USER_DATA_DIR), "asr-modules")
DEFAULT_LLM_MODELS_DIR = os.path.join(str(USER_DATA_DIR), "llm-modules")
ASR_MODELS_DIR = ""
LLM_MODELS_DIR = ""
MODELS_DIR = DEFAULT_ASR_MODELS_DIR
LEGACY_MODELS_DIR = os.path.join(BASE_DIR, "models")
if os.path.isdir(LEGACY_MODELS_DIR) and not os.path.isdir(os.path.join(BASE_DIR, "asr-modules")):
    try:
        os.rename(LEGACY_MODELS_DIR, os.path.join(BASE_DIR, "asr-modules"))   # 历史 1.3.x 一次性原地改名
    except OSError:
        pass
DEFAULT_MODEL_DIR = os.path.join(DEFAULT_ASR_MODELS_DIR, "sensevoice-small-int8")   # 默认模型：合规落在数据目录
MODEL_DIR = DEFAULT_MODEL_DIR
MODEL_NAME = os.path.basename(MODEL_DIR)
MODEL_DIR_CONFIGURED = DEFAULT_MODEL_DIR   # 配置里写的（未回退前）的值
MODEL_DIR_SOURCE = "default"

AUTO_GAIN = True
NUM_THREADS_CFG = NUM_THREADS  # config.json 可覆盖

_VAD_RUNTIME = vad_mod.VadRuntime()


def _is_ascii_alnum(ch):
    return ("0" <= ch <= "9") or ("A" <= ch <= "Z") or ("a" <= ch <= "z")


_WESTERN_SPACE_AFTER = frozenset(",.;:!?)]}")


def needs_segment_space(left, right):
    """判断两段非空文本拼接时是否需要补一个半角空格。

    规则：仅当左段末尾与右段开头均为 ASCII 字母/数字，或左段末尾为西文标点且右段开头为
    ASCII 字母/数字时补空格；中文、中文标点及中英交界直接拼接。
    """
    a = (left or "").rstrip()
    b = (right or "").lstrip()
    if not a or not b:
        return False
    prev = a[-1]
    nxt = b[0]
    return (_is_ascii_alnum(prev) and _is_ascii_alnum(nxt)) or (
        prev in _WESTERN_SPACE_AFTER and _is_ascii_alnum(nxt)
    )


def join_segments(parts):
    """全工具唯一段间拼接函数（浮窗显示、收尾粘贴、selftest 与后续分句表共用）。"""
    out = ""
    for raw in parts:
        seg = (raw or "").strip()
        if not seg:
            continue
        if not out:
            out = seg
            continue
        if needs_segment_space(out, seg):
            out += " " + seg
        else:
            out += seg
    return out


def current_vad_settings():
    """基于当前模块配置快照构造不可变 VadSettings。"""
    return vad_mod.VadSettings(
        engine=VAD_ENGINE,
        model_path=VAD_MODEL_PATH,
        threshold=VAD_THRESHOLD,
        min_silence_seconds=MIN_SILENCE_SECONDS,
        min_speech_seconds=MIN_SPEECH_SECONDS,
        onset_padding_seconds=VAD_ONSET_PADDING_SECONDS,
        max_segment_seconds=MAX_SEGMENT_SECONDS,
        sample_rate=SAMPLE_RATE,
        num_threads=vad_mod.DEFAULT_VAD_NUM_THREADS,
        vad_floor=VAD_FLOOR,
        segment_padding=SEGMENT_PADDING,
        min_segment=MIN_SEGMENT,
    )


def init_vad_runtime(log=None):
    """启动期或配置变更后显式初始化并预热 VAD 运行时（返回 VadRuntime）。"""
    return _VAD_RUNTIME.initialize(current_vad_settings(), log=log or perf_log)


def get_vad_runtime():
    return _VAD_RUNTIME


def create_vad_session(log=None):
    """分配一个独立的 VAD 会话实例（优先复用已预热池，并发时独立新建）。"""
    return _VAD_RUNTIME.create_session(current_vad_settings(), log=log or perf_log)


def _dir_has_entries(path):
    """O(1) 探测目录是否存在且包含至少一个条目（零递归扫盘，供托盘高频签名安全调用）。"""
    if not path or not os.path.isdir(path):
        return False
    try:
        with os.scandir(path) as it:
            return next(it, None) is not None
    except OSError:
        return False


def _resolve_configured_root(raw_dir):
    val = str(raw_dir or "").strip()
    if not val:
        return ""
    if os.path.isabs(val):
        return os.path.normpath(val)
    return os.path.normpath(os.path.join(BASE_DIR, val))


def resolve_asr_models_dir(prefer_model_parent=True):
    """解析当前生效的语音模型（ASR）根目录。

    优先级：
      1. config.json 显式配置的 `asr_models_dir`；
      2. 当前生效 `MODEL_DIR` 的已存在父目录（兼容手动「选择其他目录…」与旧配置）；
      3. 合规默认 `%LOCALAPPDATA%\\local-speak2text\\asr-modules`（若已存在且非空）；
      4. 程序目录内 `<BASE_DIR>\\asr-modules`（若已存在且非空，兼容源码运行与老版本原位安装）；
      5. 合规默认 `%LOCALAPPDATA%\\local-speak2text\\asr-modules`（全新安装标准落盘位置）。
    """
    explicit = _resolve_configured_root(ASR_MODELS_DIR)
    if explicit:
        return explicit
    if prefer_model_parent and MODEL_DIR:
        parent = os.path.dirname(os.path.normpath(MODEL_DIR))
        if parent and os.path.isdir(parent):
            return parent
    default_dir = os.path.join(str(USER_DATA_DIR), "asr-modules")
    if _dir_has_entries(default_dir):
        return default_dir
    legacy_dir = os.path.join(BASE_DIR, "asr-modules")
    if _dir_has_entries(legacy_dir):
        return legacy_dir
    return default_dir


def resolve_llm_models_dir():
    """解析当前生效的离线语义模型（LLM）根目录。

    优先级：
      1. config.json 显式配置的 `llm_models_dir`；
      2. 合规默认 `%LOCALAPPDATA%\\local-speak2text\\llm-modules`（若已存在且非空）；
      3. 程序目录内 `<BASE_DIR>\\llm-modules`（若已存在且非空，兼容源码运行与老版本原位安装）；
      4. 合规默认 `%LOCALAPPDATA%\\local-speak2text\\llm-modules`（全新安装标准落盘位置）。
    """
    explicit = _resolve_configured_root(LLM_MODELS_DIR)
    if explicit:
        return explicit
    default_dir = os.path.join(str(USER_DATA_DIR), "llm-modules")
    if _dir_has_entries(default_dir):
        return default_dir
    legacy_dir = os.path.join(BASE_DIR, "llm-modules")
    if _dir_has_entries(legacy_dir):
        return legacy_dir
    return default_dir


def _engine_default_model_dir():
    """`AsrEngine()` 不带参数时，**此刻**会用的模型目录（与 `__init__` 共用同一规则）。"""
    return MODEL_DIR


def _resolve_model_dir(value):
    if not value:
        root = _resolve_configured_root(ASR_MODELS_DIR) or os.path.join(str(USER_DATA_DIR), "asr-modules")
        return os.path.join(root, "sensevoice-small-int8")
    if os.path.isabs(value):
        return os.path.normpath(value)
    # 相对路径（如 "asr-modules/sensevoice-small-int8"）：优先匹配数据目录或自定义根目录，再回退 BASE_DIR
    val_norm = os.path.normpath(value)
    parts = Path(val_norm).parts
    explicit_root = _resolve_configured_root(ASR_MODELS_DIR)
    if explicit_root:
        if len(parts) >= 2 and parts[0].lower() == "asr-modules":
            cand_exp = os.path.normpath(os.path.join(explicit_root, *parts[1:]))
        else:
            cand_exp = os.path.normpath(os.path.join(explicit_root, val_norm))
        if os.path.isdir(cand_exp):
            return cand_exp
    cand_user = os.path.normpath(os.path.join(str(USER_DATA_DIR), val_norm))
    if os.path.isdir(cand_user):
        return cand_user
    cand_base = os.path.normpath(os.path.join(BASE_DIR, val_norm))
    if os.path.isdir(cand_base):
        return cand_base
    return cand_user


def _list_candidate_model_subdirs(root):
    """枚举目录下的候选语音模型子目录（模块导入早期 `iter_model_dirs` 尚未定义时用轻量布局探测兜底）。"""
    fn = globals().get("iter_model_dirs")
    if callable(fn):
        return [mpath for _n, mpath, _t in fn(str(root))]
    out = []
    try:
        for name in sorted(os.listdir(str(root))):
            sub = os.path.join(str(root), name)
            if not os.path.isdir(sub):
                continue
            try:
                entries = {e.lower() for e in os.listdir(sub)}
            except OSError:
                continue
            if any(e.endswith(".onnx") for e in entries) and (
                "tokens.txt" in entries
                or any(e.endswith("-tokens.txt") or e.endswith("_tokens.txt") for e in entries)
                or "tokenizer" in entries
            ):
                out.append(sub)
    except OSError:
        pass
    return out


def _find_existing_model_dir(configured):
    """模型目录解析：配置值优先；不存在则按数据目录 -> 程序目录与上层目录回退；返回 `(目录, 来源)`。"""
    candidates = [configured]
    search_roots = []
    explicit_root = _resolve_configured_root(ASR_MODELS_DIR)
    if explicit_root:
        search_roots.append(Path(explicit_root))
    search_roots.append(Path(str(USER_DATA_DIR)) / "asr-modules")
    for root in search_roots:
        candidates.append(str(root / "sensevoice-small-int8"))
        candidates.append(str(root / "qwen3-asr-0.6B"))
        if root.is_dir():
            candidates.extend(_list_candidate_model_subdirs(root))
    here = Path(BASE_DIR)
    for parent in [here] + list(here.parents)[:3]:
        candidates.append(str(parent / "asr-modules" / "sensevoice-small-int8"))
        candidates.append(str(parent / "asr-modules" / "qwen3-asr-0.6B"))
        candidates.append(str(parent / "models" / "sensevoice-small-int8"))   # 1.3.x 旧位置兜底
    here_asr = here / "asr-modules"
    if here_asr.is_dir():
        candidates.extend(_list_candidate_model_subdirs(here_asr))
    for i, cand in enumerate(candidates):
        if cand and os.path.isdir(cand):
            return cand, ("config" if i == 0 else "fallback")
    return configured, "missing"


MODEL_SOURCE_LABEL = {
    "config": "配置文件（命中）",
    "default": "内置默认（配置未指定）",
    "fallback": "向上查找回退（配置指定的路径不存在）",
    "missing": "未找到（加载将失败）",
}


def describe_model_resolution():
    """只读地描述模型目录解析，供 GATE 3 打印"绿灯的原因"。不改任何全局。"""
    engine_dir = str(_engine_default_model_dir())

    def _model_dir_of(path):
        try:
            with open(path, "r", encoding="utf-8-sig") as f:
                data = json.load(f)
                return data.get("model_dir") if isinstance(data, dict) else None
        except Exception:
            return None

    raw = _model_dir_of(CONFIG_PATH)
    configured = _resolve_model_dir(raw)
    resolved, hit = _find_existing_model_dir(configured)
    # 常驻配置严格按 APP_ID 拼接，避免 CONFIG_PATH 指向嵌套隔离路径时拼错末级目录名
    live_path = Path(os.environ.get("LOCALAPPDATA", "")) / APP_ID / "config.json"
    live_raw = _model_dir_of(str(live_path))
    live_configured = _resolve_model_dir(live_raw)
    return {
        "config_value": raw,
        "configured": configured,
        "configured_exists": os.path.isdir(configured),
        "resolved": resolved,
        "source": "default" if not raw else hit,
        "engine": engine_dir,
        "live_config": str(live_path),
        "live_config_exists": live_path.is_file(),
        "live_value": live_raw,
        "live_configured": live_configured,
        "live_configured_exists": os.path.isdir(live_configured),
    }


def _cfg_bool(cfg, key, default, warn):
    if key not in cfg:
        return default
    val = cfg[key]
    if isinstance(val, bool):
        return val
    warn(f"config {key}={val!r} is not bool; using default {default!r}")
    return default


def _cfg_float(cfg, key, default, lo, hi, warn):
    if key not in cfg:
        return default
    val = cfg[key]
    if isinstance(val, bool):
        warn(f"config {key}={val!r} is bool; using default {default}")
        return default
    try:
        num = float(val)
    except (TypeError, ValueError):
        warn(f"config {key}={val!r} invalid float; using default {default}")
        return default
    if not math.isfinite(num):
        warn(f"config {key}={val!r} non-finite; using default {default}")
        return default
    clamped = max(lo, min(hi, num))
    if clamped != num:
        warn(f"config {key}={num} clamped to [{lo}, {hi}] -> {clamped}")
    return clamped


def _cfg_int(cfg, key, default, lo, hi, warn):
    if key not in cfg:
        return default
    val = cfg[key]
    if isinstance(val, bool):
        warn(f"config {key}={val!r} is bool; using default {default}")
        return default
    try:
        if isinstance(val, float):
            if not math.isfinite(val):
                raise ValueError("non-finite")
            num = int(round(val))
        else:
            num = int(val)
    except (TypeError, ValueError, OverflowError):
        warn(f"config {key}={val!r} invalid int; using default {default}")
        return default
    clamped = max(lo, min(hi, num))
    if clamped != num:
        warn(f"config {key}={num} clamped to [{lo}, {hi}] -> {clamped}")
    return clamped


def _cfg_choice(cfg, key, default, valid, warn):
    if key not in cfg:
        return default
    val = cfg[key]
    if isinstance(val, str):
        norm = val.strip().lower()
        if norm in valid:
            return norm
    warn(f"config {key}={val!r} unsupported (allowed: {sorted(valid)}); using default {default!r}")
    return default


def _cfg_str(cfg, key, default, warn):
    if key not in cfg:
        return default
    val = cfg[key]
    if val is None:
        return default
    if isinstance(val, str):
        return val.strip()
    warn(f"config {key}={val!r} is not string; using default {default!r}")
    return default


def load_config(log=None):
    """逐字段解析、边界钳位并记录告警，确保单个非法字段绝不丢弃 model_dir 等有效配置。"""
    global AUTO_GAIN, MIC_GAIN_DB, SEGMENT_PADDING, VAD_FLOOR, MODEL_DIR, MODEL_NAME, NUM_THREADS_CFG
    global MODEL_DIR_CONFIGURED, MODEL_DIR_SOURCE, ASR_MODELS_DIR, LLM_MODELS_DIR, MODELS_DIR
    global DEFAULT_ASR_MODELS_DIR, DEFAULT_LLM_MODELS_DIR, DEFAULT_MODEL_DIR
    global VAD_ENGINE, VAD_MODEL_PATH, VAD_THRESHOLD, MIN_SILENCE_SECONDS
    global MIN_SPEECH_SECONDS, VAD_ONSET_PADDING_SECONDS, MAX_SEGMENT_SECONDS
    global SILENCE_END, ASR_LANGUAGE, PUNCT_MODEL_DIR
    global SEMANTIC_POLISH, SEMANTIC_SERVER_PATH, SEMANTIC_MODEL_PATH
    global SEMANTIC_THREADS, SEMANTIC_N_GPU_LAYERS, SEMANTIC_SEG_TIMEOUT, SEMANTIC_FINISH_TIMEOUT

    DEFAULT_ASR_MODELS_DIR = os.path.join(str(USER_DATA_DIR), "asr-modules")
    DEFAULT_LLM_MODELS_DIR = os.path.join(str(USER_DATA_DIR), "llm-modules")
    DEFAULT_MODEL_DIR = os.path.join(DEFAULT_ASR_MODELS_DIR, "sensevoice-small-int8")

    warn = log or perf_log
    cfg = {}
    if os.path.isfile(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8-sig") as f:
                raw_cfg = json.load(f)
            if isinstance(raw_cfg, dict):
                cfg = raw_cfg
            else:
                warn("config.json root is not an object; using defaults")
        except Exception as exc:
            warn(f"failed to read config.json ({exc}); using defaults")

    AUTO_GAIN = _cfg_bool(cfg, "auto_gain", False, warn)
    MIC_GAIN_DB = _cfg_int(cfg, "mic_gain_db", 0, -10, 30, warn)
    SEGMENT_PADDING = _cfg_float(cfg, "segment_padding", vad_mod.DEFAULT_SEGMENT_PADDING, 0.0, 1.0, warn)
    VAD_FLOOR = _cfg_float(cfg, "vad_floor", vad_mod.DEFAULT_VAD_FLOOR, 0.0005, 0.2, warn)
    NUM_THREADS_CFG = _cfg_int(cfg, "num_threads", NUM_THREADS, 1, 64, warn)

    # 神经 VAD 配置（老配置缺省全部安全回落 Silero 默认值且不覆写用户磁盘文件）
    VAD_ENGINE = _cfg_choice(cfg, "vad_engine", vad_mod.DEFAULT_VAD_ENGINE, vad_mod.VALID_VAD_ENGINES, warn)
    VAD_MODEL_PATH = _cfg_str(cfg, "vad_model_path", "", warn)
    VAD_THRESHOLD = _cfg_float(cfg, "vad_threshold", vad_mod.DEFAULT_VAD_THRESHOLD, 0.05, 0.95, warn)
    MIN_SILENCE_SECONDS = _cfg_float(
        cfg, "min_silence_seconds", vad_mod.DEFAULT_MIN_SILENCE_SECONDS, 0.15, 5.0, warn
    )
    SILENCE_END = MIN_SILENCE_SECONDS
    MIN_SPEECH_SECONDS = _cfg_float(
        cfg, "min_speech_seconds", vad_mod.DEFAULT_MIN_SPEECH_SECONDS, 0.05, 2.0, warn
    )
    VAD_ONSET_PADDING_SECONDS = _cfg_float(
        cfg, "vad_onset_padding_seconds", vad_mod.DEFAULT_VAD_ONSET_PADDING_SECONDS, 0.0, 1.0, warn
    )
    MAX_SEGMENT_SECONDS = _cfg_float(
        cfg, "max_segment_seconds", vad_mod.DEFAULT_MAX_SEGMENT_SECONDS, 5.0, 60.0, warn
    )
    ASR_MODELS_DIR = _cfg_str(cfg, "asr_models_dir", "", warn)
    _env_asr_models_dir = os.environ.get("LOCAL_SPEAK2TEXT_ASR_MODELS_DIR", "").strip()
    if _env_asr_models_dir:
        ASR_MODELS_DIR = _env_asr_models_dir
    LLM_MODELS_DIR = _cfg_str(cfg, "llm_models_dir", "", warn)
    ASR_LANGUAGE = _cfg_choice(cfg, "asr_language", "zh", VALID_ASR_LANGUAGES, warn)
    PUNCT_MODEL_DIR = _cfg_str(cfg, "punct_model_dir", "", warn)
    SEMANTIC_POLISH = _cfg_bool(cfg, "semantic_polish", False, warn)
    SEMANTIC_SERVER_PATH = _cfg_str(cfg, "semantic_server_path", "", warn)
    SEMANTIC_MODEL_PATH = _cfg_str(cfg, "semantic_model_path", "", warn)
    SEMANTIC_THREADS = _cfg_int(cfg, "semantic_threads", min(NUM_THREADS_CFG, 8), 1, 32, warn)
    SEMANTIC_N_GPU_LAYERS = _cfg_int(cfg, "semantic_n_gpu_layers", 0, -1, 999, warn)
    SEMANTIC_SEG_TIMEOUT = _cfg_float(cfg, "semantic_seg_timeout_seconds", 10.0, 1.0, 30.0, warn)
    SEMANTIC_FINISH_TIMEOUT = _cfg_float(cfg, "semantic_finish_timeout_seconds", 8.0, 1.0, 30.0, warn)

    raw_model = cfg.get("model_dir")
    if raw_model is not None and not isinstance(raw_model, str):
        warn(f"config model_dir={raw_model!r} is not string; using default")
        raw_model = None
    configured = _resolve_model_dir(raw_model)
    MODEL_DIR, hit = _find_existing_model_dir(configured)
    MODEL_DIR_CONFIGURED = configured
    if not raw_model:
        MODEL_DIR_SOURCE = "default"
    else:
        MODEL_DIR_SOURCE = hit
    MODEL_NAME = os.path.basename(os.path.normpath(MODEL_DIR))
    MODELS_DIR = resolve_asr_models_dir()


def set_auto_gain(enabled):
    global AUTO_GAIN
    AUTO_GAIN = bool(enabled)


def set_mic_gain_db(db):
    global MIC_GAIN_DB
    try:
        val = int(round(float(db)))
    except (TypeError, ValueError):
        val = 0
    MIC_GAIN_DB = max(-10, min(30, val))
    return MIC_GAIN_DB


def set_asr_language(lang):
    global ASR_LANGUAGE
    norm = str(lang or "").strip().lower()
    if norm not in VALID_ASR_LANGUAGES:
        norm = "zh"
    ASR_LANGUAGE = norm
    return ASR_LANGUAGE


def model_uses_asr_language(model_type):
    return str(model_type or "") in LANGUAGE_SENSITIVE_MODEL_TYPES


def apply_mic_gain(samples, gain_db=None):
    """在 VAD 与 ASR 之前应用线性 dB 增益 + 0.85 连续软膝压限（0 dB 零拷贝直通，非有限采样先归零消毒）。"""
    if samples is None or len(samples) == 0:
        return samples
    raw_db = MIC_GAIN_DB if gain_db is None else gain_db
    try:
        db = max(-10.0, min(30.0, float(raw_db)))
    except (TypeError, ValueError):
        db = 0.0
    if not db:
        if isinstance(samples, np.ndarray) and not np.all(np.isfinite(samples)):
            return np.nan_to_num(samples, nan=0.0, posinf=0.0, neginf=0.0).astype(np.float32, copy=False)
        return samples
    arr = np.asarray(samples, dtype=np.float32)
    if not np.all(np.isfinite(arr)):
        arr = np.nan_to_num(arr, nan=0.0, posinf=0.0, neginf=0.0)
    scale = float(10.0 ** (db / 20.0))
    boosted = arr * scale
    abs_b = np.abs(boosted)
    mask = abs_b > 0.85
    if np.any(mask):
        # 0.85 膝点处值与导数双连续（斜率 1.0），渐近上限 0.99，避免硬削波失真
        over = abs_b[mask] - 0.85
        shaped = 0.85 + 0.14 * np.tanh(over / 0.14)
        boosted = boosted.copy()
        boosted[mask] = np.sign(boosted[mask]) * shaped
    return boosted.astype(np.float32, copy=False)


def recommend_mic_gain_db(frame_stats, options=MIC_GAIN_DB_OPTIONS):
    """基于零录音标量电平列表 `[(rms, peak), ...]` 计算最匹配的麦克风 dB 增益档位。

    不接触任何原始音频波形：仅用 p20 估底噪、筛出活跃语音帧（至少 6 帧），
    按活跃语音 p70 RMS 瞄准 0.10（-20 dBFS）并受 p95 峰值 <= 0.85 约束，吸附至最近档位。
    """
    opts = tuple(sorted(int(x) for x in options))
    clean_stats = []
    for f in (frame_stats or ()):
        try:
            r_v, p_v = float(f[0]), float(f[1])
        except (TypeError, ValueError, IndexError):
            continue
        if math.isfinite(r_v) and math.isfinite(p_v) and r_v >= 0.0 and p_v >= 0.0:
            clean_stats.append((r_v, p_v))
    if len(clean_stats) < 6:
        return {"ok": False, "reason": "too_quiet_or_short", "recommended_db": 0, "active_frames": 0}
    rmss = np.array([f[0] for f in clean_stats], dtype=np.float64)
    peaks = np.array([f[1] for f in clean_stats], dtype=np.float64)
    noise_rms = float(np.percentile(rmss, 20))
    active_thr = max(noise_rms * 2.2, 0.0008)
    active_mask = rmss >= active_thr
    active_cnt = int(np.sum(active_mask))
    if active_cnt < 6:
        return {
            "ok": False,
            "reason": "too_quiet_or_short",
            "recommended_db": 0,
            "active_frames": active_cnt,
            "noise_rms": round(noise_rms, 5),
        }
    speech_rms = float(np.percentile(rmss[active_mask], 70))
    speech_peak = float(np.percentile(peaks[active_mask], 95))
    target_gain = 0.10 / max(speech_rms, 1e-5)
    peak_safe_gain = 0.85 / max(speech_peak, 1e-5)
    gain = max(1e-4, min(target_gain, peak_safe_gain))
    raw_db = 20.0 * math.log10(gain)
    snapped = min(opts, key=lambda d: (abs(d - raw_db), abs(d)))
    return {
        "ok": True,
        "reason": "ok",
        "recommended_db": int(snapped),
        "raw_db": round(raw_db, 1),
        "active_frames": active_cnt,
        "speech_rms": round(speech_rms, 5),
        "speech_peak": round(speech_peak, 5),
    }


class MicGainCalibrator:
    """隐私零录音麦克风电平校准器：回调内仅提取标量 (rms, peak) 立即丢弃 PCM，不缓存波形、不落盘。"""

    def __init__(self, stream_opener=None):
        self._stream_opener = stream_opener or open_mic_stream
        self._lock = threading.Lock()
        self._audio = None
        self._running = False
        self._frames = []
        self._level = 0.0

    def is_running(self):
        with self._lock:
            return self._running

    def current_level(self):
        with self._lock:
            return float(self._level)

    def _on_audio(self, indata, frames, time_info, status):
        if indata is None or len(indata) == 0:
            return
        ch = np.asarray(indata[:, 0], dtype=np.float32)
        rms = float(np.sqrt(np.mean(ch * ch))) if ch.size else 0.0
        peak = float(np.max(np.abs(ch))) if ch.size else 0.0
        if not (math.isfinite(rms) and math.isfinite(peak)):
            return
        # 仅保留 2 个标量浮点数，原始音频块立即离开作用域被回收
        with self._lock:
            if not self._running:
                return
            self._frames.append((rms, peak))
            if len(self._frames) > 2000:
                self._frames = self._frames[-1500:]
            # 对数映射至 0..1 供实时音量条平滑展示
            norm = min(1.0, max(0.0, (math.log10(max(rms, 1e-4)) + 4.0) / 3.2))
            self._level = 0.65 * self._level + 0.35 * norm

    def start(self):
        self.stop()
        with self._lock:
            self._frames = []
            self._level = 0.0
            self._running = True
        started_inside = False
        try:
            if self._stream_opener is open_mic_stream:
                audio = open_mic_stream(self._on_audio, start_stream=True)
                started_inside = True
            else:
                audio = self._stream_opener(self._on_audio)
        except Exception as exc:
            perf_log("calibrator mic open failed: %s" % exc)
            with self._lock:
                self._running = False
            return False, str(exc)
        if audio is None:
            with self._lock:
                self._running = False
            return False, "mic_open_failed"
        with self._lock:
            self._audio = audio
        if not started_inside:
            try:
                audio.start()
            except Exception as exc:
                perf_log("calibrator mic start failed: %s" % exc)
                self.stop()
                return False, str(exc)
        return True, ""

    def stop(self):
        with self._lock:
            audio = self._audio
            self._audio = None
            self._running = False
            self._level = 0.0
        if audio is not None:
            _ensure_thread_com()
            try:
                audio.stop()
            except Exception:
                pass
            try:
                audio.close()
            except Exception:
                pass

    def stop_and_recommend(self):
        self.stop()
        with self._lock:
            stats = list(self._frames)
            self._frames = []
        return recommend_mic_gain_db(stats)


class CustomVoiceRecorder:
    """个人真声自定义评测样本录音器：仅在用户主动点「开始录音」时采集，最长 60 秒，仅本地落盘。"""

    def __init__(self, stream_opener=None, max_seconds=60.0, apply_gain=True):
        self._stream_opener = stream_opener or open_mic_stream
        self._max_samples = max(SAMPLE_RATE, int(SAMPLE_RATE * float(max_seconds)))
        self._apply_gain = bool(apply_gain)
        self._lock = threading.Lock()
        self._audio = None
        self._running = False
        self._chunks = []
        self._total_samples = 0
        self._level = 0.0
        self._capped = False

    def is_running(self):
        with self._lock:
            return self._running

    def is_capped(self):
        with self._lock:
            return self._capped

    def current_level(self):
        with self._lock:
            return float(self._level)

    def elapsed_seconds(self):
        with self._lock:
            return round(self._total_samples / float(SAMPLE_RATE), 2)

    def _on_audio(self, indata, frames, time_info, status):
        if indata is None or len(indata) == 0:
            return
        ch = np.asarray(indata[:, 0], dtype=np.float32).reshape(-1)
        if self._apply_gain:
            ch = apply_mic_gain(ch)
        ch = np.asarray(ch, dtype=np.float32).copy()
        rms = float(np.sqrt(np.mean(ch * ch))) if ch.size else 0.0
        if not math.isfinite(rms):
            rms = 0.0
        with self._lock:
            if not self._running:
                return
            rem = self._max_samples - self._total_samples
            if rem <= 0:
                self._capped = True
                return
            if ch.size > rem:
                ch = ch[:rem]
                self._capped = True
            self._chunks.append(ch)
            self._total_samples += ch.size
            norm = min(1.0, max(0.0, (math.log10(max(rms, 1e-4)) + 4.0) / 3.2))
            self._level = 0.65 * self._level + 0.35 * norm

    def start(self):
        self.stop()
        with self._lock:
            self._chunks = []
            self._total_samples = 0
            self._level = 0.0
            self._capped = False
            self._running = True
        started_inside = False
        try:
            if self._stream_opener is open_mic_stream:
                audio = open_mic_stream(self._on_audio, start_stream=True)
                started_inside = True
            else:
                audio = self._stream_opener(self._on_audio)
        except Exception as exc:
            perf_log("custom voice recorder mic open failed: %s" % exc)
            with self._lock:
                self._running = False
            return False, str(exc)
        if audio is None:
            with self._lock:
                self._running = False
            return False, "mic_open_failed"
        with self._lock:
            self._audio = audio
        if not started_inside:
            try:
                audio.start()
            except Exception as exc:
                perf_log("custom voice recorder mic start failed: %s" % exc)
                self.stop()
                return False, str(exc)
        return True, ""

    def stop(self):
        with self._lock:
            audio = self._audio
            self._audio = None
            self._running = False
            self._level = 0.0
        if audio is not None:
            _ensure_thread_com()
            try:
                audio.stop()
            except Exception:
                pass
            try:
                audio.close()
            except Exception:
                pass

    def stop_and_get_samples(self):
        self.stop()
        with self._lock:
            chunks = list(self._chunks)
            self._chunks = []
            self._total_samples = 0
        if not chunks:
            return np.zeros(0, dtype=np.float32), 0.0
        arr = np.concatenate(chunks).astype(np.float32, copy=False)
        return arr, round(len(arr) / float(SAMPLE_RATE), 2)


def perf_log(msg):
    """性能日志：走标准 logging 通道与主日志共用轮转和锁，无可用处理器时静默。"""
    try:
        logger = logging.getLogger(APP_ID)
        if logger.handlers:
            logger.info(str(msg))
    except Exception:
        pass


# 用户数据目录（config 迁移播种）要在首次读配置前完成
seed_config()
load_config()


def apply_auto_gain(samples):
    """检测低音量并放大到目标水平；正常音量原样返回。"""
    if not AUTO_GAIN or samples is None or len(samples) == 0:
        return samples
    arr = np.asarray(samples, dtype=np.float32)
    rms = float(np.sqrt(np.mean(arr * arr)))
    if rms <= 0.0 or rms >= AUTO_GAIN_TARGET_RMS:
        return arr
    gain = min(AUTO_GAIN_TARGET_RMS / rms, AUTO_GAIN_MAX)
    boosted = arr * gain
    peak = float(np.max(np.abs(boosted)))
    if peak > 0.99:
        boosted = boosted * (0.99 / peak)  # 防削波
    return boosted


# ---------- 纯 Python 流式 ONNX metadata_props 解析（零依赖、跳过 GraphProto 仅 ~0.2ms） ----------

def _pb_read_varint_stream(f):
    val = 0
    shift = 0
    while shift <= 63:
        b = f.read(1)
        if not b:
            return None
        x = b[0]
        val |= (x & 0x7F) << shift
        if not (x & 0x80):
            return val
        shift += 7
    raise ValueError("invalid protobuf varint")


def _pb_parse_meta_entry_bytes(buf):
    pos = 0
    n = len(buf)
    key = ""
    val = ""
    while pos < n:
        tag = 0
        sh = 0
        while pos < n and sh <= 63:
            b = buf[pos]
            pos += 1
            tag |= (b & 0x7F) << sh
            if not (b & 0x80):
                break
            sh += 7
        fn, wt = tag >> 3, tag & 0x07
        if wt == 2:
            length = 0
            sh = 0
            while pos < n and sh <= 63:
                b = buf[pos]
                pos += 1
                length |= (b & 0x7F) << sh
                if not (b & 0x80):
                    break
                sh += 7
            if length < 0 or pos + length > n:
                break
            text = buf[pos : pos + length].decode("utf-8", errors="replace")
            pos += length
            if fn == 1:
                key = text
            elif fn == 2:
                val = text
        elif wt == 0:
            while pos < n and (buf[pos] & 0x80):
                pos += 1
            pos += 1
        elif wt == 1:
            pos += 8
        elif wt == 5:
            pos += 4
        else:
            break
    return key, val


def read_onnx_metadata(path):
    """流式读取 ONNX ModelProto 的 `metadata_props`（跳过数百 MB GraphProto，耗时 <1ms）。"""
    meta = {}
    try:
        size = os.path.getsize(path)
        if size < 16:
            return meta
        with open(path, "rb") as f:
            fields = 0
            while f.tell() < size and fields < 4096:
                tag = _pb_read_varint_stream(f)
                if tag is None:
                    break
                fn, wt = tag >> 3, tag & 0x07
                if fn == 0 or fn > 64:
                    break
                if wt == 0:
                    if _pb_read_varint_stream(f) is None:
                        break
                elif wt == 1:
                    f.seek(8, os.SEEK_CUR)
                elif wt == 5:
                    f.seek(4, os.SEEK_CUR)
                elif wt == 2:
                    length = _pb_read_varint_stream(f)
                    if length is None or length < 0 or f.tell() + length > size:
                        break
                    if fn == 14 and 0 < length <= 65536:
                        raw = f.read(length)
                        k, v = _pb_parse_meta_entry_bytes(raw)
                        if k:
                            meta[k] = v
                    else:
                        f.seek(length, os.SEEK_CUR)
                else:
                    break
                fields += 1
    except Exception:
        return {}
    return meta


# ---------- 热词公共轻量契约（%LOCALAPPDATA%\local-speak2text\hotwords.txt） ----------

_HOTWORDS_TEMPLATE_ZH = hw_mod.hotwords_template_text("zh")
_HOTWORDS_TEMPLATE_EN = hw_mod.hotwords_template_text("en")


def hotwords_path():
    """热词表路径（紧随 CONFIG_PATH 所在用户数据目录，测试/CI 隔离时自动重定向）。"""
    return Path(CONFIG_PATH).parent / "hotwords.txt"


def load_hotword_entries(path=None):
    """读取结构化热词词典（含 `[场景分组]`、`= 常见误识/读音`、`| 说明`）；兼容纯词条。"""
    p = Path(path) if path is not None else hotwords_path()
    return hw_mod.load_hotword_entries_from_file(p)


def load_hotwords(path=None):
    """读取去重保序的纯标准词列表（自动剥离别名与说明，供原生 ASR 消费）；文件缺失返回空列表。"""
    p = Path(path) if path is not None else hotwords_path()
    return hw_mod.load_hotwords_from_file(p)


def ensure_hotwords_template(path=None, lang="zh", ensure_guide=False):
    """首次点击「编辑热词表…」时若文件不存在则生成带完整示例的模板；`ensure_guide=True` 时对旧文件无损前置写法示例。"""
    p = Path(path) if path is not None else hotwords_path()
    return hw_mod.ensure_hotwords_file(p, lang=lang, ensure_guide=ensure_guide)


def model_supports_native_hotwords(model_type):
    return str(model_type or "") in NATIVE_HOTWORD_MODEL_TYPES


# ---------- 模型布局探测、ONNX 元数据区分、两级 mtime_ns 缓存 ----------

MODEL_REQUIREMENTS = {
    "qwen3_asr": ("conv_frontend*.onnx", "encoder*.onnx", "decoder*.onnx", "tokenizer_dir"),
    "funasr_nano": ("encoder_adaptor*.onnx", "llm*.onnx", "embedding*.onnx", "tokenizer_dir"),
    "zipformer": ("encoder*.onnx", "decoder*.onnx", "joiner*.onnx", "tokens.txt"),
    "whisper": ("*encoder*.onnx", "*decoder*.onnx", "*tokens*.txt"),
    "fire_red_asr": ("encoder*.onnx", "decoder*.onnx", "tokens.txt"),
    "fire_red_asr_ctc": ("model*.onnx", "tokens.txt"),
    "sense_voice": ("model*.onnx", "tokens.txt"),
    "paraformer": ("model*.onnx", "tokens.txt"),
}


def _find_whisper_files(model_dir):
    """查找 Whisper 模型的 encoder/decoder/tokens（支持 turbo-encoder.int8.onnx 等前缀命名，优先 int8）。"""
    try:
        names = sorted(os.listdir(model_dir))
    except OSError:
        return None
    enc_int8, enc_fp = [], []
    dec_int8, dec_fp = [], []
    tok_hits = []
    for name in names:
        low = name.lower()
        full = os.path.join(model_dir, name)
        if not os.path.isfile(full):
            continue
        if low.endswith(".onnx"):
            if "adaptor" in low:
                continue
            if "encoder" in low:
                (enc_int8 if ".int8." in low else enc_fp).append(full)
            elif "decoder" in low:
                (dec_int8 if ".int8." in low else dec_fp).append(full)
        elif low == "tokens.txt" or low.endswith("-tokens.txt") or low.endswith("_tokens.txt"):
            tok_hits.append(full)
    enc = (enc_int8 or enc_fp or [None])[0]
    dec = (dec_int8 or dec_fp or [None])[0]
    tok = None
    if tok_hits:
        tok_hits.sort(key=lambda p: (0 if os.path.basename(p).lower() == "tokens.txt" else 1, os.path.basename(p).lower()))
        tok = tok_hits[0]
    if enc and dec and tok:
        return {"encoder": enc, "decoder": dec, "tokens": tok}
    return None


def _is_whisper_onnx(encoder_onnx, model_dir):
    """依据 ONNX 元数据（n_text_ctx / n_text_state / n_mels / model_type）严格区分 Whisper 与 FireRedASR2-AED。"""
    meta = read_onnx_metadata(encoder_onnx)
    if all(k in meta for k in ("n_text_ctx", "n_text_state", "n_mels")):
        return True
    mt = (meta.get("model_type") or "").strip().lower()
    if mt:
        return "whisper" in mt
    # 仅在极小桩文件（单测）或元数据为空时按目录名/前缀文件名兜底，真实大文件后续仍由兼容校验拦截
    folder = os.path.basename(os.path.normpath(model_dir)).lower()
    return "whisper" in folder


def _find_onnx_file(model_dir, prefix):
    """按前缀动态查找 ONNX 文件，同前缀下优先选 int8 量化版。"""
    try:
        names = sorted(os.listdir(model_dir))
    except OSError:
        return None
    pref = prefix.lower()
    int8_hits = []
    fp_hits = []
    for name in names:
        low = name.lower()
        if not low.endswith(".onnx"):
            continue
        if not low.startswith(pref):
            continue
        full = os.path.join(model_dir, name)
        if not os.path.isfile(full):
            continue
        if ".int8." in low:
            int8_hits.append(full)
        else:
            fp_hits.append(full)
    if int8_hits:
        return int8_hits[0]
    if fp_hits:
        return fp_hits[0]
    return None


def _find_tokenizer_dir(model_dir):
    """动态定位 tokenizer 目录：优先 tokenizer/，其次含 vocab.json 或 tokenizer_config.json 的子目录（如 Qwen3-0.6B/）。"""
    try:
        entries = sorted(os.listdir(model_dir))
    except OSError:
        return None
    ordered = []
    for name in entries:
        if name.lower() == "tokenizer":
            ordered.insert(0, name)
        else:
            ordered.append(name)
    for name in ordered:
        sub = os.path.join(model_dir, name)
        if not os.path.isdir(sub):
            continue
        if (
            name.lower() == "tokenizer"
            or os.path.isfile(os.path.join(sub, "vocab.json"))
            or os.path.isfile(os.path.join(sub, "tokenizer_config.json"))
        ):
            return sub
    return None


def _resolve_model_files(model_dir, mtype):
    """解析该模型类型所需的全部文件路径，缺任一项返回 None。"""
    tokens = os.path.join(model_dir, "tokens.txt")
    has_tokens = os.path.isfile(tokens)

    if mtype == "qwen3_asr":
        cf = _find_onnx_file(model_dir, "conv_frontend")
        enc = _find_onnx_file(model_dir, "encoder")
        dec = _find_onnx_file(model_dir, "decoder")
        tok = _find_tokenizer_dir(model_dir)
        if cf and enc and dec and tok:
            return {"conv_frontend": cf, "encoder": enc, "decoder": dec, "tokenizer": tok}
        return None

    if mtype == "funasr_nano":
        ea = _find_onnx_file(model_dir, "encoder_adaptor")
        llm = _find_onnx_file(model_dir, "llm")
        emb = _find_onnx_file(model_dir, "embedding")
        tok = _find_tokenizer_dir(model_dir)
        if ea and llm and emb and tok:
            return {"encoder_adaptor": ea, "llm": llm, "embedding": emb, "tokenizer": tok}
        return None

    if mtype == "zipformer":
        enc = _find_onnx_file(model_dir, "encoder")
        dec = _find_onnx_file(model_dir, "decoder")
        joi = _find_onnx_file(model_dir, "joiner")
        if enc and dec and joi and has_tokens:
            return {"encoder": enc, "decoder": dec, "joiner": joi, "tokens": tokens}
        return None

    if mtype == "whisper":
        return _find_whisper_files(model_dir)

    if mtype == "fire_red_asr":
        enc = _find_onnx_file(model_dir, "encoder")
        dec = _find_onnx_file(model_dir, "decoder")
        if enc and dec and has_tokens:
            return {"encoder": enc, "decoder": dec, "tokens": tokens}
        return None

    if mtype in ("sense_voice", "fire_red_asr_ctc", "paraformer"):
        mdl = _find_onnx_file(model_dir, "model")
        if mdl and has_tokens:
            return {"model": mdl, "tokens": tokens}
        return None

    return None


def _classify_single_model_onnx(model_dir, model_onnx):
    """通过流式 ONNX metadata_props 精准区分 SenseVoice / FireRedASR2-CTC / Paraformer（根治同名冲突）。"""
    meta = read_onnx_metadata(model_onnx)
    mt = (meta.get("model_type") or "").strip().lower()
    if mt:
        if "punct" in mt or "ct-transformer" in mt or "ct_transformer" in mt:
            return "punctuation"
        if "sense_voice" in mt or "sensevoice" in mt:
            return "sense_voice"
        if "fire_red_asr" in mt or "fire-red-asr" in mt or "fireredasr" in mt:
            return "fire_red_asr_ctc"
        if "paraformer" in mt:
            return "paraformer"
    # 元数据缺失时（如单测桩文件或极旧导出）：按目录名特征兜底，默认保持兼容 sense_voice
    folder = os.path.basename(os.path.normpath(model_dir)).lower()
    if "punct" in folder or "ct-transformer" in folder:
        return "punctuation"
    if "paraformer" in folder:
        return "paraformer"
    if ("fire" in folder or "firered" in folder) and "ctc" in folder:
        return "fire_red_asr_ctc"
    return "sense_voice"


def _detect_model_type(model_dir):
    """结合文件布局与纯 Python ONNX metadata_props 精准识别 ASR 模型类型。"""
    if not model_dir or not os.path.isdir(model_dir):
        return "unknown"

    if _find_onnx_file(model_dir, "conv_frontend") and _find_onnx_file(model_dir, "encoder"):
        return "qwen3_asr"
    if (
        _find_onnx_file(model_dir, "encoder_adaptor")
        and _find_onnx_file(model_dir, "llm")
        and _find_onnx_file(model_dir, "embedding")
    ):
        return "funasr_nano"
    has_tokens = os.path.isfile(os.path.join(model_dir, "tokens.txt"))
    enc = _find_onnx_file(model_dir, "encoder")
    dec = _find_onnx_file(model_dir, "decoder")
    joi = _find_onnx_file(model_dir, "joiner")
    if enc and dec and joi and has_tokens:
        return "zipformer"
    wf = _find_whisper_files(model_dir)
    if wf and _is_whisper_onnx(wf["encoder"], model_dir):
        return "whisper"
    if enc and dec and has_tokens:
        return "fire_red_asr"
    mdl = _find_onnx_file(model_dir, "model")
    if mdl and has_tokens:
        return _classify_single_model_onnx(model_dir, mdl)
    return "unknown"


def _model_dir_complete(model_dir, mtype):
    """目录是否具备该类型必需的文件。"""
    if mtype not in MODEL_REQUIREMENTS:
        return False
    return _resolve_model_files(model_dir, mtype) is not None


_MODEL_TYPE_DISPLAY = {
    "sense_voice": "SenseVoice",
    "zipformer": "Zipformer",
    "whisper": "Whisper",
    "qwen3_asr": "Qwen3-ASR",
    "fire_red_asr_ctc": "FireRedASR2-CTC",
    "fire_red_asr": "FireRedASR2-AED",
    "funasr_nano": "Fun-ASR-Nano",
    "paraformer": "Paraformer",
}


def format_model_type(model_type):
    return _MODEL_TYPE_DISPLAY.get(str(model_type or ""), str(model_type or "unknown"))


def _verify_punctuation_onnx(model_onnx):
    """核验 CT-Transformer 标点 ONNX 元数据，防止非标点 ONNX 触发 C++ _Exit(-1) 强杀。"""
    if not model_onnx or not os.path.isfile(model_onnx):
        raise ValueError("punctuation ONNX file missing: %s" % model_onnx)
    try:
        size = os.path.getsize(model_onnx)
    except OSError as exc:
        raise ValueError("cannot stat punctuation ONNX: %s" % exc) from exc
    if size < 1024:
        return
    meta = read_onnx_metadata(model_onnx)
    mt = (meta.get("model_type") or "").strip().lower()
    if not mt or not any(h in mt for h in ("ct_transformer", "ct-transformer", "punct")):
        raise ValueError(
            "ONNX metadata model_type=%r is not a valid CT-Transformer punctuation model (%s)"
            % (mt, os.path.basename(model_onnx))
        )
    if "punctuations" not in meta:
        raise ValueError(
            "punctuation ONNX missing 'punctuations' metadata (%s)" % os.path.basename(model_onnx)
        )


def _verify_model_onnx_compatible(model_dir, mtype, files):
    """调用 sherpa_onnx C++ 构造器前核验 ONNX metadata_props，防止错配或无元数据 ONNX 触发 _Exit(-1) 强杀进程。"""
    primary = files.get("model") or files.get("encoder") or files.get("encoder_adaptor")
    if not primary or not os.path.isfile(primary):
        return
    try:
        if os.path.getsize(primary) < 1024:
            return
    except OSError:
        return
    meta = read_onnx_metadata(primary)
    mt = (meta.get("model_type") or "").strip().lower()
    # qwen3_asr 的 encoder.onnx 在官方导出中不携带 model_type 键，其余 6 类均必带
    if mtype == "qwen3_asr":
        if mt and ("punct" in mt or "ct-transformer" in mt or "ct_transformer" in mt):
            raise ValueError(f"ONNX metadata mismatch: {primary} is a punctuation model ({mt!r}), not {mtype}")
        return
    if mtype == "whisper":
        if mt and any(h in mt for h in ("punct", "ct-transformer", "ct_transformer", "fire_red_asr", "fire-red-asr", "sense_voice")):
            raise ValueError(
                f"ONNX metadata model_type={mt!r} does not match Whisper loader ({os.path.basename(model_dir)})"
            )
        missing_keys = [k for k in ("n_text_ctx", "n_text_state", "n_mels") if k not in meta]
        if missing_keys:
            raise ValueError(
                f"ONNX metadata missing required Whisper keys {missing_keys} ({os.path.basename(model_dir)})"
            )
        return
    if not mt:
        raise ValueError(
            f"ONNX metadata missing required 'model_type' for loader {mtype!r} ({os.path.basename(model_dir)})"
        )
    if "punct" in mt or "ct-transformer" in mt or "ct_transformer" in mt:
        raise ValueError(f"ONNX metadata mismatch: {primary} is a punctuation model ({mt!r}), not {mtype}")
    if mtype == "fire_red_asr_ctc":
        if not (any(h in mt for h in ("fire_red_asr", "fire-red-asr", "fireredasr")) and "ctc" in mt):
            raise ValueError(
                f"ONNX metadata model_type={mt!r} does not match CTC loader {mtype!r} ({os.path.basename(model_dir)})"
            )
        return
    if mtype == "fire_red_asr":
        if not any(h in mt for h in ("fire_red_asr", "fire-red-asr", "fireredasr")) or "ctc" in mt:
            raise ValueError(
                f"ONNX metadata model_type={mt!r} does not match AED loader {mtype!r} ({os.path.basename(model_dir)})"
            )
        return
    expected_hints = {
        "sense_voice": ("sense_voice", "sensevoice"),
        "paraformer": ("paraformer",),
        "zipformer": ("zipformer", "transducer", "conformer"),
        "funasr_nano": ("encoder_adaptor", "funasr", "sense_voice"),
    }.get(mtype)
    if expected_hints and not any(h in mt for h in expected_hints):
        raise ValueError(
            f"ONNX metadata model_type={mt!r} does not match loader {mtype!r} ({os.path.basename(model_dir)})"
        )


def _find_punctuation_model(model_dir):
    """为无标点模型（如 FireRedASR2-CTC）按配置或同级 asr-modules 兄弟目录查找经元数据核验的 CT-Transformer 标点模型。"""
    candidates = []
    if PUNCT_MODEL_DIR:
        if os.path.isabs(PUNCT_MODEL_DIR):
            candidates.append(os.path.normpath(PUNCT_MODEL_DIR))
        else:
            p_norm = os.path.normpath(PUNCT_MODEL_DIR)
            parts = Path(p_norm).parts
            asr_root = resolve_asr_models_dir()
            if len(parts) >= 2 and parts[0].lower() == "asr-modules":
                candidates.append(os.path.normpath(os.path.join(asr_root, *parts[1:])))
            candidates.append(os.path.normpath(os.path.join(asr_root, p_norm)))
            candidates.append(os.path.normpath(os.path.join(BASE_DIR, p_norm)))
    parent = os.path.dirname(os.path.normpath(model_dir))
    if parent and os.path.isdir(parent):
        try:
            for name in sorted(os.listdir(parent)):
                low = name.lower()
                if "punct" in low or "ct-transformer" in low:
                    candidates.append(os.path.join(parent, name))
        except OSError:
            pass
    for d in candidates:
        if not d or not os.path.isdir(d):
            continue
        mdl = _find_onnx_file(d, "model")
        if not mdl or not (
            os.path.isfile(os.path.join(d, "tokens.json"))
            or os.path.isfile(os.path.join(d, "tokens.txt"))
        ):
            continue
        try:
            _verify_punctuation_onnx(mdl)
        except ValueError as exc:
            perf_log("skip non-punctuation candidate %s: %s" % (d, exc))
            continue
        return mdl
    return None


def iter_model_dirs(models_dir):
    """枚举 asr-modules 下可用的模型目录，返回 [(名称, 完整路径, 类型)]。"""
    out = []
    try:
        entries = sorted(os.listdir(models_dir))
    except OSError:
        return out
    for name in entries:
        d = os.path.join(models_dir, name)
        if not os.path.isdir(d):
            continue
        t = _detect_model_type(d)
        if t in MODEL_REQUIREMENTS and _model_dir_complete(d, t):
            out.append((name, d, t))
    return out


def list_models_cached(models_dir, force=False):
    """两级 mtime_ns 缓存的模型枚举（目录及子目录均未变时零 ONNX 读盘，供托盘高频刷新使用）。"""
    if not models_dir or not os.path.isdir(models_dir):
        return []
    key = os.path.normcase(os.path.abspath(models_dir))
    try:
        parent_mtime = os.stat(models_dir).st_mtime_ns
        sub_sig = []
        with os.scandir(models_dir) as it:
            for entry in sorted(it, key=lambda e: e.name):
                try:
                    if entry.is_dir():
                        sub_sig.append((entry.name, entry.stat().st_mtime_ns))
                except OSError:
                    continue
        stamp = (parent_mtime, tuple(sub_sig))
    except OSError:
        return []

    with _MODELS_CACHE_LOCK:
        cached = _MODELS_CACHE.get(key)
        if not force and cached is not None and cached[0] == stamp:
            return list(cached[1])

    models = iter_model_dirs(models_dir)
    with _MODELS_CACHE_LOCK:
        _MODELS_CACHE[key] = (stamp, tuple(models))
    return models


def invalidate_models_cache():
    with _MODELS_CACHE_LOCK:
        _MODELS_CACHE.clear()


def find_bench_audio(models_dir):
    """找一段测试音频：优先 models\\test_zh.wav，其次 models 下任意 .wav。"""
    first = os.path.join(models_dir, "test_zh.wav")
    if os.path.exists(first):
        return first
    for root, _dirs, files in os.walk(models_dir):
        for f in sorted(files):
            if f.lower().endswith(".wav"):
                return os.path.join(root, f)
    return None


def _load_wav_mono16k(audio_path):
    import wave

    with wave.open(audio_path, "rb") as w:
        nchannels = w.getnchannels()
        sampwidth = w.getsampwidth()
        framerate = w.getframerate()
        data = w.readframes(w.getnframes())
    if framerate != SAMPLE_RATE or nchannels != 1 or sampwidth != 2:
        raise ValueError(
            "unsupported wav format (%s): expected %dHz mono 16-bit PCM, "
            "got %dHz %dch %d-bit"
            % (os.path.basename(audio_path), SAMPLE_RATE, framerate, nchannels, sampwidth * 8)
        )
    seg = np.frombuffer(data, dtype=np.int16).astype(np.float32) / 32768.0
    if len(seg) == 0:
        raise ValueError("empty wav audio: %s" % os.path.basename(audio_path))
    return seg


def transcribe_clip_realistic(engine, samples, use_vad=True, cancel_event=None):
    """按真实听写同款路径转写一段音频：Silero/RMS VAD 分段 -> 逐段识别 -> join_segments 拼接。

    若 VAD 池初始化失败或未切出任何片段（如极轻气泡音/短合成样本），自动回退分块整段识别
    （>28s 时按低能量静音点切块防止长段超限）；始终在 finally 中归还 VAD 会话句柄并响应 cancel_event。
    """
    if samples is None or len(samples) == 0:
        return ""
    if cancel_event is not None and cancel_event.is_set():
        return ""
    arr = np.asarray(samples, dtype=np.float32).reshape(-1)
    if arr.size == 0:
        return ""

    def _decode_fallback(wave_arr):
        max_len = int(SAMPLE_RATE * WHISPER_CHUNK_SECONDS)
        if len(wave_arr) <= max_len:
            if cancel_event is not None and cancel_event.is_set():
                return ""
            return engine.recognize(wave_arr)
        parts_fb = []
        for ch in AsrEngine._split_whisper_chunks(wave_arr, max_sec=WHISPER_CHUNK_SECONDS):
            if cancel_event is not None and cancel_event.is_set():
                return ""
            t_ch = engine.recognize(ch)
            if t_ch:
                parts_fb.append(t_ch)
        return join_segments(parts_fb)

    if not use_vad:
        return _decode_fallback(arr)

    segments = []
    vad_sess = None
    try:
        vad_sess = create_vad_session()
        block = int(SAMPLE_RATE * 0.1)
        for pos in range(0, arr.size, block):
            if cancel_event is not None and cancel_event.is_set():
                return ""
            done = vad_sess.accept_samples(arr[pos : pos + block])
            if done:
                segments.extend(done)
        tail = vad_sess.flush()
        if tail:
            segments.extend(tail)
    except Exception as exc:
        perf_log("transcribe_clip_realistic VAD failed, falling back to chunked decode: %s" % exc)
        segments = []
    finally:
        if vad_sess is not None:
            try:
                vad_sess.close()
            except Exception:
                pass

    if not segments:
        return _decode_fallback(arr)

    parts = []
    for seg in segments:
        if cancel_event is not None and cancel_event.is_set():
            return ""
        if seg is not None and len(seg) > 0:
            txt = engine.recognize(seg)
            if txt:
                parts.append(txt)
    if not parts:
        return _decode_fallback(arr)
    return join_segments(parts)


def _punct_extra_fp(model_dir, model_type):
    """对依赖兄弟目录 CT-Transformer 标点的模型附带标点权重指纹，标点模型增删变更时自动失效缓存。"""
    if model_type not in NON_PUNCT_MODEL_TYPES:
        return ""
    p_mdl = _find_punctuation_model(model_dir)
    if not p_mdl:
        return "nopunct"
    import bench_cache as _bc
    return _bc.file_fingerprint(p_mdl)


def decode_voice_clips_cached(
    asr_models,
    cases,
    cache_path=None,
    use_cache=True,
    force_retest=False,
    cancel_event=None,
    on_model_load=None,
    on_clip_step=None,
    asr_engine_factory=None,
):
    """Tab 2（组合评测）与 Tab 3（语音单测）共用的唯一真声解码与缓存通道。

    契约：
      - 命中全部指纹校验的已解码 clip 0ms 直接复用，全部命中时零次加载 `AsrEngine`；
      - 存在缺失或过期 clip 时仅加载该模型 1 次、走真实听写同款 Silero VAD 补解缺失项并增量回写；
      - 任何被 `cancel_event` 打断或抛异常的模型/条目绝不写入缓存。
    返回 `(cancelled: bool, model_outputs: list[(name, path, mtype, ok, err, load_s, per_case_list)])`。
    """
    import bench_cache as _bc

    def _cancelled():
        return cancel_event is not None and cancel_event.is_set()

    if _cancelled():
        return True, []
    if not asr_models or not cases:
        return False, []

    asr_lang = str(ASR_LANGUAGE or "zh")
    num_threads = int(NUM_THREADS_CFG or NUM_THREADS)
    hw_sig = _bc.hotwords_fingerprint(load_hotwords())
    vad_sig = _bc.vad_settings_fingerprint(current_vad_settings())

    valid_map = {}
    if use_cache and not force_retest:
        try:
            valid_map = _bc.get_valid_voice_decode_map(
                asr_models,
                cases,
                asr_language=asr_lang,
                num_threads=num_threads,
                vad_sig=vad_sig,
                hotwords_sig=hw_sig,
                cache_path=cache_path,
                extra_fp_fn=_punct_extra_fp,
            )
        except Exception:
            valid_map = {}

    total_models = len(asr_models)
    total_cases = len(cases)
    outputs = []

    for m_idx, (a_name, a_path, a_type) in enumerate(asr_models, 1):
        if _cancelled():
            return True, outputs
        ment = valid_map.get(a_name) if isinstance(valid_map.get(a_name), dict) else None
        cached_clips = dict(ment.get("clips") or {}) if ment else {}
        missing = [c for c in cases if c["id"] not in cached_clips]

        # 全部 clip 均命中有效缓存：0ms 零加载直接复用
        if not missing:
            if on_model_load is not None:
                on_model_load(m_idx, total_models, a_name, a_path, a_type, True)
            per_case = []
            for c_idx, clip in enumerate(cases, 1):
                if _cancelled():
                    return True, outputs
                if on_clip_step is not None:
                    on_clip_step(m_idx, total_models, a_name, c_idx, total_cases, clip, True)
                rec = cached_clips[clip["id"]]
                title = clip.get("title") or clip.get("label_zh") or clip["id"]
                asr_s = round(float(rec.get("asr_s") or 0.0), 3)
                dur = round(float(clip.get("dur") or rec.get("dur") or 0.0), 2)
                per_case.append({
                    "id": clip["id"],
                    "title": title,
                    "scope": clip.get("scope", "both"),
                    "wav_path": clip.get("wav_path", ""),
                    "dur": dur,
                    "expected": clip.get("expected_text") or clip.get("ref_text") or "",
                    "raw_asr": rec.get("raw_asr", ""),
                    "final_text": rec.get("raw_asr", ""),
                    "asr_s": asr_s,
                    "rtf": round(asr_s / dur, 3) if dur > 0 else float(rec.get("rtf") or 0.0),
                    "llm_s": 0.0,
                    "total_s": asr_s,
                    "polish_status": "plain",
                    "from_cache": True,
                })
            outputs.append((a_name, a_path, a_type, True, "", float(ment.get("load_s") or 0.0), per_case))
            continue

        if on_model_load is not None:
            on_model_load(m_idx, total_models, a_name, a_path, a_type, False)
        eng = None
        per_case = []
        fresh_to_cache = {}
        a_ok = True
        a_err = ""
        t_load = time.perf_counter()
        load_s = 0.0
        try:
            eng = asr_engine_factory(a_path) if asr_engine_factory is not None else AsrEngine(model_dir=a_path)
            load_s = round(time.perf_counter() - t_load, 1)
            if _cancelled():
                return True, outputs
            warm_arr = missing[0]["samples"]
            eng.recognize(warm_arr[: min(len(warm_arr), SAMPLE_RATE * 2)])
            if _cancelled():
                return True, outputs

            for c_idx, clip in enumerate(cases, 1):
                if _cancelled():
                    return True, outputs
                cid = clip["id"]
                title = clip.get("title") or clip.get("label_zh") or cid
                dur = round(float(clip.get("dur") or 0.0), 2)
                if cid in cached_clips:
                    if on_clip_step is not None:
                        on_clip_step(m_idx, total_models, a_name, c_idx, total_cases, clip, True)
                    rec = cached_clips[cid]
                    raw_txt = rec.get("raw_asr", "")
                    asr_s = round(float(rec.get("asr_s") or 0.0), 3)
                    rtf = round(asr_s / dur, 3) if dur > 0 else float(rec.get("rtf") or 0.0)
                    from_c = True
                else:
                    if on_clip_step is not None:
                        on_clip_step(m_idx, total_models, a_name, c_idx, total_cases, clip, False)
                    tc0 = time.perf_counter()
                    raw_txt = transcribe_clip_realistic(
                        eng, clip["samples"], use_vad=True, cancel_event=cancel_event
                    )
                    asr_s = round(time.perf_counter() - tc0, 3)
                    if _cancelled():
                        return True, outputs
                    rtf = round(asr_s / dur, 3) if dur > 0 else 0.0
                    from_c = False
                    wfp = _bc.file_fingerprint(clip.get("wav_path", ""))
                    if wfp:
                        fresh_to_cache[cid] = {
                            "wav_fp": wfp,
                            "dur": dur,
                            "raw_asr": raw_txt,
                            "asr_s": asr_s,
                            "rtf": rtf,
                        }
                per_case.append({
                    "id": cid,
                    "title": title,
                    "scope": clip.get("scope", "both"),
                    "wav_path": clip.get("wav_path", ""),
                    "dur": dur,
                    "expected": clip.get("expected_text") or clip.get("ref_text") or "",
                    "raw_asr": raw_txt,
                    "final_text": raw_txt,
                    "asr_s": asr_s,
                    "rtf": rtf,
                    "llm_s": 0.0,
                    "total_s": asr_s,
                    "polish_status": "plain",
                    "from_cache": from_c,
                })
        except Exception as exc:
            perf_log("decode_voice_clips_cached model %s failed: %s" % (a_name, exc))
            a_ok = False
            a_err = str(exc)
            load_s = round(time.perf_counter() - t_load, 1)
        finally:
            eng = None
            gc.collect()

        if a_ok and (not _cancelled()) and use_cache and fresh_to_cache:
            try:
                _bc.update_asr_voice_decodes(
                    {a_name: {"path": a_path, "type": a_type, "load_s": load_s, "clips": fresh_to_cache}},
                    asr_language=asr_lang,
                    num_threads=num_threads,
                    vad_sig=vad_sig,
                    hotwords_sig=hw_sig,
                    cache_path=cache_path,
                    extra_fp_fn=_punct_extra_fp,
                )
            except Exception as exc:
                perf_log("persist asr_voice_decodes failed: %s" % exc)

        outputs.append((a_name, a_path, a_type, a_ok, a_err, load_s, per_case))

    return False, outputs


def run_benchmark(
    models_dir,
    progress=lambda kind, name: None,
    cancel_event=None,
    suite_dir=None,
    manifest_path=None,
    use_suite=None,
    on_detail_progress=None,
    custom_dir=None,
    mode="all",
    cached_builtin_map=None,
    custom_cases=None,
    cache_path=None,
    use_voice_cache=False,
    force_voice_retest=False,
):
    """实战准确度优先的性能检测核心（无 UI）：支持分模式（内置/仅真声/全部）、缓存复用、真实 VAD 断句与协作取消。

    参数：
      cancel_event       可选 threading.Event，置位时在加载/用例间隙立即中止并返回 {"cancelled": True}
      use_suite          True 强制使用程序化标准评测集；False 使用本地单 wav；
                         None 时优先兼容已有单 wav（供既有单测），缺 wav 时自动切标准评测集
      on_detail_progress 可选详细进度回调（接收包含 phase/model_idx/case_idx/fraction/elapsed_s/eta_s 的字典）
      custom_dir         可选个人真声目录（仅测试或显式指定时覆盖；未显式传 suite_dir/manifest_path 时自动读取本地 custom-bench）
      mode               "all"（内置+真声）| "builtin_only"（仅内置实战集）| "custom_only"（仅个人真声极速测）
      cached_builtin_map 可选 {model_name: cached_row}，对命中有效缓存的模型跳过重复解码内置集
      custom_cases       可选预加载好的个人真声用例列表（若传则直接使用，跳过扫描磁盘）
    """
    def _cancelled():
        return cancel_event is not None and cancel_event.is_set()

    def _emit_detail(payload):
        if on_detail_progress is not None:
            try:
                on_detail_progress(payload)
            except Exception:
                pass

    t_bench0 = time.perf_counter()
    if _cancelled():
        return {"cancelled": True, "results": []}

    mode = str(mode or "all").strip().lower()
    if mode not in ("all", "builtin_only", "custom_only"):
        mode = "all"

    # 决定素材来源：标准版本化实战评测集 vs 本地单 WAV
    want_suite = use_suite
    legacy_audio_path = None
    if mode in ("builtin_only", "custom_only"):
        want_suite = True
    elif want_suite is None:
        legacy_audio_path = find_bench_audio(models_dir)
        want_suite = (legacy_audio_path is None) or (suite_dir is not None) or (manifest_path is not None) or (on_detail_progress is not None)

    suite_version = ""
    has_accuracy = False
    custom_count = 0
    builtin_clips = []
    custom_clips = []
    case_clips = []  # [{"id", "category", "is_field", "is_custom", "label_zh", "label_en", "ref_text", "is_long", "samples", "dur", "wav_path"}]
    models = iter_model_dirs(models_dir)

    if want_suite and not models:
        return {
            "audio_sec": 0.0,
            "long_sec": 0.0,
            "suite_version": "",
            "has_accuracy": True,
            "mode": mode,
            "case_count": 0,
            "field_case_count": 0,
            "custom_count": 0,
            "results": [],
            "reco": "",
            "reco_fast": "",
            "reco_accurate": "",
        }

    if want_suite:
        _emit_detail({
            "phase": "suite", "model_idx": 0, "model_total": 0,
            "model_name": "", "model_type": "", "case_idx": 0, "case_total": 0,
            "case_label": "", "fraction": 0.02, "elapsed_s": 0.0, "eta_s": None,
        })
        try:
            has_accuracy = True
            if mode in ("all", "builtin_only"):
                suite_info = bench_mod.ensure_bench_suite(
                    suite_dir=suite_dir, manifest_path=manifest_path, cancel_event=cancel_event
                )
                if suite_info.get("cancelled"):
                    return {"cancelled": True, "results": []}
                suite_version = suite_info["suite_version"]
                for c in suite_info["cases"]:
                    arr = _load_wav_mono16k(c["wav_path"])
                    builtin_clips.append({
                        "id": c["id"],
                        "category": c.get("category", ""),
                        "is_field": bool(c.get("is_field", False)),
                        "is_custom": False,
                        "label_zh": c.get("label_zh", c["id"]),
                        "label_en": c.get("label_en", c["id"]),
                        "ref_text": c["ref_text"],
                        "is_long": bool(c.get("is_long", False)),
                        "wav_path": c["wav_path"],
                        "samples": arr,
                        "dur": len(arr) / SAMPLE_RATE,
                    })
            if mode in ("all", "custom_only"):
                if custom_cases is not None:
                    loaded_custom = list(custom_cases)
                elif custom_dir is not False and custom_dir != "":
                    use_custom_dir = custom_dir
                    if use_custom_dir is None and suite_dir is None and manifest_path is None:
                        use_custom_dir = bench_mod.default_custom_bench_dir()
                    if use_custom_dir is not None:
                        import bench_cache as _bc
                        loaded_custom = _bc.load_runnable_voice_cases(
                            custom_dir=use_custom_dir, scope_filter=("both",), cache_path=cache_path
                        )
                    else:
                        loaded_custom = []
                else:
                    loaded_custom = []
                for cc in loaded_custom:
                    c_item = dict(cc)
                    c_item["is_custom"] = True
                    c_item["is_field"] = False  # 严守内置/真声隔离：真声绝不污染内置实战分
                    custom_clips.append(c_item)
                custom_count = len(custom_clips)

            case_clips = builtin_clips + custom_clips
            if mode == "custom_only" and not custom_clips:
                return {"error": "no_custom_voice", "mode": mode, "results": []}
        except Exception as exc:
            if mode == "custom_only":
                return {"error": str(exc), "mode": mode, "results": []}
            perf_log("bench suite unavailable (%s); trying local wav fallback" % exc)
            want_suite = False

    if not want_suite:
        audio_path = legacy_audio_path or find_bench_audio(models_dir)
        if not audio_path:
            return {"error": "no_audio"}
        try:
            seg = _load_wav_mono16k(audio_path)
        except ValueError as exc:
            return {"error": str(exc)}
        except Exception as exc:
            return {"error": "invalid wav (%s): %s" % (os.path.basename(audio_path), exc)}
        audio_sec_s = len(seg) / SAMPLE_RATE
        long_audio = np.concatenate([seg] * 3) if audio_sec_s < 10 else seg
        case_clips = [
            {"id": "short", "category": "short", "is_field": False, "is_custom": False, "label_zh": "短句", "label_en": "Short",
             "ref_text": "", "is_long": False, "wav_path": audio_path, "samples": seg, "dur": audio_sec_s},
            {"id": "long", "category": "long", "is_field": False, "is_custom": False, "label_zh": "长音频", "label_en": "Long",
             "ref_text": "", "is_long": True, "wav_path": audio_path, "samples": long_audio, "dur": len(long_audio) / SAMPLE_RATE},
        ]

    total_models = len(models)
    total_cases = len(case_clips)
    field_case_count = sum(1 for c in case_clips if c.get("is_field") and not c.get("is_custom"))
    has_long_clips = any(c["is_long"] for c in case_clips)
    short_sec_total = sum(c["dur"] for c in case_clips if not c["is_long"]) or case_clips[0]["dur"]
    long_sec_total = (sum(c["dur"] for c in case_clips if c["is_long"]) if has_long_clips else short_sec_total) or case_clips[-1]["dur"]
    all_audio_sec = sum(c["dur"] for c in case_clips)

    cached_map = cached_builtin_map if isinstance(cached_builtin_map, dict) else {}
    voice_decode_map = {}
    if use_voice_cache and custom_clips and not force_voice_retest:
        try:
            import bench_cache as _bc
            voice_decode_map = _bc.get_valid_voice_decode_map(
                models,
                custom_clips,
                asr_language=str(ASR_LANGUAGE or "zh"),
                num_threads=int(NUM_THREADS_CFG or NUM_THREADS),
                vad_sig=_bc.vad_settings_fingerprint(current_vad_settings()),
                hotwords_sig=_bc.hotwords_fingerprint(load_hotwords()),
                cache_path=cache_path,
                extra_fp_fn=_punct_extra_fp,
            )
        except Exception:
            voice_decode_map = {}

    # custom_only 模式直走与 Tab 2 组合评测完全同源的 decode_voice_clips_cached 单通道
    if mode == "custom_only" and has_accuracy:
        est_c_per_model = [
            0.1 if (
                use_voice_cache
                and not force_voice_retest
                and _n in voice_decode_map
                and all(c["id"] in voice_decode_map[_n]["clips"] for c in custom_clips)
            ) else bench_mod.estimate_model_seconds(mt, all_audio_sec)
            for _n, _d, mt in models
        ]
        est_c_total = max(1.0, sum(est_c_per_model))

        def _on_c_load(m_idx, m_tot, m_name, _p, m_type, from_c):
            done_w = sum(est_c_per_model[: m_idx - 1])
            rem_w = sum(est_c_per_model[m_idx - 1 :])
            if not from_c:
                progress("load", m_name)
            _emit_detail({
                "phase": "load", "model_idx": m_idx, "model_total": m_tot,
                "model_name": m_name, "model_type": m_type,
                "case_idx": 0, "case_total": len(custom_clips), "case_label": "",
                "fraction": min(0.98, done_w / est_c_total),
                "elapsed_s": time.perf_counter() - t_bench0,
                "eta_s": max(0.5, rem_w),
            })

        def _on_c_step(m_idx, m_tot, m_name, c_idx, c_tot, clip, from_c):
            done_w = sum(est_c_per_model[: m_idx - 1])
            cur_w = est_c_per_model[m_idx - 1]
            rem_future = sum(est_c_per_model[m_idx:])
            lbl_zh = ("复用真声解码 · " + clip["label_zh"]) if from_c else clip["label_zh"]
            lbl_en = ("Cached ASR · " + clip["label_en"]) if from_c else clip["label_en"]
            _emit_detail({
                "phase": "case", "model_idx": m_idx, "model_total": m_tot,
                "model_name": m_name, "model_type": "",
                "case_idx": c_idx, "case_total": c_tot,
                "case_label": lbl_zh, "case_label_zh": lbl_zh, "case_label_en": lbl_en,
                "fraction": min(0.98, (done_w + cur_w * ((c_idx - 0.5) / max(c_tot, 1))) / est_c_total),
                "elapsed_s": time.perf_counter() - t_bench0,
                "eta_s": max(0.2, cur_w * (1.0 - c_idx / max(c_tot, 1)) + rem_future),
            })

        cancelled_c, decoded_models = decode_voice_clips_cached(
            models,
            custom_clips,
            cache_path=cache_path,
            use_cache=use_voice_cache,
            force_retest=force_voice_retest,
            cancel_event=cancel_event,
            on_model_load=_on_c_load,
            on_clip_step=_on_c_step,
        )
        if cancelled_c:
            return {"cancelled": True, "results": []}

        results = []
        for name, d, mtype, a_ok, a_err, load_s, per_case in decoded_models:
            if not a_ok:
                results.append({
                    "name": name, "path": d, "type": mtype, "load_s": load_s,
                    "rtf_short": 0.0, "rtf_long": 0.0, "est_wait_10s": 0.0,
                    "speed_tier": "bench_speed_fail", "accuracy_pct": 0.0,
                    "field_accuracy_pct": None, "custom_accuracy_pct": 0.0,
                    "custom_count": custom_count, "punct_pct": 0.0, "chars": 0,
                    "ok": False, "from_cache": False, "error": a_err, "cases": [],
                })
                continue
            tot_asr_s = 0.0
            tot_dur = 0.0
            tot_chars = 0
            tot_hyp_toks = 0
            tot_denom = 0
            tot_edit = 0
            p_scores = []
            c_details = []
            all_cached = bool(per_case) and all(x.get("from_cache") for x in per_case)
            for rec in per_case:
                hyp = rec["raw_asr"]
                ref = rec["expected"]
                dur = float(rec.get("dur") or 0.0)
                dt = float(rec.get("asr_s") or 0.0)
                tot_asr_s += dt
                tot_dur += dur
                tot_chars += len(hyp)
                sc = bench_mod.score_transcript(ref, hyp)
                denom = max(sc["ref_tokens"], sc["hyp_tokens"], 1)
                tot_hyp_toks += sc["hyp_tokens"]
                tot_denom += denom
                tot_edit += sc["edit_distance"]
                p_scores.append(sc["punct_pct"])
                c_details.append({
                    "id": rec["id"], "category": "custom_voice",
                    "is_field": False, "is_custom": True,
                    "label_zh": rec["title"], "label_en": rec["title"],
                    "wav_path": rec.get("wav_path", ""),
                    "dur": round(dur, 2),
                    "rtf": round(dt / dur, 3) if dur > 0 else 0.0,
                    "ref": ref, "hyp": hyp,
                    "accuracy_pct": sc["accuracy_pct"], "punct_pct": sc["punct_pct"],
                })
            custom_acc = round(max(0.0, (1.0 - tot_edit / max(tot_denom, 1)) * 100.0), 1)
            punct_pct = round(sum(p_scores) / max(len(p_scores), 1), 1) if p_scores else None
            rtf_v = round(tot_asr_s / tot_dur, 3) if tot_dur > 0 else 0.0
            ok = (tot_chars > 0) and (tot_hyp_toks > 0) and (custom_acc >= 20.0)
            results.append({
                "name": name, "path": d, "type": mtype, "load_s": round(load_s, 1),
                "rtf_short": rtf_v, "rtf_long": rtf_v, "est_wait_10s": round(10.0 * rtf_v, 1),
                "speed_tier": bench_mod.speed_tier_key(rtf_v, ok),
                "accuracy_pct": custom_acc, "field_accuracy_pct": None,
                "custom_accuracy_pct": custom_acc, "custom_count": custom_count,
                "punct_pct": punct_pct, "chars": len(c_details[0]["hyp"]) if c_details else 0,
                "ok": ok, "from_cache": all_cached, "cases": c_details,
            })
        results.sort(
            key=lambda r: (
                0 if r.get("ok") else 1,
                -(float(r["custom_accuracy_pct"]) if r.get("custom_accuracy_pct") is not None else -1.0),
                float(r.get("rtf_long", 99.0)),
            )
        )
        recos = bench_mod.pick_recommendations(results)
        _emit_detail({
            "phase": "done", "model_idx": total_models, "model_total": total_models,
            "model_name": "", "model_type": "", "case_idx": total_cases, "case_total": total_cases,
            "case_label": "", "fraction": 1.0,
            "elapsed_s": time.perf_counter() - t_bench0, "eta_s": 0.0,
        })
        return {
            "audio_sec": round(all_audio_sec, 1),
            "long_sec": round(long_sec_total, 1),
            "suite_version": suite_version,
            "has_accuracy": True,
            "mode": mode,
            "case_count": total_cases,
            "field_case_count": 0,
            "custom_count": custom_count,
            "results": results,
            "reco": recos["reco"],
            "reco_fast": recos["reco_fast"],
            "reco_accurate": recos["reco_accurate"],
        }

    est_per_model = []
    for _n, _d, mt in models:
        if mode == "builtin_only" and _n in cached_map and cached_map[_n].get("ok"):
            est_per_model.append(0.1)
        elif mode == "all" and _n in cached_map and cached_map[_n].get("ok"):
            vclips_m = (voice_decode_map.get(_n) or {}).get("clips") or {}
            rem_sec = sum(c["dur"] for c in custom_clips if c["id"] not in vclips_m)
            est_per_model.append(bench_mod.estimate_model_seconds(mt, rem_sec) if rem_sec > 0 else 0.1)
        else:
            est_per_model.append(bench_mod.estimate_model_seconds(mt, all_audio_sec))
    est_total = max(1.0, sum(est_per_model))
    completed_weight = 0.0

    results = []
    for m_idx, (name, d, mtype) in enumerate(models, 1):
        if _cancelled():
            return {"cancelled": True, "results": results}

        future_est = sum(est_per_model[m_idx:])
        cur_model_est = est_per_model[m_idx - 1]
        cached_row = cached_map.get(name) if (has_accuracy and name in cached_map and cached_map[name].get("ok")) else None
        cached_vclips = dict((voice_decode_map.get(name) or {}).get("clips") or {})

        # 命中有效内置缓存且无需跑真声：零加载直接复用
        if cached_row is not None and (mode == "builtin_only" or (mode == "all" and not custom_clips)):
            reused = dict(cached_row)
            reused["path"] = d
            reused["from_cache"] = True
            results.append(reused)
            completed_weight += cur_model_est
            continue

        # mode == "all"：内置命中缓存且全部真声也命中 asr_voice_decodes -> 零加载秒出合并结果
        if (
            cached_row is not None
            and mode == "all"
            and custom_clips
            and all(c["id"] in cached_vclips for c in custom_clips)
        ):
            merged = dict(cached_row)
            merged["path"] = d
            merged["from_cache"] = True
            c_details = []
            c_edit = 0
            c_denom = 0
            for clip in custom_clips:
                vrec = cached_vclips[clip["id"]]
                hyp = vrec.get("raw_asr", "")
                sc = bench_mod.score_transcript(clip["ref_text"], hyp)
                denom = max(sc["ref_tokens"], sc["hyp_tokens"], 1)
                c_edit += sc["edit_distance"]
                c_denom += denom
                c_details.append({
                    "id": clip["id"], "category": clip.get("category", "custom_voice"),
                    "is_field": False, "is_custom": True,
                    "label_zh": clip["label_zh"], "label_en": clip["label_en"],
                    "wav_path": clip.get("wav_path", ""),
                    "dur": round(clip["dur"], 2),
                    "rtf": float(vrec.get("rtf") or 0.0),
                    "ref": clip["ref_text"], "hyp": hyp,
                    "accuracy_pct": sc["accuracy_pct"], "punct_pct": sc["punct_pct"],
                })
            merged["custom_accuracy_pct"] = round(max(0.0, (1.0 - c_edit / max(c_denom, 1)) * 100.0), 1) if c_denom > 0 else None
            merged["custom_count"] = custom_count
            builtin_only_cases = [c for c in (cached_row.get("cases") or []) if not c.get("is_custom")]
            merged["cases"] = c_details + builtin_only_cases
            results.append(merged)
            completed_weight += cur_model_est
            continue

        clips_to_run = custom_clips if (cached_row is not None and mode == "all" and custom_clips) else case_clips
        run_audio_sec = sum(c["dur"] for c in clips_to_run) or 0.1
        run_total_cases = len(clips_to_run)

        elapsed = time.perf_counter() - t_bench0
        _emit_detail({
            "phase": "load", "model_idx": m_idx, "model_total": total_models,
            "model_name": name, "model_type": mtype,
            "case_idx": 0, "case_total": run_total_cases, "case_label": "",
            "fraction": min(0.98, completed_weight / est_total),
            "elapsed_s": elapsed,
            "eta_s": max(1.0, cur_model_est + future_est),
        })
        progress("load", name)

        # 内置标准实战集强制禁热词（hotwords=[]）考模型纯裸识别能力，杜绝原生热词引擎的榜单偏置；
        # 仅对未命中缓存的个人真声样本按用户真实 hotwords.txt 还原日常听写配置。
        # 利用 case_clips = builtin_clips + custom_clips 的天然顺序串行切换引擎，绝不双驻留翻倍内存，
        # 且切到 custom_eng 时独立预热，避免冷启动 JIT 算进首条真声耗时。
        user_hotwords = load_hotwords()
        need_builtin_eng = any(not c.get("is_custom") for c in clips_to_run)
        need_custom_decode = any(c.get("is_custom") and c["id"] not in cached_vclips for c in clips_to_run)
        need_separate_custom_eng = (
            need_builtin_eng
            and need_custom_decode
            and bool(user_hotwords)
            and model_supports_native_hotwords(mtype)
        )

        eng = None
        custom_eng = None
        t0 = time.perf_counter()
        try:
            if need_builtin_eng:
                eng = AsrEngine(model_dir=d, hotwords=[])
                load_s = time.perf_counter() - t0
                if not need_separate_custom_eng:
                    custom_eng = eng
            else:
                custom_eng = AsrEngine(model_dir=d, hotwords=user_hotwords)
                eng = custom_eng
                load_s = time.perf_counter() - t0
            if _cancelled():
                return {"cancelled": True, "results": results}

            progress("decode", name)
            # 用最短片段预热当前首个 ONNX 会话（截取 ≤2s 避免 60s 长真声预热过慢）
            warm_arr = clips_to_run[0]["samples"]
            (eng if need_builtin_eng else custom_eng).recognize(
                warm_arr[: min(len(warm_arr), SAMPLE_RATE * 2)]
            )
            if _cancelled():
                return {"cancelled": True, "results": results}

            short_decode = 0.0
            long_decode = 0.0
            total_chars = 0
            total_hyp_tokens = 0
            total_tok_denom = 0
            total_edit_dist = 0
            builtin_hyp_tokens = 0
            builtin_tok_denom = 0
            builtin_edit_dist = 0
            builtin_punct_scores = []
            field_tok_denom = 0
            field_edit_dist = 0
            custom_tok_denom = 0
            custom_edit_dist = 0
            punct_scores = []
            case_details = []
            fresh_voice_clips = {}
            done_audio_in_model = 0.0
            done_decode_in_model = 0.0

            for c_idx, clip in enumerate(clips_to_run, 1):
                if _cancelled():
                    return {"cancelled": True, "results": results}

                is_cached_custom = bool(clip.get("is_custom") and clip["id"] in cached_vclips)
                # 滚动 ETA：首条用例用粗估，之后按实测 RTF 动态更新本模型剩余耗时
                rem_audio = max(0.0, run_audio_sec - done_audio_in_model)
                if done_audio_in_model > 0:
                    obs_rtf = done_decode_in_model / done_audio_in_model
                    rem_this = rem_audio * obs_rtf
                else:
                    rem_this = max(0.5, cur_model_est - load_s)
                elapsed = time.perf_counter() - t_bench0
                cur_frac = (completed_weight + cur_model_est * ((c_idx - 0.5) / max(run_total_cases, 1))) / est_total
                lbl_zh_step = ("复用真声解码 · " + clip["label_zh"]) if is_cached_custom else clip["label_zh"]
                lbl_en_step = ("Cached ASR · " + clip["label_en"]) if is_cached_custom else clip["label_en"]
                _emit_detail({
                    "phase": "case", "model_idx": m_idx, "model_total": total_models,
                    "model_name": name, "model_type": mtype,
                    "case_idx": c_idx, "case_total": run_total_cases,
                    "case_label": lbl_zh_step,
                    "case_label_zh": lbl_zh_step,
                    "case_label_en": lbl_en_step,
                    "fraction": min(0.98, cur_frac),
                    "elapsed_s": elapsed,
                    "eta_s": max(0.5, rem_this + future_est),
                })

                if is_cached_custom:
                    vrec = cached_vclips[clip["id"]]
                    hyp = vrec.get("raw_asr", "")
                    dt = float(vrec.get("asr_s") or 0.0)
                else:
                    if clip.get("is_custom") and custom_eng is None:
                        # 串行释放内置无热词引擎后再加载并预热用户热词引擎，避免双驻留内存翻倍与冷启动失真
                        eng = None
                        gc.collect()
                        if _cancelled():
                            return {"cancelled": True, "results": results}
                        custom_eng = AsrEngine(model_dir=d, hotwords=user_hotwords)
                        if _cancelled():
                            return {"cancelled": True, "results": results}
                        w_custom = clip["samples"]
                        custom_eng.recognize(w_custom[: min(len(w_custom), SAMPLE_RATE * 2)])
                        if _cancelled():
                            return {"cancelled": True, "results": results}
                    tc0 = time.perf_counter()
                    if clip.get("is_custom"):
                        hyp = transcribe_clip_realistic(
                            custom_eng, clip["samples"], use_vad=True, cancel_event=cancel_event
                        )
                    else:
                        hyp = eng.recognize(clip["samples"])
                    dt = time.perf_counter() - tc0
                    if _cancelled():
                        return {"cancelled": True, "results": results}
                    if clip.get("is_custom") and use_voice_cache:
                        import bench_cache as _bc
                        wfp = _bc.file_fingerprint(clip.get("wav_path", ""))
                        if wfp:
                            fresh_voice_clips[clip["id"]] = {
                                "wav_fp": wfp,
                                "dur": round(clip["dur"], 2),
                                "raw_asr": hyp,
                                "asr_s": round(dt, 3),
                                "rtf": round(dt / clip["dur"], 3) if clip["dur"] else 0.0,
                            }

                done_audio_in_model += clip["dur"]
                done_decode_in_model += dt
                total_chars += len(hyp)
                if clip["is_long"]:
                    long_decode += dt
                else:
                    short_decode += dt

                item_detail = {
                    "id": clip["id"],
                    "category": clip.get("category", ""),
                    "is_field": bool(clip.get("is_field", False) and not clip.get("is_custom", False)),
                    "is_custom": bool(clip.get("is_custom", False)),
                    "label_zh": clip["label_zh"],
                    "label_en": clip["label_en"],
                    "wav_path": clip.get("wav_path", ""),
                    "dur": round(clip["dur"], 2),
                    "rtf": round(dt / clip["dur"], 3) if clip["dur"] else 0.0,
                    "ref": clip["ref_text"],
                    "hyp": hyp,
                }
                if has_accuracy and clip["ref_text"]:
                    sc = bench_mod.score_transcript(clip["ref_text"], hyp)
                    denom = max(sc["ref_tokens"], sc["hyp_tokens"], 1)
                    total_hyp_tokens += sc["hyp_tokens"]
                    total_tok_denom += denom
                    total_edit_dist += sc["edit_distance"]
                    if not clip.get("is_custom"):
                        builtin_hyp_tokens += sc["hyp_tokens"]
                        builtin_tok_denom += denom
                        builtin_edit_dist += sc["edit_distance"]
                        builtin_punct_scores.append(sc["punct_pct"])
                    if clip.get("is_field") and not clip.get("is_custom"):
                        field_tok_denom += denom
                        field_edit_dist += sc["edit_distance"]
                    if clip.get("is_custom"):
                        custom_tok_denom += denom
                        custom_edit_dist += sc["edit_distance"]
                    punct_scores.append(sc["punct_pct"])
                    item_detail["accuracy_pct"] = sc["accuracy_pct"]
                    item_detail["punct_pct"] = sc["punct_pct"]
                case_details.append(item_detail)

            if cached_row is not None and mode == "all" and custom_clips:
                # 合并：保留缓存的内置集统计与明细，仅刷新真声列与真声明细
                merged = dict(cached_row)
                merged["path"] = d
                merged["from_cache"] = True
                custom_acc_pct = (
                    round(max(0.0, (1.0 - custom_edit_dist / max(custom_tok_denom, 1)) * 100.0), 1)
                    if custom_tok_denom > 0
                    else None
                )
                merged["custom_accuracy_pct"] = custom_acc_pct
                merged["custom_count"] = custom_count
                builtin_only_cases = [c for c in (cached_row.get("cases") or []) if not c.get("is_custom")]
                merged["cases"] = case_details + builtin_only_cases
                results.append(merged)
            else:
                rtf_s = round(short_decode / short_sec_total, 3) if short_sec_total else 0.0
                if has_long_clips:
                    rtf_l = round(long_decode / long_sec_total, 3) if long_sec_total else 0.0
                else:
                    rtf_l = rtf_s
                # 严守内置/真声正交：含内置集时 accuracy_pct/punct_pct 严格只算内置集，绝不被个人真声污染
                if has_accuracy:
                    if builtin_tok_denom > 0:
                        acc_pct = round(max(0.0, (1.0 - builtin_edit_dist / max(builtin_tok_denom, 1)) * 100.0), 1)
                        punct_pct = round(sum(builtin_punct_scores) / max(len(builtin_punct_scores), 1), 1) if builtin_punct_scores else None
                        eff_hyp_tokens = builtin_hyp_tokens
                    else:
                        acc_pct = round(max(0.0, (1.0 - total_edit_dist / max(total_tok_denom, 1)) * 100.0), 1)
                        punct_pct = round(sum(punct_scores) / max(len(punct_scores), 1), 1) if punct_scores else None
                        eff_hyp_tokens = total_hyp_tokens
                else:
                    acc_pct = None
                    punct_pct = None
                    eff_hyp_tokens = total_hyp_tokens
                field_acc_pct = (
                    round(max(0.0, (1.0 - field_edit_dist / max(field_tok_denom, 1)) * 100.0), 1)
                    if has_accuracy and field_tok_denom > 0
                    else None
                )
                custom_acc_pct = (
                    round(max(0.0, (1.0 - custom_edit_dist / max(custom_tok_denom, 1)) * 100.0), 1)
                    if has_accuracy and custom_tok_denom > 0
                    else None
                )
                # 防止仅吐孤立标点（如 "。"）、匹配度 0% 的失效模型被误判可用并标成「极快」
                ok = (total_chars > 0) and (
                    not has_accuracy
                    or (eff_hyp_tokens > 0 and acc_pct is not None and acc_pct >= 20.0)
                )
                results.append({
                    "name": name,
                    "path": d,
                    "type": mtype,
                    "load_s": round(load_s, 1),
                    "rtf_short": rtf_s,
                    "rtf_long": rtf_l,
                    "est_wait_10s": round(10.0 * rtf_l, 1),
                    "speed_tier": bench_mod.speed_tier_key(rtf_l, ok),
                    "accuracy_pct": acc_pct,
                    "field_accuracy_pct": field_acc_pct,
                    "custom_accuracy_pct": custom_acc_pct,
                    "custom_count": custom_count,
                    "punct_pct": punct_pct,
                    "chars": len(case_details[0]["hyp"]) if case_details else 0,
                    "ok": ok,
                    "from_cache": False,
                    "cases": case_details,
                })
            if use_voice_cache and fresh_voice_clips and not _cancelled():
                try:
                    import bench_cache as _bc
                    _bc.update_asr_voice_decodes(
                        {name: {"path": d, "type": mtype, "load_s": round(load_s, 1), "clips": fresh_voice_clips}},
                        asr_language=str(ASR_LANGUAGE or "zh"),
                        num_threads=int(NUM_THREADS_CFG or NUM_THREADS),
                        vad_sig=_bc.vad_settings_fingerprint(current_vad_settings()),
                        hotwords_sig=_bc.hotwords_fingerprint(user_hotwords),
                        cache_path=cache_path,
                        extra_fp_fn=_punct_extra_fp,
                    )
                except Exception as exc:
                    perf_log("persist voice decodes from run_benchmark failed: %s" % exc)
        except Exception as exc:
            perf_log("benchmark model %s failed: %s" % (name, exc))
            results.append({
                "name": name,
                "path": d,
                "type": mtype,
                "load_s": round(time.perf_counter() - t0, 1),
                "rtf_short": 0.0,
                "rtf_long": 0.0,
                "est_wait_10s": 0.0,
                "speed_tier": "bench_speed_fail",
                "accuracy_pct": 0.0 if has_accuracy else None,
                "field_accuracy_pct": 0.0 if (has_accuracy and field_case_count > 0) else None,
                "custom_accuracy_pct": 0.0 if (has_accuracy and custom_count > 0) else None,
                "custom_count": custom_count,
                "punct_pct": 0.0 if has_accuracy else None,
                "chars": 0,
                "ok": False,
                "from_cache": False,
                "error": str(exc),
                "cases": [],
            })
        finally:
            custom_eng = None
            eng = None
            gc.collect()
        completed_weight += cur_model_est

    if _cancelled():
        return {"cancelled": True, "results": results}

    if has_accuracy:
        if mode == "custom_only":
            results.sort(
                key=lambda r: (
                    0 if r.get("ok") else 1,
                    -(float(r["custom_accuracy_pct"]) if r.get("custom_accuracy_pct") is not None else -1.0),
                    float(r.get("rtf_long", 99.0)),
                )
            )
        else:
            # 严格按「实战识别准确度第一」降序排列（内置实战工况 -> 综合字准 -> 速度更优；失败模型沉底）
            results.sort(
                key=lambda r: (
                    0 if r.get("ok") else 1,
                    -(float(r["field_accuracy_pct"]) if r.get("field_accuracy_pct") is not None else (float(r["custom_accuracy_pct"]) if r.get("custom_accuracy_pct") is not None else (float(r["accuracy_pct"]) if r.get("accuracy_pct") is not None else -1.0))),
                    -(float(r["accuracy_pct"]) if r.get("accuracy_pct") is not None else -1.0),
                    float(r.get("rtf_long", 99.0)),
                )
            )
        recos = bench_mod.pick_recommendations(results)
    else:
        usable = [r for r in results if r["ok"] and r["rtf_long"] < 1.0]
        fastest = min(usable, key=lambda r: r["rtf_long"])["name"] if usable else ""
        recos = {"reco": fastest, "reco_fast": fastest, "reco_accurate": fastest}

    _emit_detail({
        "phase": "done", "model_idx": total_models, "model_total": total_models,
        "model_name": "", "model_type": "", "case_idx": total_cases, "case_total": total_cases,
        "case_label": "", "fraction": 1.0,
        "elapsed_s": time.perf_counter() - t_bench0, "eta_s": 0.0,
    })
    return {
        "audio_sec": round(short_sec_total if not has_accuracy else all_audio_sec, 1),
        "long_sec": round(long_sec_total, 1),
        "suite_version": suite_version,
        "has_accuracy": has_accuracy,
        "mode": mode,
        "case_count": total_cases,
        "field_case_count": field_case_count,
        "custom_count": custom_count,
        "results": results,
        "reco": recos["reco"],
        "reco_fast": recos["reco_fast"],
        "reco_accurate": recos["reco_accurate"],
    }


def run_asr_hotword_benchmark(
    models_dir,
    cancel_event=None,
    on_detail_progress=None,
    cached_map=None,
    suite_dir=None,
    manifest_path=None,
):
    """专项模拟热词识别匹配度评测（完全独立于常规实战准确度，防作弊且严格区分「不支持」与「0%」）。

    - 无原生热词能力的模型（SenseVoice / FireRedASR2-AED/CTC / Paraformer / Whisper）：
      零加载秒标 `hotword_supported=False, hotword_recall_pct=None`（绝不记为 0%）；
    - 支持原生热词能力的模型（Qwen3-ASR / Fun-ASR-Nano / Zipformer）：
      使用固定跨行业 4 场景 16 词模拟热词集（与用户个人 hotwords.txt 隔离），串行对比
      「无热词基线 vs 启用模拟热词」命中率与增益，双引擎绝不双驻留。
    """
    def _cancelled():
        return cancel_event is not None and cancel_event.is_set()

    def _emit_detail(payload):
        if on_detail_progress is not None:
            try:
                on_detail_progress(payload)
            except Exception:
                pass

    models = iter_model_dirs(models_dir)
    if not models:
        return {"error": "no_models", "results": []}
    if _cancelled():
        return {"cancelled": True, "results": []}

    t0_all = time.perf_counter()
    _emit_detail({
        "phase": "suite", "model_idx": 0, "model_total": len(models),
        "model_name": "", "model_type": "", "case_idx": 0, "case_total": 0,
        "case_label": "", "fraction": 0.02, "elapsed_s": 0.0, "eta_s": None,
    })
    try:
        suite = bench_mod.ensure_hotword_suite(
            suite_dir=suite_dir,
            manifest_path=manifest_path,
            cancel_event=cancel_event,
        )
    except Exception as exc:
        perf_log("ensure_hotword_suite failed: %s" % exc)
        return {"error": str(exc), "results": []}

    if suite.get("cancelled") or _cancelled():
        return {"cancelled": True, "results": []}

    suite_version = str(suite.get("suite_version") or "1.0.0")
    clips = []
    suite_hotwords = []
    seen_hw = set()
    total_targets = 0
    for c in suite.get("cases") or []:
        arr = _load_wav_mono16k(c["wav_path"])
        targets = [str(t).strip() for t in (c.get("targets") or c.get("hotwords") or []) if str(t).strip()]
        total_targets += len(targets)
        for hw in (c.get("hotwords") or targets):
            h = str(hw).strip()
            if h and h not in seen_hw:
                seen_hw.add(h)
                suite_hotwords.append(h)
        clips.append({
            "id": c["id"],
            "category": c.get("category", "hotword"),
            "label_zh": c.get("label_zh") or c["id"],
            "label_en": c.get("label_en") or c["id"],
            "ref_text": c.get("ref_text", ""),
            "wav_path": c["wav_path"],
            "targets": targets,
            "samples": arr,
            "dur": len(arr) / float(SAMPLE_RATE),
        })

    if not clips or total_targets <= 0:
        return {"error": "empty_hotword_suite", "results": []}

    cmap = cached_map if isinstance(cached_map, dict) else {}
    total_models = len(models)
    total_audio_sec = sum(c["dur"] for c in clips)
    est_per_model = []
    for name, _d, mtype in models:
        if not model_supports_native_hotwords(mtype):
            est_per_model.append(0.05)
        elif name in cmap and cmap[name].get("ok") and cmap[name].get("hotword_supported"):
            est_per_model.append(0.05)
        else:
            est_per_model.append(bench_mod.estimate_model_seconds(mtype, total_audio_sec * 2.0) * 1.4)
    est_total = max(1.0, sum(est_per_model))
    done_w = 0.0

    results = []
    n_clips = len(clips)
    for m_idx, (name, d, mtype) in enumerate(models, 1):
        if _cancelled():
            return {"cancelled": True, "results": results}
        cur_w = est_per_model[m_idx - 1]
        fut_w = sum(est_per_model[m_idx:])

        if not model_supports_native_hotwords(mtype):
            results.append({
                "name": name,
                "path": d,
                "type": mtype,
                "ok": True,
                "hotword_supported": False,
                "hotword_recall_pct": None,
                "hotword_base_recall_pct": None,
                "hotword_gain_pct": None,
                "hotword_hits": 0,
                "hotword_base_hits": 0,
                "hotword_total": total_targets,
                "from_cache": False,
                "cases": [],
            })
            done_w += cur_w
            continue

        if name in cmap and cmap[name].get("ok") and cmap[name].get("hotword_supported"):
            reused = dict(cmap[name])
            reused["path"] = d
            reused["type"] = mtype
            reused["from_cache"] = True
            results.append(reused)
            done_w += cur_w
            continue

        _emit_detail({
            "phase": "load", "model_idx": m_idx, "model_total": total_models,
            "model_name": name, "model_type": mtype,
            "case_idx": 0, "case_total": n_clips * 2, "case_label": "",
            "fraction": min(0.98, done_w / est_total),
            "elapsed_s": time.perf_counter() - t0_all,
            "eta_s": max(1.0, cur_w + fut_w),
        })

        base_eng = None
        hw_eng = None
        try:
            # 阶段 A：无热词基线（hotwords=[]）
            base_eng = AsrEngine(model_dir=d, hotwords=[])
            if _cancelled():
                return {"cancelled": True, "results": results}
            warm0 = clips[0]["samples"]
            base_eng.recognize(warm0[: min(len(warm0), SAMPLE_RATE * 2)])
            base_hyps = []
            for c_idx, clip in enumerate(clips, 1):
                if _cancelled():
                    return {"cancelled": True, "results": results}
                _emit_detail({
                    "phase": "case", "model_idx": m_idx, "model_total": total_models,
                    "model_name": name, "model_type": mtype,
                    "case_idx": c_idx, "case_total": n_clips * 2,
                    "case_label": "基线 · " + clip["label_zh"],
                    "case_label_zh": "基线 · " + clip["label_zh"],
                    "case_label_en": "Baseline · " + clip["label_en"],
                    "fraction": min(0.98, (done_w + cur_w * ((c_idx - 0.5) / (n_clips * 2.0))) / est_total),
                    "elapsed_s": time.perf_counter() - t0_all,
                    "eta_s": max(0.5, cur_w * (1.0 - c_idx / (n_clips * 2.0)) + fut_w),
                })
                base_hyps.append(base_eng.recognize(clip["samples"]))
            # 立即释放基线引擎再加载热词引擎，绝不双驻留内存
            base_eng = None
            gc.collect()
            if _cancelled():
                return {"cancelled": True, "results": results}

            # 阶段 B：注入标准化模拟热词集
            hw_eng = AsrEngine(model_dir=d, hotwords=suite_hotwords)
            if _cancelled():
                return {"cancelled": True, "results": results}
            hw_eng.recognize(warm0[: min(len(warm0), SAMPLE_RATE * 2)])
            hw_hyps = []
            for c_idx, clip in enumerate(clips, 1):
                if _cancelled():
                    return {"cancelled": True, "results": results}
                step_i = n_clips + c_idx
                _emit_detail({
                    "phase": "case", "model_idx": m_idx, "model_total": total_models,
                    "model_name": name, "model_type": mtype,
                    "case_idx": step_i, "case_total": n_clips * 2,
                    "case_label": "热词 · " + clip["label_zh"],
                    "case_label_zh": "热词 · " + clip["label_zh"],
                    "case_label_en": "Hotwords · " + clip["label_en"],
                    "fraction": min(0.98, (done_w + cur_w * ((step_i - 0.5) / (n_clips * 2.0))) / est_total),
                    "elapsed_s": time.perf_counter() - t0_all,
                    "eta_s": max(0.2, cur_w * (1.0 - step_i / (n_clips * 2.0)) + fut_w),
                })
                hw_hyps.append(hw_eng.recognize(clip["samples"]))

            base_hits = 0
            hw_hits = 0
            case_rows = []
            for clip, b_hyp, h_hyp in zip(clips, base_hyps, hw_hyps):
                sc_b = bench_mod.score_hotword_hits(clip["targets"], b_hyp)
                sc_h = bench_mod.score_hotword_hits(clip["targets"], h_hyp)
                base_hits += sc_b["hits"]
                hw_hits += sc_h["hits"]
                case_rows.append({
                    "id": clip["id"],
                    "category": clip["category"],
                    "is_hotword": True,
                    "label_zh": clip["label_zh"],
                    "label_en": clip["label_en"],
                    "wav_path": clip["wav_path"],
                    "ref": clip["ref_text"],
                    "targets": clip["targets"],
                    "base_hyp": b_hyp,
                    "hw_hyp": h_hyp,
                    "base_hits": sc_b["hits"],
                    "hw_hits": sc_h["hits"],
                    "target_count": sc_h["total"],
                    "matched": sc_h["matched"],
                    "missed": sc_h["missed"],
                    "base_recall_pct": sc_b["recall_pct"],
                    "hw_recall_pct": sc_h["recall_pct"],
                })

            base_pct = round(base_hits * 100.0 / total_targets, 1)
            hw_pct = round(hw_hits * 100.0 / total_targets, 1)
            results.append({
                "name": name,
                "path": d,
                "type": mtype,
                "ok": True,
                "hotword_supported": True,
                "hotword_recall_pct": hw_pct,
                "hotword_base_recall_pct": base_pct,
                "hotword_gain_pct": round(hw_pct - base_pct, 1),
                "hotword_hits": hw_hits,
                "hotword_base_hits": base_hits,
                "hotword_total": total_targets,
                "from_cache": False,
                "cases": case_rows,
            })
        except Exception as exc:
            perf_log("hotword benchmark model %s failed: %s" % (name, exc))
            results.append({
                "name": name,
                "path": d,
                "type": mtype,
                "ok": False,
                "error": str(exc),
                "hotword_supported": True,
                "hotword_recall_pct": None,
                "hotword_base_recall_pct": None,
                "hotword_gain_pct": None,
                "hotword_hits": 0,
                "hotword_base_hits": 0,
                "hotword_total": total_targets,
                "from_cache": False,
                "cases": [],
            })
        finally:
            base_eng = None
            hw_eng = None
            gc.collect()
        done_w += cur_w

    if _cancelled():
        return {"cancelled": True, "results": results}

    _emit_detail({
        "phase": "done", "model_idx": total_models, "model_total": total_models,
        "model_name": "", "model_type": "", "case_idx": n_clips * 2, "case_total": n_clips * 2,
        "case_label": "", "fraction": 1.0,
        "elapsed_s": time.perf_counter() - t0_all, "eta_s": 0.0,
    })
    return {
        "suite_version": suite_version,
        "case_count": n_clips,
        "total_targets": total_targets,
        "results": results,
    }


def _encode_piece_greedy(text, tok_set):
    res = []
    i = 0
    n = len(text)
    while i < n:
        matched = None
        for j in range(min(n, i + 16), i, -1):
            cand = text[i:j]
            if cand in tok_set:
                matched = cand
                i = j
                break
        if matched is None:
            return None
        res.append(matched)
    return res


def _prepare_zipformer_hotwords_file(model_dir, hotwords):
    """按目标模型 tokens.txt 真实词表（含 ▁/BPE 子词）将通用热词编码为合法 token 序列。"""
    if not hotwords:
        return "", ""
    tokens_path = os.path.join(model_dir, "tokens.txt")
    bpe_vocab = os.path.join(model_dir, "bpe.vocab")
    tok_set = set()
    try:
        with open(tokens_path, "r", encoding="utf-8", errors="ignore") as f:
            for raw in f:
                parts = raw.strip().rsplit(" ", 1)
                if len(parts) == 2 and parts[0]:
                    tok_set.add(parts[0])
    except OSError:
        return "", ""

    if not tok_set:
        return "", ""

    lines = []
    for hw in hotwords:
        s = hw.strip()
        if not s:
            continue
        encoded = []
        ok = True
        for seg in re.findall(r"[A-Za-z0-9]+|[^\sA-Za-z0-9]", s):
            if seg.isascii():
                pieces = (
                    _encode_piece_greedy("\u2581" + seg, tok_set)
                    or _encode_piece_greedy("\u2581" + seg.upper(), tok_set)
                    or _encode_piece_greedy("\u2581" + seg.lower(), tok_set)
                    or _encode_piece_greedy(seg, tok_set)
                    or _encode_piece_greedy(seg.upper(), tok_set)
                )
            else:
                pieces = (
                    _encode_piece_greedy("\u2581" + seg, tok_set)
                    or _encode_piece_greedy(seg, tok_set)
                )
            if not pieces:
                ok = False
                break
            encoded.extend(pieces)
        if ok and encoded:
            lines.append(" ".join(encoded))
    if not lines:
        return "", ""

    cache_dir = Path(CONFIG_PATH).parent / "cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    hw_file = cache_dir / "zipformer_hotwords.txt"
    tmp = cache_dir / "zipformer_hotwords.txt.tmp"
    try:
        tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
        os.replace(tmp, hw_file)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
    return str(hw_file), (bpe_vocab if os.path.isfile(bpe_vocab) else "")


class AsrEngine:
    """多引擎离线 ASR（自动探测 SenseVoice / Qwen3 / FireRedASR2-AED / FireRedASR2-CTC / Zipformer / FunASR-Nano / Paraformer）。"""

    def __init__(self, model_dir=None, num_threads=None, model_type=None, asr_language=None, hotwords=None):
        if model_dir is None:
            model_dir = _engine_default_model_dir()
        if num_threads is None:
            num_threads = NUM_THREADS_CFG
        if asr_language is None:
            asr_language = ASR_LANGUAGE
        self.model_dir = model_dir
        self.model_type = model_type or _detect_model_type(model_dir)
        self.asr_language = asr_language
        self.hotwords = (
            hw_mod.extract_hotword_terms(hotwords) if hotwords is not None else load_hotwords()
        )
        self.hotwords_active = bool(self.hotwords) and model_supports_native_hotwords(self.model_type)
        self.punct = None
        self.last_decode_seconds = 0.0
        self.recognizer = self._build(model_dir, num_threads)

    def _build(self, model_dir, num_threads):
        t = self.model_type
        files = _resolve_model_files(model_dir, t)
        if files is None:
            raise FileNotFoundError(
                f"incomplete or unrecognized ASR model directory ({t}): {model_dir}"
            )
        _verify_model_onnx_compatible(model_dir, t, files)

        if t == "sense_voice":
            return sherpa_onnx.OfflineRecognizer.from_sense_voice(
                model=files["model"],
                tokens=files["tokens"],
                num_threads=num_threads,
                sample_rate=SAMPLE_RATE,
                decoding_method="greedy_search",
                language=self.asr_language,
                use_itn=True,
            )
        if t == "fire_red_asr_ctc":
            rec = sherpa_onnx.OfflineRecognizer.from_fire_red_asr_ctc(
                model=files["model"],
                tokens=files["tokens"],
                num_threads=num_threads,
                decoding_method="greedy_search",
            )
            p_mdl = _find_punctuation_model(model_dir)
            if p_mdl and hasattr(sherpa_onnx, "OfflinePunctuation"):
                try:
                    _verify_punctuation_onnx(p_mdl)
                    pcfg = sherpa_onnx.OfflinePunctuationConfig(
                        model=sherpa_onnx.OfflinePunctuationModelConfig(
                            ct_transformer=p_mdl,
                            num_threads=max(1, min(4, num_threads)),
                        )
                    )
                    self.punct = sherpa_onnx.OfflinePunctuation(pcfg)
                    perf_log("punctuation model attached: %s" % os.path.basename(os.path.dirname(p_mdl)))
                except Exception as exc:
                    perf_log("punctuation model skipped (%s): %s" % (p_mdl, exc))
                    self.punct = None
            return rec
        if t == "whisper":
            enc_meta = read_onnx_metadata(files["encoder"])
            is_multi = str(enc_meta.get("is_multilingual", "1")).strip().lower()
            if is_multi in ("0", "false"):
                w_lang = "en"
            elif self.asr_language == "auto":
                w_lang = ""
            else:
                w_lang = self.asr_language
            return sherpa_onnx.OfflineRecognizer.from_whisper(
                encoder=files["encoder"],
                decoder=files["decoder"],
                tokens=files["tokens"],
                language=w_lang,
                task="transcribe",
                num_threads=num_threads,
                decoding_method="greedy_search",
            )
        if t == "fire_red_asr":
            return sherpa_onnx.OfflineRecognizer.from_fire_red_asr(
                encoder=files["encoder"],
                decoder=files["decoder"],
                tokens=files["tokens"],
                num_threads=num_threads,
                decoding_method="greedy_search",
            )
        if t == "paraformer":
            rec = sherpa_onnx.OfflineRecognizer.from_paraformer(
                paraformer=files["model"],
                tokens=files["tokens"],
                num_threads=num_threads,
                sample_rate=SAMPLE_RATE,
                decoding_method="greedy_search",
            )
            p_mdl = _find_punctuation_model(model_dir)
            if p_mdl and hasattr(sherpa_onnx, "OfflinePunctuation"):
                try:
                    _verify_punctuation_onnx(p_mdl)
                    pcfg = sherpa_onnx.OfflinePunctuationConfig(
                        model=sherpa_onnx.OfflinePunctuationModelConfig(
                            ct_transformer=p_mdl,
                            num_threads=max(1, min(4, num_threads)),
                        )
                    )
                    self.punct = sherpa_onnx.OfflinePunctuation(pcfg)
                except Exception:
                    self.punct = None
            return rec
        if t == "zipformer":
            kw = dict(
                encoder=files["encoder"],
                decoder=files["decoder"],
                joiner=files["joiner"],
                tokens=files["tokens"],
                num_threads=num_threads,
                sample_rate=SAMPLE_RATE,
                decoding_method="greedy_search",
            )
            if self.hotwords:
                hw_file, _bpe_v = _prepare_zipformer_hotwords_file(model_dir, self.hotwords)
                if hw_file:
                    kw["decoding_method"] = "modified_beam_search"
                    kw["hotwords_file"] = hw_file
                    kw["hotwords_score"] = 1.5
                    kw["modeling_unit"] = ""
                else:
                    self.hotwords_active = False
            return sherpa_onnx.OfflineRecognizer.from_transducer(**kw)
        if t == "funasr_nano":
            return sherpa_onnx.OfflineRecognizer.from_funasr_nano(
                encoder_adaptor=files["encoder_adaptor"],
                llm=files["llm"],
                embedding=files["embedding"],
                tokenizer=files["tokenizer"],
                num_threads=num_threads,
                sample_rate=SAMPLE_RATE,
                decoding_method="greedy_search",
                itn=True,
                hotwords=",".join(self.hotwords),
            )
        # qwen3_asr
        return sherpa_onnx.OfflineRecognizer.from_qwen3_asr(
            conv_frontend=files["conv_frontend"],
            encoder=files["encoder"],
            decoder=files["decoder"],
            tokenizer=files["tokenizer"],
            num_threads=num_threads,
            sample_rate=SAMPLE_RATE,
            feature_dim=128,
            decoding_method="greedy_search",
            max_new_tokens=MAX_NEW_TOKENS,
            hotwords=",".join(self.hotwords),
        )

    def _decode_one_chunk(self, arr):
        stream = self.recognizer.create_stream()
        stream.accept_waveform(SAMPLE_RATE, arr)
        self.recognizer.decode_stream(stream)
        return stream.result.text.strip()

    @staticmethod
    def _split_whisper_chunks(arr, max_sec=WHISPER_CHUNK_SECONDS):
        """将超过 Whisper 28s 安全窗的音频按低能量静音点切分，杜绝 30s C++ 硬截断。"""
        max_len = int(SAMPLE_RATE * max_sec)
        n = len(arr)
        if n <= max_len:
            return [arr]
        chunks = []
        pos = 0
        min_step = min(max_len, int(SAMPLE_RATE * max(1.0, float(max_sec) - 4.0)))
        win = int(SAMPLE_RATE * 0.1)
        while pos < n:
            if n - pos <= max_len:
                chunks.append(arr[pos:])
                break
            lo = pos + min_step
            hi = pos + max_len
            best_cut = hi
            best_e = float("inf")
            for c in range(lo, hi - win + 1, win):
                seg = arr[c : c + win]
                e = float(np.mean(seg * seg))
                if e < best_e:
                    best_e = e
                    best_cut = c + win // 2
            chunks.append(arr[pos:best_cut])
            pos = best_cut
        return chunks

    def recognize(self, samples):
        """识别一段 16kHz 单声道 float32 音频，返回文本。"""
        if samples is None or len(samples) == 0:
            return ""
        t0 = time.perf_counter()
        arr = np.asarray(samples, dtype=np.float32)
        mtype = getattr(self, "model_type", "")
        if mtype == "whisper" and len(arr) > int(SAMPLE_RATE * WHISPER_CHUNK_SECONDS):
            parts = [self._decode_one_chunk(c) for c in self._split_whisper_chunks(arr)]
            text = join_segments(parts)
        else:
            text = self._decode_one_chunk(arr)
        if mtype == "zipformer" and text:
            # 清理 SentencePiece ▁ 词表在中文全角标点后引入的多余空格
            text = re.sub(r"([，。？！：；、])\s+", r"\1", text)
        punct = getattr(self, "punct", None)
        if punct is not None and text:
            try:
                text = punct.add_punctuation(text).strip()
            except Exception as exc:
                perf_log("punctuation failed: %s" % exc)
        dt = time.perf_counter() - t0
        self.last_decode_seconds = dt
        audio_sec = len(arr) / SAMPLE_RATE
        rtf = dt / audio_sec if audio_sec else 0.0
        if os.environ.get("LST_DEBUG", "") == "1":
            perf_log(
                "%s audio=%.2fs decode=%.3fs rtf=%.3f chars=%d text=%s"
                % (self.model_type, audio_sec, dt, rtf, len(text), text)
            )
        else:
            perf_log(
                "%s audio=%.2fs decode=%.3fs rtf=%.3f chars=%d"
                % (self.model_type, audio_sec, dt, rtf, len(text))
            )
        return text


class DictationSession:
    """一次录音会话：分块 ndarray 缓冲、单调段号与预览节流状态。"""

    def __init__(self, mode):
        self.mode = mode              # "hold" 或 "cont"
        self.buf = deque()            # 待 VAD 消费的 float32 ndarray 分块队列
        self.total = 0                # 累计收到采样数
        self.vad_pos = 0              # 已被 VAD 消费的采样数
        self.lock = threading.Lock()

        # 单调片段号与实时预览节流状态（全部使用 time.monotonic）
        self.seg_id = 0
        self.active_seg_id = 0
        self.speech_started_at = 0.0
        self.last_partial = 0.0
        self.last_partial_samples = 0
        self.partial_count_in_seg = 0
        self.partial_pending = False
        self.last_decode_s = 0.0

        # 收尾与定稿计数（用于 Pipeline 主导纯静音静默收窗）
        self.final_submitted = 0
        self.final_completed = 0
        self.last_final_seg = 0       # 最近已定稿的片段号（丢弃过期预览）

        self.finishing = False
        self.finish_drain_until = 0.0
        self.finish_posted = False
        self.finish_sent = False
        self.cancel = False
        self.done = False

    def add(self, samples):
        if samples is None or len(samples) == 0:
            return
        arr = np.asarray(samples, dtype=np.float32).reshape(-1).copy()
        if arr.size == 0:
            return
        with self.lock:
            if self.cancel or self.done:
                return
            self.buf.append(arr)
            self.total += arr.size

    def pop_pending(self):
        """原子取出全部待处理音频块，供 _vad_loop 顺序喂给 VAD。"""
        with self.lock:
            if not self.buf:
                return None
            if len(self.buf) == 1:
                chunk = self.buf.popleft()
            else:
                chunk = np.concatenate(list(self.buf))
                self.buf.clear()
            self.vad_pos += chunk.size
            return chunk

    def has_pending(self):
        with self.lock:
            return bool(self.buf)

    def clear_buf(self):
        with self.lock:
            self.buf.clear()
            self.total = 0
            self.vad_pos = 0


class Pipeline:
    """VAD 线程 + 识别线程。识别调用全部串行，保证同一片段内顺序。"""

    def __init__(self, engine, sink, session_id=None, vad_session=None):
        self.engine = engine
        self.sink = sink
        self.session_id = session_id
        self._injected_vad = vad_session
        self.vad_session = None
        self.vad_backend = None
        self.session = None
        self.audio = None
        self._audio_lock = threading.Lock()
        self.vad_thread = None
        self.recog_thread = None
        self.recog_q = queue.PriorityQueue()
        self._seq = itertools.count(1)
        self._seq_lock = threading.Lock()

    def _put_recog(self, priority, seg_id, payload):
        """三元组键入队，杜绝 PriorityQueue 在同优先级平局时比较 numpy.ndarray 崩溃。"""
        with self._seq_lock:
            seq = next(self._seq)
        self.recog_q.put(((priority, seg_id, seq), payload))

    def _emit(self, *event):
        """发送流水线事件；附带 session_id 时外包会话标识，便于接收侧丢弃旧会话迟到事件。"""
        if self.session_id is not None:
            self.sink.put(("session", self.session_id, event))
        else:
            self.sink.put(event)

    def _close_audio(self):
        """安全停止并关闭音频流，避免重复调用或释放句柄泄漏。"""
        with self._audio_lock:
            audio = self.audio
            self.audio = None
        if audio is None:
            return
        _ensure_thread_com()
        try:
            audio.stop()
        except Exception:
            pass
        try:
            audio.close()
        except Exception:
            pass

    def _emit_finish_once(self, s, cancel_flag):
        with s.lock:
            if s.finish_sent:
                return False
            s.finish_sent = True
        self._emit("finish", bool(cancel_flag))
        return True

    def _drain_recog_queue(self):
        try:
            while True:
                self.recog_q.get_nowait()
        except queue.Empty:
            pass

    # ---------- 对外接口 ----------

    def start(self, mode, use_audio=True):
        self.session = DictationSession(mode)
        self.recog_q = queue.PriorityQueue()
        self._seq = itertools.count(1)
        if use_audio:
            started_inside = True
            try:
                audio = open_mic_stream(self._on_audio, start_stream=True)
            except TypeError:
                started_inside = False
                audio = open_mic_stream(self._on_audio)
            if audio is None:
                from template.i18n import t
                self._emit("error", t("err_mic_open"))
                self.session = None
                return False
            with self._audio_lock:
                self.audio = audio
            if not started_inside:
                try:
                    audio.start()
                except Exception as e:
                    from template.i18n import t
                    perf_log("mic start failed: %s" % e)
                    self._close_audio()
                    self._emit("error", t("err_mic_start", e=e))
                    self.session = None
                    return False
        try:
            vad_sess = self._injected_vad if self._injected_vad is not None else create_vad_session()
        except Exception as exc:
            self._close_audio()
            self._emit("error", str(exc))
            self.session = None
            return False
        self.vad_session = vad_sess
        self.vad_backend = getattr(vad_sess, "backend_name", "unknown")
        self.vad_thread = threading.Thread(target=self._vad_loop, daemon=True)
        self.recog_thread = threading.Thread(target=self._recog_loop, daemon=True)
        self.vad_thread.start()
        self.recog_thread.start()
        return True

    def add_samples(self, samples):
        """外部喂入采样（自测与单测用）。"""
        if self.session is not None:
            self.session.add(samples)

    def finish(self, cancel=False, tail_drain_s=None):
        """结束会话并关闭音频流。

        cancel=True 表示丢弃结果（Esc），0ms 立即停麦并唤醒退出；
        cancel=False 时若存在活跃麦克风流且 `tail_drain_s > 0`，由 `_vad_loop` 做非阻塞尾音排空
        （保护 WASAPI 硬件缓冲最后 ~100ms 尾音且绝不阻塞动作线程导致 Esc 卡死）。
        """
        s = self.session
        if s is None:
            self._close_audio()
            return
        if tail_drain_s is None:
            tail_drain_s = DEFAULT_FINISH_TAIL_DRAIN_SECONDS
        with self._audio_lock:
            has_audio = self.audio is not None
        need_close_now = False
        need_close_only = False
        with s.lock:
            if cancel:
                s.cancel = True
                s.finishing = True
                s.finish_drain_until = 0.0
                s.done = True
                need_close_now = True
            else:
                if s.finishing:
                    need_close_only = True
                    need_close_now = (s.finish_drain_until <= 0.0)
                else:
                    s.finishing = True
                    if has_audio and float(tail_drain_s) > 0.0:
                        s.finish_drain_until = time.monotonic() + float(tail_drain_s)
                    else:
                        s.finish_drain_until = 0.0
                        need_close_now = True
        if need_close_now:
            self._close_audio()
        if need_close_only:
            return
        if cancel:
            self._drain_recog_queue()
            # 高优退出哨兵：立即唤醒识别线程退出并释放采样缓冲
            self._put_recog(-1, 0, ("cancel_exit",))
            s.clear_buf()
            self._emit_finish_once(s, True)

    # ---------- 内部 ----------

    def _on_audio(self, indata, frames, time_info, status):
        if self.session is not None:
            gained = apply_mic_gain(indata[:, 0])
            self.session.add(gained)

    def _submit_final_segment(self, s, seg_samples):
        if seg_samples is None or len(seg_samples) == 0:
            return
        if s.active_seg_id != 0:
            seg_id = s.active_seg_id
            s.active_seg_id = 0
        else:
            s.seg_id += 1
            seg_id = s.seg_id
        with s.lock:
            s.final_submitted += 1
            s.partial_pending = False
            s.partial_count_in_seg = 0
            s.last_partial_samples = 0
        self._put_recog(0, seg_id, ("final", seg_id, seg_samples))

    def _maybe_schedule_partial(self, s, vad_sess, now):
        if s.finishing or s.cancel or s.active_seg_id == 0 or not vad_sess.is_speech_active:
            return
        with s.lock:
            if s.partial_pending:
                return
            count = s.partial_count_in_seg
            last_dec = s.last_decode_s
            last_t = s.last_partial
            last_len = s.last_partial_samples

        if count == 0:
            interval = (
                max(FIRST_PARTIAL_INTERVAL, min(2.5, last_dec * 1.5))
                if last_dec >= SLOW_PARTIAL_THRESHOLD_SEC
                else FIRST_PARTIAL_INTERVAL
            )
        else:
            factor = (
                SLOW_PARTIAL_ADAPTIVE_FACTOR
                if last_dec >= SLOW_PARTIAL_THRESHOLD_SEC
                else PARTIAL_ADAPTIVE_FACTOR
            )
            interval = max(PARTIAL_INTERVAL, last_dec * factor)
        if now - last_t < interval:
            return

        cur_samples = vad_sess.current_speech_samples()
        if cur_samples is None or len(cur_samples) < int(SAMPLE_RATE * PARTIAL_MIN_AUDIO_SEC):
            return
        if len(cur_samples) <= last_len:
            return

        seg_id = s.active_seg_id
        with s.lock:
            if s.partial_pending or s.finishing or s.cancel:
                return
            s.partial_pending = True
            s.last_partial = now
            s.last_partial_samples = len(cur_samples)
            s.partial_count_in_seg += 1
        self._put_recog(1, seg_id, ("partial", seg_id, cur_samples))

    def _vad_loop(self):
        s = self.session
        vad_sess = self.vad_session
        normal_exit = False
        try:
            while not s.done:
                if s.cancel:
                    break
                now = time.monotonic()
                chunk = s.pop_pending()
                if chunk is not None:
                    completed = vad_sess.accept_samples(chunk)
                    for seg_samples in completed:
                        if s.cancel:
                            break
                        self._submit_final_segment(s, seg_samples)
                    if s.cancel:
                        break
                    if vad_sess.is_speech_active:
                        if s.active_seg_id == 0:
                            s.seg_id += 1
                            s.active_seg_id = s.seg_id
                            s.speech_started_at = now
                            with s.lock:
                                s.last_partial = now
                                s.last_partial_samples = 0
                                s.partial_count_in_seg = 0
                                s.partial_pending = False
                            self._emit("speech_detected", s.seg_id)
                    elif s.active_seg_id != 0:
                        # 短突发未成段而恢复静默时复位活跃段号，防止残留脏态
                        s.active_seg_id = 0
                        with s.lock:
                            s.partial_pending = False
                            s.partial_count_in_seg = 0
                            s.last_partial_samples = 0

                if s.cancel:
                    break

                self._maybe_schedule_partial(s, vad_sess, now)

                if chunk is None:
                    # 非取消收尾期：先非阻塞等完尾音排空窗（期间 s.cancel 可 0ms 中断），再关麦排空后 flush VAD
                    if s.finishing and not s.finish_posted:
                        drain_until = s.finish_drain_until
                        if drain_until > 0.0:
                            if time.monotonic() < drain_until:
                                time.sleep(0.004)
                                continue
                            s.finish_drain_until = 0.0
                            self._close_audio()
                            # 关麦瞬间可能还有最后一帧刚写入队列，回到主循环先排空
                            continue
                        if not s.has_pending():
                            tail_segs = vad_sess.flush()
                            for seg_samples in tail_segs:
                                if s.cancel:
                                    break
                                self._submit_final_segment(s, seg_samples)
                            s.active_seg_id = 0
                            if not s.cancel:
                                self._drop_stale_partials(s)
                                with s.lock:
                                    total_finals = s.final_submitted
                                    pending_finals = s.final_submitted > s.final_completed
                                if total_finals == 0:
                                    # 纯静音或仅含被过滤短噪声：不闪「识别中…」，清预览直接静默收窗
                                    self._emit("clear_live")
                                elif pending_finals:
                                    self._emit("recognizing")
                                self._put_recog(9, 0, ("finish",))
                            s.finish_posted = True
                            s.done = True
                            normal_exit = True
                            break
                    time.sleep(0.004)
            if s.cancel:
                normal_exit = True
        except Exception as exc:
            perf_log("vad loop error (%s): %s" % (self.vad_backend, exc))
            with s.lock:
                s.done = True
                already_sent = s.finish_sent
                s.finish_sent = True
            self._close_audio()
            self._drain_recog_queue()
            self._put_recog(-1, 0, ("cancel_exit",))
            if not already_sent:
                self._emit("error", str(exc))
            normal_exit = True
        finally:
            try:
                if vad_sess is not None:
                    vad_sess.close()
            except Exception:
                pass
            if not normal_exit and not s.finish_posted:
                self._put_recog(-1, 0, ("cancel_exit",))

    def _drop_stale_partials(self, s):
        """清掉队列里还在等待的 partial 任务（收尾阶段已无意义）。"""
        dropped = []
        try:
            while True:
                dropped.append(self.recog_q.get_nowait())
        except queue.Empty:
            pass
        for pri, item in dropped:
            if item[0] == "partial":
                continue
            self.recog_q.put((pri, item))
        with s.lock:
            s.partial_pending = False

    def _recog_loop(self):
        s = self.session
        try:
            while True:
                job = self.recog_q.get()[1]
                if job[0] == "cancel_exit":
                    break
                if job[0] == "finish":
                    self._emit_finish_once(s, s.cancel)
                    break
                if s.cancel:
                    if job[0] == "partial":
                        with s.lock:
                            s.partial_pending = False
                    continue
                kind, seg_id, samples = job
                if kind == "partial":
                    try:
                        if seg_id <= s.last_final_seg or s.finishing:
                            continue
                        t0 = time.perf_counter()
                        text = self.engine.recognize(samples)
                        dt = time.perf_counter() - t0
                        with s.lock:
                            s.last_decode_s = dt
                            s.last_partial = time.monotonic()
                        if s.cancel or s.finishing or seg_id <= s.last_final_seg:
                            continue
                        self._emit("live", seg_id, text)
                    except Exception as exc:
                        perf_log("recognize error (partial seg=%s): %s" % (seg_id, exc))
                        with s.lock:
                            s.done = True
                            already_sent = s.finish_sent
                            s.finish_sent = True
                        self._close_audio()
                        self._drain_recog_queue()
                        if not already_sent:
                            self._emit("error", str(exc))
                        break
                    finally:
                        with s.lock:
                            s.partial_pending = False
                else:
                    try:
                        t0 = time.perf_counter()
                        text = self.engine.recognize(samples)
                        dt = time.perf_counter() - t0
                        with s.lock:
                            s.last_decode_s = dt
                            s.final_completed += 1
                    except Exception as exc:
                        perf_log("recognize error (final seg=%s): %s" % (seg_id, exc))
                        with s.lock:
                            s.done = True
                            already_sent = s.finish_sent
                            s.finish_sent = True
                        self._close_audio()
                        self._drain_recog_queue()
                        if not already_sent:
                            self._emit("error", str(exc))
                        break
                    if s.cancel:
                        continue
                    s.last_final_seg = max(s.last_final_seg, seg_id)
                    self._emit("commit", seg_id, text)
        finally:
            self._close_audio()
            s.clear_buf()


_COM_TLS = threading.local()


def _ensure_thread_com():
    """确保当前 Windows 线程具备 COM 上下文，防止主线程先导入 sounddevice 后工作线程启动 WASAPI 报 -9999。"""
    if sys.platform != "win32" or getattr(_COM_TLS, "initialized", False):
        return
    try:
        import ctypes

        # COINIT_MULTITHREADED (0x0)：S_OK(0) / S_FALSE(1) / RPC_E_CHANGED_MODE(0x80010106 已有 STA) 均表示 COM 就绪
        hr = ctypes.windll.ole32.CoInitializeEx(None, 0) & 0xFFFFFFFF
        if hr in (0, 1, 0x80010106):
            _COM_TLS.initialized = True
    except Exception:
        pass


def open_mic_stream(callback, sample_rate=SAMPLE_RATE, start_stream=False):
    """按优先级尝试打开（并可选启动）麦克风：WASAPI 共享(自动转换) -> MME 默认 -> MME 显式设备。

    start_stream=True 时将 `stream.start()` 纳入同一回退循环：若 WASAPI 打开成功但启动抛错，
    自动释放该句柄、写日志并回退 MME，避免卡死在单一坏后端。
    """
    _ensure_thread_com()
    import sounddevice as sd

    devices = sd.query_devices()
    hostapis = sd.query_hostapis()
    wasapi_host = next((i for i, h in enumerate(hostapis) if "WASAPI" in h["name"]), None)

    # sounddevice.default.device 为 _InputOutputPair：支持 [0] 下标访问但无 __len__
    try:
        raw_default_in = sd.default.device[0]
    except Exception:
        raw_default_in = None
    if (
        isinstance(raw_default_in, (int, np.integer))
        and not isinstance(raw_default_in, bool)
        and 0 <= int(raw_default_in) < len(devices)
    ):
        default_in = int(raw_default_in)
        default_in_name = devices[default_in].get("name", "")
    else:
        default_in = None
        default_in_name = ""

    wasapi_candidates = []
    if wasapi_host is not None:
        for i, d in enumerate(devices):
            if d.get("max_input_channels", 0) > 0 and d.get("hostapi") == wasapi_host:
                wasapi_candidates.append(i)
    wasapi_candidates.sort(key=lambda i: 0 if devices[i].get("name", "") == default_in_name else 1)

    attempts = []
    for dev in wasapi_candidates:
        attempts.append((
            f"WASAPI dev={dev} ({devices[dev].get('name', '')})",
            dict(
                samplerate=sample_rate,
                channels=1,
                dtype="float32",
                blocksize=int(sample_rate * 0.1),
                callback=callback,
                device=dev,
                extra_settings=sd.WasapiSettings(exclusive=False, auto_convert=True),
            ),
        ))

    attempts.append((
        f"MME default ({default_in_name or 'system'})",
        dict(
            samplerate=sample_rate,
            channels=1,
            dtype="float32",
            blocksize=int(sample_rate * 0.1),
            callback=callback,
        ),
    ))
    if default_in is not None:
        attempts.append((
            f"MME dev={default_in} ({default_in_name})",
            dict(
                device=default_in,
                samplerate=sample_rate,
                channels=1,
                dtype="float32",
                blocksize=int(sample_rate * 0.1),
                callback=callback,
            ),
        ))

    for desc, kw in attempts:
        stream = None
        try:
            stream = sd.InputStream(**kw)
            if start_stream:
                stream.start()
            perf_log("mic opened: %s" % desc)
            return stream
        except Exception as exc:
            perf_log("mic attempt failed (%s): %s" % (desc, exc))
            if stream is not None:
                try:
                    stream.stop()
                except Exception:
                    pass
                try:
                    stream.close()
                except Exception:
                    pass
            continue
    return None


def _similarity(actual, reference):
    """两个字符串的字符级重合率（0..1）：`difflib` 的最长匹配块占比。"""
    import difflib
    import re as _re
    strip = lambda s: _re.sub(r"[\s，。、！？,.!?；;：:\"'“”‘’()]", "", s)
    a, b = strip(actual or ""), strip(reference or "")
    if not a or not b:
        return 0.0
    return difflib.SequenceMatcher(None, a, b).ratio()


def selftest(wav_path):
    """用 WAV 文件模拟完整流水线（不进界面），打印定稿文本。"""
    import wave

    with wave.open(wav_path, "rb") as w:
        nchannels = w.getnchannels()
        sampwidth = w.getsampwidth()
        framerate = w.getframerate()
        if framerate != SAMPLE_RATE or nchannels != 1 or sampwidth != 2:
            raise RuntimeError(
                "自检输入音频格式不符（%s）：要求 %dHz 单声道 16-bit PCM，实际 %dHz %dch %d-bit"
                % (wav_path, SAMPLE_RATE, framerate, nchannels, sampwidth * 8)
            )
        data = w.readframes(w.getnframes())
    samples = np.frombuffer(data, dtype=np.int16).astype(np.float32) / 32768.0

    finish_ev = threading.Event()

    class Sink:
        def __init__(self):
            self.events = []

        def put(self, ev):
            self.events.append(ev)
            if ev[0] == "finish":
                finish_ev.set()
            elif ev[0] == "live":
                print(f"[live]   {ev[2]}")
            elif ev[0] == "commit":
                print(f"[commit] {ev[2]}")

    info = describe_model_resolution()
    print("[selftest] engine  模型目录: %s" % info["engine"])
    print("[selftest] config  model_dir: %r -> %s (%s)"
          % (info["config_value"], info["configured"],
             "存在" if info["configured_exists"] else "不存在"))
    print("[selftest] 解析结果: %s  来源=%s"
          % (info["resolved"], MODEL_SOURCE_LABEL.get(info["source"], info["source"])))
    if info["source"] == "fallback":
        print("[WARN] 本次生效配置指定的模型目录不存在，靠向上查找回退才跑通；"
              "请更新配置里的 model_dir 以消除这条隐式依赖。")
    print("[selftest] 常驻配置: %s (%s)"
          % (info["live_config"], "存在" if info["live_config_exists"] else "不存在"))
    if info["live_config_exists"]:
        print("[selftest] 常驻 model_dir: %r -> %s (%s)"
              % (info["live_value"], info["live_configured"],
                 "存在" if info["live_configured_exists"] else "不存在"))
        if not info["live_configured_exists"]:
            print("[WARN] 常驻实例配置里的 model_dir 指向的目录在磁盘上不存在；"
                  "该实例运行时只能靠向上查找回退才找得到模型——请更新那份配置。")
    if os.path.normcase(info["engine"]) != os.path.normcase(info["resolved"]):
        print("[WARN] AsrEngine() 此刻会加载的目录（%s）与解析结果（%s）不是同一个——"
              "两者已共用同一条取值规则，所以这通常意味着配置改过之后没有重跑 "
              "`load_config()`，模块级 MODEL_DIR 是陈旧的。" % (info["engine"], info["resolved"]))
    from inspect import signature as _sig
    _default = _sig(AsrEngine.__init__).parameters["model_dir"].default
    if _default is not None:
        print("[WARN] AsrEngine 的 model_dir 默认参数又内嵌了目录（%r）——"
              "那是定义时求值的导入期快照，改配置后引擎不会跟着换目录（回归）。"
              % (_default,))

    vad_rt = init_vad_runtime(log=lambda m: print("[selftest] " + str(m)))
    print("[selftest] VAD 引擎: %s (configured=%s)" % (vad_rt.active_engine, VAD_ENGINE))
    if vad_rt.fallback_reason:
        print("[WARN] VAD 降级: %s" % vad_rt.fallback_reason)

    print("加载模型…")
    engine = AsrEngine()
    sink = Sink()
    pipe = Pipeline(engine, sink)
    print("开始流水线…")
    pipe.start("hold", use_audio=False)

    block = int(SAMPLE_RATE * 0.1)
    for i in range(0, len(samples), block):
        pipe.add_samples(samples[i : i + block])
        time.sleep(0.02)

    time.sleep(0.5)
    pipe.finish()
    if not finish_ev.wait(timeout=60):
        raise RuntimeError(
            "自检超时：60s 内没有收到 finish 事件（识别未完成或流水线卡住）")

    committed = join_segments(ev[2] for ev in sink.events if ev[0] == "commit")
    print("=" * 40)
    print("定稿文本:", committed)
    if not committed.strip():
        raise RuntimeError("自检失败：定稿文本为空（模型加载成功但没有任何输出）")
    _REFS = (
        "欢迎大家来体验达摩院推出的语音识别模型",   # 本机 asr-modules/ 的 test_zh.wav
        "开饭时间早上9点至下午5点",                 # CI 下载的 sensevoice release test_wavs/zh.wav
    )
    _ratios = [(_ref, _similarity(committed, _ref)) for _ref in _REFS]
    _best_ref, _best = max(_ratios, key=lambda kv: kv[1])
    print("与参照文本的重合率:", ["%s=%.2f" % (r[:6], v) for r, v in _ratios])
    if _best < 0.6:
        raise RuntimeError(
            "自检失败：定稿文本与任何参照都相差过大（最高 %.2f < 0.6，参照 %r，"
            "实测 %r）。若换过测试 wav，把它的正确文本加进 _REFS 即可。"
            % (_best, [r for r, _ in _ratios], committed))


if __name__ == "__main__":
    if len(sys.argv) > 1:
        _wav_arg = sys.argv[1]
    else:
        _wav_cands = [
            os.path.join(resolve_asr_models_dir(), "test_zh.wav"),
            os.path.join(BASE_DIR, "asr-modules", "test_zh.wav"),
        ]
        _wav_arg = next((w for w in _wav_cands if os.path.isfile(w)), _wav_cands[0])
    selftest(_wav_arg)
