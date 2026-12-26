# -*- coding: utf-8 -*-
"""验证模型性能与准确度检测 UI 闭环：
  1. 关闭进度窗（× / Esc / 取消按钮）立刻置位 cancel_event、中止后台线程，且不弹出结果窗；
  2. 英文进度窗显示英文用例名且加载步数文案不被旧进度回调覆盖；取消中重按提示取消中而非复现禁用窗；
  3. 点击「后台运行」隐藏进度窗但后台继续执行，完成后自动弹出准确度结果窗（无强制置顶）；
  4. 结果窗展示速度档位(RTF)/参考匹配度/标点完整度、Master-Detail 逐条差异对比，并支持一键切换模型。
"""
import os
import sys
import threading
import time
import tkinter as tk
from pathlib import Path

from _cleanup import rmtree_cleanup, scratch_dir  # noqa: E402

# 实例隔离：必须在 import main 之前重定向数据根与配置
_TMP = scratch_dir("l-s2t-benchui-")
os.environ["LOCAL_SPEAK2TEXT_DATA_DIR"] = _TMP
os.environ["LOCAL_SPEAK2TEXT_CONFIG"] = str(Path(_TMP) / "config.json")

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from template import i18n  # noqa: E402
import pipeline as P  # noqa: E402
import main as M  # noqa: E402

FAILS = []


def check(name, ok, detail=""):
    print(("  ok  " if ok else "  FAIL") + " " + name + ("  " + detail if detail else ""), flush=True)
    if not ok:
        FAILS.append(name)


def pump_until(root, pred, timeout=15.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        root.update()
        if pred():
            return True
        time.sleep(0.02)
    root.update()
    return bool(pred())


i18n.init("zh")
overlay = M.Overlay()
ctrl = M.Controller(overlay, None)
notes = []
ctrl.notify = notes.append
overlay.root.after(40, ctrl.poll)

# ---------- Case A: 关闭进度窗（× / 取消）必须立即协作取消后台线程且不弹结果窗 ----------
cancel_probe = {"started": threading.Event(), "cancelled": False, "exited": threading.Event()}
orig_run_bench = M.run_benchmark


def _cancellable_bench(models_dir, progress_cb, cancel_event=None, use_suite=None, on_detail_progress=None, **kw):
    cancel_probe["started"].set()
    if on_detail_progress:
        on_detail_progress({
            "phase": "load", "model_idx": 1, "model_total": 2,
            "model_name": "mock-slow-model", "model_type": "sense_voice",
            "case_idx": 0, "case_total": 6, "case_label": "",
            "fraction": 0.15, "elapsed_s": 1.0, "eta_s": 12.0,
        })
    # 紧接着发送旧单行 progress 回调，验证不会覆写 bench_step_load
    progress_cb("load", "mock-slow-model")
    deadline = time.time() + 10.0
    while time.time() < deadline:
        if cancel_event is not None and cancel_event.is_set():
            cancel_probe["cancelled"] = True
            cancel_probe["exited"].set()
            return {"cancelled": True, "results": []}
        time.sleep(0.02)
    cancel_probe["exited"].set()
    return {"error": "timeout"}


M.run_benchmark = _cancellable_bench
try:
    ctrl._start_benchmark()
    check("A1 progress window created", ctrl._bench_win is not None and ctrl._bench_win.winfo_exists())
    check("A2 progress window is NOT forced topmost", not bool(ctrl._bench_win.attributes("-topmost")))
    check("A3 worker started", cancel_probe["started"].wait(3.0))
    # 抽干 detail 进度事件，验证 ETA、进度条已刷新且 bench_step_load 未被旧回调覆盖
    st_a = ctrl._bench_win._bench_state
    pump_until(overlay.root, lambda: int(st_a["pbar"]["value"]) >= 10, timeout=3.0)
    check("A4 progress bar, ETA & bench_step_load preserved (not clobbered by legacy callback)",
          int(st_a["pbar"]["value"]) >= 10
          and ("预计" in st_a["eta_var"].get())
          and ("1/2" in st_a["step_var"].get()),
          "val=%s step=%r eta=%r" % (st_a["pbar"]["value"], st_a["step_var"].get(), st_a["eta_var"].get()))
    # 验证英文界面下进度窗 case_label_en 无中文泄漏
    i18n.init("en")
    ctrl._bench_detail_progress({
        "phase": "case", "model_idx": 1, "model_total": 2,
        "model_name": "mock-sv", "model_type": "sense_voice",
        "case_idx": 2, "case_total": 6,
        "case_label": "中英混读技术词", "case_label_zh": "中英混读技术词", "case_label_en": "CN/EN Tech Terms",
        "fraction": 0.4, "elapsed_s": 2.0, "eta_s": 5.0,
    })
    en_step = st_a["step_var"].get()
    check("A4b English progress window renders English case_label_en with zero Chinese",
          "CN/EN Tech Terms" in en_step and not any("\u4e00" <= ch <= "\u9fff" for ch in en_step),
          repr(en_step))
    i18n.init("zh")
    # 模拟点击窗口关闭 ×（WM_DELETE_WINDOW -> _cancel_bench）
    st_a["cancel"]()
    check("A5 cancel sets cancel_event immediately", st_a["cancel_ev"].is_set())
    # 取消收尾期间重复点击「检测模型性能」应弹提示而不复现禁用窗
    notes.clear()
    ctrl._start_benchmark()
    check("A5b re-triggering benchmark during cancel notifies cancelling instead of deiconifying",
          any(i18n.t("bench_cancelling") in n for n in notes) and ctrl._bench_win.state() == "withdrawn",
          "notes=%r" % (notes,))
    check("A6 worker exited cleanly on cancel", cancel_probe["exited"].wait(3.0) and cancel_probe["cancelled"])
    pump_until(overlay.root, lambda: not ctrl._bench_running, timeout=3.0)
    check("A7 benchmark state reset & NO result window popped",
          (not ctrl._bench_running) and (ctrl._bench_result_win is None),
          "running=%s result_win=%r" % (ctrl._bench_running, ctrl._bench_result_win))
finally:
    M.run_benchmark = orig_run_bench


# ---------- Case B: 点击「后台运行」继续测速并在完成后自动弹出准确度结果窗 ----------
# 若本机存在 sensevoice-small-int8，则仅对其跑真实 6 条标准集（约 3 秒）；否则走仿真结果
_REAL_SV = Path(P.BASE_DIR) / "asr-modules" / "sensevoice-small-int8"
_REAL_MODELS_SUB = Path(_TMP) / "single-model-root"
_REAL_MODELS_SUB.mkdir(parents=True, exist_ok=True)
_use_real_sv = False
if (_REAL_SV / "model.int8.onnx").is_file() and (_REAL_SV / "tokens.txt").is_file():
    _link = _REAL_MODELS_SUB / "sensevoice-small-int8"
    try:
        os.symlink(str(_REAL_SV), str(_link), target_is_directory=True)
        _use_real_sv = True
    except OSError:
        # Windows 无开发者模式时用目录联接 mklink /J
        import subprocess
        r = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(_link), str(_REAL_SV)],
            capture_output=True, text=True,
        )
        _use_real_sv = r.returncode == 0 and _link.is_dir()

_orig_models_dir_fn = ctrl._active_models_dir
if _use_real_sv:
    ctrl._active_models_dir = lambda: str(_REAL_MODELS_SUB)
else:
    def _mock_accuracy_bench(models_dir, progress_cb, cancel_event=None, use_suite=None, on_detail_progress=None, **kw):
        if on_detail_progress:
            on_detail_progress({
                "phase": "case", "model_idx": 1, "model_total": 1,
                "model_name": "mock-sv", "model_type": "sense_voice",
                "case_idx": 1, "case_total": 2, "case_label": "日常口语",
                "fraction": 0.5, "elapsed_s": 0.3, "eta_s": 0.3,
            })
        time.sleep(0.15)
        fake_dir = str(Path(_TMP) / "mock-sv")
        os.makedirs(fake_dir, exist_ok=True)
        return {
            "audio_sec": 12.0, "long_sec": 8.0, "suite_version": "1.0.0",
            "has_accuracy": True, "case_count": 2,
            "reco": "mock-sv", "reco_fast": "mock-sv", "reco_accurate": "mock-sv",
            "results": [{
                "name": "mock-sv", "path": fake_dir, "type": "sense_voice",
                "load_s": 0.4, "rtf_short": 0.04, "rtf_long": 0.04,
                "speed_tier": "bench_speed_instant", "accuracy_pct": 95.5,
                "punct_pct": 90.0, "chars": 20, "ok": True,
                "cases": [
                    {"id": "01_daily_cn", "label_zh": "日常口语", "label_en": "Daily CN",
                     "dur": 5.0, "rtf": 0.04, "ref": "今天上午的周会提前开始。",
                     "hyp": "今天上午的周会提前开了。", "accuracy_pct": 91.7, "punct_pct": 100.0},
                ],
            }],
        }
    M.run_benchmark = _mock_accuracy_bench

try:
    ctrl._start_benchmark()
    check("B1 progress window opened (real_sv=%s)" % _use_real_sv,
          ctrl._bench_win is not None and ctrl._bench_win.winfo_exists())
    # 点击「后台运行」隐藏窗口
    ctrl._bench_win._bench_state["run_in_background"]()
    overlay.root.update()
    check("B2 Run in background hides progress window while still running",
          ctrl._bench_bg and (ctrl._bench_win is not None) and (ctrl._bench_win.state() == "withdrawn"))
    # 等后台测速完成并弹出结果窗
    finished = pump_until(overlay.root, lambda: (not ctrl._bench_running) and (ctrl._bench_result_win is not None), timeout=90.0)
    check("B3 result window popped automatically after background finish", finished)
    rwin = ctrl._bench_result_win
    if rwin is not None and rwin.winfo_exists():
        check("B4 result window is NOT forced topmost", not bool(rwin.attributes("-topmost")))
        rst = rwin._result_state
        check("B5 tree has at least 1 benchmark row", len(rst["rows"]) >= 1, "rows=%d" % len(rst["rows"]))
        det = rst["detail_text"]
        check("B6 detail diff text populated automatically",
              det is not None and len(det.get("1.0", "end").strip()) > 20)
        # 测试一键切换按钮路由到 _switch_model_dir（返回 True 时关闭结果窗，返回 False 保持窗口）
        switched = []
        orig_sw = ctrl._switch_model_dir
        ctrl._switch_model_dir = lambda p: (switched.append(p), True)[1]
        try:
            rst["switch_selected"]()
            overlay.root.update()
            check("B7 one-click switch dispatches selected model path & closes result window",
                  len(switched) == 1 and ctrl._bench_result_win is None,
                  "switched=%r" % (switched,))
        finally:
            ctrl._switch_model_dir = orig_sw
finally:
    M.run_benchmark = orig_run_bench
    ctrl._active_models_dir = _orig_models_dir_fn
    # 清理联接目录（仅删联接本身，绝不删真实模型目录）
    _junc = _REAL_MODELS_SUB / "sensevoice-small-int8"
    if _junc.exists() or _junc.is_symlink():
        try:
            os.rmdir(str(_junc))
        except OSError:
            try:
                _junc.unlink()
            except OSError:
                pass

ctrl.exit_requested = True
ctrl.stop_worker()
ctrl.hook.stop()
overlay.root.quit()
overlay.root.destroy()

check("temp dir cleaned up (no %TEMP% leak)", rmtree_cleanup(_TMP), str(_TMP))
print("BENCH UI TEST " + ("FAILED: " + ",".join(FAILS) if FAILS else "OK"), flush=True)
sys.exit(1 if FAILS else 0)
