# -*- coding: utf-8 -*-
"""运行时健壮性与安全回归测试（全打桩、零硬件/零桌面/零真实数据区接触）。"""
import ctypes
import json
import logging
import os
import queue
import sys
import threading
import time
import types
from pathlib import Path

from _cleanup import rmtree_cleanup, scratch_dir  # noqa: E402

_TMP = scratch_dir("l-s2t-resilience-")
os.environ["LOCAL_SPEAK2TEXT_DATA_DIR"] = _TMP
os.environ["LOCAL_SPEAK2TEXT_CONFIG"] = str(Path(_TMP) / "nested" / "config.json")

_SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(_SRC))

import keyboard_hook as KH  # noqa: E402
import main as M  # noqa: E402
import pipeline as P  # noqa: E402
from template import i18n, update_helper as UH  # noqa: E402

i18n.init("zh")

FAILS = []


def check(name, ok, detail=""):
    print(("  ok  " if ok else "  FAIL") + " " + name + ("  " + str(detail) if detail else ""),
          flush=True)
    if not ok:
        FAILS.append(name)


# ---------- 1. 在线更新：原地目标、frozen 守卫、防重入、later 校验 ----------
class _StubRoot:
    def __init__(self):
        self.after_calls = []
        self.cancelled_ids = []
        self.quit_calls = 0

    def after(self, delay, fn, *args):
        tid = f"t{len(self.after_calls) + 1}"
        self.after_calls.append((delay, fn, args))
        return tid

    def after_cancel(self, tid):
        self.cancelled_ids.append(tid)

    def quit(self):
        self.quit_calls += 1


class _StubOverlay:
    def __init__(self):
        self.root = _StubRoot()
        self.hidden = 0
        self.status = ""

    def hide(self):
        self.hidden += 1

    def set_status(self, text):
        self.status = text

    def set_text(self, *_a):
        pass


_ctrl = M.Controller(_StubOverlay(), None)
_notes = []
_ctrl.notify = _notes.append

_orig_dl = M.download_and_prepare
_orig_dialog = M.update_ui.run_download_dialog
_orig_repo = M.update_repo
_orig_frozen = getattr(sys, "frozen", None)
_orig_pending = UH._PUBLISHED["pending_cmd"]
try:
    _dl_calls = []

    def _capture_dl(latest, target_dir, update_dir, log=None, repo=None, progress=None):
        _dl_calls.append((latest, target_dir, update_dir, log, repo))
        UH._PUBLISHED["pending_cmd"] = str(Path(_TMP) / "apply.bat")
        return UH._PUBLISHED["pending_cmd"]

    M.update_repo = lambda: "KenneLu/local-speak2text"
    M.download_and_prepare = _capture_dl

    # 非 frozen 态：拒绝更新
    if hasattr(sys, "frozen"):
        delattr(sys, "frozen")
    UH._PUBLISHED["pending_cmd"] = None
    _ctrl._run_update_dialog("9.9.9")
    check("non-frozen runtime skips update dialog", _dl_calls == [], repr(_dl_calls))

    # frozen 态：目标为 RUN_DIR 且日志走 M.log；下载失败关闭返回 later 但无 pending_cmd 时不误报
    sys.frozen = True
    UH._PUBLISHED["pending_cmd"] = None
    _ctrl.quit_apply_update = False
    _notes.clear()
    M.update_ui.run_download_dialog = lambda dl, **kw: "later"
    _ctrl._run_update_dialog("9.9.9")
    check("later without pending_cmd does not arm update or notify",
          _ctrl.quit_apply_update is False and not _notes,
          "arm=%r notes=%r" % (_ctrl.quit_apply_update, _notes))

    # frozen 态正常下载后选 later：校验参数并通知
    def _dialog_run_and_later(dl, **kw):
        dl(lambda _d, _t: None)
        return "later"

    M.update_ui.run_download_dialog = _dialog_run_and_later
    _ctrl._run_update_dialog("9.9.9")
    check("update targets RUN_DIR with main.log",
          len(_dl_calls) == 1 and _dl_calls[0][1] == M.RUN_DIR and _dl_calls[0][3] is M.log,
          repr(_dl_calls))
    check("later with pending_cmd arms update and notifies",
          _ctrl.quit_apply_update is True and bool(_notes),
          "arm=%r notes=%r" % (_ctrl.quit_apply_update, _notes))

    # 防重入：对话框进行中再次进入被忽略
    _entered = {"n": 0}

    def _reentrant_dialog(dl, **kw):
        _entered["n"] += 1
        _ctrl._run_update_dialog("9.9.9")
        return None

    M.update_ui.run_download_dialog = _reentrant_dialog
    _ctrl._run_update_dialog("9.9.9")
    check("update dialog prevents re-entry", _entered["n"] == 1, repr(_entered))
finally:
    M.download_and_prepare = _orig_dl
    M.update_ui.run_download_dialog = _orig_dialog
    M.update_repo = _orig_repo
    UH._PUBLISHED["pending_cmd"] = _orig_pending
    if _orig_frozen is None:
        if hasattr(sys, "frozen"):
            delattr(sys, "frozen")
    else:
        sys.frozen = _orig_frozen


# ---------- 2. Pipeline.start 麦克风异常不再 ModuleNotFoundError 且关闭流 ----------
class _FakeStream:
    def __init__(self, fail_start=False):
        self.fail_start = fail_start
        self.stopped = False
        self.closed = False

    def start(self):
        if self.fail_start:
            raise RuntimeError("device busy")

    def stop(self):
        self.stopped = True

    def close(self):
        self.closed = True


_orig_open_mic = P.open_mic_stream
try:
    _q1 = queue.Queue()
    P.open_mic_stream = lambda cb: None
    _p1 = P.Pipeline(object(), _q1)
    _ok1 = _p1.start("hold", use_audio=True)
    _ev1 = _q1.get_nowait() if not _q1.empty() else None
    check("mic open failure posts i18n error without ModuleNotFoundError",
          _ok1 is False and _ev1 == ("error", i18n.t("err_mic_open")), repr(_ev1))

    _q2 = queue.Queue()
    _st2 = _FakeStream(fail_start=True)
    P.open_mic_stream = lambda cb: _st2
    _p2 = P.Pipeline(object(), _q2)
    _ok2 = _p2.start("hold", use_audio=True)
    _ev2 = _q2.get_nowait() if not _q2.empty() else None
    check("mic start failure closes stream and posts formatted error",
          _ok2 is False and _st2.closed is True and _p2.audio is None
          and _ev2 is not None and _ev2[0] == "error" and "device busy" in _ev2[1],
          "closed=%r ev=%r" % (_st2.closed, _ev2))
finally:
    P.open_mic_stream = _orig_open_mic


# ---------- 3. Pipeline.finish(cancel=True) 线程/缓冲回收 + 推理异常兜底 ----------
class _IdleEngine:
    def recognize(self, samples):
        return "ok"


class _CrashEngine:
    def recognize(self, samples):
        raise RuntimeError("onnx decode exploded")


_orig_open_mic2 = P.open_mic_stream
try:
    _st3 = _FakeStream(fail_start=False)
    P.open_mic_stream = lambda cb: _st3
    _q3 = queue.Queue()
    _p3 = P.Pipeline(_IdleEngine(), _q3)
    assert _p3.start("cont", use_audio=True)
    _p3.add_samples([0.1] * 3200)
    _p3.finish(cancel=True)
    _p3.recog_thread.join(timeout=2.0)
    _p3.vad_thread.join(timeout=2.0)
    _evs3 = []
    while not _q3.empty():
        _evs3.append(_q3.get_nowait())
    _fin3 = [e for e in _evs3 if e[0] == "finish"]
    check("cancel exits recog_thread cleanly and closes audio stream",
          not _p3.recog_thread.is_alive() and not _p3.vad_thread.is_alive()
          and _st3.stopped and _st3.closed and len(_p3.session.buf) == 0,
          "recog_alive=%s closed=%s buf=%d" % (_p3.recog_thread.is_alive(), _st3.closed, len(_p3.session.buf)))
    check("cancel emits finish event exactly once",
          _fin3 == [("finish", True)], repr(_fin3))

    # 推理异常兜底：线程退出并发出 error 事件（直流方波打桩走 RMS 后端专测 _recog_loop 异常兜底）
    _st4 = _FakeStream(fail_start=False)
    P.open_mic_stream = lambda cb: _st4
    _q4 = queue.Queue()
    _p4 = P.Pipeline(_CrashEngine(), _q4, vad_session=P.vad_mod.RmsVadSession(P.current_vad_settings()))
    assert _p4.start("hold", use_audio=True)
    _p4.add_samples([0.2] * int(P.SAMPLE_RATE * 0.6))
    time.sleep(0.08)
    _p4.finish(cancel=False)
    _p4.recog_thread.join(timeout=2.0)
    _evs4 = []
    while not _q4.empty():
        _evs4.append(_q4.get_nowait())
    check("recognition exception posts error and exits recog_thread",
          not _p4.recog_thread.is_alive()
          and any(e[0] == "error" and "onnx decode exploded" in e[1] for e in _evs4),
          repr(_evs4))
finally:
    P.open_mic_stream = _orig_open_mic2


# ---------- 4. Controller.poll 异常兜底与 type_text 剪贴板重试 ----------
_ov5 = _StubOverlay()
_c5 = M.Controller(_ov5, None)
_c5.active = True
_c5.pipe = object()
_c5.committed = "hello"
_orig_type = M.type_text
try:
    def _boom_type(_text):
        raise RuntimeError("clipboard unavailable")

    M.type_text = _boom_type
    _c5.ui_q.put(("finish", False))
    _c5.poll()
    check("poll reschedules after _handle exception and resets session state",
          len(_ov5.root.after_calls) == 1 and _c5.active is False and _c5.pipe is None and _ov5.hidden >= 1,
          "after=%d active=%r hidden=%d" % (len(_ov5.root.after_calls), _c5.active, _ov5.hidden))
finally:
    M.type_text = _orig_type

# type_text 自身剪贴板失败不外抛
_fake_clip = types.ModuleType("pyperclip")
_clip_tries = {"n": 0}


def _fail_copy(_txt):
    _clip_tries["n"] += 1
    raise OSError("OpenClipboard failed")


_fake_clip.copy = _fail_copy
_saved_clip = sys.modules.get("pyperclip")
sys.modules["pyperclip"] = _fake_clip
try:
    _res_type = M.type_text("test text")
    check("type_text retries clipboard copy and returns False without raising",
          _res_type is False and _clip_tries["n"] == 3,
          "res=%r tries=%d" % (_res_type, _clip_tries["n"]))
finally:
    if _saved_clip is None:
        sys.modules.pop("pyperclip", None)
    else:
        sys.modules["pyperclip"] = _saved_clip


# ---------- 5. KeyboardHook 64 位签名、异常仍 CallNextHookEx、异步解耦 ----------
check("KeyboardHook uses 64-bit safe LRESULT (c_ssize_t)",
      KH.LRESULT is ctypes.c_ssize_t and KH.user32.CallNextHookEx.restype is ctypes.c_ssize_t)

_next_calls = []
_orig_call_next = KH.user32.CallNextHookEx
try:
    KH.user32.CallNextHookEx = lambda h, code, wp, lp: _next_calls.append((code, wp)) or 77
    _kh = KH.KeyboardHook(on_down=lambda vk, inj: (_ for _ in ()).throw(RuntimeError("boom")))
    _kbd = KH.KBDLLHOOKSTRUCT(vkCode=M.VK_RCONTROL, scanCode=0, flags=0, time=0, dwExtraInfo=0)
    _ret = _kh._callback(0, KH.WM_KEYDOWN, ctypes.addressof(_kbd))
    check("hook callback exception still invokes CallNextHookEx",
          _ret == 77 and len(_next_calls) == 1, "ret=%r calls=%r" % (_ret, _next_calls))
finally:
    KH.user32.CallNextHookEx = _orig_call_next

# 钩子回调不阻塞执行 start
_c6 = M.Controller(_StubOverlay(), object())
_started_ev = threading.Event()
_start_tid = {}


def _slow_start(mode, use_audio=True):
    _start_tid["tid"] = threading.get_ident()
    _started_ev.set()


_c6.start = _slow_start
_c6._active_modifiers = lambda: frozenset()
_c6._on_down(M.VK_RCONTROL, False)
_ran_async = _started_ev.wait(timeout=2.0)
_c6.stop_worker()
check("hotkey callback dispatches start to async worker thread",
      _ran_async and _start_tid.get("tid") != threading.get_ident(),
      "ran=%s tid=%r main=%r" % (_ran_async, _start_tid.get("tid"), threading.get_ident()))

# 持续模式异步启动中收到右 Ctrl 抬起不得误停会话
_c7 = M.Controller(_StubOverlay(), _IdleEngine())
_c7_started = threading.Event()
_c7_release = threading.Event()
_orig_open_mic3 = P.open_mic_stream
_orig_keystate = M.user32.GetAsyncKeyState
try:
    _st7 = _FakeStream(fail_start=False)

    def _blocking_open(cb):
        _c7_started.set()
        _c7_release.wait(timeout=2.0)
        return _st7

    P.open_mic_stream = _blocking_open
    M.user32.GetAsyncKeyState = lambda vk: 0x8000 if vk == M.VK_LCONTROL else 0
    _c7._on_down(M.VK_SPACE, False)
    assert _c7_started.wait(timeout=2.0)
    _c7._on_up(M.VK_RCONTROL, False)
    _c7_release.set()
    _deadline7 = time.time() + 2.0
    while time.time() < _deadline7 and not _c7.active:
        time.sleep(0.02)
    time.sleep(0.05)
    check("cont startup ignores Right-Ctrl release",
          _c7.active is True and _c7.hold is False and _c7.finishing is False,
          "active=%r hold=%r finishing=%r" % (_c7.active, _c7.hold, _c7.finishing))

    # 退出收尾：停工作线程并取消活跃录音流
    _c7.stop_worker()
    _c7.finish(cancel=True)
    check("exit cleanup stops worker and closes active audio stream",
          _st7.stopped and _st7.closed and (_c7._action_thread is None or not _c7._action_thread.is_alive()),
          "stopped=%r closed=%r" % (_st7.stopped, _st7.closed))
finally:
    P.open_mic_stream = _orig_open_mic3
    M.user32.GetAsyncKeyState = _orig_keystate

# KeyboardHook 快启快停：PeekMessageW 先于 _installed.set() 预建队列，不超时且无双释放
_orig_u32 = KH.user32
try:
    _kh_events = []
    _q_ready = threading.Event()
    _quit_posted = threading.Event()
    _unhook_calls = []

    class _FakeUser32:
        def SetWindowsHookExW(self, *_a):
            _kh_events.append("set_hook")
            return 12345

        def PeekMessageW(self, *_a):
            _kh_events.append("peek_msg")
            _q_ready.set()
            return 0

        def GetMessageW(self, *_a):
            _kh_events.append("get_msg")
            _q_ready.set()
            _quit_posted.wait(timeout=5.0)
            return 0

        def PostThreadMessageW(self, tid, msg, wp, lp):
            if not _q_ready.is_set():
                return 0
            if msg == KH.WM_QUIT:
                _quit_posted.set()
            return 1

        def TranslateMessage(self, *_a):
            return 1

        def DispatchMessageW(self, *_a):
            return 0

        def UnhookWindowsHookEx(self, h):
            _unhook_calls.append(h)
            return 1

        def CallNextHookEx(self, *_a):
            return 0

    KH.user32 = _FakeUser32()
    _kh2 = KH.KeyboardHook()
    _ok_start = _kh2.start()
    _t0 = time.monotonic()
    _kh2.stop()
    _dt_stop = time.monotonic() - _t0
    check("KeyboardHook pre-creates message queue before ready and stops promptly once",
          _ok_start is True and "peek_msg" in _kh_events and _dt_stop < 1.0 and len(_unhook_calls) == 1,
          "ok=%r events=%r dt=%.3fs unhooks=%r" % (_ok_start, _kh_events, _dt_stop, _unhook_calls))
finally:
    KH.user32 = _orig_u32


# ---------- 6. perf_log 脱敏与标准 logging、原子配置写、LAST_INIT_ERROR ----------
_records = []


class _ListHandler(logging.Handler):
    def emit(self, record):
        _records.append(record.getMessage())


_app_logger = logging.getLogger(M.APP_ID)
_lh = _ListHandler()
_app_logger.addHandler(_lh)
_app_logger.setLevel(logging.INFO)
_saved_debug = os.environ.get("LST_DEBUG")
try:
    _eng = object.__new__(P.AsrEngine)
    _eng.model_type = "sense_voice"

    class _FakeStreamRec:
        def __init__(self):
            self.result = types.SimpleNamespace(text="机密口令12345")

        def accept_waveform(self, *_a):
            pass

    _eng.recognizer = types.SimpleNamespace(
        create_stream=lambda: _FakeStreamRec(),
        decode_stream=lambda _s: None,
    )
    os.environ.pop("LST_DEBUG", None)
    _records.clear()
    _eng.recognize(P.np.zeros(1600, dtype=P.np.float32))
    check("perf_log routes via logging and omits transcript text by default",
          len(_records) == 1 and "chars=9" in _records[0] and "机密口令12345" not in _records[0],
          repr(_records))

    os.environ["LST_DEBUG"] = "1"
    _records.clear()
    _eng.recognize(P.np.zeros(1600, dtype=P.np.float32))
    check("perf_log includes text only when LST_DEBUG=1",
          len(_records) == 1 and "text=机密口令12345" in _records[0], repr(_records))
finally:
    _app_logger.removeHandler(_lh)
    if _saved_debug is None:
        os.environ.pop("LST_DEBUG", None)
    else:
        os.environ["LST_DEBUG"] = _saved_debug

# 原子配置写：自动建父目录 + 保留未知键 + 无临时文件残留
_cfg_path = Path(M.CONFIG_PATH)
M.save_config_dict({"auto_gain": True, "custom_keep": "yes"})
M.save_config_dict({"auto_gain": False})
_loaded = json.loads(_cfg_path.read_text(encoding="utf-8"))
_left_tmps = [p.name for p in _cfg_path.parent.iterdir() if p.name.endswith(".tmp")]
check("save_config_dict atomically writes, preserves unknown keys, leaves no .tmp",
      _loaded.get("auto_gain") is False and _loaded.get("custom_keep") == "yes" and not _left_tmps,
      "loaded=%r tmps=%r" % (_loaded, _left_tmps))

# _log_handle 经包门面 __getattr__ 捕获实现模块 log_kit.LAST_INIT_ERROR
_saved_lh = M._LOG_HANDLE
_saved_lie = M._LOG_INIT_ERROR
_saved_mk = M.log_kit.make_logger
_log_impl = M.log_kit.log_kit
_saved_kit_err = _log_impl.LAST_INIT_ERROR
try:
    M._LOG_HANDLE = None
    M._LOG_INIT_ERROR = None
    _log_impl.LAST_INIT_ERROR = "PermissionError: readonly"
    M.log_kit.make_logger = lambda _d: (lambda *_a: None, lambda: None)
    _h = M._log_handle()
    check("_log_handle observes log_kit.LAST_INIT_ERROR via package facade and degrades",
          M._LOG_INIT_ERROR is not None and _h[0] is M._noop_log and "LAST_INIT_ERROR" not in vars(M.log_kit),
          repr(M._LOG_INIT_ERROR))
finally:
    M._LOG_HANDLE = _saved_lh
    M._LOG_INIT_ERROR = _saved_lie
    M.log_kit.make_logger = _saved_mk
    _log_impl.LAST_INIT_ERROR = _saved_kit_err

# ---------- 7. 模板新能力接线：AUTOSTART_TARGET / temp_kit.sweep 保活主日志 / extra_dirs ----------
import app_params as AP  # noqa: E402
from template import autostart as AS, temp_kit as TK  # noqa: E402
from template.paths import LOG_PATH as _LOG_PATH  # noqa: E402

check("app_params pins AUTOSTART_TARGET to runtime",
      getattr(AP, "AUTOSTART_TARGET", None) == "runtime")

# temp_kit.sweep 清旧临时目录后，位于 LOG_DIR 的主日志必须仍能正常写入
_sweep_scratch = Path(_TMP) / "isolated-scratch"
_sweep_scratch.mkdir(parents=True, exist_ok=True)
_saved_scratch_env = os.environ.get("LOCAL_SPEAK2TEXT_SCRATCH_DIR")
os.environ["LOCAL_SPEAK2TEXT_SCRATCH_DIR"] = str(_sweep_scratch)
try:
    _app_temp_root = TK.temp_root()
    _app_temp_root.mkdir(parents=True, exist_ok=True)
    _stale_dir = _app_temp_root / "stale-20250101-000000-abc123"
    _stale_dir.mkdir(parents=True, exist_ok=True)
    (_stale_dir / "old.txt").write_text("stale", encoding="utf-8")
    _old_ts = time.time() - (TK.MAX_AGE_SEC + 7200)
    os.utime(_stale_dir / "old.txt", (_old_ts, _old_ts))
    os.utime(_stale_dir, (_old_ts, _old_ts))

    M.log("before-temp-sweep-probe")
    _swept_n = TK.sweep(log=M.log)
    M.log("after-temp-sweep-probe")
    _log_body = _LOG_PATH.read_text(encoding="utf-8", errors="replace") if _LOG_PATH.is_file() else ""
    check("temp_kit.sweep removes stale temp dir and keeps main log writable",
          _swept_n >= 1 and not _stale_dir.exists()
          and "before-temp-sweep-probe" in _log_body
          and "after-temp-sweep-probe" in _log_body,
          "swept=%d stale_exists=%r log_ok=%r" % (
              _swept_n, _stale_dir.exists(), "after-temp-sweep-probe" in _log_body))
finally:
    if _saved_scratch_env is None:
        os.environ.pop("LOCAL_SPEAK2TEXT_SCRATCH_DIR", None)
    else:
        os.environ["LOCAL_SPEAK2TEXT_SCRATCH_DIR"] = _saved_scratch_env

# update_helper.sweep_stale_update_dirs(extra_dirs=[UPDATE_DIR]) 清理自定义更新暂存目录
_custom_upd = Path(_TMP) / "custom-update-stage"
_custom_upd.mkdir(parents=True, exist_ok=True)
TK.mark_staging(_custom_upd)
_stale_marker = _custom_upd / TK.STAGING_MARKER
_old_upd_ts = time.time() - 7200.0
os.utime(_stale_marker, (_old_upd_ts, _old_upd_ts))
os.utime(_custom_upd, (_old_upd_ts, _old_upd_ts))
_saved_td = __import__("tempfile").tempdir
_empty_td = Path(_TMP) / "empty-temp-for-upd"
_empty_td.mkdir(parents=True, exist_ok=True)
__import__("tempfile").tempdir = str(_empty_td)
try:
    _upd_removed = M.sweep_stale_update_dirs(max_age=3600.0, extra_dirs=[_custom_upd])
    check("sweep_stale_update_dirs cleans stale custom UPDATE_DIR via extra_dirs",
          _upd_removed == 1 and not _custom_upd.exists(),
          "removed=%d exists=%r" % (_upd_removed, _custom_upd.exists()))
finally:
    __import__("tempfile").tempdir = _saved_td


# ---------- 8. 会话号防串扰：取消后快起新会话丢弃旧会话迟到事件 ----------
_ov8 = _StubOverlay()
_c8 = M.Controller(_ov8, _IdleEngine())
_c8.start("cont", use_audio=False)
_sid1 = _c8._session_id
_c8.finish(cancel=True)
_c8.start("cont", use_audio=False)
_sid2 = _c8._session_id
_c8.ui_q.put(("session", _sid1, ("live", 1, "stale-live")))
_c8.ui_q.put(("session", _sid1, ("commit", 1, "stale-commit")))
_c8.ui_q.put(("session", _sid1, ("error", "stale-error")))
_c8.ui_q.put(("session", _sid1, ("finish", True)))
_c8.ui_q.put(("session", _sid2, ("commit", 1, "fresh-text")))
_c8.poll()
check("session_id drops stale events from cancelled session without harming new session",
      _sid2 > _sid1 and _c8.active is True and _c8.committed == "fresh-text"
      and "stale" not in _c8.committed and "stale" not in _c8.live,
      "sid=%d->%d active=%r committed=%r live=%r" % (_sid1, _sid2, _c8.active, _c8.committed, _c8.live))
_c8.finish(cancel=True)
_c8.poll()

# 并发窗口：旧会话 finish 收尾执行期间新会话已启动，旧会话复位不得抹毁新会话 active/pipe
_c8.start("cont", use_audio=False)
_sid_old = _c8._session_id
_c8.finish(cancel=True)
_c8.on_finish = lambda _txt: _c8.start("cont", use_audio=False)
_c8.poll()
_sid_new = _c8._session_id
check("stale finish reset does not clobber concurrently started new session state or pipe",
      _sid_new > _sid_old and _c8.active is True and _c8.pipe is not None,
      "sid=%d->%d active=%r pipe=%r" % (_sid_old, _sid_new, _c8.active, _c8.pipe))

# 旧会话取消后尚未收尾时新按键已置 _pending_mode，旧会话收尾/错误不得将其抹空
_c8.finish(cancel=True)
_c8._pending_mode = "hold"
_c8.poll()
_pm_after_finish = _c8._pending_mode
_c8.ui_q.put(("session", _sid_new, ("error", "late-err")))
_c8.poll()
_pm_after_error = _c8._pending_mode
_c8._pending_mode = None
check("session finish and error reset preserve queued new session _pending_mode",
      _pm_after_finish == "hold" and _pm_after_error == "hold",
      "after_finish=%r after_error=%r" % (_pm_after_finish, _pm_after_error))

_c8.stop_worker()


# ---------- 9. 模型目录派生 + run_benchmark 采样率校验与单模型损坏容错 ----------
_custom_models_root = Path(_TMP) / "custom-asr-root"
_custom_model_sub = _custom_models_root / "sensevoice-small-int8"
_custom_model_sub.mkdir(parents=True, exist_ok=True)
_orig_model_dir = P.MODEL_DIR
_orig_asr_root = P.ASR_MODELS_DIR
_orig_base_dir = P.BASE_DIR
try:
    P.ASR_MODELS_DIR = ""
    P.MODEL_DIR = str(_custom_model_sub)
    check("_active_models_dir prefers Path(pipeline.MODEL_DIR).parent when it exists",
          Path(_c8._active_models_dir()) == _custom_models_root, _c8._active_models_dir())
    # 无显式 asr_models_dir、MODEL_DIR 父目录不存在、且 BASE_DIR 下无旧模型时，合规回落 USER_DATA_DIR/asr-modules
    _empty_base = Path(_TMP) / "empty-base-dir"
    _empty_base.mkdir(parents=True, exist_ok=True)
    P.BASE_DIR = str(_empty_base)
    P.MODEL_DIR = str(Path(_TMP) / "missing-parent" / "sensevoice-small-int8")
    check("_active_models_dir falls back to USER_DATA_DIR/asr-modules when parent & legacy missing",
          Path(_c8._active_models_dir()) == Path(M.USER_DATA_DIR) / "asr-modules", _c8._active_models_dir())
    # 显式配置 asr_models_dir 优先级最高
    _explicit_asr = Path(_TMP) / "explicit-asr-root"
    P.ASR_MODELS_DIR = str(_explicit_asr)
    check("_active_models_dir respects explicit pipeline.ASR_MODELS_DIR",
          Path(_c8._active_models_dir()) == _explicit_asr, _c8._active_models_dir())
finally:
    P.MODEL_DIR = _orig_model_dir
    P.ASR_MODELS_DIR = _orig_asr_root
    P.BASE_DIR = _orig_base_dir

import wave as _wave  # noqa: E402

def _write_wav(path, framerate, channels=1, sampwidth=2, nframes=1600):
    with _wave.open(str(path), "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(sampwidth)
        wf.setframerate(framerate)
        wf.writeframes(b"\x00\x00" * (nframes * channels))

# 44100Hz 音频必须被明确拒绝，不再算错 RTF
_bad_wav_dir = Path(_TMP) / "bench-bad-rate"
_bad_wav_dir.mkdir(parents=True, exist_ok=True)
_write_wav(_bad_wav_dir / "test_zh.wav", framerate=44100)
_res_bad_rate = P.run_benchmark(str(_bad_wav_dir))
check("run_benchmark rejects non-16kHz wav with clear error",
      "error" in _res_bad_rate and "16000" in _res_bad_rate["error"], repr(_res_bad_rate))

# 单模型损坏抛错时记录失败并继续测试其余模型
_mix_dir = Path(_TMP) / "bench-mixed-models"
_mix_dir.mkdir(parents=True, exist_ok=True)
_write_wav(_mix_dir / "test_zh.wav", framerate=16000, nframes=3200)
for _mname in ("01-broken", "02-healthy"):
    _md = _mix_dir / _mname
    _md.mkdir(parents=True, exist_ok=True)
    (_md / "model.int8.onnx").write_bytes(b"stub")
    (_md / "tokens.txt").write_text("a\n", encoding="utf-8")

_orig_engine_cls = P.AsrEngine
try:
    class _StubBenchEngine:
        def __init__(self, model_dir=None, **_kw):
            if "01-broken" in str(model_dir):
                raise RuntimeError("corrupt onnx model")
            self.model_type = "sense_voice"

        def recognize(self, _samples):
            return "测试通过"

    P.AsrEngine = _StubBenchEngine
    _res_mix = P.run_benchmark(str(_mix_dir))
    _by_name = {r["name"]: r for r in _res_mix.get("results", [])}
    check("run_benchmark records broken model failure and continues testing remaining models",
          "error" not in _res_mix
          and len(_by_name) == 2
          and _by_name["01-broken"]["ok"] is False
          and "corrupt onnx" in _by_name["01-broken"].get("error", "")
          and _by_name["02-healthy"]["ok"] is True
          and _res_mix.get("reco") == "02-healthy",
          repr(_res_mix))
finally:
    P.AsrEngine = _orig_engine_cls


# ---------- 10. wasapi_probe 安全导入 + Tray 标题保留模型名 ----------
import importlib  # noqa: E402
_wp = importlib.import_module("wasapi_probe")
check("wasapi_probe imports cleanly without running top-level probe",
      callable(getattr(_wp, "main", None)))

_tray_stub = object.__new__(M.Tray)
_tray_stub.icon = types.SimpleNamespace(title="")
_tray_stub.status_text = ""
_tray_stub._idle_title = ""
_orig_set_state = M.tray_icons.set_state
try:
    M.tray_icons.set_state = lambda _s: True
    _ready_title = M.i18n.t("tray_ready") % (M.APP_NAME, "sense_voice")
    _tray_stub.set_title(_ready_title)
    _tray_stub.set_recording(True)
    _rec_title = _tray_stub.icon.title
    _tray_stub.set_recording(False)
    check("Tray.set_recording restores startup/model title instead of clobbering it",
          _rec_title == (M.i18n.t("tray_recording") % M.APP_NAME)
          and _tray_stub.icon.title == _ready_title,
          "rec=%r idle=%r want=%r" % (_rec_title, _tray_stub.icon.title, _ready_title))
finally:
    M.tray_icons.set_state = _orig_set_state


# ---------- 11. Wave 2 新增回归：检查更新忙态延后弹窗、迁移主日志摘要、内置单测禁热词 ----------
check("update_check_dialog is registered in _MODAL_EVENTS",
      "update_check_dialog" in M._MODAL_EVENTS)

_modal_seen = []
_orig_show_modal = _ctrl._show_modal_box
try:
    _ctrl._show_modal_box = lambda fn, t, m: _modal_seen.append((fn, t, m))
    # 听写忙态时必须延后 300ms 且重复触发须取消前一次句柄防堆叠
    _ctrl.overlay.root.after_calls.clear()
    _ctrl.overlay.root.cancelled_ids.clear()
    _ctrl.active = True
    _ctrl._show_update_check_dialog("T1", "M1", "error")
    _ctrl._show_update_check_dialog("T2", "M2", "error")
    check("update_check_dialog defers 300ms while dictation busy and cancels previous retry handle",
          _modal_seen == [] and len(_ctrl.overlay.root.after_calls) == 2
          and _ctrl.overlay.root.after_calls[0][0] == 300
          and _ctrl.overlay.root.cancelled_ids == ["t1"],
          f"modal={_modal_seen!r} after={_ctrl.overlay.root.after_calls!r} cancelled={_ctrl.overlay.root.cancelled_ids!r}")
    # 空闲态立弹 warning / info
    _ctrl.active = False
    _ctrl._show_update_check_dialog("ErrTitle", "ErrBody", "error")
    _ctrl._show_update_check_dialog("OkTitle", "OkBody", "newer")
    check("update_check_dialog routes error->showwarning and newer->showinfo when idle",
          len(_modal_seen) == 2
          and _modal_seen[0] == (M.messagebox.showwarning, "ErrTitle", "ErrBody")
          and _modal_seen[1] == (M.messagebox.showinfo, "OkTitle", "OkBody"),
          repr(_modal_seen))
finally:
    _ctrl._show_modal_box = _orig_show_modal
    _ctrl.active = False

# 迁移主日志摘要（start + done；使用不含顶层 total_files 的真实 plan 结构验证 file_count 汇总）
_mig_logs = []
_orig_log = M.log
_orig_exec_mig = M.model_migrator.execute_migration
try:
    M.log = lambda *parts: _mig_logs.append(" ".join(str(p) for p in parts))
    M.model_migrator.execute_migration = lambda plan, **_kw: {
        "ok": True,
        "cancelled": False,
        "committed": True,
        "error_code": "",
        "error": "",
        "migrated": [{"kind": "asr", "src": "a", "dst": "b", "files": 3, "bytes": 1234}],
        "cleanup_warnings": [],
        "elapsed_s": 0.42,
    }
    _ctrl._run_migration_worker(
        {"items": [{"kind": "asr", "src": "a", "dst": "b", "file_count": 3, "total_bytes": 1234}], "total_bytes": 1234}
    )
    if _ctrl._migrator_thread is not None:
        _ctrl._migrator_thread.join(timeout=5.0)
    # 排空 ui_q 里的 migration_done 防干扰
    while True:
        try:
            _ctrl.ui_q.get_nowait()
        except queue.Empty:
            break
    check("migration worker emits structured start & done summary logs from real items.file_count",
          any("model migration start:" in x and "files=3" in x and "bytes=1234" in x for x in _mig_logs)
          and any("model migration done:" in x and "status=ok" in x and "committed=True" in x and not x.endswith(" ") for x in _mig_logs),
          repr(_mig_logs))
finally:
    M.log = _orig_log
    M.model_migrator.execute_migration = _orig_exec_mig

# LOCAL_SPEAK2TEXT_ASR_MODELS_DIR 只读隔离环境变量覆盖
_env_asr_override = Path(_TMP) / "env_asr_root"
(_env_asr_override / "sensevoice-small-int8").mkdir(parents=True, exist_ok=True)
_orig_env_asr = os.environ.get("LOCAL_SPEAK2TEXT_ASR_MODELS_DIR")
try:
    os.environ["LOCAL_SPEAK2TEXT_ASR_MODELS_DIR"] = str(_env_asr_override)
    P.load_config()
    check("LOCAL_SPEAK2TEXT_ASR_MODELS_DIR overrides ASR_MODELS_DIR in load_config",
          os.path.normcase(P.ASR_MODELS_DIR) == os.path.normcase(str(_env_asr_override))
          and os.path.normcase(P.MODEL_DIR) == os.path.normcase(str(_env_asr_override / "sensevoice-small-int8")),
          f"ASR_MODELS_DIR={P.ASR_MODELS_DIR!r} MODEL_DIR={P.MODEL_DIR!r}")
finally:
    if _orig_env_asr is None:
        os.environ.pop("LOCAL_SPEAK2TEXT_ASR_MODELS_DIR", None)
    else:
        os.environ["LOCAL_SPEAK2TEXT_ASR_MODELS_DIR"] = _orig_env_asr
    P.load_config()

# 内置语音标准单测必须强制 hotwords=[]，且 mode=all 串行切引擎不双驻留并预热双引擎
_hw_test_dir = Path(_TMP) / "hw_bench_models"
(_hw_test_dir / "zipformer-demo").mkdir(parents=True, exist_ok=True)
(_hw_test_dir / "zipformer-demo" / "encoder-epoch-99-avg-1.int8.onnx").write_bytes(b"0")
(_hw_test_dir / "zipformer-demo" / "decoder-epoch-99-avg-1.int8.onnx").write_bytes(b"0")
(_hw_test_dir / "zipformer-demo" / "joiner-epoch-99-avg-1.int8.onnx").write_bytes(b"0")
(_hw_test_dir / "zipformer-demo" / "tokens.txt").write_text("a 0\n", encoding="utf-8")
_hw_file = P.hotwords_path()
_hw_file.parent.mkdir(parents=True, exist_ok=True)
_hw_file.write_text("SecretBenchCheatWord\n", encoding="utf-8")

_hw_eng_calls = []
_live_engines = [0]
_max_live_engines = [0]
_recog_counts = []
_orig_iter = P.iter_model_dirs
_orig_transcribe = P.transcribe_clip_realistic
_orig_bench_mod_ensure = None
_orig_engine_cls2 = P.AsrEngine
try:
    import bench_suite as _bs_mod  # noqa: E402
    _orig_bench_mod_ensure = _bs_mod.ensure_bench_suite
    _dummy_wav = Path(_TMP) / "hw_dummy.wav"
    import wave as _wave  # noqa: E402
    with _wave.open(str(_dummy_wav), "wb") as _wf:
        _wf.setnchannels(1)
        _wf.setsampwidth(2)
        _wf.setframerate(16000)
        _wf.writeframes(b"\x00\x00" * 16000)

    _bs_mod.ensure_bench_suite = lambda **_kw: {
        "suite_version": "2.1.0",
        "cases": [{
            "id": "c1", "category": "field", "is_field": True, "is_long": False,
            "label_zh": "测试", "label_en": "Test", "ref_text": "你好", "wav_path": str(_dummy_wav),
        }],
    }
    P.iter_model_dirs = lambda _d: [("zipformer-demo", str(_hw_test_dir / "zipformer-demo"), "zipformer")]

    class _SpyHwEngine:
        def __init__(self, model_dir=None, hotwords=None, **_kw):
            self._idx = len(_hw_eng_calls)
            _hw_eng_calls.append(list(hotwords) if hotwords is not None else None)
            _recog_counts.append(0)
            _live_engines[0] += 1
            _max_live_engines[0] = max(_max_live_engines[0], _live_engines[0])
            self.model_type = "zipformer"

        def __del__(self):
            _live_engines[0] = max(0, _live_engines[0] - 1)

        def recognize(self, _samples):
            _recog_counts[self._idx] += 1
            return "你好"

    P.AsrEngine = _SpyHwEngine
    P.transcribe_clip_realistic = lambda eng, samples, **_kw: eng.recognize(samples)
    _r_bi = P.run_benchmark(str(_hw_test_dir), use_suite=True, mode="builtin_only")
    check("builtin_only ASR benchmark enforces hotwords=[] even with active hotwords.txt",
          _r_bi.get("results") and _hw_eng_calls == [[]],
          f"calls={_hw_eng_calls!r}")

    _hw_eng_calls.clear()
    _recog_counts.clear()
    _max_live_engines[0] = 0
    import numpy as _np  # noqa: E402
    _custom_list = [{
        "id": "u1", "label_zh": "真声1", "label_en": "Voice 1",
        "ref_text": "你好", "wav_path": str(_dummy_wav),
        "is_long": False, "dur": 1.0, "samples": _np.zeros(16000, dtype=_np.float32),
    }]
    _r_all = P.run_benchmark(
        str(_hw_test_dir), use_suite=True, mode="all",
        custom_cases=_custom_list, use_voice_cache=False,
    )
    check("mode=all runs builtin with hotwords=[] then frees before loading+warming custom hotwords engine",
          _r_all.get("results")
          and _hw_eng_calls == [[], ["SecretBenchCheatWord"]]
          and _max_live_engines[0] == 1
          and _recog_counts == [2, 2],
          f"calls={_hw_eng_calls!r} max_live={_max_live_engines[0]} recog={_recog_counts!r}")
finally:
    P.AsrEngine = _orig_engine_cls2
    P.iter_model_dirs = _orig_iter
    P.transcribe_clip_realistic = _orig_transcribe
    if _orig_bench_mod_ensure is not None:
        _bs_mod.ensure_bench_suite = _orig_bench_mod_ensure

_ctrl.stop_worker()
_c5.stop_worker()

check("temp dir cleaned up (no %TEMP% leak)", rmtree_cleanup(_TMP), str(_TMP))
print("RUNTIME RESILIENCE TEST " + ("FAILED: " + ",".join(FAILS) if FAILS else "OK"), flush=True)
sys.exit(1 if FAILS else 0)
