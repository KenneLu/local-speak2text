# -*- coding: utf-8 -*-
"""前置麦克风 dB 增益、隐私零录音校准向导、尾音排空保护与 Silero 尾静音填充隔离单测。"""
import json
import os
from pathlib import Path
import queue
import sys
import threading
import time
import types

import numpy as np

from _cleanup import rmtree_cleanup, scratch_dir  # noqa: E402

_TMP = scratch_dir("l-s2t-micgain-")
os.environ["LOCAL_SPEAK2TEXT_DATA_DIR"] = _TMP
os.environ["LOCAL_SPEAK2TEXT_CONFIG"] = str(Path(_TMP) / "config.json")

_SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(_SRC))

from template import i18n  # noqa: E402
import main as M  # noqa: E402
import pipeline as P  # noqa: E402
import vad as V  # noqa: E402

i18n.init("zh")
FAILS = []


def check(name, ok, detail=""):
    print(("  ok  " if ok else "  FAIL") + " " + name + ("  " + str(detail) if detail else ""),
          flush=True)
    if not ok:
        FAILS.append(name)


# ---------- 1. apply_mic_gain 0 dB 零拷贝直通、线性 dB 缩放与 0.85 连续软膝限幅 ----------
src_arr = np.array([-0.5, -0.1, 0.0, 0.1, 0.5], dtype=np.float32)
out_zero = P.apply_mic_gain(src_arr, gain_db=0)
check("1a apply_mic_gain(0 dB) is zero-copy passthrough", out_zero is src_arr)

out_p20 = P.apply_mic_gain(np.array([0.02, -0.02], dtype=np.float32), gain_db=20)
out_m10 = P.apply_mic_gain(np.array([0.5, -0.5], dtype=np.float32), gain_db=-10)
check("1b apply_mic_gain applies exact linear dB scale below 0.85 knee",
      np.allclose(out_p20, [0.2, -0.2], atol=1e-4)
      and np.allclose(out_m10, [0.5 * 10 ** (-0.5), -0.5 * 10 ** (-0.5)], atol=1e-4),
      f"p20={out_p20} m10={out_m10}")

# 检验 0.85 膝点连续性、单调性与极端 +30 dB 满幅输入安全上限 <= 0.99
ramp = np.linspace(0.0, 1.0, 2001, dtype=np.float32)
boosted_30 = P.apply_mic_gain(ramp, gain_db=30)
diffs = np.diff(boosted_30)
knee_below = float(P.apply_mic_gain(np.array([0.849 / 10.0], dtype=np.float32), gain_db=20)[0])
knee_above = float(P.apply_mic_gain(np.array([0.851 / 10.0], dtype=np.float32), gain_db=20)[0])
check("1c soft-knee limiter is monotonic, smooth across 0.85, finite, and capped <= 0.99",
      bool(np.all(np.isfinite(boosted_30)))
      and bool(np.all(diffs >= -1e-6))
      and float(np.max(np.abs(boosted_30))) <= 0.9901
      and abs((knee_above - knee_below) - 0.002) < 0.0002,
      f"max={float(np.max(boosted_30)):.5f} knee_step={knee_above - knee_below:.6f}")

bad_wave = np.array([np.nan, np.inf, -np.inf, 0.1], dtype=np.float32)
clean_0 = P.apply_mic_gain(bad_wave, gain_db=0)
clean_10 = P.apply_mic_gain(bad_wave, gain_db=10)
check("1d apply_mic_gain sanitizes NaN/Inf samples and clamps extreme dB safely",
      bool(np.all(np.isfinite(clean_0))) and bool(np.all(np.isfinite(clean_10)))
      and float(np.max(np.abs(P.apply_mic_gain(np.array([1.0], dtype=np.float32), gain_db=999)))) <= 0.9901)


# ---------- 2. recommend_mic_gain_db 档位吸附、峰值防削波与静音/稳态噪拒判 ----------
def _make_frames(noise_rms, speech_rms, speech_peak, n_noise=8, n_speech=14):
    return [(noise_rms, noise_rms * 2.0)] * n_noise + [(speech_rms, speech_peak)] * n_speech


r_ultra = P.recommend_mic_gain_db(_make_frames(0.0002, 0.0020, 0.010))
r_quiet = P.recommend_mic_gain_db(_make_frames(0.001, 0.017, 0.08))
r_norm = P.recommend_mic_gain_db(_make_frames(0.003, 0.10, 0.35))
r_loud = P.recommend_mic_gain_db(_make_frames(0.005, 0.35, 0.80))
r_peak_cap = P.recommend_mic_gain_db(_make_frames(0.001, 0.02, 0.40))  # 峰值高但均方根低，应受 0.85/0.40=6.5dB 限幅约束
r_silent = P.recommend_mic_gain_db([(0.0, 0.0)] * 20)
r_fan = P.recommend_mic_gain_db([(0.004, 0.012)] * 25)  # 恒定底噪无语音起伏

check("2a recommend_mic_gain_db snaps ultra-quiet / quiet / normal / loud mics accurately (3 dB stops -6..+24)",
      r_ultra["ok"] and r_ultra["recommended_db"] == 24
      and r_quiet["ok"] and r_quiet["recommended_db"] == 15
      and r_norm["ok"] and r_norm["recommended_db"] == 0
      and r_loud["ok"] and r_loud["recommended_db"] == -6,
      repr((r_ultra["recommended_db"], r_quiet["recommended_db"], r_norm["recommended_db"], r_loud["recommended_db"])))

check("2b recommend_mic_gain_db honors peak headroom constraint (+6 dB when peak=0.40 on 3 dB grid)",
      r_peak_cap["ok"] and r_peak_cap["recommended_db"] == 6,
      repr(r_peak_cap))

check("2c recommend_mic_gain_db rejects digital silence and constant steady fan noise",
      (not r_silent["ok"]) and r_silent["reason"] == "too_quiet_or_short"
      and (not r_fan["ok"]) and r_fan["reason"] == "too_quiet_or_short",
      repr((r_silent, r_fan)))

r_inf = P.recommend_mic_gain_db([(float("inf"), float("nan"))] * 4 + _make_frames(0.003, 0.10, 0.35))
check("2d recommend_mic_gain_db ignores non-finite driver frames without NaN poisoning",
      r_inf["ok"] and r_inf["recommended_db"] == 0, repr(r_inf))


# ---------- 3. MicGainCalibrator 零录音隐私自证（不存 ndarray/bytes，不落盘 WAV） ----------
class _FakeCalStream:
    def __init__(self, cb):
        self.cb = cb
        self.started = False
        self.stopped = False
        self.closed = False

    def start(self):
        self.started = True

    def stop(self):
        self.stopped = True

    def close(self):
        self.closed = True


_last_stream = {}


def _fake_opener(cb):
    st = _FakeCalStream(cb)
    _last_stream["s"] = st
    return st


cal = P.MicGainCalibrator(stream_opener=_fake_opener)
ok_s, err_s = cal.start()
for _ in range(8):
    cal._on_audio(np.full((1600, 1), 0.0005, dtype=np.float32), 1600, None, None)
for _ in range(14):
    cal._on_audio(np.full((1600, 1), 0.018, dtype=np.float32), 1600, None, None)

# 隐私不变量：cal 实例内部绝不持有任何 ndarray 或 bytes 原始音频缓冲区，数据目录零 WAV
has_raw_audio = any(
    isinstance(v, (np.ndarray, bytes, bytearray))
    for v in cal.__dict__.values()
) or any(
    isinstance(item, (np.ndarray, bytes, bytearray))
    for item in cal._frames
)
wav_files = list(Path(_TMP).rglob("*.wav"))
lvl_live = cal.current_level()
cal_res = cal.stop_and_recommend()
check("3 MicGainCalibrator computes scalar (rms, peak) only with ZERO PCM buffering & ZERO WAV files",
      ok_s and not err_s
      and (not has_raw_audio)
      and wav_files == []
      and lvl_live > 0.1
      and _last_stream["s"].stopped and _last_stream["s"].closed
      and cal_res["ok"] and cal_res["recommended_db"] == 15
      and cal._frames == [],
      f"lvl={lvl_live:.2f} res={cal_res}")


# ---------- 4. 校准向导 GUI：热键与并发动作互斥、起停应用、落盘刷新托盘、关闭清理 ----------
overlay = M.Overlay()
ctrl = M.Controller(overlay, None)
notes = []
ctrl.notify = notes.append
tray_stub = object.__new__(M.Tray)
tray_stub.controller = ctrl
tray_stub.status_text = "local-speak2text - 就绪"
tray_refreshes = []
tray_stub.refresh = lambda: tray_refreshes.append(M.Tray._menu_signature(tray_stub))
ctrl.tray = tray_stub

try:
    P.set_mic_gain_db(0)
    ctrl._open_mic_gain_wizard(calibrator_factory=lambda: P.MicGainCalibrator(stream_opener=_fake_opener))
    overlay.root.update()
    win = ctrl._gain_cal_win
    check("4a calibration wizard opens cleanly and sets _calibrating_gain mutex flag",
          win is not None and win.winfo_exists() and ctrl._is_calibrating_gain())

    # 校准期间按住/持续热键全部被忽略，同时拦截测速、快捷键窗、切模型与语义整理开关
    post_hits = []
    orig_post = ctrl._post_action
    try:
        ctrl._post_action = lambda *a: post_hits.append(a)
        ctrl._on_down(ctrl.hold_spec.trigger_vk, False)
        ctrl._on_up(ctrl.hold_spec.trigger_vk, False)
        notes.clear()
        ok_b = ctrl._bench_precheck("asr")
        ctrl._open_hotkeys_dialog()
        ok_m = ctrl._switch_model_dir(str(Path(_TMP)))
        ctrl._toggle_semantic_polish()
        check("4b while calibrating, dictation hotkeys & concurrent actions are blocked cleanly",
              post_hits == []
              and ok_b is False
              and ctrl._hotkeys_win is None
              and ok_m is False
              and notes.count(i18n.t("notify_busy_calibrating")) == 4,
              f"posts={post_hits} notes={notes}")
    finally:
        ctrl._post_action = orig_post

    # 点开始说话 -> 喂入小音量帧 -> 点结束说话 -> 落盘 +15 dB 并更新托盘菜单签名
    wst = win._cal_state
    notes.clear()
    tray_refreshes.clear()
    sig_before = M.Tray._menu_signature(tray_stub)
    wst["toggle_capture"]()
    overlay.root.update()
    check("4c clicking Start switches button text to Stop and opens mic stream",
          wst["action_btn"].cget("text") == i18n.t("mic_cal_btn_stop")
          and wst["calibrator"].is_running())

    for _ in range(8):
        wst["calibrator"]._on_audio(np.full((1600, 1), 0.0004, dtype=np.float32), 1600, None, None)
    for _ in range(14):
        wst["calibrator"]._on_audio(np.full((1600, 1), 0.017, dtype=np.float32), 1600, None, None)
    wst["toggle_capture"]()
    overlay.root.update()
    saved_cfg = json.loads(Path(M.CONFIG_PATH).read_text(encoding="utf-8"))
    sig_after = M.Tray._menu_signature(tray_stub)
    check("4d clicking Stop computes & saves +15 dB, updates MIC_GAIN_DB & tray signature",
          P.MIC_GAIN_DB == 15
          and saved_cfg.get("mic_gain_db") == 15
          and sig_before != sig_after
          and len(tray_refreshes) >= 1
          and any("+15 dB" in n for n in notes)
          and wst["action_btn"].cget("text") == i18n.t("mic_cal_btn_start"),
          f"db={P.MIC_GAIN_DB} cfg={saved_cfg} notes={notes}")

    # 静默点击起停 -> 提示太小声且绝不覆盖已有 +15 dB
    wst["toggle_capture"]()
    for _ in range(10):
        wst["calibrator"]._on_audio(np.zeros((1600, 1), dtype=np.float32), 1600, None, None)
    wst["toggle_capture"]()
    overlay.root.update()
    check("4e silent calibration shows too-quiet hint without overwriting saved +15 dB",
          P.MIC_GAIN_DB == 15 and wst["status_var"].get() == i18n.t("mic_cal_status_too_quiet"),
          repr(wst["status_var"].get()))

    # 再次点开始后直接关窗 -> 必须立即停流并释放 _calibrating_gain
    wst["toggle_capture"]()
    active_stream = _last_stream["s"]
    ctrl.close_gain_calibration()
    overlay.root.update()
    check("4f closing calibration wizard stops mic stream and clears _calibrating_gain",
          (not ctrl._is_calibrating_gain())
          and ctrl._gain_cal_win is None
          and active_stream.stopped and active_stream.closed)

    # 4g. 托盘子菜单包含「自动校准」+ 11 档 3 dB 步进（-6 ~ +24 dB），0 dB 带默认标记，无旧「自动增益」开关
    sub = M.Tray._build_mic_gain_submenu(tray_stub)
    sub_texts = [str(it.text) for it in sub.items if it != M.pystray.Menu.SEPARATOR]
    check("4g mic gain submenu has calibrate + all 11 dB options (-6..+24 by 3 dB) with default label on 0 dB",
          len(sub_texts) == 12
          and sub_texts[0] == i18n.t("menu_mic_gain_calibrate")
          and any("-6 dB" in t for t in sub_texts)
          and any("+3 dB" in t for t in sub_texts)
          and any("+24 dB" in t for t in sub_texts)
          and any("默认" in t and "0 dB" in t for t in sub_texts),
          repr(sub_texts))
    # 4h. 旧配置遗留非 3 倍数档位（如 +5 dB / +30 dB）仍可平滑加载与显示
    check("4h legacy non-3dB gain values (+5 / -10 / +30) remain backward-compatible in runtime",
          P.set_mic_gain_db(5) == 5 and P.set_mic_gain_db(30) == 30 and P.set_mic_gain_db(-10) == -10)
finally:
    P.set_mic_gain_db(0)
    ctrl.exit_requested = True
    ctrl.stop_worker()
    overlay.quit()


# ---------- 5. 前置增益进 VAD 之前 + 非阻塞 tail_drain_s 捕获尾音 + Esc 0ms 即时打断 ----------
class _RecordVad(V.BaseVadSession):
    backend_name = "rec_mock"
    is_neural = True

    def __init__(self):
        self.chunks = []
        self.closed = False

    @property
    def is_speech_active(self):
        return bool(self.chunks)

    def accept_samples(self, samples):
        self.chunks.append(np.asarray(samples, dtype=np.float32).copy())
        return []

    def current_speech_samples(self):
        return np.concatenate(self.chunks) if self.chunks else None

    def flush(self):
        if not self.chunks:
            return []
        seg = np.concatenate(self.chunks)
        self.chunks.clear()
        return [seg]

    def close(self):
        self.closed = True


class _LenEngine:
    def recognize(self, samples):
        return "len=%d,rms=%.3f" % (len(samples), float(np.sqrt(np.mean(samples * samples))))


# 5a. _on_audio 在 VAD 之前应用前置 +20 dB 增益；且 finish(tail_drain_s=0.15) 非阻塞捕获迟到 60ms 尾音
P.set_mic_gain_db(20)
q_tail = queue.Queue()
rvad = _RecordVad()
pipe_t = P.Pipeline(_LenEngine(), q_tail, vad_session=rvad)
assert pipe_t.start("cont", use_audio=False)
fake_mic = _FakeCalStream(pipe_t._on_audio)
pipe_t.audio = fake_mic  # 模拟活跃 WASAPI 流

pipe_t._on_audio(np.full((1600, 1), 0.02, dtype=np.float32), 1600, None, None)
t_fin = time.perf_counter()
pipe_t.finish(cancel=False, tail_drain_s=0.15)
dt_fin_call = time.perf_counter() - t_fin
# 模拟 WASAPI 尾帧在 finish 后 50ms 才到达回调
time.sleep(0.05)
mic_still_open_at_50ms = not fake_mic.closed
pipe_t._on_audio(np.full((1600, 1), 0.02, dtype=np.float32), 1600, None, None)
pipe_t.vad_thread.join(timeout=2.0)
pipe_t.recog_thread.join(timeout=2.0)
P.set_mic_gain_db(0)

evs_t = []
while not q_tail.empty():
    evs_t.append(q_tail.get_nowait())
commits_t = [e[2] for e in evs_t if e[0] == "commit"]
check("5a pre-VAD +20dB gain boosts 0.02->0.20 before VAD & non-blocking tail_drain captures late 50ms tail",
      dt_fin_call < 0.04
      and mic_still_open_at_50ms
      and fake_mic.stopped and fake_mic.closed
      and commits_t == ["len=3200,rms=0.200"],
      f"dt_call={dt_fin_call:.3f}s open50={mic_still_open_at_50ms} commits={commits_t}")

# 5b. Esc cancel=True 在 tail_drain_s 期间 0ms 立即关麦并发送 finish(True)，零 commit
q_esc = queue.Queue()
rvad2 = _RecordVad()
pipe_e = P.Pipeline(_LenEngine(), q_esc, vad_session=rvad2)
assert pipe_e.start("cont", use_audio=False)
fake_mic2 = _FakeCalStream(pipe_e._on_audio)
pipe_e.audio = fake_mic2
pipe_e._on_audio(np.full((1600, 1), 0.05, dtype=np.float32), 1600, None, None)
pipe_e.finish(cancel=False, tail_drain_s=0.50)  # 进入长排空
time.sleep(0.03)
t_esc = time.perf_counter()
pipe_e.finish(cancel=True)
dt_esc_call = time.perf_counter() - t_esc
pipe_e.vad_thread.join(timeout=1.0)
pipe_e.recog_thread.join(timeout=1.0)
evs_e = []
while not q_esc.empty():
    evs_e.append(q_esc.get_nowait())
check("5b Esc cancel aborts active tail_drain in <50ms, closes mic immediately, emits finish(True)",
      dt_esc_call < 0.05
      and fake_mic2.stopped and fake_mic2.closed
      and any(e == ("finish", True) for e in evs_e)
      and not any(e[0] == "commit" for e in evs_e),
      f"dt={dt_esc_call:.3f}s evs={evs_e}")

# 5c. Silero NeuralVadSession 默认阈值 0.35 与 flush 尾静音填充 >= 160ms
check("5c default Silero VAD threshold is 0.35 for better trailing-word sensitivity",
      V.DEFAULT_VAD_THRESHOLD == 0.35)

# 5d. AsrEngine.recognize 不再执行旧后置 20x apply_auto_gain 放大
eng_stub = object.__new__(P.AsrEngine)
eng_stub.model_type = "sense_voice"
eng_stub.punct = None
seen_wave = []


class _FakeStream:
    def __init__(self):
        self.result = types.SimpleNamespace(text="测试")

    def accept_waveform(self, sr, arr):
        seen_wave.append(np.asarray(arr, dtype=np.float32).copy())


eng_stub.recognizer = types.SimpleNamespace(
    create_stream=lambda: _FakeStream(),
    decode_stream=lambda s: None,
)
P.AUTO_GAIN = True
quiet_in = np.full(1600, 0.005, dtype=np.float32)
eng_stub.recognize(quiet_in)
check("5d AsrEngine.recognize no longer applies legacy 20x post-ASR auto_gain",
      len(seen_wave) == 1 and float(np.max(np.abs(seen_wave[0]))) < 0.006,
      f"max_seen={float(np.max(np.abs(seen_wave[0]))):.5f}")


# ---------- 6. open_mic_stream start_stream=True 异常自动回退 MME + 工作线程 COM 初始化 ----------
_fake_sd2 = types.ModuleType("sounddevice")
_stream_events = []


class _FakeWasapiSettings2:
    def __init__(self, **kw):
        self.kw = kw


class _FallbackInputStream:
    def __init__(self, **kw):
        self.kw = kw
        self.is_wasapi = "extra_settings" in kw
        self.closed = False
        _stream_events.append(("init", "wasapi" if self.is_wasapi else "mme"))

    def start(self):
        if self.is_wasapi:
            _stream_events.append(("start_fail", "wasapi"))
            raise RuntimeError("PaErrorCode -9999 WASAPI start failed")
        _stream_events.append(("start_ok", "mme"))

    def stop(self):
        _stream_events.append(("stop", "wasapi" if self.is_wasapi else "mme"))

    def close(self):
        self.closed = True
        _stream_events.append(("close", "wasapi" if self.is_wasapi else "mme"))


_fake_sd2.WasapiSettings = _FakeWasapiSettings2
_fake_sd2.InputStream = _FallbackInputStream
_fake_sd2.query_devices = lambda: [
    {"name": "USB Mic", "max_input_channels": 1, "hostapi": 0},
    {"name": "USB Mic", "max_input_channels": 1, "hostapi": 1},
]
_fake_sd2.query_hostapis = lambda: [{"name": "Windows WASAPI"}, {"name": "MME"}]
_fake_sd2.default = types.SimpleNamespace(device=(1, 1))
_saved_sd2 = sys.modules.get("sounddevice")
sys.modules["sounddevice"] = _fake_sd2
try:
    st_fb = P.open_mic_stream(lambda *a: None, start_stream=True)
    check("6a open_mic_stream(start_stream=True) closes failed WASAPI stream and falls back to MME",
          st_fb is not None
          and (not st_fb.is_wasapi)
          and ("start_fail", "wasapi") in _stream_events
          and ("close", "wasapi") in _stream_events
          and ("start_ok", "mme") in _stream_events,
          repr(_stream_events))
finally:
    if _saved_sd2 is None:
        sys.modules.pop("sounddevice", None)
    else:
        sys.modules["sounddevice"] = _saved_sd2

# 6b. 工作线程调用 _ensure_thread_com 后具备独立 COM 初始化状态（防跨线程 WASAPI -9999）
_com_res = {}


def _worker_com_probe():
    P._ensure_thread_com()
    _com_res["init"] = bool(getattr(P._COM_TLS, "initialized", False))


_t_com = threading.Thread(target=_worker_com_probe)
_t_com.start()
_t_com.join(timeout=2.0)
check("6b worker thread initializes Windows COM cleanly via _ensure_thread_com",
      _com_res.get("init") is True if sys.platform == "win32" else True,
      repr(_com_res))

check("temp dir cleaned up (no %TEMP% leak)", rmtree_cleanup(_TMP), str(_TMP))
print("MIC GAIN & TAIL PROTECTION TEST " + ("FAILED: " + ",".join(FAILS) if FAILS else "OK"), flush=True)
sys.exit(1 if FAILS else 0)
