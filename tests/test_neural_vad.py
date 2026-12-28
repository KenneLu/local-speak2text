# -*- coding: utf-8 -*-
"""神经 VAD、流水线五项缺陷根治、逐字段配置与轻量接线全量隔离单测。"""
import json
import os
import queue
import subprocess
import sys
import threading
import time
import types
import wave
from pathlib import Path

import numpy as np

from _cleanup import rmtree_cleanup, scratch_dir  # noqa: E402

_TMP = scratch_dir("l-s2t-nvad-")
os.environ["LOCAL_SPEAK2TEXT_DATA_DIR"] = _TMP
os.environ["LOCAL_SPEAK2TEXT_CONFIG"] = str(Path(_TMP) / "nested-cfg" / "config.json")

_REPO = Path(__file__).resolve().parents[1]
_SRC = _REPO / "src"
sys.path.insert(0, str(_SRC))

import main as M  # noqa: E402
import pipeline as P  # noqa: E402
import vad as V  # noqa: E402
from template import i18n  # noqa: E402
from template.appconfig import APP_ID  # noqa: E402

i18n.init("zh")
FAILS = []


def check(name, ok, detail=""):
    print(("  ok  " if ok else "  FAIL") + " " + name + ("  " + str(detail) if detail else ""),
          flush=True)
    if not ok:
        FAILS.append(name)


# ---------- 1. join_segments & needs_segment_space 唯一段间拼接规则 ----------
check("1a CJK direct concat without extra spaces",
      P.join_segments(["你好，", "世界。"]) == "你好，世界。"
      and P.join_segments(["今天", "天气", "不错"]) == "今天天气不错")
check("1b ASCII alnum + alnum and western punct + alnum insert single space",
      P.join_segments(["Hello", "world"]) == "Hello world"
      and P.join_segments(["Hello,", "world!"]) == "Hello, world!"
      and P.join_segments(["Python 3", "13"]) == "Python 3 13")
check("1c mixed CJK/ASCII boundary stays natural without unwanted spaces",
      P.join_segments(["我用", "VS Code", "写代码"]) == "我用VS Code写代码"
      and P.join_segments(["Hello.", "你好"]) == "Hello.你好"
      and P.join_segments(["", "  ", "有效文本", ""]) == "有效文本")


# ---------- 2. load_config 逐字段容错/钳位 + 老配置无缝迁移 + describe_model_resolution APP_ID ----------
_CFG_PATH = Path(P.CONFIG_PATH)
_CFG_PATH.parent.mkdir(parents=True, exist_ok=True)
_CUSTOM_MODEL = Path(_TMP) / "valid-model-dir"
_CUSTOM_MODEL.mkdir(parents=True, exist_ok=True)

_ORIG_MODEL_DIR = P.MODEL_DIR
try:
    # 2a. 老配置缺省 VAD 键 -> 无感走 Silero 默认，不改写磁盘文件
    legacy = {"auto_gain": False, "model_dir": str(_CUSTOM_MODEL)}
    _CFG_PATH.write_text(json.dumps(legacy, ensure_ascii=False, indent=2), encoding="utf-8")
    warns = []
    P.load_config(log=warns.append)
    check("2a legacy config defaults to Silero neural VAD without rewriting disk file",
          P.VAD_ENGINE == "silero"
          and P.VAD_THRESHOLD == 0.35
          and P.MIN_SILENCE_SECONDS == 0.95
          and P.MIN_SPEECH_SECONDS == 0.18
          and P.VAD_ONSET_PADDING_SECONDS == 0.3
          and P.MAX_SEGMENT_SECONDS == 30.0
          and P.ASR_LANGUAGE == "zh"
          and P.AUTO_GAIN is False
          and P.MIC_GAIN_DB == 0
          and P.MODEL_DIR == str(_CUSTOM_MODEL)
          and not warns
          and json.loads(_CFG_PATH.read_text(encoding="utf-8")) == legacy,
          repr(warns))

    # 2b. 单字段非法值告警并钳位/回退，绝不丢弃已配置的 model_dir
    mixed_bad = {
        "model_dir": str(_CUSTOM_MODEL),
        "vad_engine": "unknown_engine",
        "vad_threshold": "not-a-float",
        "min_silence_seconds": 99.0,
        "min_speech_seconds": -1.0,
        "vad_onset_padding_seconds": float("nan"),
        "max_segment_seconds": 120.0,
        "num_threads": True,
        "asr_language": "klingon",
    }
    # json 不允许 NaN 标准值，以字符串 "nan" 模拟非法浮点
    mixed_bad["vad_onset_padding_seconds"] = "nan"
    _CFG_PATH.write_text(json.dumps(mixed_bad), encoding="utf-8")
    warns.clear()
    P.load_config(log=warns.append)
    check("2b bad single fields warn & clamp/fallback WITHOUT losing valid model_dir",
          P.MODEL_DIR == str(_CUSTOM_MODEL)
          and P.VAD_ENGINE == "silero"
          and P.VAD_THRESHOLD == 0.35
          and P.MIN_SILENCE_SECONDS == 5.0
          and P.MIN_SPEECH_SECONDS == 0.05
          and P.VAD_ONSET_PADDING_SECONDS == 0.3
          and P.MAX_SEGMENT_SECONDS == 60.0
          and P.NUM_THREADS_CFG == P.NUM_THREADS
          and P.ASR_LANGUAGE == "zh"
          and len(warns) >= 8,
          f"model={P.MODEL_DIR} warns={len(warns)}")

    # 2c. describe_model_resolution live_config 必须锚定 APP_ID，不受嵌套 CONFIG_PATH 干扰
    res = P.describe_model_resolution()
    live_p = Path(res["live_config"])
    check("2c describe_model_resolution live_config uses APP_ID (not nested-cfg)",
          live_p.parent.name == APP_ID and live_p.name == "config.json",
          str(live_p))
finally:
    _CFG_PATH.write_text(json.dumps({"auto_gain": True, "vad_engine": "silero"}), encoding="utf-8")
    P.load_config()
    P.MODEL_DIR = _ORIG_MODEL_DIR


# ---------- 3. open_mic_stream -1 / 越界 default.device[0] 守卫 ----------
_fake_sd = types.ModuleType("sounddevice")
_opened_kw = []


class _FakeWasapiSettings:
    def __init__(self, **kw):
        self.kw = kw


class _FakeInputStream:
    def __init__(self, **kw):
        _opened_kw.append(kw)


class _NoLenInputOutputPair:
    """精确复刻真实 sounddevice._InputOutputPair：支持 [0] 下标但没有 __len__。"""

    def __init__(self, inp, outp):
        self._pair = (inp, outp)

    def __getitem__(self, idx):
        return self._pair[idx]


_fake_sd.WasapiSettings = _FakeWasapiSettings
_fake_sd.InputStream = _FakeInputStream
_fake_sd.query_devices = lambda: [
    {"name": "Mic A", "max_input_channels": 1, "hostapi": 0},
    {"name": "Tail Trap Device", "max_input_channels": 1, "hostapi": 1},
]
_fake_sd.query_hostapis = lambda: [{"name": "Windows WASAPI"}, {"name": "MME"}]
_saved_sd = sys.modules.get("sounddevice")
sys.modules["sounddevice"] = _fake_sd
try:
    for label, bad_default in (
        ("valid 0 (no __len__)", _NoLenInputOutputPair(0, 1)),
        ("-1 (no __len__)", _NoLenInputOutputPair(-1, -1)),
        ("out-of-range (no __len__)", _NoLenInputOutputPair(999, 0)),
        ("None (no __len__)", _NoLenInputOutputPair(None, None)),
    ):
        _opened_kw.clear()
        _fake_sd.default = types.SimpleNamespace(device=bad_default)
        st = P.open_mic_stream(lambda *a: None)
        # 严禁调用 len(sd.default.device)，且严禁把 -1 当负索引命中 devices[-1]
        used_devs = [k.get("device") for k in _opened_kw]
        check(f"3 open_mic_stream guards default_in={label} safely",
              st is not None and -1 not in used_devs and 999 not in used_devs,
              f"used_devs={used_devs}")
finally:
    if _saved_sd is None:
        sys.modules.pop("sounddevice", None)
    else:
        sys.modules["sounddevice"] = _saved_sd


# ---------- 4. 防 _Exit(-1) 前置校验 + 一次性降级告警 ----------
_bad_dir = Path(_TMP) / "bad-vad"
_bad_dir.mkdir(parents=True, exist_ok=True)
_garbage = _bad_dir / "garbage.onnx"
_garbage.write_bytes(b"<html>404 Not Found</html>" * 200)
_tiny = _bad_dir / "tiny.onnx"
_tiny.write_bytes(b"\x08\x07")
_missing = _bad_dir / "does_not_exist.onnx"

for label, eng, path in (
    ("missing silero", "silero", str(_missing)),
    ("corrupt garbage onnx", "silero", str(_garbage)),
    ("tiny truncated onnx", "silero", str(_tiny)),
    ("missing ten", "ten", str(_missing)),
):
    rt = V.VadRuntime()
    logs = []
    rt.initialize(V.VadSettings(engine=eng, model_path=path), log=logs.append)
    fb1 = rt.consume_fallback_reason()
    fb2 = rt.consume_fallback_reason()
    check(f"4 pre-validation intercepts {label} in Python & emits one-shot fallback notice",
          rt.active_engine == "rms" and bool(fb1) and fb2 is None,
          f"active={rt.active_engine} fb1={fb1!r}")

# 伪造同体积错误 SHA-256 的内置 silero 校验拦截
_wrong_sha = _bad_dir / "silero_vad.onnx"
_wrong_sha.write_bytes(b"\x00" * V.SILERO_EXPECTED_BYTES)
ok_sha, why_sha = V.validate_vad_asset("silero", _wrong_sha, is_bundled=True)
check("4 bundled silero SHA-256 mismatch blocked before C++ load",
      ok_sha is False and "sha256" in why_sha, why_sha)

# 构造合法但非 VAD 签名的最小 ONNX ModelProto（ir_version=8 + graph(in=["foo"], out=["bar"]) + pad > 1KB）
def _pb_varint(n):
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)

def _pb_ld(fn, payload):
    return _pb_varint((fn << 3) | 2) + _pb_varint(len(payload)) + payload

_fake_graph = (
    _pb_ld(11, _pb_ld(1, b"foo"))
    + _pb_ld(12, _pb_ld(1, b"bar"))
    + _pb_ld(2, b"x" * 1200)  # GraphProto.name 填充至 >= 1KB
)
_valid_non_vad_onnx = _bad_dir / "non_vad_valid.onnx"
_valid_non_vad_onnx.write_bytes(
    _pb_varint((1 << 3) | 0) + _pb_varint(8) + _pb_ld(7, _fake_graph)
)

# 在真实子进程里验证错配合法 ONNX 均在 Python 层拦下并降级 RMS，绝不触发 C++ _Exit(-1)
_bundled_silero = _REPO / "resources" / "vad" / "silero_vad.onnx"
_mismatch_cases = [
    ("silero<-non_vad_onnx", "silero", str(_valid_non_vad_onnx)),
    ("ten<-non_vad_onnx", "ten", str(_valid_non_vad_onnx)),
]
if _bundled_silero.is_file():
    _mismatch_cases.append(("ten<-silero_vad.onnx", "ten", str(_bundled_silero)))
_qwen_fe = _REPO / "asr-modules" / "qwen3-asr-0.6B" / "conv_frontend.onnx"
if _qwen_fe.is_file():
    _mismatch_cases.append(("silero<-conv_frontend.onnx", "silero", str(_qwen_fe)))
    _mismatch_cases.append(("ten<-conv_frontend.onnx", "ten", str(_qwen_fe)))

_sub_env = dict(os.environ)
_sub_env["PYTHONPATH"] = str(_SRC)
for label, eng, mpath in _mismatch_cases:
    _code = (
        "import sys, vad; "
        f"rt = vad.VadRuntime().initialize(vad.VadSettings(engine={eng!r}, model_path={mpath!r})); "
        "assert rt.active_engine == 'rms' and rt.fallback_reason, (rt.active_engine, rt.fallback_reason); "
        "print('SAFE_FALLBACK:', rt.fallback_reason)"
    )
    proc = subprocess.run(
        [sys.executable, "-c", _code],
        env=_sub_env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    check(f"4 subprocess anti-_Exit(-1) blocks {label} -> RMS fallback",
          proc.returncode == 0 and "SAFE_FALLBACK:" in proc.stdout,
          f"rc={proc.returncode} out={proc.stdout.strip()!r} err={proc.stderr.strip()!r}")

# resolve_vad_model_path("ten") 识别官方连字符文件名 ten-vad.onnx
_orig_app_dir = V.APP_DIR
_ten_app = Path(_TMP) / "ten-app-root"
_ten_vad_dir = _ten_app / "resources" / "vad"
_ten_vad_dir.mkdir(parents=True, exist_ok=True)
(_ten_vad_dir / "ten-vad.onnx").write_bytes(b"stub")
try:
    V.APP_DIR = _ten_app
    tp, is_b = V.resolve_vad_model_path("ten")
    check("4 resolve_vad_model_path('ten') finds official hyphenated ten-vad.onnx",
          is_b is True and tp.name == "ten-vad.onnx" and tp.is_file(), str(tp))
finally:
    V.APP_DIR = _orig_app_dir

# 显式选择 engine='rms' 不触发降级告警
rt_rms = V.VadRuntime()
rt_rms.initialize(V.VadSettings(engine="rms"))
check("4 explicit engine='rms' produces no fallback warning",
      rt_rms.active_engine == "rms" and rt_rms.consume_fallback_reason() is None)

# RmsVadSession.flush() 幂等性
rms_s = V.RmsVadSession(V.VadSettings(engine="rms"))
rms_s.accept_samples(np.full(int(16000 * 0.6), 0.2, dtype=np.float32))
rms_f1 = rms_s.flush()
rms_f2 = rms_s.flush()
rms_s.close()
check("4 RmsVadSession.flush() is idempotent on repeated calls",
      len(rms_f1) == 1 and rms_f2 == [], f"f1={len(rms_f1)} f2={len(rms_f2)}")


# ---------- 5. 2.0 秒定长预录环 _PreRollRing 精确基址切片 ----------
ring = V._PreRollRing(32000)
for blk in range(0, 80000, 512):
    arr = np.arange(blk, blk + 512, dtype=np.float32)
    ring.append(arr)
sl = ring.slice_range(75000, 79800)
check("5 2.0s pre-roll ring caps memory and preserves exact global sample indices",
      ring._total <= 32768
      and len(sl) == 4800
      and float(sl[0]) == 75000.0
      and float(sl[-1]) == 79799.0,
      f"total={ring._total} base={ring.base_sample} len={len(sl)}")
ring.clear()
check("5 pre-roll ring clears completely on release", ring._total == 0)


# ---------- 6. 模拟 VAD 全链路流水线缺陷根治验证（CI 与本机完全一致） ----------
class _MockStreamingVad(V.BaseVadSession):
    """可控模拟 VAD：记录喂料总量与 flush 顺序，支持多拍预览与异常注入。"""

    backend_name = "mock_neural"
    is_neural = True

    def __init__(self, fail_on_accept=False):
        self.fail_on_accept = fail_on_accept
        self.received = 0
        self.flushed_at_received = None
        self.closed = False
        self._buf = []
        self._active = False

    @property
    def is_speech_active(self):
        return self._active

    def accept_samples(self, samples):
        if self.fail_on_accept:
            raise RuntimeError("vad exploded mid-stream")
        arr = np.asarray(samples, dtype=np.float32)
        self.received += len(arr)
        self._buf.append(arr.copy())
        self._active = True
        return []

    def current_speech_samples(self):
        if not self._active or not self._buf:
            return None
        return np.concatenate(self._buf)

    def flush(self):
        self.flushed_at_received = self.received
        self._active = False
        if not self._buf:
            return []
        seg = np.concatenate(self._buf)
        self._buf.clear()
        return [seg]

    def close(self):
        self.closed = True


# 6a. partial_pending 正确复位 -> 单段内连续多拍 live 刷新（含慢模型自适应退避 + 零空串 live）
class _TimedStubEngine:
    def __init__(self, delay_s=0.02):
        self.delay_s = delay_s
        self.calls = 0

    def recognize(self, samples):
        self.calls += 1
        time.sleep(self.delay_s)
        return f"beat{self.calls}({len(samples)})"


_orig_first = P.FIRST_PARTIAL_INTERVAL
_orig_part = P.PARTIAL_INTERVAL
_orig_fac = P.PARTIAL_ADAPTIVE_FACTOR
try:
    P.FIRST_PARTIAL_INTERVAL = 0.06
    P.PARTIAL_INTERVAL = 0.08
    P.PARTIAL_ADAPTIVE_FACTOR = 2.0

    q_multi = queue.Queue()
    mvad = _MockStreamingVad()
    eng_m = _TimedStubEngine(delay_s=0.015)
    pipe_m = P.Pipeline(eng_m, q_multi, vad_session=mvad)
    assert pipe_m.start("hold", use_audio=False)
    for _ in range(5):
        pipe_m.add_samples(np.ones(3200, dtype=np.float32) * 0.1)
        time.sleep(0.10)
    # 收尾前再塞一段尾音后立即 finish，检验尾音 100% 排空再 flush
    pipe_m.add_samples(np.ones(1600, dtype=np.float32) * 0.1)
    pipe_m.finish(cancel=False)
    pipe_m.vad_thread.join(timeout=3.0)
    pipe_m.recog_thread.join(timeout=3.0)

    evs_m = []
    while not q_multi.empty():
        evs_m.append(q_multi.get_nowait())
    lives_m = [e for e in evs_m if e[0] == "live"]
    commits_m = [e for e in evs_m if e[0] == "commit"]
    speech_m = [e for e in evs_m if e[0] == "speech_detected"]
    recog_m = [e for e in evs_m if e[0] == "recognizing"]
    fin_m = [e for e in evs_m if e[0] == "finish"]
    check("6a partial_pending resets -> multiple live refreshes in single segment + speech_detected",
          len(speech_m) == 1
          and len(lives_m) >= 3
          and all(e[2] != "" for e in lives_m)
          and len(commits_m) == 1
          and len(recog_m) == 1
          and fin_m == [("finish", False)],
          f"speech={len(speech_m)} lives={len(lives_m)} commits={len(commits_m)} fin={fin_m}")
    check("6a _vad_loop drains ALL trailing samples before vad.flush() (0 tail drop)",
          mvad.flushed_at_received == 5 * 3200 + 1600 and mvad.closed is True,
          f"flushed_at={mvad.flushed_at_received} expected={5 * 3200 + 1600}")

    # 6b. 慢模型自适应退避验证（decode 0.10s * 2.5 = 0.25s > PARTIAL_INTERVAL 0.08s）
    P.PARTIAL_ADAPTIVE_FACTOR = 2.5
    q_slow = queue.Queue()
    mvad_s = _MockStreamingVad()
    eng_s = _TimedStubEngine(delay_s=0.10)
    pipe_s = P.Pipeline(eng_s, q_slow, vad_session=mvad_s)
    assert pipe_s.start("hold", use_audio=False)
    for _ in range(5):
        pipe_s.add_samples(np.ones(3200, dtype=np.float32) * 0.1)
        time.sleep(0.08)
    pipe_s.finish(cancel=False)
    pipe_s.vad_thread.join(timeout=3.0)
    pipe_s.recog_thread.join(timeout=3.0)
    evs_s = []
    while not q_slow.empty():
        evs_s.append(q_slow.get_nowait())
    lives_s = [e for e in evs_s if e[0] == "live"]
    check("6b slow-model adaptive backoff prevents partial pileup",
          1 <= len(lives_s) <= 2, f"slow lives={len(lives_s)}")

    # 6b2. 超慢模型（>= 0.8s，如 FireRedASR2-AED / Whisper）首拍退避至 min(2.5, 1.5x)，续拍 3.5x
    P.FIRST_PARTIAL_INTERVAL = 0.7
    P.PARTIAL_INTERVAL = 1.0
    P.PARTIAL_ADAPTIVE_FACTOR = 2.5
    p_slow_chk = P.Pipeline(object(), queue.Queue())
    s_chk = P.DictationSession("hold")
    s_chk.active_seg_id = 1
    s_chk.last_decode_s = 1.2
    s_chk.last_partial = 100.0
    s_chk.partial_count_in_seg = 0
    mv_chk = _MockStreamingVad()
    mv_chk.accept_samples(np.ones(4800, dtype=np.float32) * 0.1)
    # 1.2 * 1.5 = 1.8s -> 1.0s 时不应触发首拍，2.0s 时才触发
    p_slow_chk._maybe_schedule_partial(s_chk, mv_chk, 101.0)
    first_blocked = (s_chk.partial_count_in_seg == 0)
    p_slow_chk._maybe_schedule_partial(s_chk, mv_chk, 102.0)
    first_fired = (s_chk.partial_count_in_seg == 1)
    s_chk.partial_pending = False
    mv_chk.accept_samples(np.ones(4800, dtype=np.float32) * 0.1)
    # 续拍 1.2 * 3.5 = 4.2s -> +3.0s 拦截，+4.5s 触发
    p_slow_chk._maybe_schedule_partial(s_chk, mv_chk, 105.0)
    second_blocked = (s_chk.partial_count_in_seg == 1)
    p_slow_chk._maybe_schedule_partial(s_chk, mv_chk, 106.5)
    second_fired = (s_chk.partial_count_in_seg == 2)
    check("6b2 slow ASR (>=0.8s) throttles first partial (1.5x cap 2.5s) & subsequent partials (3.5x)",
          first_blocked and first_fired and second_blocked and second_fired,
          repr((first_blocked, first_fired, second_blocked, second_fired)))
finally:
    P.FIRST_PARTIAL_INTERVAL = _orig_first
    P.PARTIAL_INTERVAL = _orig_part
    P.PARTIAL_ADAPTIVE_FACTOR = _orig_fac

# 6c. PriorityQueue 三元组防同优先级比较 numpy.ndarray 崩溃
pipe_pq = P.Pipeline(object(), queue.Queue())
try:
    pipe_pq._put_recog(1, 1, ("partial", 1, np.zeros(100, dtype=np.float32)))
    pipe_pq._put_recog(1, 1, ("partial", 1, np.ones(100, dtype=np.float32)))
    pipe_pq._put_recog(0, 1, ("final", 1, np.zeros(100, dtype=np.float32)))
    pipe_pq._put_recog(0, 1, ("final", 1, np.ones(100, dtype=np.float32)))
    popped = [pipe_pq.recog_q.get_nowait()[1][0] for _ in range(4)]
    pq_ok = popped == ["final", "final", "partial", "partial"]
except Exception as exc:
    pq_ok = False
    popped = repr(exc)
check("6c PriorityQueue 3-tuple never compares ndarray payloads on tie", pq_ok, repr(popped))

# 6d. _vad_loop 异常处理：发 error、关闭 VAD、唤醒 recog_thread 防挂死
q_err = queue.Queue()
mvad_err = _MockStreamingVad(fail_on_accept=True)
pipe_err = P.Pipeline(_TimedStubEngine(0.0), q_err, vad_session=mvad_err)
assert pipe_err.start("hold", use_audio=False)
pipe_err.add_samples(np.ones(1600, dtype=np.float32) * 0.1)
pipe_err.vad_thread.join(timeout=2.0)
pipe_err.recog_thread.join(timeout=2.0)
evs_err = []
while not q_err.empty():
    evs_err.append(q_err.get_nowait())
check("6d _vad_loop exception emits error, closes VAD, and exits both threads cleanly",
      not pipe_err.vad_thread.is_alive()
      and not pipe_err.recog_thread.is_alive()
      and mvad_err.closed is True
      and any(e[0] == "error" and "vad exploded" in e[1] for e in evs_err),
      repr(evs_err))


# ---------- 7. 真实内置 silero_vad.onnx 测试（本地与 CI 均实跑） ----------
rt_real = P.init_vad_runtime()
check("7a bundled silero_vad.onnx initializes and passes SHA-256",
      rt_real.active_engine == "silero" and rt_real.consume_fallback_reason() is None,
      f"engine={rt_real.active_engine} path={rt_real.model_path}")

# 7b. 纯静音 + 直流偏置 + 40ms 按键瞬态点击：零幻觉、零 recognizing 闪烁、静默收窗
q_sil = queue.Queue()
eng_sil = _TimedStubEngine(0.0)
pipe_sil = P.Pipeline(eng_sil, q_sil)
assert pipe_sil.start("hold", use_audio=False)
noise_mix = np.concatenate([
    np.zeros(16000, dtype=np.float32),
    np.full(9600, 0.2, dtype=np.float32),            # 直流偏置
    np.random.default_rng(42).normal(0, 0.002, 640).astype(np.float32),  # 40ms 轻点击
    np.zeros(8000, dtype=np.float32),
])
pipe_sil.add_samples(noise_mix)
time.sleep(0.05)
pipe_sil.finish(cancel=False)
pipe_sil.vad_thread.join(timeout=3.0)
pipe_sil.recog_thread.join(timeout=3.0)
evs_sil = []
while not q_sil.empty():
    evs_sil.append(q_sil.get_nowait())
check("7b real Silero on silence + DC + click emits zero recognition and silent finish (no recognizing flash)",
      eng_sil.calls == 0
      and not any(e[0] in ("live", "commit", "recognizing") for e in evs_sil)
      and any(e[0] == "clear_live" for e in evs_sil)
      and any(e[0] == "finish" and e[1] is False for e in evs_sil),
      f"calls={eng_sil.calls} evs={evs_sil}")

# 7c. 真实语音（asr-modules/test_zh.wav 存在时实跑：起音 0.3s 冻结、0.5s 停顿多拍不冻结、短单字保活、超长硬切）
_REAL_WAV = _REPO / "asr-modules" / "test_zh.wav"
if _REAL_WAV.is_file():
    with wave.open(str(_REAL_WAV), "rb") as wf:
        assert wf.getframerate() == 16000 and wf.getnchannels() == 1 and wf.getsampwidth() == 2
        real_speech = np.frombuffer(wf.readframes(wf.getnframes()), dtype=np.int16).astype(np.float32) / 32768.0

    # (i) 首段 0.3s 起音前缀冻结：在语音前加 1.0s 静音，检查首段 partial 与 final 均完整带上 0.3s 前缀且预录环释放
    sess_onset = rt_real.create_session(P.current_vad_settings())
    try:
        padded_onset = np.concatenate([np.zeros(16000, dtype=np.float32), real_speech])
        partial_len = 0
        ring_after_det = None
        for off in range(0, len(padded_onset), 1600):
            sess_onset.accept_samples(padded_onset[off : off + 1600])
            if sess_onset.is_speech_active and partial_len == 0:
                cur = sess_onset.current_speech_samples()
                partial_len = len(cur) if cur is not None else 0
                ring_after_det = sess_onset._ring._total
                break
        # 继续喂完并 flush
        rem_segs = sess_onset.accept_samples(padded_onset[off + 1600 :])
        rem_segs.extend(sess_onset.flush())
        # 原始 Silero 检出片段长度约 67776，加上 0.3s (4800) 起音回填应 >= 72000
        check("7c-1 real Silero freezes 0.3s onset prefix for partial+final and releases pre-roll ring",
              partial_len > 4800
              and ring_after_det == 0
              and len(rem_segs) == 1
              and len(rem_segs[0]) >= 71000
              and sess_onset._first_onset_prefix is None,
              f"partial_len={partial_len} ring_after_det={ring_after_det} final_len={[len(s) for s in rem_segs]}")
    finally:
        sess_onset.close()

    # (ii) 复现用户真机场景：句中 0.5s 短停顿（<0.7s 断句阈值）续说 -> 多拍 live 持续刷新绝不冻结
    _orig_first2 = P.FIRST_PARTIAL_INTERVAL
    _orig_part2 = P.PARTIAL_INTERVAL
    try:
        P.FIRST_PARTIAL_INTERVAL = 0.20
        P.PARTIAL_INTERVAL = 0.25
        part_a = real_speech[14000:40000]  # ~1.6s 真声
        part_b = real_speech[40000:74000]  # ~2.1s 真声
        paused_clip = np.concatenate([part_a, np.zeros(8000, dtype=np.float32), part_b])  # 0.5s 停顿

        q_p = queue.Queue()
        eng_p = _TimedStubEngine(delay_s=0.01)
        pipe_p = P.Pipeline(eng_p, q_p)
        assert pipe_p.start("hold", use_audio=False)
        for off in range(0, len(paused_clip), 1600):
            pipe_p.add_samples(paused_clip[off : off + 1600])
            time.sleep(0.03)
        pipe_p.finish(cancel=False)
        pipe_p.vad_thread.join(timeout=5.0)
        pipe_p.recog_thread.join(timeout=5.0)

        evs_p = []
        while not q_p.empty():
            evs_p.append(q_p.get_nowait())
        lives_p = [e for e in evs_p if e[0] == "live"]
        commits_p = [e for e in evs_p if e[0] == "commit"]
        check("7c-2 real Silero mid-utterance 0.5s pause refreshes live multiple times without freezing",
              len(lives_p) >= 3 and len(commits_p) == 1,
              f"lives={len(lives_p)} commits={len(commits_p)}")
    finally:
        P.FIRST_PARTIAL_INTERVAL = _orig_first2
        P.PARTIAL_INTERVAL = _orig_part2

    # (iii) 短单字（~0.35s 真声）立松手保活，不误吞
    short_word = real_speech[16000 : 16000 + 5600]  # 0.35s 真实语音
    sess_short = rt_real.create_session(P.current_vad_settings())
    try:
        s_out = sess_short.accept_samples(short_word)
        s_out.extend(sess_short.flush())
        check("7c-3 real Silero preserves short ~0.35s single-syllable utterance",
              len(s_out) == 1 and len(s_out[0]) >= 3200,
              f"segs={[len(x) for x in s_out]}")
    finally:
        sess_short.close()

    # (iv) 连续 40s 高密度人声触发显式硬切护栏 + 30s 吞吐性能回归（杜绝 14x O(N^2) current_segment 拷贝风暴）
    core = real_speech[16000:72000]
    long_30s = np.tile(core, 9)[: 16000 * 30]
    sess_perf = rt_real.create_session(P.current_vad_settings())
    try:
        t_p0 = time.perf_counter()
        for off in range(0, len(long_30s), 1600):
            sess_perf.accept_samples(long_30s[off : off + 1600])
        perf_f1 = sess_perf.flush()
        perf_f2 = sess_perf.flush()
        dt_30s = time.perf_counter() - t_p0
        check("7c-4a 30s continuous speech processes without O(N^2) current_segment storm (<2.0s) and flush is idempotent",
              dt_30s < 2.0 and len(perf_f1) >= 1 and perf_f2 == [],
              f"dt_30s={dt_30s:.3f}s f1={len(perf_f1)} f2={len(perf_f2)}")
    finally:
        sess_perf.close()

    long_40s = np.tile(core, 12)[: 16000 * 40]
    sess_hc = rt_real.create_session(P.current_vad_settings())
    try:
        hc_segs = []
        for off in range(0, len(long_40s), 1600):
            hc_segs.extend(sess_hc.accept_samples(long_40s[off : off + 1600]))
        hc_segs.extend(sess_hc.flush())
        check("7c-4b real Silero hard-cut guard splits >35s continuous speech cleanly",
              len(hc_segs) >= 2 and all(len(x) <= 16000 * 37 for x in hc_segs),
              f"seg_lens_sec={[round(len(x)/16000, 2) for x in hc_segs]}")
    finally:
        sess_hc.close()

    # (v) 70s 长静音（超 60s 底层 buffer）后开口：预录环起音回填索引零漂移
    sess_70s = rt_real.create_session(P.current_vad_settings())
    try:
        zero_blk = np.zeros(16000, dtype=np.float32)
        for _ in range(70):
            sess_70s.accept_samples(zero_blk)
        segs_70s = sess_70s.accept_samples(real_speech)
        segs_70s.extend(sess_70s.flush())
        check("7c-5 70s leading silence keeps 0.3s onset pre-roll exact with zero drift",
              len(segs_70s) == 1 and len(segs_70s[0]) >= 71000,
              f"seg_lens={[len(x) for x in segs_70s]}")
    finally:
        sess_70s.close()


# ---------- 8. Controller 轻量接线验证（speech_detected / recognizing / 纯静音静默收窗 / join_segments） ----------
class _RecOverlay:
    def __init__(self):
        self.root = types.SimpleNamespace(after=lambda *_a: None, quit=lambda: None)
        self.statuses = []
        self.texts = []
        self.visible = False

    def is_visible(self):
        return self.visible

    def show(self, _mode):
        self.visible = True

    def hide(self):
        self.visible = False

    def set_status(self, text):
        self.statuses.append(text)

    def set_text(self, committed, live):
        self.texts.append((committed, live))


ov = _RecOverlay()
ctrl = M.Controller(ov, None)
pasted = []
orig_type = M.type_text
try:
    M.type_text = lambda txt: pasted.append(txt) or True

    # 8a. 纯静音会话：finish(False) 不闪「识别中…」，clear_live 清残留，零粘贴
    ctrl.active = True
    ctrl.hold = True
    ctrl._handle(("show_ui", "hold"))
    ctrl._handle(("live", 1, "误检噪声"))
    ctrl._handle(("clear_live",))
    ctrl._handle(("finish", False))
    check("8a pure silence closes silently without recognizing flash or stale paste",
          i18n.t("status_recognizing") not in ov.statuses
          and pasted == []
          and ov.visible is False,
          f"statuses={ov.statuses} pasted={pasted}")

    # 8b. 检测到语音状态反馈 -> recognizing -> 中英拼接一致性（含前导空白 live 裁剪对齐）
    ov.statuses.clear()
    ov.texts.clear()
    pasted.clear()
    ctrl.active = True
    ctrl.hold = True
    ctrl._handle(("show_ui", "hold"))
    ctrl._handle(("speech_detected", 1))
    ctrl._handle(("commit", 1, "Hello"))
    ctrl._handle(("live", 2, " world"))
    ctrl._handle(("recognizing",))
    ctrl._handle(("commit", 2, "world"))
    ctrl._handle(("finish", False))
    hold_lbl, toggle_lbl = ctrl.hotkey_labels("zh")
    check("8b speech_detected cue, recognizing status, and English segment spacing all match",
          i18n.t("status_listening_hold_speech", hold=hold_lbl) in ov.statuses
          and i18n.t("status_recognizing") in ov.statuses
          and ("Hello", " world") in ov.texts
          and pasted == ["Hello world"],
          f"statuses={ov.statuses} texts={ov.texts} pasted={pasted}")

    # 8c. 持续模式与按住模式段间定稿均回落聆听态
    ov.statuses.clear()
    pasted.clear()
    ctrl.active = True
    ctrl.hold = False
    ctrl._handle(("show_ui", "cont"))
    ctrl._handle(("speech_detected", 1))
    ctrl._handle(("commit", 1, "第一句。"))
    check("8c continuous mode returns to listening status after segment commit",
          ov.statuses[-2] == i18n.t("status_listening_cont_speech", toggle=toggle_lbl)
          and ov.statuses[-1] == i18n.t("status_listening_cont", toggle=toggle_lbl),
          f"statuses={ov.statuses}")
    ctrl._handle(("finish", True))

    ov.statuses.clear()
    pasted.clear()
    ctrl.active = True
    ctrl.hold = True
    ctrl._handle(("show_ui", "hold"))
    ctrl._handle(("speech_detected", 1))
    ctrl._handle(("commit", 1, "第一句。"))
    check("8c hold mode also returns to listening status after segment commit",
          ov.statuses[-2] == i18n.t("status_listening_hold_speech", hold=hold_lbl)
          and ov.statuses[-1] == i18n.t("status_listening_hold", hold=hold_lbl),
          f"statuses={ov.statuses}")
    ctrl._handle(("finish", True))
finally:
    M.type_text = orig_type
    ctrl.stop_worker()


# ---------- 9. selftest 采样率校验拒绝 44100Hz WAV ----------
_bad_sr_wav = Path(_TMP) / "bad_44k.wav"
with wave.open(str(_bad_sr_wav), "wb") as wf:
    wf.setnchannels(1)
    wf.setsampwidth(2)
    wf.setframerate(44100)
    wf.writeframes(b"\x00\x00" * 4410)

try:
    P.selftest(str(_bad_sr_wav))
    sr_rejected = False
    sr_err = "no error"
except RuntimeError as exc:
    sr_rejected = "16000" in str(exc) and "44100" in str(exc)
    sr_err = str(exc)
check("9 selftest explicitly rejects non-16kHz wav", sr_rejected, sr_err)

check("temp dir cleaned up (no %TEMP% leak)", rmtree_cleanup(_TMP), str(_TMP))
print("NEURAL VAD TEST " + ("FAILED: " + ",".join(FAILS) if FAILS else "OK"), flush=True)
sys.exit(1 if FAILS else 0)
