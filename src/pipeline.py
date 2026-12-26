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
import itertools
import json
import logging
import math
import os
import queue
import sys
import threading
import time
from pathlib import Path

import numpy as np
import sherpa_onnx

from template.appconfig import APP_ID
from template.paths import APP_DIR, CONFIG_PATH as _USER_CONFIG_PATH, seed_config
import vad as vad_mod

SAMPLE_RATE = 16000
NUM_THREADS = 8                # ONNX 解码线程数（config.json 可覆盖；实测本机 8 最优）
MAX_NEW_TOKENS = 384          # 单片段最多生成的 token 数（约 40 秒中文）

# VAD 与实时预览参数（配置缺省时的出厂默认值）
FRAME_SECONDS = 0.02          # RMS 兜底每帧 20ms
START_DEBOUNCE = 0.15         # RMS 兜底连续有声去抖时长
SILENCE_END = 0.70            # 静音多久断句（与 MIN_SILENCE_SECONDS 同步）
MAX_SEGMENT_SECONDS = 30.0    # 单片段硬上限（秒）
MIN_SEGMENT = 0.30            # RMS 兜底短于该时长的片段丢弃
FIRST_PARTIAL_INTERVAL = 0.7  # 首拍实时预览间隔（秒，缩短起口盲窗）
PARTIAL_INTERVAL = 1.0        # 后续实时预览基础间隔（秒）
PARTIAL_ADAPTIVE_FACTOR = 2.5 # 慢模型自适应退避倍率（max(1.0, last_decode_s * 2.5)）
PARTIAL_MIN_AUDIO_SEC = 0.15  # 触发预览的最短语音时长（秒）
SEGMENT_PADDING = 0.15        # RMS 兜底断句前后余量（秒）
VAD_FLOOR = 0.005             # RMS 兜底绝对音量下限

# 神经 VAD 配置项（老配置缺省自动走内置 Silero）
VAD_ENGINE = vad_mod.DEFAULT_VAD_ENGINE
VAD_MODEL_PATH = ""
VAD_THRESHOLD = vad_mod.DEFAULT_VAD_THRESHOLD
MIN_SILENCE_SECONDS = vad_mod.DEFAULT_MIN_SILENCE_SECONDS
MIN_SPEECH_SECONDS = vad_mod.DEFAULT_MIN_SPEECH_SECONDS
VAD_ONSET_PADDING_SECONDS = vad_mod.DEFAULT_VAD_ONSET_PADDING_SECONDS
ASR_LANGUAGE = "auto"
VALID_ASR_LANGUAGES = frozenset({"auto", "zh", "en", "yue", "ja", "ko"})

# 自动音量增益（AGC）：识别前把低音量音频放大到正常水平
AUTO_GAIN_TARGET_RMS = 0.08   # 目标音量（RMS）
AUTO_GAIN_MAX = 20.0          # 最大放大倍数（防止把噪声一起抬上天）

BASE_DIR = str(APP_DIR)
CONFIG_PATH = str(_USER_CONFIG_PATH)
MODELS_DIR = os.path.join(BASE_DIR, "asr-modules")            # 资源模块目录（1.4.0 起，原 models/ 自动迁移）
LEGACY_MODELS_DIR = os.path.join(BASE_DIR, "models")
if os.path.isdir(LEGACY_MODELS_DIR) and not os.path.isdir(MODELS_DIR):
    try:
        os.rename(LEGACY_MODELS_DIR, MODELS_DIR)   # 一次性迁移，用户已下载的模型不重下
    except OSError:
        pass
DEFAULT_MODEL_DIR = os.path.join(MODELS_DIR, "sensevoice-small-int8")   # 默认模型：更轻、RTF 更低（1.4.0 起）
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


def _engine_default_model_dir():
    """`AsrEngine()` 不带参数时，**此刻**会用的模型目录（与 `__init__` 共用同一规则）。"""
    return MODEL_DIR


def _resolve_model_dir(value):
    if not value:
        return DEFAULT_MODEL_DIR
    if os.path.isabs(value):
        return value
    return os.path.normpath(os.path.join(BASE_DIR, value))


def _find_existing_model_dir(configured):
    """模型目录解析：配置值优先；不存在则向上层目录查找；返回 `(目录, 来源)`。"""
    candidates = [configured]
    here = Path(BASE_DIR)
    for parent in [here] + list(here.parents)[:3]:
        candidates.append(str(parent / "asr-modules" / "sensevoice-small-int8"))
        candidates.append(str(parent / "asr-modules" / "qwen3-asr-0.6B"))
        candidates.append(str(parent / "models" / "sensevoice-small-int8"))   # 1.3.x 旧位置兜底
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
    global AUTO_GAIN, SEGMENT_PADDING, VAD_FLOOR, MODEL_DIR, MODEL_NAME, NUM_THREADS_CFG
    global MODEL_DIR_CONFIGURED, MODEL_DIR_SOURCE
    global VAD_ENGINE, VAD_MODEL_PATH, VAD_THRESHOLD, MIN_SILENCE_SECONDS
    global MIN_SPEECH_SECONDS, VAD_ONSET_PADDING_SECONDS, MAX_SEGMENT_SECONDS
    global SILENCE_END, ASR_LANGUAGE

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

    AUTO_GAIN = _cfg_bool(cfg, "auto_gain", True, warn)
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
    ASR_LANGUAGE = _cfg_choice(cfg, "asr_language", "auto", VALID_ASR_LANGUAGES, warn)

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


def set_auto_gain(enabled):
    global AUTO_GAIN
    AUTO_GAIN = bool(enabled)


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


def _detect_model_type(model_dir):
    """根据目录内文件名识别模型类型，用于自动选择 sherpa-onnx loader。"""
    try:
        files = {f.lower() for f in os.listdir(model_dir)}
    except OSError:
        files = set()

    def has(*names):
        return all(any(f == n.lower() or f.startswith(n.lower()) for f in files) for n in names)

    if has("conv_frontend.onnx", "encoder"):
        return "qwen3_asr"
    if has("model.int8.onnx", "tokens.txt"):
        return "sense_voice"
    if has("encoder.int8.onnx", "decoder.int8.onnx", "tokens.txt"):
        return "fire_red_asr"
    if any(f.startswith("model.int8.onnx") or f == "model.onnx" for f in files) and has("tokens.txt"):
        return "paraformer"
    return "qwen3_asr"


# 各类型模型必需的文件（用于严格校验，防止把不完整目录当 qwen3 默认类型）
MODEL_REQUIREMENTS = {
    "qwen3_asr": ("conv_frontend.onnx", "encoder.int8.onnx", "decoder.int8.onnx", "tokenizer"),
    "sense_voice": ("model.int8.onnx", "tokens.txt"),
    "fire_red_asr": ("encoder.int8.onnx", "decoder.int8.onnx", "tokens.txt"),
    "paraformer": ("model.int8.onnx", "tokens.txt"),
}


def _model_dir_complete(model_dir, mtype):
    """目录是否具备该类型必需的文件（qwen3 的 tokenizer 是子目录，单独判）。"""
    try:
        files = {f.lower() for f in os.listdir(model_dir)}
    except OSError:
        return False
    for req in MODEL_REQUIREMENTS[mtype]:
        if req == "tokenizer":
            if "tokenizer" not in files:
                return False
        elif not any(f == req or f.startswith(req) for f in files):
            return False
    return True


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


def run_benchmark(models_dir, progress=lambda kind, name: None):
    """性能检测核心（无 UI）：对 asr-modules 下每个模型测加载/短句/长音频。"""
    import wave

    audio_path = find_bench_audio(models_dir)
    if not audio_path:
        return {"error": "no_audio"}
    try:
        with wave.open(audio_path, "rb") as w:
            nchannels = w.getnchannels()
            sampwidth = w.getsampwidth()
            framerate = w.getframerate()
            data = w.readframes(w.getnframes())
    except Exception as exc:
        return {"error": "invalid wav (%s): %s" % (os.path.basename(audio_path), exc)}
    if framerate != SAMPLE_RATE or nchannels != 1 or sampwidth != 2:
        return {
            "error": (
                "unsupported wav format (%s): expected %dHz mono 16-bit PCM, "
                "got %dHz %dch %d-bit"
            ) % (os.path.basename(audio_path), SAMPLE_RATE, framerate, nchannels, sampwidth * 8)
        }
    seg = np.frombuffer(data, dtype=np.int16).astype(np.float32) / 32768.0
    if len(seg) == 0:
        return {"error": "empty wav audio: %s" % os.path.basename(audio_path)}
    audio_sec = len(seg) / SAMPLE_RATE
    long_audio = np.concatenate([seg] * 3) if audio_sec < 10 else seg
    long_sec = len(long_audio) / SAMPLE_RATE

    results = []
    for name, d, mtype in iter_model_dirs(models_dir):
        progress("load", name)
        eng = None
        t0 = time.perf_counter()
        try:
            eng = AsrEngine(model_dir=d)
            load_s = time.perf_counter() - t0
            progress("decode", name)
            eng.recognize(seg)  # 预热
            t0 = time.perf_counter()
            txt_short = eng.recognize(seg)
            dt_short = time.perf_counter() - t0
            t0 = time.perf_counter()
            txt_long = eng.recognize(long_audio)
            dt_long = time.perf_counter() - t0
            results.append({
                "name": name, "type": mtype, "load_s": round(load_s, 1),
                "rtf_short": round(dt_short / audio_sec, 3),
                "rtf_long": round(dt_long / long_sec, 3),
                "chars": len(txt_short), "ok": bool(txt_short.strip()),
            })
        except Exception as exc:
            perf_log("benchmark model %s failed: %s" % (name, exc))
            results.append({
                "name": name, "type": mtype, "load_s": round(time.perf_counter() - t0, 1),
                "rtf_short": 0.0, "rtf_long": 0.0,
                "chars": 0, "ok": False, "error": str(exc),
            })
        finally:
            eng = None
    usable = [r for r in results if r["ok"] and r["rtf_long"] < 1.0]
    reco = min(usable, key=lambda r: r["rtf_long"])["name"] if usable else ""
    return {"audio_sec": round(audio_sec, 1), "long_sec": round(long_sec, 1),
            "results": results, "reco": reco}


class AsrEngine:
    """按模型目录自动选择 sherpa-onnx loader（qwen3_asr / sense_voice / fire_red_asr / paraformer）。"""

    def __init__(self, model_dir=None, num_threads=None, model_type=None, asr_language=None):
        if model_dir is None:
            model_dir = _engine_default_model_dir()
        if num_threads is None:
            num_threads = NUM_THREADS_CFG
        if asr_language is None:
            asr_language = ASR_LANGUAGE
        self.model_dir = model_dir
        self.model_type = model_type or _detect_model_type(model_dir)
        self.asr_language = asr_language
        self.last_decode_seconds = 0.0
        self.recognizer = self._build(model_dir, num_threads)

    def _build(self, model_dir, num_threads):
        t = self.model_type
        if t == "sense_voice":
            return sherpa_onnx.OfflineRecognizer.from_sense_voice(
                model=os.path.join(model_dir, "model.int8.onnx"),
                tokens=os.path.join(model_dir, "tokens.txt"),
                num_threads=num_threads,
                sample_rate=SAMPLE_RATE,
                decoding_method="greedy_search",
                language=self.asr_language,
                use_itn=True,
            )
        if t == "fire_red_asr":
            return sherpa_onnx.OfflineRecognizer.from_fire_red_asr(
                encoder=os.path.join(model_dir, "encoder.int8.onnx"),
                decoder=os.path.join(model_dir, "decoder.int8.onnx"),
                tokens=os.path.join(model_dir, "tokens.txt"),
                num_threads=num_threads,
                decoding_method="greedy_search",
            )
        if t == "paraformer":
            return sherpa_onnx.OfflineRecognizer.from_paraformer(
                paraformer=os.path.join(model_dir, "model.int8.onnx"),
                tokens=os.path.join(model_dir, "tokens.txt"),
                num_threads=num_threads,
                sample_rate=SAMPLE_RATE,
                decoding_method="greedy_search",
            )
        # qwen3_asr（默认）
        return sherpa_onnx.OfflineRecognizer.from_qwen3_asr(
            conv_frontend=os.path.join(model_dir, "conv_frontend.onnx"),
            encoder=os.path.join(model_dir, "encoder.int8.onnx"),
            decoder=os.path.join(model_dir, "decoder.int8.onnx"),
            tokenizer=os.path.join(model_dir, "tokenizer"),
            num_threads=num_threads,
            sample_rate=SAMPLE_RATE,
            feature_dim=128,
            decoding_method="greedy_search",
            max_new_tokens=MAX_NEW_TOKENS,
        )

    def recognize(self, samples):
        """识别一段 16kHz 单声道 float32 音频，返回文本。"""
        if samples is None or len(samples) == 0:
            return ""
        t0 = time.perf_counter()
        samples = apply_auto_gain(samples)
        stream = self.recognizer.create_stream()
        stream.accept_waveform(SAMPLE_RATE, np.asarray(samples, dtype=np.float32))
        self.recognizer.decode_stream(stream)
        dt = time.perf_counter() - t0
        self.last_decode_seconds = dt
        audio_sec = len(samples) / SAMPLE_RATE
        text = stream.result.text.strip()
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
            audio = open_mic_stream(self._on_audio)
            if audio is None:
                from template.i18n import t
                self._emit("error", t("err_mic_open"))
                self.session = None
                return False
            with self._audio_lock:
                self.audio = audio
            try:
                audio.start()
            except Exception as e:
                from template.i18n import t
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

    def finish(self, cancel=False):
        """结束会话并确保关闭音频流。cancel=True 表示丢弃结果（Esc）。"""
        s = self.session
        if s is None:
            self._close_audio()
            return
        need_close_only = False
        with s.lock:
            if cancel:
                s.cancel = True
                s.finishing = True
                s.done = True
            else:
                if s.finishing:
                    need_close_only = True
                else:
                    s.finishing = True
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
            self.session.add(indata[:, 0])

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

        interval = (
            FIRST_PARTIAL_INTERVAL
            if count == 0
            else max(PARTIAL_INTERVAL, last_dec * PARTIAL_ADAPTIVE_FACTOR)
        )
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
                    # 严格先排空全部已到达采样（杜绝收尾丢 80~150ms 尾音），再 flush VAD
                    if s.finishing and not s.finish_posted and not s.has_pending():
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


def open_mic_stream(callback, sample_rate=SAMPLE_RATE):
    """按优先级尝试打开麦克风：WASAPI 共享(自动转换) -> MME 默认 -> MME 显式设备。"""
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
        try:
            stream = sd.InputStream(**kw)
            perf_log("mic opened: %s" % desc)
            return stream
        except Exception:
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
    selftest(sys.argv[1] if len(sys.argv) > 1 else os.path.join(MODELS_DIR, "test_zh.wav"))
