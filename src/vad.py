# -*- coding: utf-8 -*-
"""统一语音活动检测（VAD）抽象：内置 Silero 神经 VAD（默认）、预留 TEN 神经 VAD、自动降级 RMS。

设计硬约束（基于 sherpa-onnx 2.0.4 实测）：
  1. 临界区立即物化深拷贝：`vad.front` / `vad.current_segment` 返回内部引用且 `.samples` 为 Python list，
     必须在 `vad.pop()` 或下次 `accept_waveform()` 前拷贝为 `np.ndarray(dtype=np.float32)`；
  2. 严格单窗喂料：Silero 512 采样（32ms）、TEN 256 采样（16ms），残帧暂存并在 `flush()` 时补齐送入；
  3. 2.0 秒定长预录环 + 首段首次检出即冻结 `first_onset_prefix`（默认 0.3s），首段 `partial` 与 `final` 共享
     同一份起音前缀，弹出首段即释放，彻底杜绝长静音漂移与 30s 长句吃首字；
  4. 显式硬切护栏：底层 C++ `max_speech_duration` 仅软抬阈值不硬切，超过 `max_segment_seconds + 5s`
     主动 `flush()` + `reset()` 切段防内存与解码耗时无限膨胀；
  5. 防 `_Exit(-1)` 前置校验：构造 C++ `VoiceActivityDetector` 前先在 Python 层校验文件存在、体积范围、
     内置 Silero SHA-256、ONNX protobuf 帧结构与 `config.validate()`，任何不合法均安全降级回 RMS。
"""
from collections import deque
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import sys
import threading

import numpy as np

from template.paths import APP_DIR

SAMPLE_RATE = 16000

SILERO_FILENAME = "silero_vad.onnx"
SILERO_EXPECTED_BYTES = 1807522
SILERO_EXPECTED_SHA256 = "a35ebf52fd3ce5f1469b2a36158dba761bc47b973ea3382b3186ca15b1f5af28"
SILERO_WINDOW_SIZE = 512

TEN_FILENAME = "ten-vad.onnx"
TEN_FILENAMES = ("ten-vad.onnx", "ten-vad.int8.onnx", "ten_vad.onnx")
TEN_WINDOW_SIZE = 256

_SILERO_V4_INPUTS = frozenset({"input", "sr", "h", "c"})
_SILERO_V4_OUTPUTS = frozenset({"output", "hn", "cn"})
_SILERO_V5_INPUTS = frozenset({"input", "state", "sr"})
_SILERO_V5_OUTPUTS = frozenset({"output", "stateN"})
_TEN_REQUIRED_META = ("window", "mean", "inv_stddev")

MIN_VAD_MODEL_BYTES = 1024
MAX_VAD_MODEL_BYTES = 64 * 1024 * 1024

DEFAULT_VAD_ENGINE = "silero"
VALID_VAD_ENGINES = frozenset({"silero", "ten", "rms"})
DEFAULT_VAD_THRESHOLD = 0.35
DEFAULT_MIN_SILENCE_SECONDS = 0.95
DEFAULT_MIN_SPEECH_SECONDS = 0.18
DEFAULT_VAD_ONSET_PADDING_SECONDS = 0.3
DEFAULT_MAX_SEGMENT_SECONDS = 30.0
DEFAULT_VAD_NUM_THREADS = 1

HARD_CUT_GRACE_SECONDS = 5.0
PRE_ROLL_SECONDS = 2.0

# RMS 兜底后端参数
RMS_FRAME_SECONDS = 0.02
RMS_START_DEBOUNCE = 0.15
DEFAULT_VAD_FLOOR = 0.005
DEFAULT_SEGMENT_PADDING = 0.15
DEFAULT_MIN_SEGMENT = 0.30


@dataclass(frozen=True)
class VadSettings:
    """VAD 运行配置快照（不可变，便于比对配置变更）。"""

    engine: str = DEFAULT_VAD_ENGINE
    model_path: str = ""
    threshold: float = DEFAULT_VAD_THRESHOLD
    min_silence_seconds: float = DEFAULT_MIN_SILENCE_SECONDS
    min_speech_seconds: float = DEFAULT_MIN_SPEECH_SECONDS
    onset_padding_seconds: float = DEFAULT_VAD_ONSET_PADDING_SECONDS
    max_segment_seconds: float = DEFAULT_MAX_SEGMENT_SECONDS
    sample_rate: int = SAMPLE_RATE
    num_threads: int = DEFAULT_VAD_NUM_THREADS
    vad_floor: float = DEFAULT_VAD_FLOOR
    segment_padding: float = DEFAULT_SEGMENT_PADDING
    min_segment: float = DEFAULT_MIN_SEGMENT


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest().lower()


def _read_varint(buf, pos, end):
    val = 0
    shift = 0
    while pos < end and shift <= 63:
        b = buf[pos]
        pos += 1
        val |= (b & 0x7F) << shift
        if not (b & 0x80):
            return val, pos
        shift += 7
    raise ValueError("invalid protobuf varint")


def _skip_pb_field(buf, pos, end, wire_type):
    if wire_type == 0:
        _, pos = _read_varint(buf, pos, end)
        return pos
    if wire_type == 1:
        if pos + 8 > end:
            raise ValueError("truncated 64-bit protobuf field")
        return pos + 8
    if wire_type == 2:
        length, pos = _read_varint(buf, pos, end)
        if length < 0 or pos + length > end:
            raise ValueError("truncated length-delimited protobuf field")
        return pos + length
    if wire_type == 5:
        if pos + 4 > end:
            raise ValueError("truncated 32-bit protobuf field")
        return pos + 4
    raise ValueError(f"unsupported protobuf wire type {wire_type}")


def _parse_value_info_name(buf, start, end):
    pos = start
    while pos < end:
        tag, pos = _read_varint(buf, pos, end)
        fn, wt = tag >> 3, tag & 0x07
        if fn == 1 and wt == 2:
            length, pos = _read_varint(buf, pos, end)
            if length < 0 or pos + length > end:
                raise ValueError("truncated ValueInfoProto.name")
            return bytes(buf[pos : pos + length]).decode("utf-8", errors="replace")
        pos = _skip_pb_field(buf, pos, end, wt)
    return ""


def _parse_graph_io(buf, start, end):
    pos = start
    inputs = []
    outputs = []
    while pos < end:
        tag, pos = _read_varint(buf, pos, end)
        fn, wt = tag >> 3, tag & 0x07
        if wt == 2 and fn in (11, 12):
            length, pos = _read_varint(buf, pos, end)
            if length < 0 or pos + length > end:
                raise ValueError("truncated GraphProto input/output")
            name = _parse_value_info_name(buf, pos, pos + length)
            if fn == 11:
                inputs.append(name)
            else:
                outputs.append(name)
            pos += length
        else:
            pos = _skip_pb_field(buf, pos, end, wt)
    return inputs, outputs


def _parse_meta_entry(buf, start, end):
    pos = start
    key = ""
    val = ""
    while pos < end:
        tag, pos = _read_varint(buf, pos, end)
        fn, wt = tag >> 3, tag & 0x07
        if wt == 2 and fn in (1, 2):
            length, pos = _read_varint(buf, pos, end)
            if length < 0 or pos + length > end:
                raise ValueError("truncated StringStringEntryProto")
            text = bytes(buf[pos : pos + length]).decode("utf-8", errors="replace")
            if fn == 1:
                key = text
            else:
                val = text
            pos += length
        else:
            pos = _skip_pb_field(buf, pos, end, wt)
    return key, val


def _inspect_onnx_model(path):
    """纯 Python 解析 ONNX ModelProto 顶层结构、Graph I/O 张量名与 metadata_props（零拷贝、耗时 <2ms）。"""
    try:
        raw = Path(path).read_bytes()
    except OSError as exc:
        return None, f"unreadable file: {exc}"
    n = len(raw)
    if n < MIN_VAD_MODEL_BYTES:
        return None, f"file too small ({n} bytes)"
    view = memoryview(raw)
    pos = 0
    seen_ir_version = False
    seen_graph = False
    inputs = []
    outputs = []
    meta = {}
    fields = 0
    try:
        while pos < n:
            tag, pos = _read_varint(view, pos, n)
            fn, wt = tag >> 3, tag & 0x07
            if fn == 0 or fn > 64:
                return None, f"unexpected protobuf field {fn}"
            if fn == 1 and wt == 0:
                val, pos = _read_varint(view, pos, n)
                if 1 <= val <= 30:
                    seen_ir_version = True
            elif fn == 7 and wt == 2:
                length, pos = _read_varint(view, pos, n)
                if length <= 0 or pos + length > n:
                    return None, "invalid GraphProto length"
                seen_graph = True
                inputs, outputs = _parse_graph_io(view, pos, pos + length)
                pos += length
            elif fn == 14 and wt == 2:
                length, pos = _read_varint(view, pos, n)
                if length < 0 or pos + length > n:
                    return None, "invalid metadata_props length"
                k, v = _parse_meta_entry(view, pos, pos + length)
                if k:
                    meta[k] = v
                pos += length
            else:
                pos = _skip_pb_field(view, pos, n, wt)
            fields += 1
            if fields > 2048:
                return None, "too many top-level fields"
    except ValueError as exc:
        return None, str(exc)
    if not (seen_ir_version and seen_graph):
        return None, "missing ONNX ModelProto ir_version or graph"
    return {"inputs": inputs, "outputs": outputs, "meta": meta}, "ok"


def _validate_vad_onnx_contract(engine, path):
    """在调用 C++ VoiceActivityDetector 前校验 ONNX 张量签名与元数据契约，彻底拦截 _Exit(-1)。"""
    info, reason = _inspect_onnx_model(path)
    if info is None:
        return False, reason
    in_set = frozenset(info["inputs"])
    out_set = frozenset(info["outputs"])
    meta = info["meta"]
    if engine == "silero":
        is_v4 = (
            len(info["inputs"]) == 4
            and in_set == _SILERO_V4_INPUTS
            and len(info["outputs"]) == 3
            and out_set == _SILERO_V4_OUTPUTS
        )
        is_v5 = (
            len(info["inputs"]) == 3
            and in_set == _SILERO_V5_INPUTS
            and len(info["outputs"]) == 2
            and out_set == _SILERO_V5_OUTPUTS
        )
        if not (is_v4 or is_v5):
            return False, (
                f"silero ONNX I/O mismatch: inputs={info['inputs']} outputs={info['outputs']}"
            )
        return True, "ok"
    if engine == "ten":
        if meta.get("model_type") != "ten-vad":
            return False, f"ten-vad metadata model_type mismatch: {meta.get('model_type')!r}"
        missing_meta = [k for k in _TEN_REQUIRED_META if not meta.get(k)]
        if missing_meta:
            return False, f"ten-vad metadata missing keys: {missing_meta}"
        return True, "ok"
    return False, f"unsupported neural vad engine: {engine!r}"


def resolve_vad_model_path(engine, custom_path=""):
    """解析 VAD ONNX 路径，返回 `(Path | None, is_bundled)`。"""
    custom = (custom_path or "").strip()
    if custom:
        p = Path(custom)
        if not p.is_absolute():
            p = Path(APP_DIR) / p
        return p, False

    filenames = (SILERO_FILENAME,) if engine == "silero" else TEN_FILENAMES
    roots = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        roots.append(Path(meipass) / "resources" / "vad")
    roots.append(Path(APP_DIR) / "_internal" / "resources" / "vad")
    roots.append(Path(APP_DIR) / "resources" / "vad")

    for root in roots:
        for fname in filenames:
            cand = root / fname
            if cand.is_file():
                return cand, True
    return roots[-1] / filenames[0], True


def validate_vad_asset(engine, path, is_bundled):
    """构造 C++ VoiceActivityDetector 前置强校验，把所有可预见错误拦在 Python 层。"""
    if path is None:
        return False, "model path unresolved"
    p = Path(path)
    if not p.is_file():
        return False, f"model file missing: {p}"
    try:
        size = p.stat().st_size
    except OSError as exc:
        return False, f"cannot stat model file: {exc}"
    if size < MIN_VAD_MODEL_BYTES or size > MAX_VAD_MODEL_BYTES:
        return False, f"model size out of bounds ({size} bytes)"

    if engine == "silero" and is_bundled:
        if size != SILERO_EXPECTED_BYTES:
            return False, f"bundled silero size mismatch ({size} != {SILERO_EXPECTED_BYTES})"
        digest = sha256_file(p)
        if digest != SILERO_EXPECTED_SHA256:
            return False, f"bundled silero sha256 mismatch ({digest[:12]}...)"
        return True, "ok"

    return _validate_vad_onnx_contract(engine, p)


def build_sherpa_vad_config(settings, model_path):
    """构建并调用 `cfg.validate()` 预校验 `sherpa_onnx.VadModelConfig`。"""
    import sherpa_onnx

    cfg = sherpa_onnx.VadModelConfig()
    cfg.sample_rate = int(settings.sample_rate)
    cfg.num_threads = max(1, int(settings.num_threads))
    cfg.provider = "cpu"
    cfg.debug = False

    if settings.engine == "silero":
        cfg.silero_vad.model = str(model_path)
        cfg.silero_vad.threshold = float(settings.threshold)
        cfg.silero_vad.min_silence_duration = float(settings.min_silence_seconds)
        cfg.silero_vad.min_speech_duration = float(settings.min_speech_seconds)
        cfg.silero_vad.max_speech_duration = float(settings.max_segment_seconds)
        cfg.silero_vad.window_size = SILERO_WINDOW_SIZE
    elif settings.engine == "ten":
        if not hasattr(cfg, "ten_vad"):
            raise RuntimeError("sherpa-onnx build does not expose ten_vad")
        cfg.ten_vad.model = str(model_path)
        cfg.ten_vad.threshold = float(settings.threshold)
        cfg.ten_vad.min_silence_duration = float(settings.min_silence_seconds)
        cfg.ten_vad.min_speech_duration = float(settings.min_speech_seconds)
        cfg.ten_vad.max_speech_duration = float(settings.max_segment_seconds)
        cfg.ten_vad.window_size = TEN_WINDOW_SIZE
    else:
        raise ValueError(f"unsupported neural vad engine: {settings.engine!r}")

    if not cfg.validate():
        raise ValueError(f"sherpa_onnx VadModelConfig.validate() returned False ({settings.engine})")
    return cfg


class BaseVadSession:
    """单次听写会话的 VAD 抽象接口（供 Pipeline 与单测统一消费）。"""

    backend_name = "base"
    is_neural = False

    @property
    def is_speech_active(self):
        return False

    def accept_samples(self, samples):
        raise NotImplementedError

    def current_speech_samples(self):
        return None

    def flush(self):
        return []

    def close(self):
        pass


class _PreRollRing:
    """2.0 秒定长预录环，记录精确全局采样基址 `base_sample`，冻结后即清空释放。"""

    def __init__(self, max_samples):
        self.max_samples = max(0, int(max_samples))
        self._chunks = deque()
        self._total = 0
        self.base_sample = 0

    def append(self, chunk):
        if self.max_samples <= 0 or chunk is None or len(chunk) == 0:
            return
        arr = np.asarray(chunk, dtype=np.float32).copy()
        self._chunks.append(arr)
        self._total += len(arr)
        while self._chunks and (self._total - len(self._chunks[0])) >= self.max_samples:
            old = self._chunks.popleft()
            self._total -= len(old)
            self.base_sample += len(old)

    def slice_range(self, start_sample, end_sample):
        """截取 `[start_sample, end_sample)` 区间并深拷贝为连续 float32 数组。"""
        if not self._chunks or end_sample <= start_sample:
            return np.empty(0, dtype=np.float32)
        lo = max(self.base_sample, int(start_sample))
        hi = min(self.base_sample + self._total, int(end_sample))
        if hi <= lo:
            return np.empty(0, dtype=np.float32)
        rel_lo = lo - self.base_sample
        rel_hi = hi - self.base_sample
        parts = []
        cursor = 0
        for ch in self._chunks:
            ch_len = len(ch)
            ch_end = cursor + ch_len
            if ch_end > rel_lo and cursor < rel_hi:
                s = max(0, rel_lo - cursor)
                e = min(ch_len, rel_hi - cursor)
                parts.append(ch[s:e])
            cursor = ch_end
            if cursor >= rel_hi:
                break
        if not parts:
            return np.empty(0, dtype=np.float32)
        if len(parts) == 1:
            return parts[0].copy()
        return np.concatenate(parts).astype(np.float32, copy=False)

    def clear(self):
        self._chunks.clear()
        self._total = 0


class NeuralVadSession(BaseVadSession):
    """基于 `sherpa_onnx.VoiceActivityDetector`（Silero / TEN）的会话封装。"""

    is_neural = True

    def __init__(self, detector, settings, release_cb=None):
        self._vad = detector
        self._settings = settings
        self._release_cb = release_cb
        self._closed = False
        self.backend_name = settings.engine
        self._window_size = SILERO_WINDOW_SIZE if settings.engine == "silero" else TEN_WINDOW_SIZE
        self._sample_rate = int(settings.sample_rate)
        self._onset_pad_samples = max(0, int(round(settings.onset_padding_seconds * self._sample_rate)))
        self._hard_cut_samples = int(
            round((settings.max_segment_seconds + HARD_CUT_GRACE_SECONDS) * self._sample_rate)
        )
        # 仅当活跃语段累计采样接近硬切门槛时才抽查一次 current_segment，避免每窗 pybind11 O(N^2) 拷贝
        self._hard_cut_check_threshold = max(
            0,
            self._hard_cut_samples
            - int(round(settings.min_speech_seconds * self._sample_rate))
            - self._window_size * 4,
        )
        self._rem = np.empty(0, dtype=np.float32)
        self._ring = _PreRollRing(int(round(PRE_ROLL_SECONDS * self._sample_rate)))
        self._first_segment_pending = True
        self._first_onset_frozen = False
        self._first_onset_prefix = None
        self._speech_active = False
        self._active_speech_samples = 0
        self._fed_windows = 0
        self._flushed = False

    @property
    def is_speech_active(self):
        return self._speech_active

    def _freeze_first_onset(self, seg_start):
        if self._first_onset_frozen or not self._first_segment_pending:
            return
        self._first_onset_frozen = True
        if self._onset_pad_samples > 0 and seg_start is not None and seg_start > 0:
            want_from = max(0, int(seg_start) - self._onset_pad_samples)
            prefix = self._ring.slice_range(want_from, int(seg_start))
            self._first_onset_prefix = prefix if prefix.size > 0 else None
        else:
            self._first_onset_prefix = None
        self._ring.clear()

    def _drain_completed(self):
        """在临界区内把已就绪片段立即深拷贝为 ndarray 并弹出。"""
        out = []
        vad = self._vad
        if vad is None:
            return out
        while not vad.empty():
            seg = vad.front
            seg_start = int(seg.start)
            arr = np.array(seg.samples, dtype=np.float32, copy=True)
            vad.pop()
            if arr.size == 0:
                continue
            if self._first_segment_pending:
                if not self._first_onset_frozen:
                    self._freeze_first_onset(seg_start)
                if self._first_onset_prefix is not None and self._first_onset_prefix.size > 0:
                    arr = np.concatenate([self._first_onset_prefix, arr])
                self._first_segment_pending = False
                self._first_onset_prefix = None
                self._ring.clear()
            out.append(arr)
        return out

    def _step_window(self, win):
        """严格按原生单窗步长送入底层检测器。"""
        vad = self._vad
        if vad is None:
            return []
        if self._first_segment_pending and not self._first_onset_frozen:
            self._ring.append(win)
        vad.accept_waveform(win)
        self._fed_windows += 1

        completed = []
        if self._first_segment_pending and not self._first_onset_frozen:
            if not vad.empty():
                self._freeze_first_onset(int(vad.front.start))
            elif vad.is_speech_detected():
                cs = vad.current_segment
                if cs is not None and int(cs.start) >= 0:
                    self._freeze_first_onset(int(cs.start))

        drained = self._drain_completed()
        if drained:
            completed.extend(drained)
            self._active_speech_samples = 0

        # 硬切上限保护：用轻量整型计数器追踪活跃语音长度，逼近门槛时才抽查 current_segment
        if vad.is_speech_detected():
            self._active_speech_samples += len(win)
            if self._active_speech_samples >= self._hard_cut_check_threshold:
                cs = vad.current_segment
                if cs is not None and len(cs.samples) >= self._hard_cut_samples:
                    vad.flush()
                    completed.extend(self._drain_completed())
                    vad.reset()
                    self._active_speech_samples = 0
                    self._first_segment_pending = False
                    self._first_onset_frozen = True
                    self._first_onset_prefix = None
                    self._ring.clear()
        else:
            self._active_speech_samples = 0

        self._speech_active = bool(vad.is_speech_detected())
        return completed

    def accept_samples(self, samples):
        if self._closed or self._vad is None or samples is None or len(samples) == 0:
            return []
        arr = np.asarray(samples, dtype=np.float32).reshape(-1)
        if self._rem.size > 0:
            arr = np.concatenate([self._rem, arr])
            self._rem = np.empty(0, dtype=np.float32)

        completed = []
        w = self._window_size
        n = len(arr)
        off = 0
        while off + w <= n:
            completed.extend(self._step_window(arr[off : off + w]))
            off += w
        if off < n:
            self._rem = arr[off:].copy()
        return completed

    def current_speech_samples(self):
        if self._closed or self._vad is None or not self._vad.is_speech_detected():
            return None
        cs = self._vad.current_segment
        if cs is None or not cs.samples:
            return None
        arr = np.array(cs.samples, dtype=np.float32, copy=True)
        if arr.size == 0:
            return None
        if (
            self._first_segment_pending
            and self._first_onset_prefix is not None
            and self._first_onset_prefix.size > 0
        ):
            return np.concatenate([self._first_onset_prefix, arr])
        return arr

    def flush(self):
        if self._closed or self._flushed or self._vad is None:
            return []
        self._flushed = True
        completed = []
        if self._rem.size > 0:
            pad_len = self._window_size - self._rem.size
            win = np.pad(self._rem, (0, pad_len), mode="constant")
            self._rem = np.empty(0, dtype=np.float32)
            completed.extend(self._step_window(win))
        if self._fed_windows > 0:
            # 冲刷 Silero/TEN 尾部前瞻窗（160ms = 5 窗），避免句尾轻声字或快说单字立松手时被截断
            trail_wins = max(1, int(round(0.160 * self._sample_rate / self._window_size)))
            zeros = np.zeros(self._window_size, dtype=np.float32)
            for _ in range(trail_wins):
                completed.extend(self._step_window(zeros))
        self._vad.flush()
        completed.extend(self._drain_completed())
        self._speech_active = False
        self._active_speech_samples = 0
        self._ring.clear()
        self._first_onset_prefix = None
        return completed

    def close(self):
        if self._closed:
            return
        self._closed = True
        self._speech_active = False
        self._ring.clear()
        self._rem = np.empty(0, dtype=np.float32)
        self._first_onset_prefix = None
        vad = self._vad
        self._vad = None
        if vad is not None and self._release_cb is not None:
            self._release_cb(vad)


class RmsVadSession(BaseVadSession):
    """能量阈值 RMS VAD 兜底后端（实现与神经 VAD 完全一致的会话接口）。"""

    backend_name = "rms"
    is_neural = False

    def __init__(self, settings):
        self._settings = settings
        self._sample_rate = int(settings.sample_rate)
        self._frame_len = max(1, int(round(self._sample_rate * RMS_FRAME_SECONDS)))
        self._pad_samples = max(0, int(round(self._sample_rate * settings.segment_padding)))
        self._min_seg_samples = int(round(self._sample_rate * settings.min_segment))
        self._max_seg_samples = int(round(self._sample_rate * settings.max_segment_seconds))
        self._vad_floor = float(settings.vad_floor)
        self._min_silence = float(settings.min_silence_seconds)

        # 初值从 vad_floor 起步（不再硬编码 0.01 抬高首字门槛）
        self._noise_rms = self._vad_floor
        self._rem = np.empty(0, dtype=np.float32)
        self._pre_ring = _PreRollRing(self._pad_samples + self._frame_len * 16)
        self._seg_chunks = []
        self._seg_samples = 0
        self._lead_chunks = []
        self._speech_frames = 0
        self._speaking = False
        self._trailing = 0.0
        self._closed = False
        self._flushed = False

    @property
    def is_speech_active(self):
        return self._speaking

    def _emit_segment(self):
        if not self._seg_chunks:
            self._reset_seg()
            return None
        arr = np.concatenate(self._seg_chunks).astype(np.float32, copy=False)
        self._reset_seg()
        if len(arr) < self._min_seg_samples:
            return None
        return arr

    def _reset_seg(self):
        self._seg_chunks = []
        self._seg_samples = 0
        self._lead_chunks = []
        self._speech_frames = 0
        self._speaking = False
        self._trailing = 0.0

    def _step_frame(self, frame):
        rms = float(np.sqrt(np.mean(frame * frame))) if len(frame) else 0.0
        thr = max(self._noise_rms * 2.2, self._vad_floor)
        is_speech = rms > thr
        if not is_speech:
            self._noise_rms = 0.95 * self._noise_rms + 0.05 * rms

        if not self._speaking:
            if is_speech:
                self._lead_chunks.append(frame.copy())
                self._speech_frames += 1
                if self._speech_frames * RMS_FRAME_SECONDS >= RMS_START_DEBOUNCE:
                    # 取前导 padding + 已缓存起音帧
                    lead_total = sum(len(c) for c in self._lead_chunks)
                    # 当前帧尚未追加入 _pre_ring，故环内仅包含此前 lead_total - len(frame) 个采样
                    in_ring_lead = max(0, lead_total - len(frame))
                    ring_end = self._pre_ring.base_sample + self._pre_ring._total
                    pad_end = max(self._pre_ring.base_sample, ring_end - in_ring_lead)
                    pad_start = max(self._pre_ring.base_sample, pad_end - self._pad_samples)
                    pad = self._pre_ring.slice_range(pad_start, pad_end)
                    self._seg_chunks = ([pad] if pad.size > 0 else []) + self._lead_chunks
                    self._seg_samples = sum(len(c) for c in self._seg_chunks)
                    self._lead_chunks = []
                    self._speaking = True
                    self._trailing = 0.0
            else:
                self._lead_chunks = []
                self._speech_frames = 0
            self._pre_ring.append(frame)
            return None

        # speaking
        self._seg_chunks.append(frame.copy())
        self._seg_samples += len(frame)
        self._pre_ring.append(frame)

        if self._seg_samples >= self._max_seg_samples:
            return self._emit_segment()

        if is_speech:
            self._trailing = 0.0
        else:
            self._trailing += len(frame) / self._sample_rate
            if self._trailing >= self._min_silence:
                return self._emit_segment()
        return None

    def accept_samples(self, samples):
        if self._closed or samples is None or len(samples) == 0:
            return []
        arr = np.asarray(samples, dtype=np.float32).reshape(-1)
        if self._rem.size > 0:
            arr = np.concatenate([self._rem, arr])
            self._rem = np.empty(0, dtype=np.float32)

        completed = []
        f = self._frame_len
        n = len(arr)
        off = 0
        while off + f <= n:
            seg = self._step_frame(arr[off : off + f])
            if seg is not None:
                completed.append(seg)
            off += f
        if off < n:
            self._rem = arr[off:].copy()
        return completed

    def current_speech_samples(self):
        if self._closed or not self._speaking or not self._seg_chunks:
            return None
        return np.concatenate(self._seg_chunks).astype(np.float32, copy=True)

    def flush(self):
        if self._closed or self._flushed:
            return []
        self._flushed = True
        completed = []
        if self._rem.size > 0:
            seg = self._step_frame(self._rem)
            self._rem = np.empty(0, dtype=np.float32)
            if seg is not None:
                completed.append(seg)
        if self._speaking:
            seg = self._emit_segment()
            if seg is not None:
                completed.append(seg)
        else:
            self._reset_seg()
        return completed

    def close(self):
        self._closed = True
        self._reset_seg()
        self._pre_ring.clear()
        self._rem = np.empty(0, dtype=np.float32)


class VadRuntime:
    """线程安全的 VAD 运行时与预热池：支持启动校验、热复用与一次性降级告警。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._settings = None
        self._sherpa_cfg = None
        self._buffer_seconds = 60.0
        self._pool = []
        self.active_engine = "rms"
        self.model_path = None
        self.fallback_reason = None
        self._pending_fallback_notice = None

    def _initialize_locked(self, settings, log=None):
        """须持 self._lock 调用：按配置校验并预热 VAD，失败自动降级 RMS。"""
        self._settings = settings
        self._sherpa_cfg = None
        self._pool.clear()
        self.model_path = None
        self.fallback_reason = None
        self._pending_fallback_notice = None

        if settings.engine == "rms":
            self.active_engine = "rms"
            return self

        model_path, is_bundled = resolve_vad_model_path(settings.engine, settings.model_path)
        ok, reason = validate_vad_asset(settings.engine, model_path, is_bundled)
        if not ok:
            self._record_fallback(settings.engine, reason, log)
            return self

        try:
            import sherpa_onnx

            cfg = build_sherpa_vad_config(settings, model_path)
            buf_sec = max(
                60.0,
                float(settings.max_segment_seconds)
                + float(settings.min_silence_seconds)
                + HARD_CUT_GRACE_SECONDS
                + 5.0,
            )
            detector = sherpa_onnx.VoiceActivityDetector(cfg, buffer_size_in_seconds=buf_sec)
        except Exception as exc:
            self._record_fallback(settings.engine, str(exc), log)
            return self

        self._sherpa_cfg = cfg
        self._buffer_seconds = buf_sec
        self._pool = [detector]
        self.active_engine = settings.engine
        self.model_path = str(model_path)
        if log:
            log("VAD initialized: %s (%s)" % (self.active_engine, model_path.name))
        return self

    def initialize(self, settings, log=None):
        """按配置校验并预热 VAD；神经后端校验/构造失败时自动安全降级为 RMS。"""
        with self._lock:
            return self._initialize_locked(settings, log=log)

    def _record_fallback(self, requested_engine, reason, log=None):
        msg = f"{requested_engine} unavailable ({reason}); falling back to RMS"
        self.active_engine = "rms"
        self.fallback_reason = msg
        self._pending_fallback_notice = msg
        if log:
            log("VAD warning: %s" % msg)

    def consume_fallback_reason(self):
        """消费一次性降级原因（仅返回一次，供启动期弹单次托盘提示）。"""
        with self._lock:
            reason = self._pending_fallback_notice
            self._pending_fallback_notice = None
            return reason

    def ensure_initialized(self, settings, log=None):
        with self._lock:
            if self._settings != settings:
                self._initialize_locked(settings, log=log)
        return self

    def _release_detector(self, detector, settings_snapshot):
        try:
            detector.reset()
        except Exception:
            return
        with self._lock:
            if self._settings == settings_snapshot and len(self._pool) < 1:
                self._pool.append(detector)

    def create_session(self, settings, log=None):
        """为一次听写会话分配独占 VAD 实例（同锁校验并绑定一致配置快照，零竞态）。"""
        with self._lock:
            if self._settings != settings:
                self._initialize_locked(settings, log=log)
            used_settings = self._settings
            if self.active_engine == "rms" or self._sherpa_cfg is None:
                return RmsVadSession(used_settings)
            if self._pool:
                det = self._pool.pop()
                try:
                    det.reset()
                    return NeuralVadSession(
                        det,
                        used_settings,
                        release_cb=lambda d, s=used_settings: self._release_detector(d, s),
                    )
                except Exception as exc:
                    self._record_fallback(used_settings.engine, f"reset failed: {exc}", log)
                    return RmsVadSession(used_settings)
            cfg = self._sherpa_cfg
            buf_sec = self._buffer_seconds

        # 并发重叠会话（如旧会话取消尚未退出）：新建独立实例避免共享 C++ 检测器
        try:
            import sherpa_onnx

            det = sherpa_onnx.VoiceActivityDetector(cfg, buffer_size_in_seconds=buf_sec)
            return NeuralVadSession(
                det,
                used_settings,
                release_cb=lambda d, s=used_settings: self._release_detector(d, s),
            )
        except Exception as exc:
            with self._lock:
                self._record_fallback(used_settings.engine, f"detector spawn failed: {exc}", log)
            return RmsVadSession(used_settings)
