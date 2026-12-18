# -*- coding: utf-8 -*-
"""退出确认弹窗：点「退出」应弹确认窗；按 Esc 取消不退出；点确认才发 exit。"""
import os
import re
import sys
import time
import tkinter as tk
from pathlib import Path

from _cleanup import rmtree_cleanup, scratch_dir  # noqa: E402

# 实例隔离：必须在 import main 之前重定向数据根与配置，否则导入期的
# seed_config() 与退出确认的 load/save_config_dict 会读写用户真实的配置。
_TMP = scratch_dir("l-s2t-quit-")
os.environ["LOCAL_SPEAK2TEXT_DATA_DIR"] = _TMP
os.environ["LOCAL_SPEAK2TEXT_CONFIG"] = str(Path(_TMP) / "config.json")

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from template import i18n  # noqa: E402
import main as M  # noqa: E402

i18n.init("zh")
overlay = M.Overlay()
ctrl = M.Controller(overlay, None)

state = {"exited": False}
errors = []
watchdog_id = [None]
orig_quit = overlay.root.quit


def _toplevels():
    try:
        return [w for w in overlay.root.winfo_children() if isinstance(w, tk.Toplevel)]
    except tk.TclError:
        return []


def _force_shutdown(reason=None):
    """记录可选异常、关闭所有子弹窗以退出嵌套 wait_window 并立即销毁主窗口。"""
    if reason is not None:
        errors.append(reason)
    ctrl.exit_requested = True
    if watchdog_id[0] is not None:
        try:
            overlay.root.after_cancel(watchdog_id[0])
        except Exception:
            pass
        watchdog_id[0] = None
    for child in list(_toplevels()):
        try:
            child.grab_release()
        except Exception:
            pass
        try:
            child.destroy()
        except Exception:
            pass
    try:
        orig_quit()
    except Exception:
        pass
    try:
        overlay.root.destroy()
    except Exception:
        pass


def _on_tk_exception(exc_type, exc_val, _exc_tb):
    err = exc_val if exc_val is not None else exc_type("Tk callback error")
    _force_shutdown(err)


overlay.root.report_callback_exception = _on_tk_exception


def guarded_quit():
    # exit 事件里会调 root.quit；拦截它以观察退出信号，随后由收尾阶段销毁窗口
    state["exited"] = True


overlay.root.quit = guarded_quit
overlay.root.after(40, ctrl.poll)


def _wait_until(predicate, on_ready, desc, timeout_s=4.0, step_ms=30):
    deadline = time.monotonic() + timeout_s

    def _tick():
        if errors:
            return
        if predicate():
            on_ready()
            return
        if time.monotonic() >= deadline:
            raise AssertionError("timeout waiting for: %s" % desc)
        overlay.root.after(step_ms, _tick)

    overlay.root.after(step_ms, _tick)


def _invoke_escape_binding(win, binding_script):
    """在无焦点无头桌面上 event_generate 被系统丢弃时，直接执行窗口已绑定的 <Escape> 回调。"""
    match = re.search(r"\[([^\s\]]+)", binding_script)
    assert match, "unexpected <Escape> binding script: %r" % (binding_script,)
    win.tk.call(
        match.group(1),
        "0", "??", "??", "??", "27", "0", "0", str(win),
        "0", "0", "\x1b", "0", "Escape", "65307", str(win), "2", "0", "0", "0",
    )


# 第一步：托盘点退出 -> 应弹确认窗，且尚未退出（_quit 在 Tray 上，走队列封送）
class FakeTray:
    controller = ctrl


M.Tray._quit(FakeTray, None, None)


def phase2():
    tops = _toplevels()
    assert tops, "confirm dialog missing"
    assert not state["exited"], "should NOT exit before confirmation"
    print("phase1: dialog shown, not exited", flush=True)
    # 第二步：验证 <Escape> 绑定存在且能关闭弹窗、仍不退出。
    win = tops[0]
    esc_binding = win.bind("<Escape>")
    assert esc_binding, "confirm dialog missing <Escape> binding"
    try:
        win.focus_force()
        win.update_idletasks()
    except tk.TclError:
        pass
    try:
        win.event_generate("<Escape>")
        overlay.root.update_idletasks()
    except tk.TclError:
        pass

    # 短轮询等待 event_generate 生效；若无焦点无头桌面丢弃合成按键，则直接调用已绑定的 <Escape> 回调验证
    esc_deadline = time.monotonic() + 0.35

    def _check_escape_closed():
        if errors:
            return
        if not _toplevels():
            phase3()
            return
        if time.monotonic() < esc_deadline:
            overlay.root.after(30, _check_escape_closed)
            return
        print("phase2: unfocused session fallback invoking bound <Escape> callback", flush=True)
        _invoke_escape_binding(win, esc_binding)
        _wait_until(lambda: not _toplevels(), phase3, "dialog closed after <Escape> binding")

    overlay.root.after(30, _check_escape_closed)


def phase3():
    tops = _toplevels()
    assert not tops, "dialog should be closed after cancel"
    assert not state["exited"], "cancel must not exit"
    print("phase2: cancel keeps app running", flush=True)
    # 第三步：再次点退出 -> 点「退出」确认 -> exit 事件入队 -> poll 处理 -> exited
    M.Tray._quit(FakeTray, None, None)
    _wait_until(lambda: bool(_toplevels()), phase4, "second confirm dialog shown")


def phase4():
    tops = _toplevels()
    assert tops, "confirm dialog missing on second quit"
    buttons = [
        b for t in tops for f in t.winfo_children()
        if isinstance(f, tk.Frame)
        for b in f.winfo_children() if isinstance(b, tk.Button)
    ]
    assert buttons, "confirm dialog buttons missing"
    confirm_label = i18n.t("quit_confirm_yes")
    yes_btn = next((b for b in buttons if b.cget("text") == confirm_label), buttons[0])
    yes_btn.invoke()
    _wait_until(
        lambda: state["exited"] and not _toplevels(),
        phase5,
        "confirmed quit to emit exit and close dialog",
    )


def phase5():
    assert state["exited"], "confirmed quit should exit"
    print("phase3: confirmed quit exits", flush=True)
    print("QUIT CONFIRM TEST OK", flush=True)
    _force_shutdown()


watchdog_id[0] = overlay.root.after(
    10000,
    lambda: _force_shutdown(TimeoutError("test_quit_confirm timed out after 10s")),
)
_wait_until(lambda: bool(_toplevels()), phase2, "first confirm dialog shown")

try:
    overlay.root.mainloop()
finally:
    ctrl.stop_worker()
    _cleaned = rmtree_cleanup(_TMP)

if errors:
    raise errors[0]
assert _cleaned, "temp dir not cleaned (leak): %s" % _TMP
