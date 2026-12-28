# -*- coding: utf-8 -*-
"""UI、浮窗、托盘、多屏、段号去重与快捷键设置弹窗全量隔离单测。"""
import ctypes
import json
import os
import sys
import tkinter as tk
import types
from pathlib import Path

from _cleanup import rmtree_cleanup, scratch_dir  # noqa: E402

_TMP = scratch_dir("l-s2t-ui-res-")
os.environ["LOCAL_SPEAK2TEXT_DATA_DIR"] = _TMP
os.environ["LOCAL_SPEAK2TEXT_CONFIG"] = str(Path(_TMP) / "config.json")

_SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(_SRC))

import hotkeys as HK  # noqa: E402
import main as M  # noqa: E402
from template import i18n  # noqa: E402

i18n.init("zh")
FAILS = []


def check(name, ok, detail=""):
    print(("  ok  " if ok else "  FAIL") + " " + name + ("  " + str(detail) if detail else ""),
          flush=True)
    if not ok:
        FAILS.append(name)


# 预先写入老版本配置（不含 4 个热键键 + 含自定义未知键），验证读取不覆写原文件、保存合并保留未知键
_CFG_FILE = Path(M.CONFIG_PATH)
_LEGACY_CFG = {
    "auto_gain": True,
    "language": "zh",
    "model_dir": "asr-modules/sensevoice-small-int8",
    "user_custom_keep": "keep-me-intact",
}
_CFG_FILE.write_text(json.dumps(_LEGACY_CFG, ensure_ascii=False, indent=2), encoding="utf-8")

overlay = M.Overlay()
ctrl = M.Controller(overlay, None)
notes = []
ctrl.notify = notes.append

try:
    # ---------- 0. 老配置缺省新键无感回落默认且不覆写磁盘原文件 ----------
    raw_after_init = json.loads(_CFG_FILE.read_text(encoding="utf-8"))
    check("0 legacy config loads defaults without rewriting user config.json",
          ctrl.hold_spec.canonical == "rctrl"
          and ctrl.toggle_spec.canonical == "lctrl+space"
          and ctrl.hold_tap_ms == 150
          and ctrl.hold_release_debounce_ms == 200
          and raw_after_init == _LEGACY_CFG,
          repr(raw_after_init))

    # ---------- 1. 浮窗 GA_ROOT WS_EX_NOACTIVATE 与反复无焦点展示 ----------
    target_win = tk.Toplevel(overlay.root)
    target_win.geometry("240x80+40+40")
    target_win.deiconify()
    target_win.update()
    target_win.focus_force()
    target_win.update()
    target_hwnd = int(ctypes.windll.user32.GetAncestor(ctypes.wintypes.HWND(target_win.winfo_id()), M.GA_ROOT) or target_win.winfo_id())
    fg_before = int(ctypes.windll.user32.GetForegroundWindow() or 0)
    hwnd = overlay._root_hwnd()
    all_no_steal = True
    for _ in range(3):
        overlay.show("hold")
        overlay.root.update()
        fg_after = int(ctypes.windll.user32.GetForegroundWindow() or 0)
        if not overlay.is_visible() or fg_after == hwnd or fg_after != fg_before:
            all_no_steal = False
        overlay.hide()
        overlay.root.update_idletasks()
    ex = int(M._get_window_long(ctypes.wintypes.HWND(hwnd), M.GWL_EXSTYLE))
    check("1 overlay GA_ROOT has WS_EX_NOACTIVATE and WS_EX_TOOLWINDOW",
          bool(ex & M.WS_EX_NOACTIVATE) and bool(ex & M.WS_EX_TOOLWINDOW),
          f"hwnd={hwnd} ex={ex:#x}")
    check("1 precondition: overlay itself does not hold foreground focus before overlay.show()",
          fg_before != hwnd,
          f"fg_before={fg_before} target={target_hwnd} overlay={hwnd}")
    check("1 overlay.show() preserves foreground focus across 3 consecutive shows",
          all_no_steal, f"fg_before={fg_before} hwnd={hwnd}")
    target_win.destroy()

    # ---------- 2. 收尾严格先 hide 再 type_text、粘贴失败告警、且双击 rearm 在 type_text 之后 ----------
    order = []
    orig_hide = overlay.hide
    orig_type = M.type_text
    orig_post = ctrl._post_action
    try:
        def _rec_hide():
            order.append("hide")
            orig_hide()

        def _rec_type_fail(text):
            order.append(("type", text))
            return False

        def _rec_post(*a):
            order.append(("post", a))

        overlay.hide = _rec_hide
        M.type_text = _rec_type_fail
        ctrl._post_action = _rec_post
        notes.clear()
        ctrl.active = True
        ctrl.committed = "测试首句"
        ctrl.live = ""
        ctrl._hold_rearm_pending = True
        ctrl._hold_phys_down = True
        ctrl._handle(("finish", False))
        check("2 finish runs hide -> type_text -> deferred rearm in strict order",
              order == ["hide", ("type", "测试首句"), ("post", ("start", "hold", True))],
              repr(order))
        check("2 type_text returning False notifies user (never silently drops text)",
              len(notes) == 1 and notes[0] == i18n.t("notify_paste_failed"), repr(notes))

        # 极限场景：grace_ms=0 双击续录期间若用户在 type_text 60ms 内松手，finally 复核后取消起录并回 IDLE
        order.clear()
        ctrl.hold_release_debounce_ms = 0
        ctrl._pending_mode = None
        ctrl._hold_state = M._HOLD_IDLE

        def _type_with_mid_release(text):
            order.append(("type_rel", text))
            ctrl._on_up(HK.VK_RCONTROL, False)
            return True

        M.type_text = _type_with_mid_release
        ctrl.active = True
        ctrl.committed = "第二句"
        ctrl.live = ""
        ctrl._hold_rearm_pending = True
        ctrl._hold_phys_down = True
        ctrl._handle(("finish", False))
        check("2 releasing hold key during type_text with grace=0 aborts deferred rearm cleanly",
              order[:2] == ["hide", ("type_rel", "第二句")]
              and ("post", ("start", "hold", True)) not in order
              and ctrl._hold_state == M._HOLD_IDLE
              and ctrl._pending_mode is None,
              f"order={order} state={ctrl._hold_state} pending={ctrl._pending_mode}")
        ctrl.hold_release_debounce_ms = HK.DEFAULT_HOLD_RELEASE_DEBOUNCE_MS
    finally:
        overlay.hide = orig_hide
        M.type_text = orig_type
        ctrl._post_action = orig_post
        ctrl._hold_rearm_pending = False
        ctrl._hold_phys_down = False
        ctrl._pending_mode = None
        ctrl._hold_state = M._HOLD_IDLE

    # ---------- 3. 麦克风打开失败在浮窗隐藏态下主动可见报错 + 托盘提示 ----------
    notes.clear()
    overlay.hide()
    overlay.root.update_idletasks()
    check("3 precondition: overlay is hidden", not overlay.is_visible())
    ctrl._handle(("error", "无法打开麦克风"))
    overlay.root.update_idletasks()
    check("3 error while hidden reveals overlay and posts tray notification",
          overlay.is_visible() and "无法打开麦克风" in overlay.status.cget("text")
          and any("无法打开麦克风" in n for n in notes),
          f"vis={overlay.is_visible()} status={overlay.status.cget('text')!r} notes={notes}")
    overlay.hide()

    # ---------- 4. 多屏负坐标工作区定位与动态高度 ----------
    orig_work = overlay._monitor_work_area
    orig_px = overlay.root.winfo_pointerx
    orig_py = overlay.root.winfo_pointery
    try:
        overlay._monitor_work_area = lambda px, py: (-1920, 0, 0, 1040)
        overlay.root.winfo_pointerx = lambda: -500
        overlay.root.winfo_pointery = lambda: 980
        overlay._anchor_x = None
        overlay._anchor_bottom = None
        overlay._work_rect = None
        h3 = overlay._calc_height(3)
        overlay._place(M.WINDOW_WIDTH, h3)
        check("4 negative-X secondary monitor keeps overlay inside left monitor work area",
              -1912 <= overlay._anchor_x <= -M.WINDOW_WIDTH - 8
              and overlay._anchor_bottom <= 1040 - 8,
              f"x={overlay._anchor_x} bottom={overlay._anchor_bottom} h={h3}")
        orig_reqh = overlay.status.winfo_reqheight
        try:
            overlay.status.winfo_reqheight = lambda: 42
            h_hidpi = overlay._calc_height(3)
            check("4 dynamic height reflects status.winfo_reqheight() for High DPI",
                  h_hidpi == 3 * overlay._line_h + 44, f"h_hidpi={h_hidpi}")
        finally:
            overlay.status.winfo_reqheight = orig_reqh
    finally:
        overlay._monitor_work_area = orig_work
        overlay.root.winfo_pointerx = orig_px
        overlay.root.winfo_pointery = orig_py

    # ---------- 5. seg_id > last_seg 防迟到重复显示/双倍粘贴 + 跨段空预览防闪空 ----------
    ctrl._reset_session_ui()
    ctrl.active = True
    ctrl._handle(("commit", 1, "你好"))
    ctrl._handle(("live", 1, "你好"))
    check("5 late live with seg_id == last_seg is dropped (no double paste)",
          ctrl.committed == "你好" and ctrl.live == "",
          f"committed={ctrl.committed!r} live={ctrl.live!r}")
    ctrl._reset_session_ui()
    ctrl.active = True
    ctrl._handle(("live", 2, "第二句草稿"))
    ctrl._handle(("commit", 1, "第一句"))
    check("5 earlier commit does not flash-clear newer segment live text",
          ctrl.committed == "第一句" and ctrl.live == "第二句草稿" and ctrl._live_seg == 2,
          f"committed={ctrl.committed!r} live={ctrl.live!r} live_seg={ctrl._live_seg}")
    # 新段空预览不提前闪空上一段未定稿灰字
    ctrl._handle(("live", 3, ""))
    check("5 empty live for next segment does not flash-clear uncommitted live text",
          ctrl.live == "第二句草稿" and ctrl._live_seg == 2,
          f"live={ctrl.live!r} live_seg={ctrl._live_seg}")
    ctrl._reset_session_ui()

    # ---------- 6. 托盘开关异常处理与即时刷新 ----------
    tray_stub = object.__new__(M.Tray)
    tray_stub.controller = ctrl
    tray_stub.icon = types.SimpleNamespace(title="")
    tray_stub.status_text = ""
    tray_stub._idle_title = ""
    tray_notes = []
    tray_refreshes = []
    tray_stub.notify = lambda msg, title=M.APP_NAME: tray_notes.append(msg)
    tray_stub.refresh = lambda: tray_refreshes.append(tray_stub.status_text)

    tray_stub.set_title("local-speak2text - 就绪 [sense_voice]")
    check("6a Tray.set_title triggers immediate refresh()",
          len(tray_refreshes) == 1 and tray_stub.status_text == "local-speak2text - 就绪 [sense_voice]",
          repr(tray_refreshes))

    orig_is_as = M.is_autostart_enabled
    orig_set_as = M.set_autostart
    try:
        M.is_autostart_enabled = lambda: False

        def _deny_as(_v):
            raise PermissionError("registry denied")

        M.set_autostart = _deny_as
        tray_notes.clear()
        tray_stub._toggle_autostart(None, None)
        check("6b _toggle_autostart catches OSError and notifies",
              len(tray_notes) == 1 and "registry denied" in tray_notes[0], repr(tray_notes))
    finally:
        M.is_autostart_enabled = orig_is_as
        M.set_autostart = orig_set_as

    orig_save = M.save_config_dict
    orig_set_gain = M.set_mic_gain_db
    gain_calls = []
    try:
        M.set_mic_gain_db = gain_calls.append
        M.save_config_dict = lambda _cfg: (_ for _ in ()).throw(OSError("disk full"))
        tray_notes.clear()
        tray_stub._select_mic_gain(15)
        check("6c _select_mic_gain failure keeps runtime mic_gain_db unchanged and notifies",
              gain_calls == [] and len(tray_notes) == 1 and "disk full" in tray_notes[0],
              f"gains={gain_calls} notes={tray_notes}")

        M.save_config_dict = orig_save
        tray_refreshes.clear()
        tray_stub._select_mic_gain(15)
        check("6c _select_mic_gain success applies runtime mic_gain_db and calls refresh()",
              gain_calls == [15] and len(tray_refreshes) >= 1,
              f"gains={gain_calls} refreshes={len(tray_refreshes)}")
    finally:
        M.save_config_dict = orig_save
        M.set_mic_gain_db = orig_set_gain
        M.set_mic_gain_db(0)

    ctrl.engine = None
    ctrl._model_load_failed = True
    ctrl.active = False
    i18n.init("zh")
    tray_stub._toggle_language(None, None)
    check("6d _toggle_language updates title when model load failed",
          "model load failed" in tray_stub.status_text, repr(tray_stub.status_text))
    ctrl._model_load_failed = False
    tray_stub._toggle_language(None, None)
    check("6d _toggle_language updates title when model still loading",
          "正在加载模型" in tray_stub.status_text, repr(tray_stub.status_text))
    ctrl.engine = types.SimpleNamespace(model_type="sense_voice")
    ctrl.active = True
    tray_stub._toggle_language(None, None)
    check("6d _toggle_language updates recording icon title while recording",
          "recording" in tray_stub.icon.title, repr(tray_stub.icon.title))
    ctrl.active = False
    ctrl.engine = None
    i18n.init("zh")

    # ---------- 7. 模态弹窗防重入、录制中拦截切模型与 poll 嵌套续约 ----------
    orig_askdir = M.filedialog.askdirectory
    orig_confirm_dlg = M.tray_kit.confirm_quit_dialog
    try:
        notes.clear()
        ctrl.active = True
        ask_calls = []
        M.filedialog.askdirectory = lambda **_kw: ask_calls.append(1) or ""
        ctrl._choose_model_dir()
        check("7 _choose_model_dir blocked while recording",
              ask_calls == [] and notes == [i18n.t("notify_busy_recording")],
              f"calls={ask_calls} notes={notes}")
        ctrl.active = False

        def _reenter_choose(**_kw):
            ask_calls.append(1)
            ctrl._choose_model_dir()
            return ""

        M.filedialog.askdirectory = _reenter_choose
        ctrl._choose_model_dir()
        check("7 _choose_model_dir prevents re-entry", len(ask_calls) == 1, repr(ask_calls))

        quit_calls = []
        poll_was_scheduled = []

        def _reenter_quit(*_a, **_k):
            quit_calls.append(1)
            poll_was_scheduled.append(ctrl._poll_scheduled)
            ctrl._confirm_quit()
            return {"go": False}

        M.tray_kit.confirm_quit_dialog = _reenter_quit
        ctrl.ui_q.put(("quit_confirm",))
        ctrl.poll()
        check("7 _confirm_quit prevents re-entry and poll reschedules before nested modal",
              len(quit_calls) == 1 and poll_was_scheduled == [True],
              f"calls={quit_calls} scheduled={poll_was_scheduled}")
    finally:
        M.filedialog.askdirectory = orig_askdir
        M.tray_kit.confirm_quit_dialog = orig_confirm_dlg

    # ---------- 8. 托盘「快捷键设置…」弹窗：录制拦截、单实例、防自激、重复键录单修饰、点输入框退录键、校验、保存热生效 ----------
    notes.clear()
    ctrl.active = True
    ctrl._open_hotkeys_dialog()
    check("8a hotkey dialog blocked while recording",
          ctrl._hotkeys_win is None and notes == [i18n.t("notify_busy_recording")],
          f"win={ctrl._hotkeys_win} notes={notes}")
    ctrl.active = False

    ctrl._open_hotkeys_dialog()
    overlay.root.update_idletasks()
    win1 = ctrl._hotkeys_win
    ctrl._open_hotkeys_dialog()
    tops = [w for w in overlay.root.winfo_children() if isinstance(w, tk.Toplevel)]
    check("8b hotkey dialog is single-instance",
          win1 is not None and ctrl._hotkeys_win is win1 and len(tops) == 1,
          f"tops={len(tops)}")

    st = win1._hotkeys_state

    # 8c. 录键期防自激 + 按住单修饰键触发系统重复键 (>0.5s) 仍可顺利录上
    started_in_capture = []
    orig_post2 = ctrl._post_action
    orig_mods2 = ctrl._active_modifiers
    try:
        ctrl._post_action = lambda *a: started_in_capture.append(a)
        ctrl._active_modifiers = lambda: frozenset()
        st["begin_capture"]("hold")
        check("8c begin_capture installs capture_cb on Controller", ctrl._capture_cb is not None)
        ctrl._on_down(HK.VK_RMENU, False)
        ctrl._on_down(HK.VK_RMENU, False)  # 模拟按住 >0.5s 触发系统重复按下
        ctrl._on_up(HK.VK_RMENU, False)
        ctrl.poll()
        check("8c single-modifier capture succeeds despite OS key-repeat and never triggers dictation",
              started_in_capture == [] and ctrl._hold_state == M._HOLD_IDLE
              and st["draft"]["hold"].canonical == "ralt"
              and st["hold_var"].get() == "右 Alt"
              and ctrl._capture_cb is None,
              f"posted={started_in_capture} hold={st['draft']['hold'].canonical} var={st['hold_var'].get()!r}")
    finally:
        ctrl._post_action = orig_post2
        ctrl._active_modifiers = orig_mods2

    # 8c-2. 录键态点击/聚焦同一窗口内的毫秒输入框立即退出录键，输入数字不被吞、不报错
    st["begin_capture"]("hold")
    check("8c-2 capturing active before clicking tap_entry", ctrl._capture_cb is not None)
    st["tap_entry"].focus_force()
    win1.update()
    sw_digit = ctrl._on_down(ord("1"), False)
    ctrl._on_up(ord("1"), False)
    ctrl.poll()
    check("8c-2 focusing tap_entry cancels capture so typing digits is NOT swallowed or errored",
          ctrl._capture_cb is None and sw_digit is False and st["err_var"].get() == "",
          f"cb={ctrl._capture_cb} sw={sw_digit} err={st['err_var'].get()!r}")
    st["begin_capture"]("toggle")
    st["grace_entry"].event_generate("<Button-1>")
    win1.update()
    check("8c-2 clicking grace_entry also cancels capture immediately",
          ctrl._capture_cb is None and st["draft"]["capturing"] is None)

    # 8d. 校验与 Esc 行为：无修饰 Esc 静默取消录键不报红字；带修饰 Ctrl+Esc 报保留键红字
    st["begin_capture"]("hold")
    st["handle_capture"]("down", HK.VK_ESCAPE, frozenset())
    check("8d bare Esc cancels capture cleanly without angry red error",
          ctrl._capture_cb is None and st["err_var"].get() == "",
          f"err={st['err_var'].get()!r}")

    st["begin_capture"]("hold")
    st["handle_capture"]("down", HK.VK_ESCAPE, frozenset({HK.VK_LCONTROL}))
    check("8d Ctrl+Esc shows reserved Esc error",
          ctrl._capture_cb is None and st["err_var"].get() == i18n.t("hotkeys_err_esc"))

    st["begin_capture"]("hold")
    st["handle_capture"]("down", HK.VK_LWIN, frozenset())
    st["handle_capture"]("up", HK.VK_LWIN, frozenset())
    check("8d bare Win blocked during capture",
          st["err_var"].get() == i18n.t("hotkeys_err_bare_win"))

    st["begin_capture"]("toggle")
    st["handle_capture"]("down", HK.VK_LCONTROL, frozenset())
    st["handle_capture"]("up", HK.VK_LCONTROL, frozenset())
    check("8d single modifier blocked for toggle",
          st["err_var"].get() == i18n.t("hotkeys_err_toggle_single_mod"))

    # 先把 hold 置回 rctrl，toggle 录成 rctrl+space -> 同侧冲突拦截
    st["begin_capture"]("hold")
    st["handle_capture"]("down", HK.VK_RCONTROL, frozenset())
    st["handle_capture"]("up", HK.VK_RCONTROL, frozenset())
    st["begin_capture"]("toggle")
    st["handle_capture"]("down", HK.VK_SPACE, frozenset({HK.VK_RCONTROL}))
    st["save"]()
    check("8d same-side conflict (rctrl vs rctrl+space) blocked on save",
          st["err_var"].get() == i18n.t("hotkeys_err_conflict_mod") and ctrl._hotkeys_win is win1)

    st["tap_var"].set("999")
    st["save"]()
    check("8d out-of-range debounce ms blocked on save",
          st["err_var"].get() == i18n.t("hotkeys_err_ms_range"))

    # 8d-2. 窗口打开期间若录音启动，点保存亦拦截
    ctrl.active = True
    st["save"]()
    check("8d-2 save blocked if recording became active while dialog open",
          st["err_var"].get() == i18n.t("notify_busy_recording") and ctrl._hotkeys_win is win1)
    ctrl.active = False

    # 8e. 合法修改保存：热生效 + 磁盘持久化 + 保留未知键 + 4 处动态文案同步更新
    st["begin_capture"]("hold")
    st["handle_capture"]("down", HK.VK_SPACE, frozenset({HK.VK_LMENU}))
    st["begin_capture"]("toggle")
    st["handle_capture"]("down", HK.SINGLE_FUNCTION_NAME_TO_VK["f8"], frozenset())
    st["tap_var"].set("120")
    st["grace_var"].set("180")
    notes.clear()
    st["save"]()
    overlay.root.update_idletasks()

    saved_cfg = json.loads(_CFG_FILE.read_text(encoding="utf-8"))
    check("8e save persists custom hotkeys/ms, preserves unknown keys, and hot-reloads Controller",
          ctrl._hotkeys_win is None
          and ctrl._capture_cb is None
          and ctrl.hold_spec.canonical == "lalt+space"
          and ctrl.toggle_spec.canonical == "f8"
          and ctrl.hold_tap_ms == 120
          and ctrl.hold_release_debounce_ms == 180
          and saved_cfg.get("hotkey_hold") == "lalt+space"
          and saved_cfg.get("hotkey_toggle") == "f8"
          and saved_cfg.get("hold_tap_ms") == 120
          and saved_cfg.get("hold_release_debounce_ms") == 180
          and saved_cfg.get("user_custom_keep") == "keep-me-intact",
          repr(saved_cfg))

    i18n.init("zh")
    h_zh, t_zh = ctrl.hotkey_labels("zh")
    check("8e zh dynamic strings reflect custom hotkeys",
          "左 Alt+空格" in i18n.t("status_listening_hold", hold=h_zh)
          and "F8" in i18n.t("status_listening_cont", toggle=t_zh)
          and "左 Alt+空格" in i18n.t("notify_ready", hold=h_zh, model="sense_voice")
          and "左 Alt+空格" in i18n.t("help_body", hold=h_zh, toggle=t_zh)
          and "F8" in i18n.t("help_body", hold=h_zh, toggle=t_zh))
    i18n.init("en")
    h_en, t_en = ctrl.hotkey_labels("en")
    check("8e en dynamic strings reflect custom hotkeys",
          "Left-Alt+Space" in i18n.t("status_listening_hold", hold=h_en)
          and "F8" in i18n.t("status_listening_cont", toggle=t_en)
          and "Left-Alt+Space" in i18n.t("notify_ready", hold=h_en, model="sense_voice")
          and "Left-Alt+Space" in i18n.t("help_body", hold=h_en, toggle=t_en)
          and "F8" in i18n.t("help_body", hold=h_en, toggle=t_en))
    i18n.init("zh")

    # 8f. 清除单个/全部快捷键（无快捷键模式）、置灰防抖框、持久化与就绪通知自适应 + 恢复默认一键还原
    ctrl._open_hotkeys_dialog()
    overlay.root.update_idletasks()
    st_clr = ctrl._hotkeys_win._hotkeys_state
    # 故意先填非法毫秒值再点清除 hold，确保置灰后保存不会被不可编辑的输入框卡死
    st_clr["tap_var"].set("999")
    st_clr["clear_slot"]("hold")
    check("8f-1 clearing hold disables tap/grace entries and shows disabled label",
          st_clr["draft"]["hold"] is None
          and st_clr["hold_var"].get() == "无（已禁用）"
          and str(st_clr["tap_entry"].cget("state")) == "disabled"
          and str(st_clr["grace_entry"].cget("state")) == "disabled")
    notes.clear()
    st_clr["save"]()
    overlay.root.update_idletasks()
    saved_no_hold = json.loads(_CFG_FILE.read_text(encoding="utf-8"))
    i18n.init("zh")
    ready_zh_tog = ctrl._ready_notify_text("sense_voice")
    i18n.init("en")
    ready_en_tog = ctrl._ready_notify_text("sense_voice")
    i18n.init("zh")
    check("8f-2 saving cleared hold persists empty string, keeps previous valid ms, and updates ready toast",
          ctrl._hotkeys_win is None
          and ctrl.hold_spec is None
          and ctrl.toggle_spec.canonical == "f8"
          and ctrl.hold_tap_ms == 120
          and saved_no_hold.get("hotkey_hold") == ""
          and saved_no_hold.get("hotkey_toggle") == "f8"
          and "F8" in ready_zh_tog and "无（已禁用）" not in ready_zh_tog
          and "F8" in ready_en_tog and "None (Disabled)" not in ready_en_tog,
          f"cfg={saved_no_hold} zh={ready_zh_tog!r} en={ready_en_tog!r}")

    ctrl._open_hotkeys_dialog()
    overlay.root.update_idletasks()
    st_clr2 = ctrl._hotkeys_win._hotkeys_state
    check("8f-3 re-opening dialog with hold=None keeps tap/grace disabled",
          str(st_clr2["tap_entry"].cget("state")) == "disabled"
          and str(st_clr2["grace_entry"].cget("state")) == "disabled")
    st_clr2["clear_slot"]("toggle")
    notes.clear()
    st_clr2["save"]()
    overlay.root.update_idletasks()
    saved_no_both = json.loads(_CFG_FILE.read_text(encoding="utf-8"))
    reloaded_warns = []
    reloaded_none = HK.load_hotkey_settings(saved_no_both, log=reloaded_warns.append)
    i18n.init("zh")
    ready_zh_off = ctrl._ready_notify_text("sense_voice")
    i18n.init("en")
    ready_en_off = ctrl._ready_notify_text("sense_voice")
    i18n.init("zh")
    check("8f-4 saving both cleared persists empty strings, notifies disabled, and reloads cleanly",
          ctrl.hold_spec is None and ctrl.toggle_spec is None
          and saved_no_both.get("hotkey_hold") == ""
          and saved_no_both.get("hotkey_toggle") == ""
          and notes == [i18n.t("hotkeys_disabled_saved")]
          and reloaded_none["hold_spec"] is None
          and reloaded_none["toggle_spec"] is None
          and not reloaded_warns
          and ready_zh_off == i18n.t("notify_ready_disabled", model="sense_voice")
          and "hotkeys disabled" in ready_en_off,
          f"notes={notes} warns={reloaded_warns} en={ready_en_off!r}")

    # 8g. 恢复默认重新启用防抖输入框、给出中性保存提示并保存生效
    ctrl._open_hotkeys_dialog()
    overlay.root.update_idletasks()
    st2 = ctrl._hotkeys_win._hotkeys_state
    st2["reset_defaults"]()
    check("8g reset_defaults re-enables tap/grace entries and shows neutral save hint",
          str(st2["tap_entry"].cget("state")) == "normal"
          and str(st2["grace_entry"].cget("state")) == "normal"
          and st2["err_var"].get() == i18n.t("hotkeys_reset_hint"),
          repr(st2["err_var"].get()))
    st2["save"]()
    check("8g reset_defaults + save restores rctrl / lctrl+space / 150 / 200",
          ctrl.hold_spec.canonical == "rctrl"
          and ctrl.toggle_spec.canonical == "lctrl+space"
          and ctrl.hold_tap_ms == 150
          and ctrl.hold_release_debounce_ms == 200)
finally:
    ctrl.exit_requested = True
    ctrl.stop_worker()
    try:
        overlay.quit()
    except Exception:
        pass

check("temp dir cleaned up (no %TEMP% leak)", rmtree_cleanup(_TMP), str(_TMP))
print("UI HOTKEY RESILIENCE TEST " + ("FAILED: " + ",".join(FAILS) if FAILS else "OK"), flush=True)
sys.exit(1 if FAILS else 0)
