# -*- coding: utf-8 -*-
"""一体化模型评测中心（非置顶、可缩放 4 Tab 窗口）。

Tabs:
  0 ("voice"): 我的真声用例库（6 套只读内置模板 + 复制为自定义 + 无限自定义 + 60s 录音 + ▶ 试听 + 照稿实读/仅测组合分离）
  1 ("combo"): ASR + LLM 组合评测（两阶段 O(M+N) 零重复解码 + 四态不抢答提示 + 悬浮说明 + 三行对照 + ▶ 试听 + 一键应用组合不关窗）
  2 ("asr"):   语音模型单测 (ASR)（独立「本人真声」列 + 内置实战缓存复用 + 逐条 ▶ 试听 + 切换不关窗）
  3 ("llm"):   语义模型单测 (LLM)（24 题离线语义缓存复用 + 未通过置顶 + 切换不关窗）

核心交互不变量：
  1. 打开/浏览评测中心与一键切换模型/组合**绝不锁全局听写热键**、**绝不自动关闭窗口**；
     仅在 Tab 1 主动录音期间（开始录音 -> 结束录音/切页/关窗）置位 `ctrl._recording_custom_sample = True`；
  2. 所有 7 类边界（删录音/删用例、清空全部、开始录音、切 Tab、启动任意测速、切换模型/组合、关窗）
     前一律同步调用 `bench_cache.stop_wav_playback()` 释放文件句柄。
"""
import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import subprocess
import sys
import tkinter as tk
from tkinter import messagebox, ttk

from template import i18n
import bench_cache
import bench_suite
import pipeline
import semantic as semantic_mod
import semantic_bench


_TAB_KEYS = ("voice", "combo", "asr", "llm")


def _norm_path(p):
    if not p:
        return ""
    try:
        return os.path.normcase(os.path.abspath(str(p)))
    except Exception:
        return str(p)


def _format_gain_db(db):
    v = int(db)
    return ("+%d dB" % v) if v > 0 else ("%d dB" % v)


def _is_active_asr_path(model_path):
    cur = getattr(pipeline, "MODEL_DIR", "") or ""
    return bool(cur and model_path and _norm_path(cur) == _norm_path(model_path))


def _active_llm_norm(ctrl):
    base_dir = str(getattr(pipeline, "BASE_DIR", ""))
    llm_dir = ctrl._llm_models_dir() if hasattr(ctrl, "_llm_models_dir") else pipeline.resolve_llm_models_dir()
    active = semantic_mod.resolve_active_llm_model(
        base_dir, getattr(pipeline, "SEMANTIC_MODEL_PATH", ""), llm_dir=llm_dir
    )
    return _norm_path(active) if active else ""


class _BC_MONITORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", wintypes.RECT),
        ("rcWork", wintypes.RECT),
        ("dwFlags", wintypes.DWORD),
    ]


_BC_USER32 = None
if sys.platform == "win32":
    try:
        # 独立 WinDLL 实例，杜绝与 main.py 绑定到全局 ctypes.windll.user32.GetMonitorInfoW 的 argtypes 冲突
        _BC_USER32 = ctypes.WinDLL("user32")
        _BC_USER32.MonitorFromPoint.argtypes = [wintypes.POINT, wintypes.DWORD]
        _BC_USER32.MonitorFromPoint.restype = ctypes.c_void_p
        _BC_USER32.GetMonitorInfoW.argtypes = [ctypes.c_void_p, ctypes.POINTER(_BC_MONITORINFO)]
        _BC_USER32.GetMonitorInfoW.restype = wintypes.BOOL
    except Exception:
        _BC_USER32 = None


def _monitor_work_rect_for_point(px, py, fallback_w=1920, fallback_h=1080):
    """返回点 (px, py) 所在显示器的工作区 `(left, top, right, bottom)`，多屏负坐标安全。"""
    if _BC_USER32 is not None:
        try:
            pt = wintypes.POINT(int(px), int(py))
            hmon = _BC_USER32.MonitorFromPoint(pt, 2)  # MONITOR_DEFAULTTONEAREST
            if hmon:
                mi = _BC_MONITORINFO()
                mi.cbSize = ctypes.sizeof(_BC_MONITORINFO)
                if _BC_USER32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
                    rc = mi.rcWork
                    return (int(rc.left), int(rc.top), int(rc.right), int(rc.bottom))
        except Exception:
            pass
    return (0, 0, int(fallback_w), int(fallback_h))


class _HoverTooltip:
    """轻量单例悬浮提示（纯 stdlib Tk，多屏防越界，失焦/切页/点击/销毁连同挂起定时器必清，零孤儿弹窗）。"""

    _active_tip = None
    _active_popup = None
    _pending_tip = None

    def __init__(self, widget, text_or_fn, delay_ms=350):
        self.widget = widget
        self._text_or_fn = text_or_fn
        self._delay_ms = max(0, int(delay_ms))
        self._after_id = None
        widget.bind("<Enter>", self._on_enter, add="+")
        widget.bind("<Leave>", self._on_leave, add="+")
        widget.bind("<ButtonPress>", self._on_leave, add="+")
        widget.bind("<FocusOut>", self._on_leave, add="+")
        widget.bind("<Unmap>", self._on_leave, add="+")
        widget.bind("<Destroy>", self._on_leave, add="+")

    @classmethod
    def attach(cls, widget, text_or_fn, delay_ms=350):
        tip = cls(widget, text_or_fn, delay_ms=delay_ms)
        widget._hover_tooltip = tip
        return tip

    @classmethod
    def hide_all(cls):
        pending = cls._pending_tip
        cls._pending_tip = None
        if pending is not None:
            pending._cancel_timer()
        active = cls._active_tip
        cls._active_tip = None
        if active is not None:
            active._cancel_timer()
        pop = cls._active_popup
        cls._active_popup = None
        if pop is not None:
            try:
                if pop.winfo_exists():
                    pop.destroy()
            except Exception:
                pass

    def _cancel_timer(self):
        aid = self._after_id
        self._after_id = None
        if _HoverTooltip._pending_tip is self:
            _HoverTooltip._pending_tip = None
        if aid is not None:
            try:
                self.widget.after_cancel(aid)
            except Exception:
                pass

    def _on_enter(self, _ev=None):
        if _HoverTooltip._pending_tip is not None and _HoverTooltip._pending_tip is not self:
            _HoverTooltip._pending_tip._cancel_timer()
        self._cancel_timer()
        try:
            if not self.widget.winfo_exists():
                return
            _HoverTooltip._pending_tip = self
            self._after_id = self.widget.after(self._delay_ms, self.show_now)
        except Exception:
            if _HoverTooltip._pending_tip is self:
                _HoverTooltip._pending_tip = None
            self._after_id = None

    def _on_leave(self, _ev=None):
        self._cancel_timer()
        if _HoverTooltip._active_tip is self:
            _HoverTooltip.hide_all()

    @classmethod
    def show_text_near_pointer(cls, widget, text, owner=None):
        text = (text or "").strip()
        if not text:
            return None
        try:
            if not widget.winfo_exists() or not widget.winfo_ismapped():
                return None
        except Exception:
            return None
        cls.hide_all()
        try:
            parent = widget.winfo_toplevel()
            pop = tk.Toplevel(parent)
            pop.wm_overrideredirect(True)
            pop.wm_attributes("-topmost", True)
            lbl = tk.Label(
                pop,
                text=text,
                font=("Microsoft YaHei", 8),
                bg="#FFFBEB",
                fg="#1F2937",
                justify="left",
                wraplength=340,
                padx=8,
                pady=5,
                bd=1,
                relief="solid",
            )
            lbl.pack()
            pop.update_idletasks()
            tw = pop.winfo_reqwidth()
            th = pop.winfo_reqheight()
            px = widget.winfo_pointerx()
            py = widget.winfo_pointery()
            wl, wt, wr, wb = _monitor_work_rect_for_point(
                px, py, widget.winfo_screenwidth(), widget.winfo_screenheight()
            )
            x = px + 14
            y = py + 18
            if x + tw > wr - 8:
                x = max(wl + 8, px - tw - 10)
            if y + th > wb - 8:
                y = max(wt + 8, py - th - 12)
            x = max(wl + 4, x)
            y = max(wt + 4, y)
            pop.wm_geometry(f"+{x}+{y}")
            cls._active_tip = owner
            cls._active_popup = pop
            return pop
        except Exception:
            cls.hide_all()
            return None

    def show_now(self):
        self._after_id = None
        if _HoverTooltip._pending_tip is self:
            _HoverTooltip._pending_tip = None
        try:
            if not self.widget.winfo_exists() or not self.widget.winfo_ismapped():
                return None
            text = self._text_or_fn() if callable(self._text_or_fn) else self._text_or_fn
        except Exception:
            return None
        return _HoverTooltip.show_text_near_pointer(self.widget, text, owner=self)


class _TreeHoverTooltip:
    """ttk.Treeview 行/列单元格与表头悬浮提示（共用 _HoverTooltip 单例防越界弹窗）。"""

    def __init__(self, tree, text_fn, delay_ms=320):
        self.tree = tree
        self._text_fn = text_fn
        self._delay_ms = max(0, int(delay_ms))
        self._after_id = None
        self._last_cell = None
        tree.bind("<Motion>", self._on_motion, add="+")
        tree.bind("<Leave>", self._on_leave, add="+")
        tree.bind("<ButtonPress>", self._on_leave, add="+")
        tree.bind("<FocusOut>", self._on_leave, add="+")
        tree.bind("<Unmap>", self._on_leave, add="+")
        tree.bind("<Destroy>", self._on_leave, add="+")

    @classmethod
    def attach(cls, tree, text_fn, delay_ms=320):
        tip = cls(tree, text_fn, delay_ms=delay_ms)
        tree._tree_hover_tooltip = tip
        return tip

    def _cancel_timer(self):
        aid = self._after_id
        self._after_id = None
        if _HoverTooltip._pending_tip is self:
            _HoverTooltip._pending_tip = None
        if aid is not None:
            try:
                self.tree.after_cancel(aid)
            except Exception:
                pass

    def _on_leave(self, _ev=None):
        self._last_cell = None
        self._cancel_timer()
        if _HoverTooltip._active_tip is self:
            _HoverTooltip.hide_all()

    def _on_motion(self, ev):
        try:
            if not self.tree.winfo_exists() or not self.tree.winfo_ismapped():
                return
            region = self.tree.identify_region(ev.x, ev.y)
            row_id = self.tree.identify_row(ev.y) if region in ("cell", "tree") else ""
            col_id = self.tree.identify_column(ev.x)
        except Exception:
            return
        cell = (region, row_id, col_id)
        if cell == self._last_cell:
            return
        self._last_cell = cell
        self._cancel_timer()
        if _HoverTooltip._active_tip is self:
            _HoverTooltip.hide_all()
        try:
            txt = (self._text_fn(region, row_id, col_id) or "").strip()
        except Exception:
            txt = ""
        if not txt:
            return
        if _HoverTooltip._pending_tip is not None and _HoverTooltip._pending_tip is not self:
            _HoverTooltip._pending_tip._cancel_timer()
        try:
            _HoverTooltip._pending_tip = self
            self._after_id = self.tree.after(self._delay_ms, lambda t=txt: self._show(t))
        except Exception:
            if _HoverTooltip._pending_tip is self:
                _HoverTooltip._pending_tip = None
            self._after_id = None

    def _show(self, text):
        self._after_id = None
        if _HoverTooltip._pending_tip is self:
            _HoverTooltip._pending_tip = None
        _HoverTooltip.show_text_near_pointer(self.tree, text, owner=self)


class BenchCenterWindow:
    """单实例一体化模型评测中心窗口（由 Controller 持有与调度）。"""

    def __init__(self, ctrl, initial_tab="asr", recorder_factory=None, custom_dir=None, cache_path=None):
        self.ctrl = ctrl
        self._recorder_factory = recorder_factory
        self._custom_dir = custom_dir
        self._cache_path = cache_path
        self._closed = False

        # Tab 1 录音状态
        self._recorder = None
        self._meter_job = None
        self._play_poll_job = None
        self._voice_cases = []
        self._selected_voice_id = None
        self._loading_editor = False

        # Tab 2 组合勾选与数据
        self._combo_asr_vars = {}  # name -> (BooleanVar, (name, path, mtype))
        self._combo_asr_cbs = {}   # name -> tk.Checkbutton
        self._combo_llm_vars = {}  # stem -> (BooleanVar, (stem, path, mb))
        self._combo_llm_cbs = {}   # stem -> tk.Checkbutton
        self._combo_include_plain = tk.BooleanVar(value=True)
        self._combo_force_redecode = tk.BooleanVar(value=False)
        self._combo_row_map = {}
        self._combo_selected_row = None
        self._combo_sort = {"col": None, "rev": False}

        # Tab 3 ASR 数据
        self._asr_row_map = {}
        self._asr_selected_row = None
        self._asr_sort = {"col": None, "rev": False}
        self._asr_last_result = None

        # Tab 4 LLM 数据
        self._llm_row_map = {}
        self._llm_selected_row = None
        self._llm_sort = {"col": None, "rev": False}
        self._llm_last_result = None

        # 构建非置顶、可缩放主窗口
        self.win = tk.Toplevel(ctrl.overlay.root)
        self.win.title(i18n.t("bc_title"))
        self.win.resizable(True, True)
        sw = max(960, self.win.winfo_screenwidth())
        sh = max(640, self.win.winfo_screenheight())
        init_w = min(1040, sw - 40)
        init_h = min(700, sh - 80)
        min_w = min(920, init_w)
        min_h = min(600, init_h)
        self.win.minsize(min_w, min_h)
        self.win.geometry(
            "%dx%d+%d+%d"
            % (init_w, init_h, max(20, (sw - init_w) // 2), max(24, (sh - init_h) // 3))
        )

        # 内嵌进度栏（平时隐藏，评测运行中自动展示于顶部）
        self._progress_frame = tk.Frame(self.win, bg="#F0F4F8", bd=1, relief="solid")
        self._prog_step_var = tk.StringVar(value="")
        self._prog_eta_var = tk.StringVar(value="")
        pf_left = tk.Frame(self._progress_frame, bg="#F0F4F8")
        pf_left.pack(side="left", fill="x", expand=True, padx=10, pady=6)
        tk.Label(
            pf_left, textvariable=self._prog_step_var, font=("Microsoft YaHei", 9, "bold"),
            bg="#F0F4F8", fg="#1F3A5F", anchor="w", justify="left",
        ).pack(fill="x")
        self._prog_bar = ttk.Progressbar(pf_left, orient="horizontal", mode="determinate", maximum=100)
        self._prog_bar.pack(fill="x", pady=(3, 2))
        tk.Label(
            pf_left, textvariable=self._prog_eta_var, font=("Microsoft YaHei", 8),
            bg="#F0F4F8", fg="#4A5568", anchor="w", justify="left",
        ).pack(fill="x")
        pf_btns = tk.Frame(self._progress_frame, bg="#F0F4F8")
        pf_btns.pack(side="right", padx=(4, 10), pady=6)
        self._prog_bg_btn = tk.Button(
            pf_btns, text=i18n.t("bench_bg_btn"), command=self._on_run_in_bg, padx=10, pady=2
        )
        self._prog_bg_btn.pack(side="left", padx=(0, 6))
        self._prog_cancel_btn = tk.Button(
            pf_btns, text=i18n.t("bench_cancel_btn"), command=self._on_cancel_bench, padx=10, pady=2
        )
        self._prog_cancel_btn.pack(side="left")

        # 4 Tab Notebook
        self.nb = ttk.Notebook(self.win)
        self.nb.pack(fill="both", expand=True, padx=10, pady=(8, 4))

        self._tab_frames = {}
        tab_labels = {
            "voice": i18n.t("bc_tab_voice"),
            "combo": i18n.t("bc_tab_combo"),
            "asr": i18n.t("bc_tab_asr"),
            "llm": i18n.t("bc_tab_llm"),
        }
        for key in _TAB_KEYS:
            f = tk.Frame(self.nb)
            self._tab_frames[key] = f
            self.nb.add(f, text=tab_labels[key])

        self._build_tab_voice(self._tab_frames["voice"])
        self._build_tab_combo(self._tab_frames["combo"])
        self._build_tab_asr(self._tab_frames["asr"])
        self._build_tab_llm(self._tab_frames["llm"])

        # 底部常驻当前生效模型与关闭条
        ttk.Separator(self.win, orient="horizontal").pack(fill="x", padx=10)
        foot = tk.Frame(self.win)
        foot.pack(fill="x", padx=12, pady=(6, 8))
        self._active_status_var = tk.StringVar(value="")
        tk.Label(
            foot, textvariable=self._active_status_var, font=("Microsoft YaHei", 9),
            fg="#1F3A5F", anchor="w", justify="left",
        ).pack(side="left", fill="x", expand=True)
        self._close_btn = tk.Button(foot, text=i18n.t("help_close"), command=self.close, padx=14, pady=2)
        self._close_btn.pack(side="right")

        self.nb.bind("<<NotebookTabChanged>>", self._on_tab_changed)
        self.win.protocol("WM_DELETE_WINDOW", self.close)
        self.win.bind("<Escape>", self._on_escape)
        self.win.bind("<Destroy>", self._on_destroy)
        self.win.bind("<FocusOut>", self._on_win_focus_out, add="+")
        self.win.bind("<Unmap>", self._on_win_focus_out, add="+")

        # 初次加载各 Tab 缓存与用例库
        self.refresh_voice_library()
        self.refresh_asr_view()
        self.refresh_llm_view()
        self.refresh_combo_selectors()
        self.refresh_combo_view()
        self.refresh_active_badges()
        self.select_tab(initial_tab)
        if getattr(self.ctrl, "_bench_running", False):
            self.set_running_state(True)

        # 供无头 UI 回归测试访问的确定性句柄
        self.win._center_state = {
            "window": self,
            "notebook": self.nb,
            "tooltip_cls": _HoverTooltip,
            "select_tab": self.select_tab,
            "current_tab": self.current_tab_key,
            "close": self.close,
            "refresh_all": self.refresh_all,
            "voice": {
                "tree": self._v_tree,
                "title_var": self._v_title_var,
                "title_entry": self._v_title_entry,
                "scope_var": self._v_scope_var,
                "scope_rbs": (self._v_scope_rb_both, self._v_scope_rb_combo),
                "enabled_var": self._v_enabled_var,
                "enabled_cb": self._v_enabled_cb,
                "readonly_hint_var": self._v_readonly_hint_var,
                "prompt_txt": self._v_prompt_txt,
                "expected_txt": self._v_expected_txt,
                "status_var": self._v_status_var,
                "summary_var": self._v_summary_var,
                "add_btn": self._v_add_btn,
                "open_btn": self._v_open_btn,
                "clear_btn": self._v_clear_btn,
                "save_btn": self._v_save_btn,
                "rec_btn": self._v_rec_btn,
                "play_btn": self._v_play_btn,
                "del_btn": self._v_del_btn,
                "toggle_record": self._v_toggle_record,
                "save_current": self._v_save_current,
                "clone_current": self._v_clone_current,
                "toggle_enabled": self._v_on_toggle_enabled,
                "add_case": self._v_add_case,
                "delete_current": self._v_delete_current,
                "clear_all": self._v_clear_all,
                "play_selected": self._v_toggle_play_selected,
                "select_case": self._v_select_case_by_id,
                "get_recorder": lambda: self._recorder,
            },
            "combo": {
                "tree": self._c_tree,
                "detail_text": self._c_detail_txt,
                "run_btn": self._c_run_btn,
                "apply_btn": self._c_apply_btn,
                "asr_vars": self._combo_asr_vars,
                "asr_cbs": self._combo_asr_cbs,
                "llm_vars": self._combo_llm_vars,
                "llm_cbs": self._combo_llm_cbs,
                "include_plain_var": self._combo_include_plain,
                "force_redecode_var": self._combo_force_redecode,
                "force_redecode_cb": self._c_force_redecode_cb,
                "include_plain_cb": self._c_include_plain_cb,
                "row_map": self._combo_row_map,
                "apply_selected": self._c_apply_selected,
                "start_combo": self._c_start_combo,
                "render_result": self.on_combo_result,
            },
            "asr": {
                "tree": self._a_tree,
                "detail_text": self._a_detail_txt,
                "reco_var": self._a_reco_var,
                "stale_var": self._a_stale_var,
                "custom_btn": self._a_custom_btn,
                "builtin_btn": self._a_builtin_btn,
                "hw_btn": self._a_hw_btn,
                "all_btn": self._a_all_btn,
                "switch_btn": self._a_switch_btn,
                "row_map": self._asr_row_map,
                "switch_selected": self._a_switch_selected,
                "render_result": self.on_asr_result,
            },
            "llm": {
                "tree": self._l_tree,
                "detail_text": self._l_detail_txt,
                "reco_var": self._l_reco_var,
                "stale_var": self._l_stale_var,
                "missing_btn": self._l_missing_btn,
                "all_btn": self._l_all_btn,
                "edit_prompt_btn": self._l_edit_prompt_btn,
                "switch_btn": self._l_switch_btn,
                "row_map": self._llm_row_map,
                "switch_selected": self._l_switch_selected,
                "render_result": self.on_llm_result,
            },
        }

    # ---------- 通用窗口控制 ----------

    def exists(self):
        if self._closed:
            return False
        try:
            return bool(self.win.winfo_exists())
        except Exception:
            return False

    def bring_to_front(self, tab_key=None):
        if not self.exists():
            return
        try:
            self.win.deiconify()
            self.win.lift()
            self.win.focus_force()
        except Exception:
            pass
        if tab_key:
            self.select_tab(tab_key)
        self.refresh_active_badges()

    def select_tab(self, tab_key):
        if tab_key in _TAB_KEYS:
            try:
                self.nb.select(_TAB_KEYS.index(tab_key))
            except Exception:
                pass

    def current_tab_key(self):
        try:
            idx = self.nb.index(self.nb.select())
            if 0 <= idx < len(_TAB_KEYS):
                return _TAB_KEYS[idx]
        except Exception:
            pass
        return "asr"

    def _on_escape(self, _ev=None):
        if self._recorder is not None and self._recorder.is_running():
            self._v_stop_recording(save=False)
            return
        self.close()

    def _on_win_focus_out(self, ev=None):
        if ev is None or ev.widget is self.win:
            _HoverTooltip.hide_all()

    def _on_tab_changed(self, _ev=None):
        # 切换 Tab 必须立即清理悬浮提示、停播试听，且若正在录音先安全停录释放热键互斥
        _HoverTooltip.hide_all()
        bench_cache.stop_wav_playback()
        self._update_play_button_label()
        if self._recorder is not None and self._recorder.is_running():
            self._v_stop_recording(save=False)
        cur = self.current_tab_key()
        self.ctrl._bench_center_last_tab = cur
        if cur == "combo":
            self.refresh_combo_selectors()
            self._c_update_voice_summary()
        elif cur == "asr":
            self.refresh_asr_view()
        elif cur == "llm":
            self.refresh_llm_view()

    def _on_destroy(self, ev):
        if ev.widget is self.win:
            self._cleanup_resources()
            if getattr(self.ctrl, "_bench_center", None) is self:
                self.ctrl._bench_center = None

    def _cleanup_resources(self):
        if not self._closed:
            try:
                idx = self.nb.index(self.nb.select())
                if 0 <= idx < len(_TAB_KEYS):
                    self.ctrl._bench_center_last_tab = _TAB_KEYS[idx]
            except Exception:
                pass
        self._closed = True
        _HoverTooltip.hide_all()
        bench_cache.stop_wav_playback()
        self._stop_meter_timer()
        if self._play_poll_job is not None:
            try:
                self.win.after_cancel(self._play_poll_job)
            except Exception:
                pass
            self._play_poll_job = None
        self._v_abort_recorder_only()
        # 销毁关窗（× / Esc / 关闭按钮）且中心测速仍在进行时立即协作取消，防遗留孤儿线程与 llama-server
        if getattr(self.ctrl, "_bench_running", False) and getattr(self.ctrl, "_bench_in_center", False):
            self.ctrl.cancel_benchmark()

    def close(self, _ev=None):
        self._cleanup_resources()
        if getattr(self.ctrl, "_bench_center", None) is self:
            self.ctrl._bench_center = None
        try:
            if self.win.winfo_exists():
                self.win.destroy()
        except Exception:
            pass

    def refresh_all(self):
        if not self.exists():
            return
        self.refresh_voice_library()
        self.refresh_asr_view()
        self.refresh_llm_view()
        self.refresh_combo_selectors()
        self.refresh_combo_view()
        self.refresh_active_badges()

    # ---------- 内嵌进度条与后台/取消 ----------

    def set_running_state(self, running, title_hint=""):
        if not self.exists():
            return
        if running:
            if title_hint:
                self._prog_step_var.set(title_hint)
            if not self._prog_eta_var.get():
                self._prog_eta_var.set(i18n.t("bench_eta_preparing"))
            self._prog_bar["value"] = 2
            try:
                self._prog_bg_btn.config(state="normal")
                self._prog_cancel_btn.config(state="normal")
            except Exception:
                pass
            if not self._progress_frame.winfo_ismapped():
                self._progress_frame.pack(fill="x", padx=10, pady=(8, 0), before=self.nb)
        else:
            try:
                self._progress_frame.pack_forget()
            except Exception:
                pass
            self._prog_step_var.set("")
            self._prog_eta_var.set("")
            self._prog_bar["value"] = 0

        btn_state = "disabled" if running else "normal"
        for b in (
            self._a_custom_btn, self._a_builtin_btn, self._a_hw_btn, self._a_all_btn,
            self._l_missing_btn, self._l_all_btn, self._c_run_btn,
            self._c_force_redecode_cb, self._c_include_plain_cb,
            self._v_add_btn, self._v_clear_btn, self._v_save_btn,
            self._v_rec_btn, self._v_del_btn, self._v_enabled_cb,
        ):
            try:
                b.config(state=btn_state)
            except Exception:
                pass
        if not running and self._selected_voice_id:
            self._v_load_into_editor(self._selected_voice_id)

    def update_progress(self, payload):
        if not self.exists():
            return
        if not self._progress_frame.winfo_ismapped():
            self.set_running_state(True)
        phase = payload.get("phase", "")
        frac = float(payload.get("fraction") or 0.0)
        self._prog_bar["value"] = max(2, min(100, int(round(frac * 100))))
        elapsed = int(round(float(payload.get("elapsed_s") or 0.0)))
        eta = payload.get("eta_s")
        if phase == "suite":
            self._prog_step_var.set(i18n.t("bench_running"))
            self._prog_eta_var.set(i18n.t("bench_eta_preparing"))
        elif phase == "load":
            self._prog_step_var.set(
                i18n.t("bench_step_load")
                % (payload.get("model_idx", 1), max(1, payload.get("model_total", 1)), payload.get("model_name", ""))
            )
            if eta is not None:
                self._prog_eta_var.set(i18n.t("bench_eta_line") % (elapsed, max(1, int(round(float(eta))))))
        elif phase == "case":
            cur_lang = i18n.current_lang()
            case_lbl = (
                payload.get("case_label_zh") if cur_lang == "zh" else payload.get("case_label_en")
            ) or payload.get("case_label", "")
            self._prog_step_var.set(
                i18n.t("bench_step_case")
                % (
                    payload.get("model_idx", 1),
                    max(1, payload.get("model_total", 1)),
                    payload.get("model_name", ""),
                    payload.get("case_idx", 1),
                    max(1, payload.get("case_total", 1)),
                    case_lbl,
                )
            )
            if eta is not None:
                self._prog_eta_var.set(i18n.t("bench_eta_line") % (elapsed, max(0, int(round(float(eta))))))

    def _on_run_in_bg(self):
        _HoverTooltip.hide_all()
        self.ctrl._bench_bg = True
        try:
            self.win.withdraw()
        except Exception:
            pass

    def _on_cancel_bench(self):
        self.ctrl.cancel_benchmark()
        self._prog_step_var.set(i18n.t("bench_cancelling"))
        self._prog_eta_var.set("")
        for b in (self._prog_bg_btn, self._prog_cancel_btn):
            try:
                b.config(state="disabled")
            except Exception:
                pass

    # ---------- 底部实时生效状态 + 三表 ★ 同步 ----------

    def refresh_active_badges(self):
        if not self.exists():
            return
        asr_dir = getattr(pipeline, "MODEL_DIR", "") or ""
        asr_name = os.path.basename(os.path.normpath(asr_dir)) if asr_dir else "-"
        sem_on = bool(getattr(pipeline, "SEMANTIC_POLISH", False))
        base_dir = str(getattr(pipeline, "BASE_DIR", ""))
        llm_dir = self.ctrl._llm_models_dir() if hasattr(self.ctrl, "_llm_models_dir") else pipeline.resolve_llm_models_dir()
        llm_file = semantic_mod.resolve_active_llm_model(
            base_dir, getattr(pipeline, "SEMANTIC_MODEL_PATH", ""), llm_dir=llm_dir
        )
        llm_stem = Path(llm_file).stem if llm_file else "-"
        if sem_on:
            sem_desc = i18n.t("bc_active_sem_on") % llm_stem
        else:
            sem_desc = i18n.t("bc_active_sem_off")
        gain_str = _format_gain_db(int(getattr(pipeline, "MIC_GAIN_DB", 0)))
        self._active_status_var.set(i18n.t("bc_active_bar") % (asr_name, sem_desc, gain_str))
        # 更新 Tab 1 增益横幅提示
        try:
            self._v_privacy_var.set(i18n.t("bc_voice_privacy_banner") % gain_str)
        except Exception:
            pass
        # 刷新三个结果表的 ★ 标记而不重置当前选中项
        self._refresh_tree_stars()

    def _refresh_tree_stars(self):
        # ASR 表 ★
        for iid, row in list(self._asr_row_map.items()):
            try:
                vals = list(self._a_tree.item(iid, "values"))
                if vals:
                    raw_name = row.get("name", "")
                    vals[0] = ("★ " + raw_name) if _is_active_asr_path(row.get("path", "")) else raw_name
                    self._a_tree.item(iid, values=vals)
            except Exception:
                pass
        # LLM 表 ★
        act_llm = _active_llm_norm(self.ctrl)
        sem_on = bool(getattr(pipeline, "SEMANTIC_POLISH", False))
        for iid, row in list(self._llm_row_map.items()):
            try:
                vals = list(self._l_tree.item(iid, "values"))
                if vals:
                    raw_name = row.get("name", "")
                    is_act = sem_on and act_llm and _norm_path(row.get("path", "")) == act_llm
                    vals[0] = ("★ " + raw_name) if is_act else raw_name
                    self._l_tree.item(iid, values=vals)
            except Exception:
                pass
        # Combo 表 ★
        for iid, row in list(self._combo_row_map.items()):
            try:
                vals = list(self._c_tree.item(iid, "values"))
                if vals:
                    base_lbl = self._format_combo_label(row)
                    asr_match = _is_active_asr_path(row.get("asr_path", ""))
                    if row.get("is_plain_asr"):
                        is_act = asr_match and (not sem_on)
                    else:
                        is_act = asr_match and sem_on and act_llm and (_norm_path(row.get("llm_path", "")) == act_llm)
                    vals[0] = ("★ " + base_lbl) if is_act else base_lbl
                    self._c_tree.item(iid, values=vals)
            except Exception:
                pass

    # ---------- 通用可点击 [▶ 试听] 标签工具 ----------

    def _clear_play_tags(self, text_widget):
        try:
            for tg in text_widget.tag_names():
                if tg.startswith("play_"):
                    text_widget.tag_delete(tg)
        except Exception:
            pass

    def _insert_play_tag(self, text_widget, wav_path, tag_counter):
        if not wav_path or not os.path.isfile(wav_path):
            return
        tag_name = "play_%d" % tag_counter[0]
        tag_counter[0] += 1
        text_widget.insert("end", "  ")
        text_widget.insert("end", i18n.t("bc_inline_play_tag"), ("play_link", tag_name))

        def _on_click(_ev=None, wp=wav_path):
            if bench_cache.is_wav_playing(wp):
                bench_cache.stop_wav_playback()
            else:
                ok, err = bench_cache.play_wav_async(wp)
                if not ok and self.ctrl.notify:
                    self.ctrl.notify(i18n.t("bc_play_failed") % err)
            self._update_play_button_label()
            return "break"

        text_widget.tag_bind(tag_name, "<Button-1>", _on_click)
        text_widget.tag_bind(tag_name, "<Enter>", lambda _e: text_widget.config(cursor="hand2"))
        text_widget.tag_bind(tag_name, "<Leave>", lambda _e: text_widget.config(cursor=""))

    # =========================================================================
    # TAB 1: 我的真声用例库
    # =========================================================================

    def _build_tab_voice(self, parent):
        gain_str = _format_gain_db(int(getattr(pipeline, "MIC_GAIN_DB", 0)))
        self._v_privacy_var = tk.StringVar(value=i18n.t("bc_voice_privacy_banner") % gain_str)
        banner = tk.Label(
            parent, textvariable=self._v_privacy_var, font=("Microsoft YaHei", 9),
            bg="#FFF8E6", fg="#7C4D00", anchor="w", justify="left", padx=10, pady=6,
            relief="solid", bd=1,
        )
        banner.pack(fill="x", padx=10, pady=(8, 6))

        pane = tk.PanedWindow(parent, orient="horizontal", sashwidth=6, relief="flat")
        pane.pack(fill="both", expand=True, padx=10, pady=(0, 6))

        # 左侧用例列表 + 3 按钮
        left = tk.Frame(pane)
        pane.add(left, minsize=340, width=390)

        tree_box = tk.Frame(left)
        tree_box.pack(fill="both", expand=True)
        vsb = ttk.Scrollbar(tree_box, orient="vertical")
        self._v_tree = ttk.Treeview(
            tree_box,
            columns=("enabled", "title", "scope", "rec"),
            show="headings",
            selectmode="browse",
            yscrollcommand=vsb.set,
        )
        vsb.config(command=self._v_tree.yview)
        for cid, head, w, anc in (
            ("enabled", i18n.t("bc_vcol_en"), 36, "center"),
            ("title", i18n.t("bc_vcol_title"), 198, "w"),
            ("scope", i18n.t("bc_vcol_scope"), 78, "center"),
            ("rec", i18n.t("bc_vcol_rec"), 60, "center"),
        ):
            self._v_tree.heading(cid, text=head)
            self._v_tree.column(cid, width=w, minwidth=34, anchor=anc)
        vsb.pack(side="right", fill="y")
        self._v_tree.pack(side="left", fill="both", expand=True)
        self._v_tree.bind("<<TreeviewSelect>>", self._v_on_tree_select)
        self._v_tree.bind("<Double-1>", self._v_on_tree_double_click)

        left_bar = tk.Frame(left)
        left_bar.pack(fill="x", pady=(6, 0))
        self._v_add_btn = tk.Button(left_bar, text=i18n.t("bc_voice_btn_add"), command=self._v_add_case, padx=8, pady=3)
        self._v_add_btn.pack(side="left")
        self._v_open_btn = tk.Button(left_bar, text=i18n.t("custom_voice_btn_open_dir"), command=self._v_open_dir, padx=8, pady=3)
        self._v_open_btn.pack(side="left", padx=(6, 0))
        self._v_clear_btn = tk.Button(left_bar, text=i18n.t("custom_voice_btn_clear"), command=self._v_clear_all, padx=8, pady=3)
        self._v_clear_btn.pack(side="right")

        # 右侧编辑器 + 录音/试听 + 4 按钮
        right = tk.Frame(pane, padx=8)
        pane.add(right, minsize=460)

        r1 = tk.Frame(right)
        r1.pack(fill="x", pady=(0, 4))
        tk.Label(r1, text=i18n.t("bc_voice_lbl_title"), font=("Microsoft YaHei", 9)).pack(side="left")
        self._v_title_var = tk.StringVar(value="")
        self._v_title_entry = tk.Entry(
            r1, textvariable=self._v_title_var, font=("Microsoft YaHei", 9),
            readonlybackground="#F3F4F6",
        )
        self._v_title_entry.pack(side="left", fill="x", expand=True, padx=(6, 10))
        self._v_enabled_var = tk.BooleanVar(value=True)
        self._v_enabled_cb = tk.Checkbutton(
            r1, text=i18n.t("bc_voice_lbl_enabled"), variable=self._v_enabled_var,
            command=self._v_on_toggle_enabled, font=("Microsoft YaHei", 9),
        )
        self._v_enabled_cb.pack(side="right")

        self._v_readonly_hint_var = tk.StringVar(value="")
        self._v_readonly_hint_lbl = tk.Label(
            right, textvariable=self._v_readonly_hint_var, font=("Microsoft YaHei", 8),
            fg="#1E40AF", anchor="w", justify="left",
        )
        self._v_readonly_hint_lbl.pack(fill="x", pady=(0, 4))

        r2 = tk.LabelFrame(right, text=i18n.t("bc_voice_lbl_scope"), font=("Microsoft YaHei", 9), padx=8, pady=4)
        r2.pack(fill="x", pady=(0, 6))
        self._v_scope_var = tk.StringVar(value="both")
        self._v_scope_rb_both = tk.Radiobutton(
            r2, text=i18n.t("bc_voice_scope_both_desc"), variable=self._v_scope_var,
            value="both", font=("Microsoft YaHei", 9), anchor="w", justify="left",
            disabledforeground="#374151",
        )
        self._v_scope_rb_both.pack(fill="x")
        self._v_scope_rb_combo = tk.Radiobutton(
            r2, text=i18n.t("bc_voice_scope_combo_desc"), variable=self._v_scope_var,
            value="combo_only", font=("Microsoft YaHei", 9), anchor="w", justify="left",
            disabledforeground="#374151",
        )
        self._v_scope_rb_combo.pack(fill="x")

        tk.Label(right, text=i18n.t("bc_voice_lbl_prompt"), font=("Microsoft YaHei", 9), anchor="w").pack(fill="x")
        self._v_prompt_txt = tk.Text(
            right, height=3, wrap="word", font=("Microsoft YaHei", 9),
            bg="#FFFFFF", fg="#374151", bd=1, relief="solid",
        )
        self._v_prompt_txt.pack(fill="x", pady=(2, 6))

        tk.Label(right, text=i18n.t("bc_voice_lbl_expected"), font=("Microsoft YaHei", 9, "bold"), anchor="w").pack(fill="x")
        self._v_expected_txt = tk.Text(
            right, height=5, wrap="word", font=("Microsoft YaHei", 9),
            bg="#FFFFFF", fg="#111827", bd=1, relief="solid",
        )
        self._v_expected_txt.pack(fill="both", expand=True, pady=(2, 6))

        # 实时录音电平条 + 计时器
        rec_box = tk.Frame(right, bg="#F5F7FA", bd=1, relief="solid", padx=8, pady=6)
        rec_box.pack(fill="x", pady=(0, 6))
        meter_row = tk.Frame(rec_box, bg="#F5F7FA")
        meter_row.pack(fill="x")
        self._v_meter = tk.Canvas(meter_row, height=14, bg="#E5E9EF", highlightthickness=0)
        self._v_meter.pack(side="left", fill="x", expand=True, padx=(0, 8))
        self._v_meter_bar = self._v_meter.create_rectangle(0, 0, 0, 14, fill="#2E7D32", width=0)
        self._v_timer_var = tk.StringVar(value="0.0s / 60s")
        tk.Label(
            meter_row, textvariable=self._v_timer_var, font=("Microsoft YaHei", 9),
            bg="#F5F7FA", fg="#374151", width=11, anchor="e",
        ).pack(side="right")
        self._v_status_var = tk.StringVar(value=i18n.t("bc_voice_status_idle"))
        tk.Label(
            rec_box, textvariable=self._v_status_var, font=("Microsoft YaHei", 9),
            bg="#F5F7FA", fg="#1F3A5F", anchor="w", justify="left",
        ).pack(fill="x", pady=(4, 0))

        # 右侧 4 按钮栏（清晰紧凑，中英文零裁切；内置模板切换为「复制为自定义」）
        right_bar = tk.Frame(right)
        right_bar.pack(fill="x")
        self._v_save_btn = tk.Button(right_bar, text=i18n.t("bc_voice_btn_save"), command=self._v_save_current, padx=10, pady=3)
        self._v_save_btn.pack(side="left")
        _HoverTooltip.attach(
            self._v_save_btn,
            lambda: (
                i18n.t("bc_tip_voice_clone")
                if (self._v_get_case(self._selected_voice_id) or {}).get("is_template")
                else i18n.t("bc_tip_voice_save")
            ),
        )
        self._v_rec_btn = tk.Button(
            right_bar, text=i18n.t("custom_voice_btn_start"), command=self._v_toggle_record,
            bg="#1F5FBF", fg="#FFFFFF", activebackground="#174999", activeforeground="#FFFFFF",
            padx=12, pady=3,
        )
        self._v_rec_btn.pack(side="left", padx=(8, 0))
        self._v_play_btn = tk.Button(right_bar, text=i18n.t("bc_voice_btn_play"), command=self._v_toggle_play_selected, padx=10, pady=3)
        self._v_play_btn.pack(side="left", padx=(8, 0))
        self._v_del_btn = tk.Button(right_bar, text=i18n.t("bc_voice_btn_del_rec"), command=self._v_delete_current, padx=10, pady=3)
        self._v_del_btn.pack(side="right")

        # 底部快捷跳转条
        jump_bar = tk.Frame(parent)
        jump_bar.pack(fill="x", padx=10, pady=(0, 6))
        self._v_summary_var = tk.StringVar(value="")
        tk.Label(jump_bar, textvariable=self._v_summary_var, font=("Microsoft YaHei", 9), fg="#4A5568").pack(side="left")
        tk.Button(
            jump_bar, text=i18n.t("bc_voice_jump_combo"),
            command=lambda: self.select_tab("combo"), padx=10, pady=2,
        ).pack(side="right")
        tk.Button(
            jump_bar, text=i18n.t("bc_voice_jump_asr"),
            command=lambda: self.select_tab("asr"), padx=10, pady=2,
        ).pack(side="right", padx=(0, 8))

    def refresh_voice_library(self, select_id=None):
        if not self.exists():
            return
        lang = i18n.current_lang()
        self._voice_cases = bench_cache.load_voice_library(
            custom_dir=self._custom_dir, lang=lang, cache_path=self._cache_path
        )
        prev_id = select_id or self._selected_voice_id
        for iid in self._v_tree.get_children():
            self._v_tree.delete(iid)
        both_ready = 0
        total_ready = 0
        builtin_tag = i18n.t("bc_voice_tag_builtin")
        for c in self._voice_cases:
            cid = c["id"]
            en_mark = "☑" if c.get("enabled", True) else "☐"
            sc_lbl = (
                i18n.t("bc_scope_short_both")
                if c.get("scope", "both") == "both"
                else i18n.t("bc_scope_short_combo")
            )
            if c.get("recorded"):
                rec_lbl = "%.1fs" % float(c.get("duration_sec") or 0.0)
                if c.get("enabled", True):
                    total_ready += 1
                    if c.get("scope", "both") == "both":
                        both_ready += 1
            else:
                rec_lbl = i18n.t("bc_voice_unrecorded")
            disp_title = ("%s %s" % (builtin_tag, c["title"])) if c.get("is_template") else c["title"]
            self._v_tree.insert("", "end", iid=cid, values=(en_mark, disp_title, sc_lbl, rec_lbl))

        self._v_summary_var.set(i18n.t("bc_voice_summary") % (total_ready, both_ready))
        if prev_id and any(c["id"] == prev_id for c in self._voice_cases):
            self._v_select_case_by_id(prev_id)
        elif self._voice_cases:
            self._v_select_case_by_id(self._voice_cases[0]["id"])

    def _v_get_case(self, case_id):
        for c in self._voice_cases:
            if c["id"] == case_id:
                return c
        return None

    def _v_select_case_by_id(self, case_id):
        if not case_id:
            return
        try:
            self._v_tree.selection_set(case_id)
            self._v_tree.focus(case_id)
        except Exception:
            pass
        self._v_load_into_editor(case_id)

    def _v_on_tree_select(self, _ev=None):
        sel = self._v_tree.selection()
        if not sel:
            return
        # 避免程序化刷新同条目的异步 <<TreeviewSelect>> 误打断正在进行的录音或重置用户编辑
        if sel[0] == self._selected_voice_id and (
            (self._recorder is not None and self._recorder.is_running()) or self._loading_editor
        ):
            return
        if sel[0] != self._selected_voice_id:
            self._v_load_into_editor(sel[0])

    def _v_on_tree_double_click(self, ev):
        if getattr(self.ctrl, "_bench_running", False):
            return
        # 双击行快速切换启用勾选
        iid = self._v_tree.identify_row(ev.y)
        if not iid:
            return
        c = self._v_get_case(iid)
        if not c:
            return
        new_en = not bool(c.get("enabled", True))
        bench_cache.save_voice_case(
            {"id": iid, "enabled": new_en},
            custom_dir=self._custom_dir,
            lang=i18n.current_lang(),
            cache_path=self._cache_path,
        )
        c["enabled"] = new_en
        self._v_update_tree_enabled_row(iid, new_en)
        if iid == self._selected_voice_id:
            self._loading_editor = True
            try:
                self._v_enabled_var.set(new_en)
            finally:
                self._loading_editor = False
        self._reproject_asr_custom_from_cache()

    def _v_update_tree_enabled_row(self, case_id, enabled):
        try:
            vals = list(self._v_tree.item(case_id, "values"))
            if vals:
                vals[0] = "☑" if enabled else "☐"
                self._v_tree.item(case_id, values=vals)
        except Exception:
            pass
        total_ready = sum(1 for x in self._voice_cases if x.get("recorded") and x.get("enabled", True))
        both_ready = sum(
            1 for x in self._voice_cases
            if x.get("recorded") and x.get("enabled", True) and x.get("scope", "both") == "both"
        )
        self._v_summary_var.set(i18n.t("bc_voice_summary") % (total_ready, both_ready))

    def _v_on_toggle_enabled(self):
        """勾选/取消「参与评测」立即落盘并同步重投影真声成绩，不覆盖自定义用例尚未保存的编辑草稿。"""
        if self._loading_editor or getattr(self.ctrl, "_bench_running", False):
            return
        cid = self._selected_voice_id
        c = self._v_get_case(cid)
        if not c:
            return
        new_en = bool(self._v_enabled_var.get())
        bench_cache.save_voice_case(
            {"id": cid, "enabled": new_en},
            custom_dir=self._custom_dir,
            lang=i18n.current_lang(),
            cache_path=self._cache_path,
        )
        c["enabled"] = new_en
        self._v_update_tree_enabled_row(cid, new_en)
        self._reproject_asr_custom_from_cache()

    def _v_load_into_editor(self, case_id):
        if self._recorder is not None and self._recorder.is_running():
            self._v_stop_recording(save=False)
        bench_cache.stop_wav_playback()
        c = self._v_get_case(case_id)
        if c is None:
            return
        self._loading_editor = True
        try:
            self._selected_voice_id = case_id
            is_tpl = bool(c.get("is_template"))
            running = bool(getattr(self.ctrl, "_bench_running", False))
            self._v_title_entry.config(state="normal")
            self._v_prompt_txt.config(state="normal")
            self._v_expected_txt.config(state="normal")

            self._v_title_var.set(c.get("title", ""))
            self._v_enabled_var.set(bool(c.get("enabled", True)))
            self._v_scope_var.set(c.get("scope", "both"))
            self._v_prompt_txt.delete("1.0", "end")
            self._v_prompt_txt.insert("1.0", c.get("read_prompt", ""))
            self._v_expected_txt.delete("1.0", "end")
            self._v_expected_txt.insert("1.0", c.get("expected_text", ""))

            if is_tpl:
                self._v_title_entry.config(state="readonly", fg="#374151")
                self._v_scope_rb_both.config(state="disabled")
                self._v_scope_rb_combo.config(state="disabled")
                self._v_prompt_txt.config(state="disabled", bg="#F3F4F6", fg="#374151")
                self._v_expected_txt.config(state="disabled", bg="#F3F4F6", fg="#374151")
                self._v_readonly_hint_var.set(i18n.t("bc_voice_readonly_hint"))
                self._v_save_btn.config(
                    text=i18n.t("bc_voice_btn_clone"),
                    command=self._v_clone_current,
                    state="disabled" if running else "normal",
                )
            else:
                self._v_title_entry.config(state="normal", fg="#111827")
                self._v_scope_rb_both.config(state="normal")
                self._v_scope_rb_combo.config(state="normal")
                self._v_prompt_txt.config(state="normal", bg="#FFFFFF", fg="#374151")
                self._v_expected_txt.config(state="normal", bg="#FFFFFF", fg="#111827")
                self._v_readonly_hint_var.set("")
                self._v_save_btn.config(
                    text=i18n.t("bc_voice_btn_save"),
                    command=self._v_save_current,
                    state="disabled" if running else "normal",
                )
            self._v_enabled_cb.config(state="disabled" if running else "normal")

            if c.get("recorded"):
                self._v_status_var.set(i18n.t("bc_voice_status_recorded") % float(c.get("duration_sec") or 0.0))
                self._v_rec_btn.config(
                    text=i18n.t("bc_voice_btn_rerecord"),
                    state="disabled" if running else "normal",
                )
                self._v_play_btn.config(state="normal")
            else:
                self._v_status_var.set(i18n.t("bc_voice_status_idle"))
                self._v_rec_btn.config(
                    text=i18n.t("custom_voice_btn_start"),
                    state="disabled" if running else "normal",
                )
                self._v_play_btn.config(state="disabled")
            if is_tpl:
                self._v_del_btn.config(
                    text=i18n.t("bc_voice_btn_del_rec"),
                    state="normal" if (c.get("recorded") and not running) else "disabled",
                )
            else:
                self._v_del_btn.config(
                    text=i18n.t("bc_voice_btn_del_case"),
                    state="disabled" if running else "normal",
                )
            self._v_timer_var.set("0.0s / 60s")
            self._update_play_button_label()
        finally:
            self._loading_editor = False

    def _reproject_asr_custom_from_cache(self):
        """真声用例文本/范围/开关变更后，利用已有 asr_voice_decodes 0ms 重新投影 asr_custom 与托盘徽标。

        当最后一条「照稿实读 (scope='both')」真声被禁用、改范围或删除时，立即清空 `asr_custom`
        （保留 `asr_voice_decodes` 供重新勾选时 0ms 恢复），彻底杜绝 Tab 3 与托盘残留幽灵 `真声XX%` 徽标。
        """
        try:
            models = pipeline.list_models_cached(self.ctrl._active_models_dir())
            both_cases = bench_cache.load_runnable_voice_cases(
                custom_dir=self._custom_dir,
                scope_filter=("both",),
                lang=i18n.current_lang(),
                cache_path=self._cache_path,
            )
            if not both_cases:
                bench_cache.clear_asr_custom_cache(cache_path=self._cache_path)
                self.refresh_asr_view()
                if getattr(self.ctrl, "tray", None) is not None and hasattr(self.ctrl.tray, "refresh"):
                    self.ctrl.tray.refresh()
                return
            if models:
                projected = bench_cache.project_asr_custom_from_voice_decodes(
                    models,
                    both_cases,
                    asr_language=str(getattr(pipeline, "ASR_LANGUAGE", "zh") or "zh"),
                    num_threads=int(getattr(pipeline, "NUM_THREADS_CFG", 8)),
                    vad_sig=bench_cache.vad_settings_fingerprint(pipeline.current_vad_settings()),
                    hotwords_sig=bench_cache.hotwords_fingerprint(pipeline.load_hotwords()),
                    cache_path=self._cache_path,
                    extra_fp_fn=pipeline._punct_extra_fp,
                )
                self.refresh_asr_view()
                if projected and getattr(self.ctrl, "tray", None) is not None and hasattr(self.ctrl.tray, "refresh"):
                    self.ctrl.tray.refresh()
        except Exception:
            pass

    def _v_save_current(self, silent=False, refresh_tree=True):
        if getattr(self.ctrl, "_bench_running", False):
            return False
        cid = self._selected_voice_id
        if not cid:
            return False
        c = self._v_get_case(cid)
        if c and c.get("is_template"):
            # 内置标准模板只读：仅允许同步 enabled 开关，严禁覆盖标准文本
            bench_cache.save_voice_case(
                {"id": cid, "enabled": bool(self._v_enabled_var.get())},
                custom_dir=self._custom_dir,
                lang=i18n.current_lang(),
                cache_path=self._cache_path,
            )
            self._reproject_asr_custom_from_cache()
            if refresh_tree:
                self.refresh_voice_library(select_id=cid)
            return True
        title = self._v_title_var.get().strip()
        exp = self._v_expected_txt.get("1.0", "end").strip()
        prompt = self._v_prompt_txt.get("1.0", "end").strip()
        if not exp:
            self._v_status_var.set(i18n.t("custom_voice_err_empty_ref"))
            return False
        if not title:
            title = exp[:18]
        bench_cache.save_voice_case(
            {
                "id": cid,
                "title": title,
                "scope": self._v_scope_var.get(),
                "enabled": bool(self._v_enabled_var.get()),
                "read_prompt": prompt,
                "expected_text": exp,
            },
            custom_dir=self._custom_dir,
            lang=i18n.current_lang(),
            cache_path=self._cache_path,
        )
        self._reproject_asr_custom_from_cache()
        if refresh_tree:
            self.refresh_voice_library(select_id=cid)
        if not silent:
            self._v_status_var.set(i18n.t("bc_voice_saved_ok"))
        return True

    def _v_clone_current(self):
        if getattr(self.ctrl, "_bench_running", False):
            return None
        cid = self._selected_voice_id
        if not cid:
            return None
        bench_cache.stop_wav_playback()
        if self._recorder is not None and self._recorder.is_running():
            self._v_stop_recording(save=False)
        new_id = bench_cache.clone_voice_case(
            cid, custom_dir=self._custom_dir, lang=i18n.current_lang(), cache_path=self._cache_path
        )
        self.refresh_voice_library(select_id=new_id)
        self._v_status_var.set(i18n.t("bc_voice_cloned_ok"))
        try:
            self._v_expected_txt.focus_set()
        except Exception:
            pass
        return new_id

    def _v_add_case(self):
        if getattr(self.ctrl, "_bench_running", False):
            return
        bench_cache.stop_wav_playback()
        if self._recorder is not None and self._recorder.is_running():
            self._v_stop_recording(save=False)
        n = sum(1 for c in self._voice_cases if not c.get("is_template")) + 1
        cid = bench_cache.save_voice_case(
            {
                "title": i18n.t("bc_voice_new_default_title") % n,
                "scope": "both",
                "enabled": True,
                "read_prompt": "",
                "expected_text": i18n.t("custom_voice_default_ref"),
            },
            custom_dir=self._custom_dir,
            lang=i18n.current_lang(),
            cache_path=self._cache_path,
        )
        self.refresh_voice_library(select_id=cid)

    def _v_delete_current(self, confirm=True):
        if getattr(self.ctrl, "_bench_running", False):
            return
        cid = self._selected_voice_id
        if not cid:
            return
        c = self._v_get_case(cid)
        if not c:
            return
        bench_cache.stop_wav_playback()
        if self._recorder is not None and self._recorder.is_running():
            self._v_stop_recording(save=False)
        if c.get("is_template"):
            if confirm and not messagebox.askyesno(
                i18n.t("bc_title"), i18n.t("bc_voice_confirm_del_rec"), parent=self.win
            ):
                return
            bench_cache.delete_voice_recording(
                cid, custom_dir=self._custom_dir, lang=i18n.current_lang(), cache_path=self._cache_path
            )
            self._reproject_asr_custom_from_cache()
            self.refresh_voice_library(select_id=cid)
        else:
            if confirm and not messagebox.askyesno(
                i18n.t("bc_title"), i18n.t("bc_voice_confirm_del_case") % c.get("title", ""), parent=self.win
            ):
                return
            bench_cache.delete_voice_case(
                cid, custom_dir=self._custom_dir, lang=i18n.current_lang(), cache_path=self._cache_path
            )
            self._reproject_asr_custom_from_cache()
            self._selected_voice_id = None
            self.refresh_voice_library()

    def _v_clear_all(self, confirm=True):
        if getattr(self.ctrl, "_bench_running", False):
            return
        bench_cache.stop_wav_playback()
        if self._recorder is not None and self._recorder.is_running():
            self._v_stop_recording(save=False)
        if confirm and not messagebox.askyesno(
            i18n.t("bc_title"), i18n.t("bc_voice_confirm_clear_all"), parent=self.win
        ):
            return
        removed = bench_cache.clear_all_voice_recordings(
            custom_dir=self._custom_dir, lang=i18n.current_lang(), cache_path=self._cache_path
        )
        self._selected_voice_id = None
        self.refresh_voice_library()
        self.refresh_asr_view()
        self.refresh_combo_view()
        if getattr(self.ctrl, "tray", None) is not None and hasattr(self.ctrl.tray, "refresh"):
            self.ctrl.tray.refresh()
        self._v_status_var.set(i18n.t("custom_voice_status_cleared") % removed)

    def _v_open_dir(self):
        cdir = Path(self._custom_dir) if self._custom_dir is not None else bench_suite.default_custom_bench_dir()
        cdir.mkdir(parents=True, exist_ok=True)
        try:
            os.startfile(str(cdir))
        except Exception:
            try:
                subprocess.Popen(["explorer.exe", str(cdir)])
            except Exception:
                pass

    def _v_toggle_play_selected(self):
        c = self._v_get_case(self._selected_voice_id)
        if not c or not c.get("recorded") or not c.get("wav_path"):
            return
        wp = c["wav_path"]
        if bench_cache.is_wav_playing(wp):
            bench_cache.stop_wav_playback()
            self._update_play_button_label()
            return
        ok, err = bench_cache.play_wav_async(wp)
        if not ok:
            self._v_status_var.set(i18n.t("bc_play_failed") % err)
        self._update_play_button_label()
        self._schedule_play_poll()

    def _update_play_button_label(self):
        if not self.exists():
            return
        c = self._v_get_case(self._selected_voice_id)
        wp = c.get("wav_path", "") if c else ""
        try:
            if wp and bench_cache.is_wav_playing(wp):
                self._v_play_btn.config(text=i18n.t("bc_voice_btn_stop_play"))
            else:
                self._v_play_btn.config(text=i18n.t("bc_voice_btn_play"))
        except Exception:
            pass

    def _schedule_play_poll(self):
        if not self.exists():
            return
        if self._play_poll_job is not None:
            try:
                self.win.after_cancel(self._play_poll_job)
            except Exception:
                pass
            self._play_poll_job = None
        if bench_cache.is_wav_playing():
            self._play_poll_job = self.win.after(200, self._on_play_poll)
        else:
            self._update_play_button_label()

    def _on_play_poll(self):
        self._play_poll_job = None
        self._update_play_button_label()
        if bench_cache.is_wav_playing() and self.exists():
            self._play_poll_job = self.win.after(200, self._on_play_poll)

    def _stop_meter_timer(self):
        if self._meter_job is not None:
            try:
                self.win.after_cancel(self._meter_job)
            except Exception:
                pass
            self._meter_job = None

    def _v_abort_recorder_only(self):
        rec = self._recorder
        self._recorder = None
        if rec is not None:
            try:
                rec.stop()
            except Exception:
                pass
        with self.ctrl._state_lock:
            self.ctrl._recording_custom_sample = False

    def _v_toggle_record(self):
        if self._recorder is not None and self._recorder.is_running():
            self._v_stop_recording(save=True)
        else:
            self._v_start_recording()

    def _v_start_recording(self):
        # 录音前先停试听、校验非空期望文本并保存元数据
        bench_cache.stop_wav_playback()
        self._update_play_button_label()
        if not self._v_save_current(silent=True, refresh_tree=False):
            return
        if self.ctrl._is_dictation_busy():
            if self.ctrl.notify:
                self.ctrl.notify(i18n.t("notify_busy_recording"))
            return
        if getattr(self.ctrl, "_calibrating_gain", False):
            if self.ctrl.notify:
                self.ctrl.notify(i18n.t("notify_busy_calibrating"))
            return
        if getattr(self.ctrl, "_bench_running", False):
            if self.ctrl.notify:
                self.ctrl.notify(i18n.t("notify_busy_benchmark"))
            return
        if getattr(self.ctrl, "_migrating_models", False):
            if self.ctrl.notify:
                self.ctrl.notify(i18n.t("notify_busy_migrating"))
            return

        rec = (
            self._recorder_factory()
            if self._recorder_factory is not None
            else pipeline.CustomVoiceRecorder(max_seconds=bench_cache.MAX_CUSTOM_VOICE_SECONDS)
        )
        # 仅在真正录音期间加锁屏蔽听写热键，浏览评测中心绝不锁热键
        with self.ctrl._state_lock:
            self.ctrl._recording_custom_sample = True
        ok, err = rec.start()
        if not ok:
            with self.ctrl._state_lock:
                self.ctrl._recording_custom_sample = False
            self._v_status_var.set(i18n.t("custom_voice_err_mic") % err)
            return
        self._recorder = rec
        self._v_rec_btn.config(text=i18n.t("custom_voice_btn_stop"), bg="#C62828", activebackground="#991B1B")
        self._v_play_btn.config(state="disabled")
        self._v_status_var.set(i18n.t("custom_voice_status_recording"))
        self._v_tick_meter()

    def _v_tick_meter(self):
        rec = self._recorder
        if rec is None or not rec.is_running() or not self.exists():
            return
        lv = rec.current_level()
        el = rec.elapsed_seconds()
        try:
            mw = max(120, self._v_meter.winfo_width())
            self._v_meter.coords(self._v_meter_bar, 0, 0, int(mw * lv), 14)
            color = "#2E7D32" if lv < 0.78 else ("#EF6C00" if lv < 0.94 else "#C62828")
            self._v_meter.itemconfig(self._v_meter_bar, fill=color)
            self._v_timer_var.set("%.1fs / 60s" % el)
        except Exception:
            pass
        if rec.is_capped():
            self._v_stop_recording(save=True)
            return
        self._meter_job = self.win.after(60, self._v_tick_meter)

    def _v_stop_recording(self, save=True):
        self._stop_meter_timer()
        rec = self._recorder
        self._recorder = None
        samples = None
        if rec is not None:
            if save:
                samples, _dur = rec.stop_and_get_samples()
            else:
                rec.stop()
        with self.ctrl._state_lock:
            self.ctrl._recording_custom_sample = False
        try:
            self._v_meter.coords(self._v_meter_bar, 0, 0, 0, 14)
            self._v_rec_btn.config(bg="#1F5FBF", activebackground="#174999")
        except Exception:
            pass

        cid = self._selected_voice_id
        if save and samples is not None and cid:
            try:
                _wp, saved_dur = bench_cache.save_voice_recording(
                    cid, samples, custom_dir=self._custom_dir, lang=i18n.current_lang(), cache_path=self._cache_path
                )
                self.refresh_voice_library(select_id=cid)
                self._v_status_var.set(i18n.t("bc_voice_status_recorded") % saved_dur)
            except ValueError:
                self._v_status_var.set(i18n.t("custom_voice_err_too_short"))
                self._v_load_into_editor(cid)
            except Exception as exc:
                self._v_status_var.set(i18n.t("custom_voice_err_save") % exc)
                self._v_load_into_editor(cid)
        elif cid:
            self._v_load_into_editor(cid)

    # =========================================================================
    # TAB 2: ASR + LLM 组合评测
    # =========================================================================

    def _build_tab_combo(self, parent):
        # 顶部紧凑勾选矩阵（限高 <= 104px，保持下方表格与三行对照充裕空间）
        sel_bar = tk.Frame(parent)
        sel_bar.pack(fill="x", padx=10, pady=(8, 4))

        # 左侧 ASR 勾选组
        asr_lf = tk.LabelFrame(sel_bar, text=i18n.t("bc_combo_pick_asr"), font=("Microsoft YaHei", 9, "bold"), padx=6, pady=4)
        asr_lf.pack(side="left", fill="both", expand=True, padx=(0, 6))
        asr_hdr = tk.Frame(asr_lf)
        asr_hdr.pack(fill="x")
        tk.Button(asr_hdr, text=i18n.t("bc_btn_select_all"), command=lambda: self._c_set_all_asr(True), padx=6, pady=0, font=("Microsoft YaHei", 8)).pack(side="left")
        tk.Button(asr_hdr, text=i18n.t("bc_btn_clear_all"), command=lambda: self._c_set_all_asr(False), padx=6, pady=0, font=("Microsoft YaHei", 8)).pack(side="left", padx=(4, 0))
        self._c_force_redecode_cb = tk.Checkbutton(
            asr_hdr, text=i18n.t("bc_combo_force_redecode"), variable=self._combo_force_redecode,
            font=("Microsoft YaHei", 8),
        )
        self._c_force_redecode_cb.pack(side="right")
        _HoverTooltip.attach(self._c_force_redecode_cb, i18n.t("bc_tip_force_redecode"))
        self._c_asr_checks_frame = tk.Frame(asr_lf)
        self._c_asr_checks_frame.pack(fill="x", pady=(3, 0))

        # 右侧 LLM 勾选组
        llm_lf = tk.LabelFrame(sel_bar, text=i18n.t("bc_combo_pick_llm"), font=("Microsoft YaHei", 9, "bold"), padx=6, pady=4)
        llm_lf.pack(side="left", fill="both", expand=True)
        llm_hdr = tk.Frame(llm_lf)
        llm_hdr.pack(fill="x")
        tk.Button(llm_hdr, text=i18n.t("bc_btn_select_all"), command=lambda: self._c_set_all_llm(True), padx=6, pady=0, font=("Microsoft YaHei", 8)).pack(side="left")
        tk.Button(llm_hdr, text=i18n.t("bc_btn_clear_all"), command=lambda: self._c_set_all_llm(False), padx=6, pady=0, font=("Microsoft YaHei", 8)).pack(side="left", padx=(4, 0))
        self._c_include_plain_cb = tk.Checkbutton(
            llm_hdr, text=i18n.t("bc_combo_include_plain"), variable=self._combo_include_plain,
            command=self._c_update_voice_summary, font=("Microsoft YaHei", 8),
        )
        self._c_include_plain_cb.pack(side="right")
        _HoverTooltip.attach(self._c_include_plain_cb, i18n.t("bc_tip_include_plain"))
        self._c_llm_checks_frame = tk.Frame(llm_lf)
        self._c_llm_checks_frame.pack(fill="x", pady=(3, 0))

        # 操作与真声状态栏
        act = tk.Frame(parent)
        act.pack(fill="x", padx=10, pady=(2, 4))
        self._c_run_btn = tk.Button(
            act, text=i18n.t("bc_combo_btn_run"), command=self._c_start_combo,
            bg="#1F5FBF", fg="#FFFFFF", activebackground="#174999", activeforeground="#FFFFFF",
            padx=12, pady=3,
        )
        self._c_run_btn.pack(side="left")
        self._c_voice_hint_var = tk.StringVar(value="")
        tk.Label(act, textvariable=self._c_voice_hint_var, font=("Microsoft YaHei", 9), fg="#4A5568").pack(side="left", padx=(10, 0))
        self._c_go_voice_btn = tk.Button(
            act, text=i18n.t("bc_combo_goto_voice"), command=lambda: self.select_tab("voice"), padx=8, pady=2
        )
        self._c_go_voice_btn.pack(side="right")

        # 组合结果表
        tframe = tk.Frame(parent)
        tframe.pack(fill="x", padx=10, pady=(2, 4))
        csb = ttk.Scrollbar(tframe, orient="vertical")
        cols = ("combo", "final_acc", "format", "asr_wait", "llm_avg", "total_wait")
        heads = (
            i18n.t("bc_ccol_combo"),
            i18n.t("bc_ccol_acc"),
            i18n.t("bc_ccol_fmt"),
            i18n.t("bc_ccol_asr_s"),
            i18n.t("bc_ccol_llm_s"),
            i18n.t("bc_ccol_tot_s"),
        )
        widths = (310, 95, 85, 95, 95, 105)
        self._c_tree = ttk.Treeview(
            tframe, columns=cols, show="headings", height=6, selectmode="browse", yscrollcommand=csb.set
        )
        csb.config(command=self._c_tree.yview)
        for cid, head, w in zip(cols, heads, widths):
            self._c_tree.heading(cid, text=head, command=lambda c=cid: self._sort_combo_tree(c))
            self._c_tree.column(cid, width=w, minwidth=60, anchor="w" if cid == "combo" else "center")
        csb.pack(side="right", fill="y")
        self._c_tree.pack(side="left", fill="x", expand=True)
        self._c_tree.bind("<<TreeviewSelect>>", self._c_on_select)

        # 三行明细（期望终稿 / ASR 原稿 / LLM 终稿 + ▶ 试听）
        self._c_detail_hdr_var = tk.StringVar(value=i18n.t("bc_combo_detail_empty"))
        tk.Label(parent, textvariable=self._c_detail_hdr_var, font=("Microsoft YaHei", 9, "bold"), fg="#1F3A5F", anchor="w").pack(
            fill="x", padx=10, pady=(2, 2)
        )
        dframe = tk.Frame(parent)
        dframe.pack(fill="both", expand=True, padx=10, pady=(0, 6))
        dsb = ttk.Scrollbar(dframe, orient="vertical")
        self._c_detail_txt = tk.Text(
            dframe, height=9, wrap="word", font=("Microsoft YaHei", 9),
            bg="#FAFAFB", fg="#1F1F1F", bd=1, relief="solid",
            yscrollcommand=dsb.set, state="disabled",
        )
        dsb.config(command=self._c_detail_txt.yview)
        dsb.pack(side="right", fill="y")
        self._c_detail_txt.pack(side="left", fill="both", expand=True)
        self._c_detail_txt.tag_configure("case_hdr", foreground="#0F766E", font=("Microsoft YaHei", 9, "bold"))
        self._c_detail_txt.tag_configure("aa_ok", foreground="#0F766E", font=("Microsoft YaHei", 9, "bold"))
        self._c_detail_txt.tag_configure("aa_warn", foreground="#B45309", font=("Microsoft YaHei", 9, "bold"))
        self._c_detail_txt.tag_configure("diff", foreground="#C0392B", background="#FDECEC")
        self._c_detail_txt.tag_configure("muted", foreground="#5F6B76")
        self._c_detail_txt.tag_configure("raw", foreground="#4A6572")
        self._c_detail_txt.tag_configure("play_link", foreground="#1D4ED8", underline=True, font=("Microsoft YaHei", 9, "bold"))

        bot = tk.Frame(parent)
        bot.pack(fill="x", padx=10, pady=(0, 6))
        self._c_apply_btn = tk.Button(
            bot, text=i18n.t("bc_combo_btn_apply"), command=self._c_apply_selected, state="disabled", padx=12, pady=3
        )
        self._c_apply_btn.pack(side="left")
        tk.Label(bot, text=i18n.t("bc_keep_open_hint"), font=("Microsoft YaHei", 8), fg="#6B7682").pack(side="left", padx=(10, 0))

    def _c_set_all_asr(self, val):
        for var, _meta in self._combo_asr_vars.values():
            var.set(bool(val))
        self._c_update_voice_summary()

    def _c_set_all_llm(self, val):
        for var, _meta in self._combo_llm_vars.values():
            var.set(bool(val))
        self._c_update_voice_summary()

    def _c_update_voice_summary(self):
        cases = bench_cache.load_runnable_voice_cases(
            custom_dir=self._custom_dir, lang=i18n.current_lang(), cache_path=self._cache_path
        )
        if cases:
            tot_s = round(sum(c["dur"] for c in cases), 1)
            n_asr = sum(1 for var, _m in self._combo_asr_vars.values() if var.get())
            n_llm = sum(1 for var, _m in self._combo_llm_vars.values() if var.get())
            n_plain = n_asr if self._combo_include_plain.get() else 0
            base_msg = i18n.t("bc_combo_voice_ready") % (len(cases), tot_s)
            if n_asr > 0:
                total_rows = n_asr * n_llm + n_plain
                base_msg += " · " + (i18n.t("bc_combo_count_fmt") % total_rows)
            self._c_voice_hint_var.set(base_msg)
        else:
            self._c_voice_hint_var.set(i18n.t("bc_combo_voice_empty"))

    def refresh_combo_selectors(self):
        if not self.exists():
            return
        self._c_update_voice_summary()
        prev_asr = {k: bool(v[0].get()) for k, v in self._combo_asr_vars.items()}
        prev_llm = {k: bool(v[0].get()) for k, v in self._combo_llm_vars.items()}

        for w in self._c_asr_checks_frame.winfo_children():
            w.destroy()
        for w in self._c_llm_checks_frame.winfo_children():
            w.destroy()
        self._combo_asr_vars.clear()
        self._combo_asr_cbs.clear()
        self._combo_llm_vars.clear()
        self._combo_llm_cbs.clear()

        models = pipeline.list_models_cached(self.ctrl._active_models_dir())
        cache = bench_cache.load_bench_cache(self._cache_path)
        builtin_sec = cache.get("asr_builtin") or {}
        hw_sec = cache.get("asr_hotword") or {}

        def _asr_rank_key(item):
            name = item[0]
            ent = builtin_sec.get(name) or {}
            row = ent.get("row") or {}
            f_acc = row.get("field_accuracy_pct")
            if f_acc is None:
                f_acc = row.get("accuracy_pct")
            return (0 if row.get("ok") else 1, -(float(f_acc) if f_acc is not None else -1.0), name)

        ranked_asr = sorted(models, key=_asr_rank_key)
        default_top3 = {m[0] for m in ranked_asr[:3]}

        if not ranked_asr:
            tk.Label(self._c_asr_checks_frame, text=i18n.t("menu_models_empty"), fg="#6B7682", font=("Microsoft YaHei", 8)).pack(anchor="w")
        else:
            asr_single_col = len(ranked_asr) <= 5
            for idx, m in enumerate(ranked_asr):
                name, _mdir, mtype = m
                checked = prev_asr.get(name, name in default_top3)
                var = tk.BooleanVar(value=checked)
                self._combo_asr_vars[name] = (var, m)
                has_hw = pipeline.model_supports_native_hotwords(mtype)
                hw_tag = i18n.t("bc_combo_asr_hw_ok") if has_hw else i18n.t("bc_combo_asr_hw_none")
                cb_lbl = "%s %s" % (name, hw_tag)
                if has_hw:
                    hw_row = (hw_sec.get(name) or {}).get("row") or {}
                    if hw_row.get("ok") and hw_row.get("hotword_recall_pct") is not None:
                        tip_asr = i18n.t("bc_tip_asr_hw_native_tested") % (
                            float(hw_row.get("hotword_base_recall_pct") or 0.0),
                            float(hw_row.get("hotword_recall_pct") or 0.0),
                            float(hw_row.get("hotword_gain_pct") or 0.0),
                        )
                    else:
                        tip_asr = i18n.t("bc_tip_asr_hw_native_untested")
                else:
                    tip_asr = i18n.t("bc_tip_asr_hw_unsupported")
                cb = tk.Checkbutton(
                    self._c_asr_checks_frame, text=cb_lbl, variable=var,
                    command=self._c_update_voice_summary, font=("Microsoft YaHei", 8), anchor="w",
                )
                if asr_single_col:
                    cb.grid(row=idx, column=0, sticky="w", padx=(0, 4))
                else:
                    cb.grid(row=idx // 2, column=idx % 2, sticky="w", padx=(0, 8))
                _HoverTooltip.attach(cb, tip_asr)
                self._combo_asr_cbs[name] = cb

        base_dir = str(getattr(pipeline, "BASE_DIR", ""))
        llm_dir = self.ctrl._llm_models_dir() if hasattr(self.ctrl, "_llm_models_dir") else pipeline.resolve_llm_models_dir()
        llms = semantic_mod.list_llm_models_cached(base_dir, llm_dir=llm_dir)
        cur_psig = semantic_bench.current_prompt_sig()
        llm_sec = cache.get("llm_builtin") or {}
        if not llms:
            tk.Label(self._c_llm_checks_frame, text=i18n.t("menu_llm_models_empty"), fg="#6B7682", font=("Microsoft YaHei", 8)).pack(anchor="w")
        else:
            single_col = len(llms) <= 4
            for idx, lm in enumerate(llms):
                stem = lm[0]
                checked = prev_llm.get(stem, True)
                var = tk.BooleanVar(value=checked)
                self._combo_llm_vars[stem] = (var, lm)
                aa = bench_cache.get_llm_anti_answer_status(
                    stem, expected_prompt_sig=cur_psig, cache_path=self._cache_path
                )
                state = aa["state"]
                if state == "ok":
                    cb_lbl = "%s %s" % (stem, i18n.t("bc_combo_badge_ok"))
                    tip_txt = i18n.t("bc_tip_llm_aa_ok") % (aa["passed"], aa["total"])
                elif state == "warn":
                    cb_lbl = "%s %s" % (stem, i18n.t("bc_combo_badge_warn") % (aa["passed"], aa["total"]))
                    tip_txt = i18n.t("bc_tip_llm_aa_warn") % (aa["passed"], aa["total"])
                elif state == "stale":
                    cb_lbl = "%s %s" % (stem, i18n.t("bc_combo_badge_stale"))
                    tip_txt = i18n.t("bc_tip_llm_aa_stale")
                else:
                    cb_lbl = stem
                    tip_txt = i18n.t("bc_tip_llm_aa_untested")
                l_ent = llm_sec.get(stem) if isinstance(llm_sec.get(stem), dict) else None
                l_row = (l_ent or {}).get("row") or {}
                if (
                    state in ("ok", "warn")
                    and l_row.get("ok")
                    and l_row.get("hotword_pct") is not None
                ):
                    tip_txt += "\n" + (
                        i18n.t("bc_tip_llm_hw_tested")
                        % (
                            int(l_row.get("hotword_passed") or 0),
                            int(l_row.get("hotword_total") or len(semantic_bench.HOTWORD_BENCH_CASES)),
                            float(l_row.get("hotword_pct") or 0.0),
                        )
                    )
                cb = tk.Checkbutton(
                    self._c_llm_checks_frame, text=cb_lbl, variable=var,
                    command=self._c_update_voice_summary, font=("Microsoft YaHei", 8), anchor="w",
                )
                if single_col:
                    cb.grid(row=idx, column=0, sticky="w", padx=(0, 4))
                else:
                    cb.grid(row=idx // 2, column=idx % 2, sticky="w", padx=(0, 6))
                _HoverTooltip.attach(cb, tip_txt)
                self._combo_llm_cbs[stem] = cb
        self._c_update_voice_summary()

    def _c_start_combo(self):
        bench_cache.stop_wav_playback()
        asr_sel = [meta for var, meta in self._combo_asr_vars.values() if var.get()]
        llm_sel = [meta for var, meta in self._combo_llm_vars.values() if var.get()]
        inc_plain = bool(self._combo_include_plain.get())
        if not asr_sel:
            messagebox.showinfo(i18n.t("bc_title"), i18n.t("bc_combo_err_no_asr"), parent=self.win)
            return
        if not llm_sel and not inc_plain:
            messagebox.showinfo(i18n.t("bc_title"), i18n.t("bc_combo_err_no_llm"), parent=self.win)
            return
        cases = bench_cache.load_runnable_voice_cases(
            custom_dir=self._custom_dir, lang=i18n.current_lang(), cache_path=self._cache_path
        )
        if not cases:
            if messagebox.askyesno(i18n.t("bc_title"), i18n.t("bc_combo_prompt_record"), parent=self.win):
                self.select_tab("voice")
            return
        self.ctrl._start_combo_benchmark(
            asr_models=asr_sel,
            llm_models=llm_sel,
            cases=cases,
            include_plain_asr=inc_plain,
            force_redecode_asr=bool(self._combo_force_redecode.get()),
            cache_path=self._cache_path,
        )

    @staticmethod
    def _format_combo_label(row):
        if row.get("is_plain_asr"):
            return i18n.t("bc_combo_plain_fmt") % row.get("asr_name", "")
        return "%s + %s" % (row.get("asr_name", ""), row.get("llm_name", ""))

    def refresh_combo_view(self):
        if not self.exists():
            return
        cache = bench_cache.load_bench_cache(self._cache_path)
        combo_data = cache.get("combo")
        if isinstance(combo_data, dict) and combo_data.get("results"):
            self.on_combo_result(combo_data)

    def on_combo_result(self, result):
        if not self.exists():
            return
        rows = list((result or {}).get("results") or [])
        self._combo_last_rows = rows
        self._populate_combo_tree(rows, best_id=(result or {}).get("best_combo_id", ""))

    def _populate_combo_tree(self, rows, best_id=""):
        for iid in self._c_tree.get_children():
            self._c_tree.delete(iid)
        self._combo_row_map.clear()
        self._combo_selected_row = None

        for idx, r in enumerate(rows):
            iid = "c%d" % idx
            self._combo_row_map[iid] = r
            lbl = self._format_combo_label(r)
            acc_s = ("%.1f%%" % float(r.get("final_acc_pct", 0.0))) if r.get("ok") else i18n.t("bench_verdict_fail")
            fmt_v = r.get("format_pct")
            fmt_s = ("%.0f%%" % float(fmt_v)) if (r.get("ok") and fmt_v is not None) else "—"
            asr_s = "%.1fs" % float(r.get("asr_wait_10s", 0.0)) if r.get("ok") else "—"
            llm_s = ("%.2fs" % float(r.get("avg_llm_s", 0.0))) if (r.get("ok") and not r.get("is_plain_asr")) else ("0.0s" if r.get("ok") else "—")
            tot_s = "%.1fs" % float(r.get("total_wait_10s", 0.0)) if r.get("ok") else "—"
            self._c_tree.insert("", "end", iid=iid, values=(lbl, acc_s, fmt_s, asr_s, llm_s, tot_s))

        self._refresh_tree_stars()
        default_iid = None
        if best_id:
            for iid, r in self._combo_row_map.items():
                if r.get("combo_id") == best_id:
                    default_iid = iid
                    break
        if default_iid is None and self._combo_row_map:
            default_iid = next(iter(self._combo_row_map))
        if default_iid:
            self._c_tree.selection_set(default_iid)
            self._c_tree.focus(default_iid)
            self._c_render_detail(self._combo_row_map[default_iid])
        else:
            self._c_render_detail(None)

    def _sort_combo_tree(self, col):
        rows = list(getattr(self, "_combo_last_rows", []) or [])
        if not rows:
            return
        rev = (not self._combo_sort["rev"]) if self._combo_sort["col"] == col else (col in ("final_acc", "format"))
        self._combo_sort = {"col": col, "rev": rev}

        def _key(r):
            if col == "combo":
                return self._format_combo_label(r).lower()
            if col == "final_acc":
                return float(r.get("final_acc_pct") or -1.0)
            if col == "format":
                return float(r["format_pct"]) if r.get("format_pct") is not None else -1.0
            if col == "asr_wait":
                return float(r.get("asr_wait_10s") or 999.0)
            if col == "llm_avg":
                return float(r.get("avg_llm_s") or 999.0)
            return float(r.get("total_wait_10s") or 999.0)

        rows.sort(key=lambda r: (0 if r.get("ok") else 1, -_key(r) if (rev and col != "combo") else _key(r)))
        if col == "combo" and rev:
            rows.sort(key=lambda r: (0 if r.get("ok") else 1, _key(r)), reverse=True)
        self._populate_combo_tree(rows)

    def _c_on_select(self, _ev=None):
        sel = self._c_tree.selection()
        if sel and sel[0] in self._combo_row_map:
            self._c_render_detail(self._combo_row_map[sel[0]])

    def _c_render_detail(self, row):
        self._combo_selected_row = row
        can_apply = bool(row and row.get("ok") and row.get("asr_path") and os.path.isdir(row.get("asr_path", "")))
        if can_apply and not row.get("is_plain_asr"):
            can_apply = bool(row.get("llm_path") and semantic_mod._is_valid_gguf_file(row["llm_path"]))
        try:
            self._c_apply_btn.config(state="normal" if can_apply else "disabled")
        except Exception:
            pass
        txt = self._c_detail_txt
        txt.config(state="normal")
        txt.delete("1.0", "end")
        self._clear_play_tags(txt)
        if not row:
            self._c_detail_hdr_var.set(i18n.t("bc_combo_detail_empty"))
            txt.config(state="disabled")
            return
        lbl = self._format_combo_label(row)
        self._c_detail_hdr_var.set(
            i18n.t("bc_combo_detail_hdr") % (lbl, float(row.get("final_acc_pct", 0.0)), float(row.get("total_wait_10s", 0.0)))
        )
        # 在组合明细顶部展示该 LLM 的四态「只整理不抢答」单测健康提示（通过 / 易抢答警告 / 缓存过期 / 未单测）
        if not row.get("is_plain_asr") and row.get("llm_name"):
            aa = bench_cache.get_llm_anti_answer_status(
                row["llm_name"],
                expected_prompt_sig=semantic_bench.current_prompt_sig(),
                cache_path=self._cache_path,
            )
            st = aa["state"]
            if st == "ok":
                txt.insert("end", (i18n.t("bc_combo_aa_ok") % (aa["passed"], aa["total"])) + "\n\n", "aa_ok")
            elif st == "warn":
                txt.insert("end", (i18n.t("bc_combo_aa_warn") % (aa["passed"], aa["total"])) + "\n\n", "aa_warn")
            elif st == "stale":
                txt.insert("end", i18n.t("bc_combo_aa_stale") + "\n\n", "aa_warn")
            else:
                txt.insert("end", i18n.t("bc_combo_aa_untested") + "\n\n", "muted")
        cases = list(row.get("cases") or [])
        if not cases:
            txt.insert("end", str(row.get("error") or i18n.t("bench_verdict_fail")) + "\n", "diff")
            txt.config(state="disabled")
            return
        tag_ctr = [0]
        for c in cases:
            acc_s = ("%.1f%%" % float(c.get("acc_pct", 0.0))) if c.get("acc_pct") is not None else "-"
            hdr = "[%s] %s | ASR %.2fs + LLM %.2fs" % (
                c.get("title") or c.get("id", ""),
                acc_s,
                float(c.get("asr_s", 0.0)),
                float(c.get("llm_s", 0.0)),
            )
            if c.get("format_pct") is not None:
                hdr += " | %s %.0f%%" % (i18n.t("bc_ccol_fmt"), float(c["format_pct"]))
            txt.insert("end", hdr, "case_hdr")
            self._insert_play_tag(txt, c.get("wav_path", ""), tag_ctr)
            txt.insert("end", "\n")

            exp = c.get("expected", "")
            raw = c.get("raw_asr", "")
            fin = c.get("final_text", "")
            exp_spans, fin_spans = bench_suite.diff_transcript_spans(exp, fin) if (exp and fin) else ([("eq", exp)], [("eq", fin)])
            txt.insert("end", "  " + i18n.t("bc_combo_lbl_expected"), "muted")
            for tag, seg in exp_spans:
                txt.insert("end", seg, "diff" if tag == "diff" else "")
            txt.insert("end", "\n")
            txt.insert("end", "  " + i18n.t("bc_combo_lbl_asr_raw"), "muted")
            txt.insert("end", (raw or "-") + "\n", "raw")
            txt.insert("end", "  " + i18n.t("bc_combo_lbl_final"), "muted")
            for tag, seg in fin_spans:
                txt.insert("end", seg, "diff" if tag == "diff" else "")
            if c.get("polish_status") and str(c["polish_status"]).startswith("fallback"):
                txt.insert("end", "  " + i18n.t("bc_combo_fallback_note"), "diff")
            txt.insert("end", "\n\n")
        txt.config(state="disabled")

    def _c_apply_selected(self):
        row = self._combo_selected_row
        if not row or not row.get("asr_path"):
            return
        bench_cache.stop_wav_playback()
        llm_target = None if row.get("is_plain_asr") else (row.get("llm_path") or None)
        self.ctrl.apply_combo(row["asr_path"], llm_target)
        # 切换后绝不关窗，立即刷新底部提示（异步切换完成后还会再次刷新 ★）
        self.refresh_active_badges()

    # =========================================================================
    # TAB 3: 语音模型单测 (ASR)
    # =========================================================================

    def _build_tab_asr(self, parent):
        # 过期缓存提示条（仅需要时 pack）
        self._a_stale_var = tk.StringVar(value="")
        self._a_stale_lbl = tk.Label(
            parent, textvariable=self._a_stale_var, font=("Microsoft YaHei", 8),
            bg="#FFF8E6", fg="#7C4D00", anchor="w", padx=10, pady=4,
        )

        # 顶部三档独立测速栏
        bar = tk.Frame(parent)
        bar.pack(fill="x", padx=10, pady=(8, 4))
        self._a_custom_btn = tk.Button(
            bar, text=i18n.t("bc_asr_btn_custom_only"),
            command=lambda: self._a_start("custom_only", force=False),
            bg="#0F766E", fg="#FFFFFF", activebackground="#115E59", activeforeground="#FFFFFF",
            padx=10, pady=3,
        )
        self._a_custom_btn.pack(side="left")
        _HoverTooltip.attach(self._a_custom_btn, i18n.t("bc_tip_asr_custom"))
        self._a_builtin_btn = tk.Button(
            bar, text=i18n.t("bc_asr_btn_builtin_cached"),
            command=lambda: self._a_start("builtin_only", force=False),
            padx=10, pady=3,
        )
        self._a_builtin_btn.pack(side="left", padx=(8, 0))
        _HoverTooltip.attach(self._a_builtin_btn, i18n.t("bc_tip_asr_builtin"))
        self._a_hw_btn = tk.Button(
            bar, text=i18n.t("bc_asr_btn_hotwords"),
            command=self._a_start_hotwords,
            padx=10, pady=3,
        )
        self._a_hw_btn.pack(side="left", padx=(8, 0))
        _HoverTooltip.attach(self._a_hw_btn, i18n.t("bc_tip_asr_hotwords"))
        self._a_all_btn = tk.Button(
            bar, text=i18n.t("bc_asr_btn_retest_all"),
            command=lambda: self._a_start("all", force=True),
            padx=10, pady=3,
        )
        self._a_all_btn.pack(side="left", padx=(8, 0))
        _HoverTooltip.attach(self._a_all_btn, i18n.t("bc_tip_asr_all"))
        self._a_cache_info_var = tk.StringVar(value="")
        tk.Label(bar, textvariable=self._a_cache_info_var, font=("Microsoft YaHei", 8), fg="#5F6B76").pack(side="right")

        # 9 列结果表（含独立「本人真声」与「模拟热词」列，不支持原生热词明确标「不支持」非 0%，支持 Hover 提示）
        tframe = tk.Frame(parent)
        tframe.pack(fill="x", padx=10, pady=(2, 4))
        asb = ttk.Scrollbar(tframe, orient="vertical")
        cols = ("model", "type", "custom_acc", "field_acc", "accuracy", "punct", "hotwords", "speed", "load")
        heads = (
            i18n.t("bench_col_model"),
            i18n.t("bench_col_type"),
            i18n.t("bc_acol_custom"),
            i18n.t("bench_col_field_acc"),
            i18n.t("bench_col_accuracy"),
            i18n.t("bench_col_punct"),
            i18n.t("bc_acol_hotwords"),
            i18n.t("bench_col_speed"),
            i18n.t("bench_col_load"),
        )
        widths = (196, 120, 74, 78, 70, 54, 88, 160, 56)
        self._a_tree = ttk.Treeview(
            tframe, columns=cols, show="headings", height=6, selectmode="browse", yscrollcommand=asb.set
        )
        asb.config(command=self._a_tree.yview)
        for cid, head, w in zip(cols, heads, widths):
            self._a_tree.heading(cid, text=head, command=lambda c=cid: self._sort_asr_tree(c))
            self._a_tree.column(cid, width=w, minwidth=48, anchor="w" if cid in ("model", "type", "speed") else "center")
        asb.pack(side="right", fill="y")
        self._a_tree.pack(side="left", fill="x", expand=True)
        self._a_tree.bind("<<TreeviewSelect>>", self._a_on_select)
        _TreeHoverTooltip.attach(self._a_tree, self._a_tree_tooltip)

        # 清爽 2 行推荐摘要（彻底消除末尾悬挂的 |）
        self._a_reco_var = tk.StringVar(value="")
        tk.Label(
            parent, textvariable=self._a_reco_var, font=("Microsoft YaHei", 9, "bold"),
            fg="#1F1F1F", anchor="w", justify="left", wraplength=980,
        ).pack(fill="x", padx=10, pady=(2, 2))

        self._a_detail_hdr_var = tk.StringVar(value=i18n.t("bench_detail_empty"))
        tk.Label(parent, textvariable=self._a_detail_hdr_var, font=("Microsoft YaHei", 9), fg="#1F3A5F", anchor="w").pack(
            fill="x", padx=10, pady=(2, 2)
        )

        dframe = tk.Frame(parent)
        dframe.pack(fill="both", expand=True, padx=10, pady=(0, 6))
        dsb = ttk.Scrollbar(dframe, orient="vertical")
        self._a_detail_txt = tk.Text(
            dframe, height=10, wrap="word", font=("Microsoft YaHei", 9),
            bg="#FAFAFB", fg="#1F1F1F", bd=1, relief="solid",
            yscrollcommand=dsb.set, state="disabled",
        )
        dsb.config(command=self._a_detail_txt.yview)
        dsb.pack(side="right", fill="y")
        self._a_detail_txt.pack(side="left", fill="both", expand=True)
        self._a_detail_txt.tag_configure("case_hdr", foreground="#1F3A5F", font=("Microsoft YaHei", 9, "bold"))
        self._a_detail_txt.tag_configure("custom_hdr", foreground="#0F766E", font=("Microsoft YaHei", 9, "bold"))
        self._a_detail_txt.tag_configure("hw_ok", foreground="#0F766E", font=("Microsoft YaHei", 9, "bold"))
        self._a_detail_txt.tag_configure("hw_warn", foreground="#B45309", font=("Microsoft YaHei", 9, "bold"))
        self._a_detail_txt.tag_configure("hw_hdr", foreground="#6D28D9", font=("Microsoft YaHei", 9, "bold"))
        self._a_detail_txt.tag_configure("diff", foreground="#C0392B", background="#FDECEC")
        self._a_detail_txt.tag_configure("muted", foreground="#5F6B76")
        self._a_detail_txt.tag_configure("play_link", foreground="#1D4ED8", underline=True, font=("Microsoft YaHei", 9, "bold"))

        bot = tk.Frame(parent)
        bot.pack(fill="x", padx=10, pady=(0, 6))
        self._a_switch_btn = tk.Button(
            bot, text=i18n.t("bench_switch_btn"), command=self._a_switch_selected, state="disabled", padx=12, pady=3
        )
        self._a_switch_btn.pack(side="left")
        tk.Button(
            bot, text=i18n.t("bc_asr_goto_voice"), command=lambda: self.select_tab("voice"), padx=10, pady=3
        ).pack(side="left", padx=(8, 0))
        tk.Label(bot, text=i18n.t("bc_keep_open_hint"), font=("Microsoft YaHei", 8), fg="#6B7682").pack(side="left", padx=(10, 0))

    def _a_start(self, mode, force=False):
        bench_cache.stop_wav_playback()
        if mode == "custom_only":
            cases = bench_cache.load_runnable_voice_cases(
                custom_dir=self._custom_dir,
                scope_filter=("both",),
                lang=i18n.current_lang(),
                cache_path=self._cache_path,
            )
            if not cases:
                if messagebox.askyesno(i18n.t("bc_title"), i18n.t("bc_asr_no_custom_prompt"), parent=self.win):
                    self.select_tab("voice")
                return
        self.ctrl._start_asr_benchmark(
            mode=mode, force_retest=force, custom_dir=self._custom_dir, cache_path=self._cache_path
        )

    def _a_start_hotwords(self):
        bench_cache.stop_wav_playback()
        self.ctrl._start_asr_hotword_benchmark(force_retest=True, cache_path=self._cache_path)

    def _a_tree_tooltip(self, region, row_id, col_id):
        if region == "heading":
            if col_id == "#7":
                return i18n.t("bc_tip_tree_hw_col")
            return ""
        if region not in ("cell", "tree") or not row_id or row_id not in self._asr_row_map:
            return ""
        row = self._asr_row_map[row_id]
        has_hw = pipeline.model_supports_native_hotwords(row.get("type", ""))
        if not has_hw:
            return i18n.t("bc_tip_asr_hw_unsupported")
        if row.get("hotword_recall_pct") is not None:
            return i18n.t("bc_tip_asr_hw_native_tested") % (
                float(row.get("hotword_base_recall_pct") or 0.0),
                float(row.get("hotword_recall_pct") or 0.0),
                float(row.get("hotword_gain_pct") or 0.0),
            )
        return i18n.t("bc_tip_asr_hw_native_untested")

    def _build_merged_asr_rows_from_cache(self):
        models = pipeline.list_models_cached(self.ctrl._active_models_dir())
        cache = bench_cache.load_bench_cache(self._cache_path)
        b_sec = cache.get("asr_builtin") or {}
        c_sec = cache.get("asr_custom") or {}
        h_sec = cache.get("asr_hotword") or {}
        asr_lang = str(getattr(pipeline, "ASR_LANGUAGE", "zh") or "zh")
        num_threads = int(getattr(pipeline, "NUM_THREADS_CFG", 8))
        hw_sig = bench_cache.hotwords_fingerprint(pipeline.load_hotwords())
        builtin_hw_sig = bench_cache.hotwords_fingerprint([])
        vad_sig = bench_cache.vad_settings_fingerprint(pipeline.current_vad_settings())
        both_cases = bench_cache.load_voice_library(
            custom_dir=self._custom_dir, lang=i18n.current_lang(), cache_path=self._cache_path
        )
        cur_voice_sig = bench_cache.voice_cases_signature(both_cases, scope_filter=("both",))
        manifest_ver = ""
        try:
            manifest_ver = bench_suite.load_manifest().get("suite_version", "")
        except Exception:
            pass

        stale_reasons = []
        rows = []
        latest_updated = ""
        for name, mdir, mtype in models:
            b_ent = b_sec.get(name) if isinstance(b_sec.get(name), dict) else None
            c_ent = c_sec.get(name) if isinstance(c_sec.get(name), dict) else None
            h_ent = h_sec.get(name) if isinstance(h_sec.get(name), dict) else None
            b_row = dict(b_ent["row"]) if (b_ent and isinstance(b_ent.get("row"), dict)) else None
            c_row = dict(c_ent["row"]) if (c_ent and isinstance(c_ent.get("row"), dict)) else None
            h_row = dict(h_ent["row"]) if (h_ent and isinstance(h_ent.get("row"), dict)) else None
            if b_row is None and c_row is None and h_row is None:
                continue

            lang_key = asr_lang if mtype in ("sense_voice", "whisper") else "*"
            hw_key = hw_sig if mtype in ("qwen3_asr", "funasr_nano", "zipformer") else "*"
            builtin_hw_key = builtin_hw_sig if mtype in ("qwen3_asr", "funasr_nano", "zipformer") else "*"
            if b_ent:
                if b_ent.get("asr_language") != lang_key:
                    stale_reasons.append("lang")
                elif b_ent.get("hotwords_sig", "*") != builtin_hw_key:
                    stale_reasons.append("hotwords")
                elif manifest_ver and b_ent.get("suite_version") != manifest_ver:
                    stale_reasons.append("suite")
                elif int(b_ent.get("num_threads", 0)) != num_threads:
                    stale_reasons.append("threads")
                latest_updated = max(latest_updated, str(b_ent.get("updated_at") or ""))
            if c_ent:
                if c_ent.get("custom_asr_sig") != cur_voice_sig:
                    stale_reasons.append("voice")
                elif c_ent.get("asr_language") != lang_key or c_ent.get("vad_sig") != vad_sig:
                    stale_reasons.append("voice")
                elif c_ent.get("hotwords_sig", "*") != hw_key:
                    stale_reasons.append("hotwords")
                latest_updated = max(latest_updated, str(c_ent.get("updated_at") or ""))
            if h_ent:
                latest_updated = max(latest_updated, str(h_ent.get("updated_at") or ""))

            base = dict(b_row or c_row or {
                "name": name, "path": mdir, "type": mtype, "ok": bool((h_row or {}).get("ok", True)),
                "load_s": 0.0, "rtf_short": 0.0, "rtf_long": 0.0, "est_wait_10s": 0.0,
                "accuracy_pct": None, "field_accuracy_pct": None, "punct_pct": None, "cases": [],
            })
            base["path"] = mdir
            base["type"] = mtype
            if c_row is not None and c_row.get("custom_accuracy_pct") is not None:
                base["custom_accuracy_pct"] = c_row["custom_accuracy_pct"]
                base["custom_count"] = c_row.get("custom_count", 0)
            elif b_row is not None:
                base["custom_accuracy_pct"] = None
                base["custom_count"] = 0
            # 融合独立模拟热词评测缓存（不支持原生热词恒标 hotword_supported=False, recall=None）
            has_native_hw = pipeline.model_supports_native_hotwords(mtype)
            base["hotword_supported"] = has_native_hw
            if has_native_hw and h_row and h_row.get("ok") and h_row.get("hotword_recall_pct") is not None:
                base["hotword_recall_pct"] = h_row.get("hotword_recall_pct")
                base["hotword_base_recall_pct"] = h_row.get("hotword_base_recall_pct")
                base["hotword_gain_pct"] = h_row.get("hotword_gain_pct")
                base["hotword_hits"] = h_row.get("hotword_hits", 0)
                base["hotword_base_hits"] = h_row.get("hotword_base_hits", 0)
                base["hotword_total"] = h_row.get("hotword_total", 0)
                base["hotword_cases"] = list(h_row.get("cases") or [])
            else:
                base["hotword_recall_pct"] = None
                base["hotword_base_recall_pct"] = None
                base["hotword_gain_pct"] = None
                base["hotword_hits"] = 0
                base["hotword_base_hits"] = 0
                base["hotword_total"] = 0
                base["hotword_cases"] = []
            # 合并明细（个人真声明细 + 内置明细）
            c_cases = [x for x in ((c_row or {}).get("cases") or []) if x.get("is_custom")]
            b_cases = [x for x in ((b_row or {}).get("cases") or []) if not x.get("is_custom")]
            base["cases"] = c_cases + b_cases
            rows.append(base)

        rows.sort(
            key=lambda r: (
                0 if r.get("ok") else 1,
                -(float(r["custom_accuracy_pct"]) if r.get("custom_accuracy_pct") is not None else -1.0),
                -(float(r["field_accuracy_pct"]) if r.get("field_accuracy_pct") is not None else (float(r["accuracy_pct"]) if r.get("accuracy_pct") is not None else -1.0)),
                float(r.get("rtf_long", 99.0)),
            )
        )
        return rows, sorted(set(stale_reasons)), latest_updated

    def refresh_asr_view(self):
        if not self.exists():
            return
        rows, stale, updated_at = self._build_merged_asr_rows_from_cache()
        if stale:
            self._a_stale_var.set(i18n.t("bc_asr_stale_notice"))
            if not self._a_stale_lbl.winfo_ismapped():
                self._a_stale_lbl.pack(fill="x", padx=10, pady=(6, 0), before=self._a_custom_btn.master)
        else:
            try:
                self._a_stale_lbl.pack_forget()
            except Exception:
                pass
        self._a_cache_info_var.set((i18n.t("bc_cache_updated") % updated_at) if updated_at else i18n.t("bc_cache_empty"))
        recos = bench_suite.pick_recommendations(rows) if rows else {"reco": "", "reco_fast": "", "reco_accurate": ""}
        self._asr_last_result = {"results": rows, **recos}
        self._populate_asr_tree(rows, recos)

    def on_asr_result(self, result):
        if not self.exists():
            return
        # 直接从最新缓存重绘（完整融合内置+真声两桶）
        self.refresh_asr_view()

    def _populate_asr_tree(self, rows, recos=None):
        for iid in self._a_tree.get_children():
            self._a_tree.delete(iid)
        self._asr_row_map.clear()
        self._asr_selected_row = None

        for idx, r in enumerate(rows):
            iid = "a%d" % idx
            self._asr_row_map[iid] = r
            has_speed = bool(r.get("ok") and (float(r.get("rtf_long", 0.0) or 0.0) > 0.0 or r.get("accuracy_pct") is not None))
            tier_key = r.get("speed_tier") or bench_suite.speed_tier_key(r.get("rtf_long", 0), r.get("ok", False))
            tier_txt = i18n.t(tier_key)
            speed_cell = ("%s (RTF %.2f)" % (tier_txt, float(r.get("rtf_long", 0.0)))) if has_speed else ("—" if r.get("ok") else tier_txt)
            c_val = r.get("custom_accuracy_pct")
            c_cell = ("%.1f%%" % float(c_val)) if (r.get("ok") and c_val is not None) else "—"
            f_val = r.get("field_accuracy_pct")
            f_cell = ("%.1f%%" % float(f_val)) if (r.get("ok") and f_val is not None) else "—"
            a_val = r.get("accuracy_pct")
            a_cell = ("%.1f%%" % float(a_val)) if (r.get("ok") and a_val is not None) else "—"
            p_val = r.get("punct_pct")
            p_cell = ("%.1f%%" % float(p_val)) if (r.get("ok") and p_val is not None) else "—"
            has_hw = pipeline.model_supports_native_hotwords(r.get("type", ""))
            if not has_hw:
                hw_cell = i18n.t("bc_hw_not_supported")
            elif r.get("hotword_recall_pct") is not None:
                hw_v = float(r["hotword_recall_pct"])
                hw_g = float(r.get("hotword_gain_pct") or 0.0)
                if abs(hw_g) >= 0.5:
                    hw_cell = "%.0f%% (%+.0f%%)" % (hw_v, hw_g)
                else:
                    hw_cell = "%.1f%%" % hw_v
            else:
                hw_cell = i18n.t("bc_hw_pending")
            load_cell = r.get("load_s", 0.0) if has_speed else "—"
            vals = (
                r["name"],
                pipeline.format_model_type(r.get("type", "")),
                c_cell,
                f_cell,
                a_cell,
                p_cell,
                hw_cell,
                speed_cell,
                load_cell,
            )
            self._a_tree.insert("", "end", iid=iid, values=vals)

        self._refresh_tree_stars()
        # 干净 2 行推荐摘要（绝无悬挂 |）
        recos = recos or {}
        reco_acc = recos.get("reco_accurate") or ""
        reco_fast = recos.get("reco_fast") or ""
        rows_by_name = {r.get("name"): r for r in rows}
        lang = i18n.current_lang()

        def _sfx(mname):
            mr = rows_by_name.get(mname) or {}
            notes = []
            w10 = mr.get("est_wait_10s")
            if w10 is None:
                w10 = round(10.0 * float(mr.get("rtf_long", 0.0) or 0.0), 1)
            if float(w10) >= 2.0:
                notes.append(i18n.t("bench_wait_10s_note") % float(w10))
            pp = mr.get("punct_pct")
            if pp is not None and float(pp) < 30.0:
                notes.append(i18n.t("bench_nopunct_tip"))
            if not notes:
                return ""
            return ("（" + "；".join(notes) + "）") if lang == "zh" else (" (" + "; ".join(notes) + ")")

        if not rows:
            self._a_reco_var.set(i18n.t("bc_asr_empty_hint"))
        elif reco_acc and reco_fast and reco_acc == reco_fast:
            self._a_reco_var.set((i18n.t("bench_reco_both_same") % reco_acc) + _sfx(reco_acc))
        elif reco_acc and reco_fast:
            line1 = (i18n.t("bc_asr_reco_line1") % reco_acc) + _sfx(reco_acc)
            line2 = (i18n.t("bc_asr_reco_line2") % reco_fast) + _sfx(reco_fast)
            self._a_reco_var.set(line1 + "\n" + line2)
        elif reco_acc or reco_fast:
            pick = reco_acc or reco_fast
            self._a_reco_var.set((i18n.t("bench_reco") % pick) + _sfx(pick))
        else:
            self._a_reco_var.set(i18n.t("bench_reco_none"))

        default_iid = None
        target = reco_acc or reco_fast
        for iid, r in self._asr_row_map.items():
            if target and r.get("name") == target:
                default_iid = iid
                break
        if default_iid is None and self._asr_row_map:
            default_iid = next(iter(self._asr_row_map))
        if default_iid:
            self._a_tree.selection_set(default_iid)
            self._a_tree.focus(default_iid)
            self._a_render_detail(self._asr_row_map[default_iid])
        else:
            self._a_render_detail(None)

    def _sort_asr_tree(self, col):
        rows = list((self._asr_last_result or {}).get("results") or [])
        if not rows:
            return
        desc_default = col in ("custom_acc", "field_acc", "accuracy", "punct", "hotwords")
        rev = (not self._asr_sort["rev"]) if self._asr_sort["col"] == col else desc_default
        self._asr_sort = {"col": col, "rev": rev}

        def _val(r):
            if col == "model":
                return r.get("name", "").lower()
            if col == "type":
                return pipeline.format_model_type(r.get("type", "")).lower()
            if col == "custom_acc":
                return float(r["custom_accuracy_pct"]) if r.get("custom_accuracy_pct") is not None else -1.0
            if col == "field_acc":
                return float(r["field_accuracy_pct"]) if r.get("field_accuracy_pct") is not None else -1.0
            if col == "accuracy":
                return float(r["accuracy_pct"]) if r.get("accuracy_pct") is not None else -1.0
            if col == "punct":
                return float(r["punct_pct"]) if r.get("punct_pct") is not None else -1.0
            if col == "hotwords":
                if not pipeline.model_supports_native_hotwords(r.get("type", "")):
                    return -2.0
                return float(r["hotword_recall_pct"]) if r.get("hotword_recall_pct") is not None else -1.0
            if col == "speed":
                return float(r.get("rtf_long") or 99.0)
            return float(r.get("load_s") or 99.0)

        if col in ("model", "type"):
            rows.sort(key=lambda r: _val(r), reverse=rev)
        else:
            rows.sort(key=lambda r: (0 if r.get("ok") else 1, -_val(r) if rev else _val(r)))
        self._populate_asr_tree(rows, self._asr_last_result)

    def _a_on_select(self, _ev=None):
        sel = self._a_tree.selection()
        if sel and sel[0] in self._asr_row_map:
            self._a_render_detail(self._asr_row_map[sel[0]])

    def _a_render_detail(self, row):
        self._asr_selected_row = row
        can_switch = bool(row and row.get("ok") and row.get("path") and os.path.isdir(row.get("path", "")))
        try:
            self._a_switch_btn.config(state="normal" if can_switch else "disabled")
        except Exception:
            pass
        txt = self._a_detail_txt
        txt.config(state="normal")
        txt.delete("1.0", "end")
        self._clear_play_tags(txt)
        if not row:
            self._a_detail_hdr_var.set(i18n.t("bench_detail_empty"))
            txt.config(state="disabled")
            return
        w10 = row.get("est_wait_10s")
        if w10 is None:
            w10 = round(10.0 * float(row.get("rtf_long", 0.0) or 0.0), 1)
        self._a_detail_hdr_var.set(i18n.t("bench_detail_header") % (row["name"], float(w10)))

        # 顶部明确展示当前模型的热词原生能力（区分「不支持」与「0%」）
        has_hw = pipeline.model_supports_native_hotwords(row.get("type", ""))
        if not has_hw:
            txt.insert("end", i18n.t("bc_asr_detail_hw_unsupported") + "\n\n", "hw_warn")
        elif row.get("hotword_recall_pct") is not None:
            txt.insert(
                "end",
                (
                    i18n.t("bc_asr_detail_hw_tested")
                    % (
                        int(row.get("hotword_base_hits") or 0),
                        int(row.get("hotword_total") or 0),
                        float(row.get("hotword_base_recall_pct") or 0.0),
                        int(row.get("hotword_hits") or 0),
                        int(row.get("hotword_total") or 0),
                        float(row.get("hotword_recall_pct") or 0.0),
                        float(row.get("hotword_gain_pct") or 0.0),
                    )
                )
                + "\n\n",
                "hw_ok",
            )
        else:
            txt.insert("end", i18n.t("bc_asr_detail_hw_pending") + "\n\n", "muted")

        cases = list(row.get("cases") or [])
        hw_cases = list(row.get("hotword_cases") or [])
        if not cases and not hw_cases:
            txt.insert("end", str(row.get("error") or i18n.t("bench_verdict_fail")) + "\n", "diff")
            txt.config(state="disabled")
            return
        lang = i18n.current_lang()
        ordered = sorted(cases, key=lambda c: (0 if c.get("is_custom") else (1 if c.get("is_field") else 2)))
        acc_lbl = i18n.t("bench_col_accuracy").rstrip("% ").strip()
        pnc_lbl = i18n.t("bench_col_punct").rstrip("% ").strip()
        tag_ctr = [0]
        for hc in hw_cases:
            hname = (hc.get("label_zh") if lang == "zh" else hc.get("label_en")) or hc.get("id", "")
            hdr_h = "[%s] %d/%d (%.0f%%) -> %d/%d (%.0f%%)" % (
                hname,
                int(hc.get("base_hits") or 0),
                int(hc.get("target_count") or 0),
                float(hc.get("base_recall_pct") or 0.0),
                int(hc.get("hw_hits") or 0),
                int(hc.get("target_count") or 0),
                float(hc.get("hw_recall_pct") or 0.0),
            )
            txt.insert("end", hdr_h, "hw_hdr")
            self._insert_play_tag(txt, hc.get("wav_path", ""), tag_ctr)
            txt.insert("end", "\n")
            txt.insert("end", "  " + i18n.t("bc_asr_detail_hw_targets"), "muted")
            txt.insert("end", ", ".join(hc.get("targets") or []) + "\n")
            txt.insert("end", "  " + i18n.t("bc_asr_detail_hw_base"), "muted")
            txt.insert("end", (hc.get("base_hyp") or "-") + "\n")
            txt.insert("end", "  " + i18n.t("bc_asr_detail_hw_boost"), "muted")
            txt.insert("end", (hc.get("hw_hyp") or "-") + "\n\n")
        for c in ordered:
            cname = (c.get("label_zh") if lang == "zh" else c.get("label_en")) or c.get("id", "")
            acc_s = ("%.1f%%" % c["accuracy_pct"]) if c.get("accuracy_pct") is not None else "-"
            pnc_s = ("%.1f%%" % c["punct_pct"]) if c.get("punct_pct") is not None else "-"
            hdr_tag = "custom_hdr" if c.get("is_custom") else "case_hdr"
            # 消除旧版「[本人真声] [本人真声 #1]」重复标签
            if c.get("is_custom"):
                c_tag = i18n.t("bc_tag_custom_plain")
                badge = cname if (cname.startswith(c_tag) or cname.startswith("本人真声") or cname.startswith("我的真声")) else ("%s · %s" % (c_tag, cname))
            elif c.get("is_field"):
                f_tag = i18n.t("bc_tag_field_plain")
                badge = cname if cname.startswith(f_tag) else ("%s · %s" % (f_tag, cname))
            else:
                badge = cname
            txt.insert(
                "end",
                "[%s] RTF %.2f | %s %s | %s %s" % (badge, float(c.get("rtf", 0.0)), acc_lbl, acc_s, pnc_lbl, pnc_s),
                hdr_tag,
            )
            wp = c.get("wav_path", "")
            if not wp and not c.get("is_custom") and c.get("id"):
                # 兼容旧缓存中尚未保存 wav_path 的内置条目
                cand = bench_suite.default_suite_dir() / (str(c["id"]) + ".wav")
                if cand.is_file():
                    wp = str(cand)
            self._insert_play_tag(txt, wp, tag_ctr)
            txt.insert("end", "\n")

            ref = c.get("ref", "")
            hyp = c.get("hyp", "")
            if ref and hyp:
                ref_spans, hyp_spans = bench_suite.diff_transcript_spans(ref, hyp)
                txt.insert("end", "  " + i18n.t("bench_detail_ref"), "muted")
                for tag, seg in ref_spans:
                    txt.insert("end", seg, "diff" if tag == "diff" else "")
                txt.insert("end", "\n")
                txt.insert("end", "  " + i18n.t("bench_detail_hyp"), "muted")
                for tag, seg in hyp_spans:
                    txt.insert("end", seg, "diff" if tag == "diff" else "")
                txt.insert("end", "\n\n")
            else:
                txt.insert("end", "  " + i18n.t("bench_detail_ref"), "muted")
                txt.insert("end", ref + "\n")
                txt.insert("end", "  " + i18n.t("bench_detail_hyp"), "muted")
                txt.insert("end", (hyp or "-") + "\n\n", "diff" if not hyp else "")
        txt.config(state="disabled")

    def _a_switch_selected(self):
        row = self._asr_selected_row
        if not row or not row.get("path"):
            return
        bench_cache.stop_wav_playback()
        self.ctrl._switch_model_dir(row["path"])
        # 切换后绝不关窗，保持评测中心开启便于用户立刻按右 Ctrl 实测对比
        self.refresh_active_badges()

    # =========================================================================
    # TAB 4: 语义模型单测 (LLM)
    # =========================================================================

    def _build_tab_llm(self, parent):
        self._l_stale_var = tk.StringVar(value="")
        self._l_stale_lbl = tk.Label(
            parent, textvariable=self._l_stale_var, font=("Microsoft YaHei", 8),
            bg="#FFF8E6", fg="#7C4D00", anchor="w", padx=10, pady=4,
        )

        bar = tk.Frame(parent)
        bar.pack(fill="x", padx=10, pady=(8, 4))
        self._l_missing_btn = tk.Button(
            bar, text=i18n.t("bc_llm_btn_uncached"),
            command=lambda: self._l_start(force=False),
            bg="#1F5FBF", fg="#FFFFFF", activebackground="#174999", activeforeground="#FFFFFF",
            padx=10, pady=3,
        )
        self._l_missing_btn.pack(side="left")
        _HoverTooltip.attach(self._l_missing_btn, i18n.t("bc_tip_llm_uncached"))
        self._l_all_btn = tk.Button(
            bar, text=i18n.t("bc_llm_btn_retest_all"),
            command=lambda: self._l_start(force=True),
            padx=10, pady=3,
        )
        self._l_all_btn.pack(side="left", padx=(8, 0))
        _HoverTooltip.attach(self._l_all_btn, i18n.t("bc_tip_llm_all"))
        self._l_edit_prompt_btn = tk.Button(
            bar, text=i18n.t("bc_llm_btn_edit_prompt"),
            command=self._l_open_prompt_editor,
            padx=10, pady=3,
        )
        self._l_edit_prompt_btn.pack(side="left", padx=(8, 0))
        _HoverTooltip.attach(self._l_edit_prompt_btn, i18n.t("bc_tip_llm_edit_prompt"))
        self._l_cache_info_var = tk.StringVar(value="")
        tk.Label(bar, textvariable=self._l_cache_info_var, font=("Microsoft YaHei", 8), fg="#5F6B76").pack(side="right")

        tframe = tk.Frame(parent)
        tframe.pack(fill="x", padx=10, pady=(2, 4))
        lsb = ttk.Scrollbar(tframe, orient="vertical")
        cols = ("model", "size", "boot", "speed", "pass_rate", "anti_answer", "hotwords")
        heads = (
            i18n.t("bench_col_model"),
            i18n.t("sem_bench_col_size"),
            i18n.t("bench_col_load"),
            i18n.t("sem_bench_col_speed"),
            i18n.t("sem_bench_col_pass"),
            i18n.t("sem_bench_col_anti_answer"),
            i18n.t("sem_bench_col_hotwords"),
        )
        widths = (220, 74, 62, 174, 108, 96, 102)
        self._l_tree = ttk.Treeview(
            tframe, columns=cols, show="headings", height=6, selectmode="browse", yscrollcommand=lsb.set
        )
        lsb.config(command=self._l_tree.yview)
        for cid, head, w in zip(cols, heads, widths):
            self._l_tree.heading(cid, text=head, command=lambda c=cid: self._sort_llm_tree(c))
            self._l_tree.column(cid, width=w, minwidth=50, anchor="w" if cid in ("model", "speed") else "center")
        lsb.pack(side="right", fill="y")
        self._l_tree.pack(side="left", fill="x", expand=True)
        self._l_tree.bind("<<TreeviewSelect>>", self._l_on_select)
        _TreeHoverTooltip.attach(self._l_tree, self._l_tree_tooltip)

        self._l_reco_var = tk.StringVar(value="")
        tk.Label(
            parent, textvariable=self._l_reco_var, font=("Microsoft YaHei", 9, "bold"),
            fg="#1F1F1F", anchor="w", justify="left", wraplength=980,
        ).pack(fill="x", padx=10, pady=(2, 2))

        self._l_detail_hdr_var = tk.StringVar(value=i18n.t("sem_bench_detail_empty"))
        tk.Label(parent, textvariable=self._l_detail_hdr_var, font=("Microsoft YaHei", 9), fg="#1F3A5F", anchor="w").pack(
            fill="x", padx=10, pady=(2, 2)
        )

        dframe = tk.Frame(parent)
        dframe.pack(fill="both", expand=True, padx=10, pady=(0, 6))
        dsb = ttk.Scrollbar(dframe, orient="vertical")
        self._l_detail_txt = tk.Text(
            dframe, height=10, wrap="word", font=("Microsoft YaHei", 9),
            bg="#FAFAFB", fg="#1F1F1F", bd=1, relief="solid",
            yscrollcommand=dsb.set, state="disabled",
        )
        dsb.config(command=self._l_detail_txt.yview)
        dsb.pack(side="right", fill="y")
        self._l_detail_txt.pack(side="left", fill="both", expand=True)
        self._l_detail_txt.tag_configure("case_hdr", foreground="#1F3A5F", font=("Microsoft YaHei", 9, "bold"))
        self._l_detail_txt.tag_configure("warn_hdr", foreground="#B45309", font=("Microsoft YaHei", 9, "bold"))
        self._l_detail_txt.tag_configure("fail_hdr", foreground="#B91C1C", font=("Microsoft YaHei", 9, "bold"))
        self._l_detail_txt.tag_configure("diff", foreground="#C0392B", background="#FDECEC")
        self._l_detail_txt.tag_configure("muted", foreground="#5F6B76")

        bot = tk.Frame(parent)
        bot.pack(fill="x", padx=10, pady=(0, 6))
        self._l_switch_btn = tk.Button(
            bot, text=i18n.t("sem_bench_switch_enable_btn"), command=self._l_switch_selected, state="disabled", padx=12, pady=3
        )
        self._l_switch_btn.pack(side="left")
        tk.Label(bot, text=i18n.t("bc_keep_open_hint"), font=("Microsoft YaHei", 8), fg="#6B7682").pack(side="left", padx=(10, 0))

    def _l_start(self, force=False):
        bench_cache.stop_wav_playback()
        self.ctrl._start_llm_benchmark_center(force_retest=force, cache_path=self._cache_path)

    def _l_open_prompt_editor(self):
        if hasattr(self.ctrl, "open_prompt_editor"):
            self.ctrl.open_prompt_editor()

    def _l_tree_tooltip(self, region, row_id, col_id):
        if region == "heading":
            if col_id == "#7":
                return i18n.t("bc_tip_llm_hw_untested")
            return ""
        if region not in ("cell", "tree") or not row_id or row_id not in self._llm_row_map:
            return ""
        row = self._llm_row_map[row_id]
        if row.get("ok") and row.get("hotword_pct") is not None:
            return i18n.t("bc_tip_llm_hw_tested") % (
                int(row.get("hotword_passed") or 0),
                int(row.get("hotword_total") or len(semantic_bench.HOTWORD_BENCH_CASES)),
                float(row.get("hotword_pct") or 0.0),
            )
        return i18n.t("bc_tip_llm_hw_untested")

    def refresh_llm_view(self):
        if not self.exists():
            return
        base_dir = str(getattr(pipeline, "BASE_DIR", ""))
        llm_dir = self.ctrl._llm_models_dir() if hasattr(self.ctrl, "_llm_models_dir") else pipeline.resolve_llm_models_dir()
        llms = semantic_mod.list_llm_models_cached(base_dir, llm_dir=llm_dir)
        cache = bench_cache.load_bench_cache(self._cache_path)
        l_sec = cache.get("llm_builtin") or {}
        cur_psig = semantic_bench.current_prompt_sig()
        has_stale = False
        rows = []
        latest_updated = ""
        for stem, full_path, _mb in llms:
            ent = l_sec.get(stem)
            if isinstance(ent, dict) and isinstance(ent.get("row"), dict):
                if ent.get("prompt_sig", "") != cur_psig:
                    has_stale = True
                row = dict(ent["row"])
                row["path"] = full_path
                rows.append(row)
                latest_updated = max(latest_updated, str(ent.get("updated_at") or ""))
        if has_stale:
            self._l_stale_var.set(i18n.t("bc_llm_stale_notice"))
            if not self._l_stale_lbl.winfo_ismapped():
                self._l_stale_lbl.pack(fill="x", padx=10, pady=(6, 0), before=self._l_missing_btn.master)
        else:
            self._l_stale_var.set("")
            try:
                self._l_stale_lbl.pack_forget()
            except Exception:
                pass
        rows.sort(
            key=lambda r: (
                0 if r.get("ok") else 1,
                -float(r.get("pass_rate_pct", 0.0)),
                -int(r.get("anti_answer_passed", 0)),
                float(r.get("p95_s", 99.0)),
            )
        )
        self._l_cache_info_var.set((i18n.t("bc_cache_updated") % updated_at) if (updated_at := latest_updated) else i18n.t("bc_cache_empty"))
        rf, ra = semantic_bench.pick_semantic_recommendations(rows) if rows else ("", "")
        recos = {"reco_fast": rf, "reco_accurate": ra}
        self._llm_last_result = {"results": rows, **recos}
        self._populate_llm_tree(rows, recos)

    def on_llm_result(self, result):
        if not self.exists():
            return
        self.refresh_llm_view()
        self.refresh_combo_selectors()
        if self._combo_selected_row is not None:
            self._c_render_detail(self._combo_selected_row)

    def _populate_llm_tree(self, rows, recos=None):
        for iid in self._l_tree.get_children():
            self._l_tree.delete(iid)
        self._llm_row_map.clear()
        self._llm_selected_row = None

        default_cnt = len(semantic_bench.TEST_CASES)
        for idx, r in enumerate(rows):
            iid = "l%d" % idx
            self._llm_row_map[iid] = r
            mb = float(r.get("model_mb") or 0.0)
            size_cell = ("%.1f GB" % (mb / 1024.0)) if mb >= 1024.0 else ("%.0f MB" % mb)
            tier_key = r.get("speed_tier") or semantic_bench.semantic_speed_tier_key(r.get("p95_s", 0.0), r.get("ok", False))
            tier_txt = i18n.t(tier_key)
            speed_cell = ("%s (%.2fs)" % (tier_txt, float(r.get("p95_s", 0.0)))) if r.get("ok") else tier_txt
            pass_cell = (
                "%d/%d (%.0f%%)" % (int(r.get("passed", 0)), int(r.get("total", default_cnt)), float(r.get("pass_rate_pct", 0.0)))
                if r.get("ok")
                else "—"
            )
            aa_cell = (
                "%d/%d" % (int(r.get("anti_answer_passed", 0)), int(r.get("anti_answer_total", 4)))
                if r.get("ok")
                else "—"
            )
            hw_cell = (
                "%d/%d (%.0f%%)"
                % (
                    int(r.get("hotword_passed", 0)),
                    int(r.get("hotword_total", len(semantic_bench.HOTWORD_BENCH_CASES))),
                    float(r.get("hotword_pct", 0.0)),
                )
                if (r.get("ok") and r.get("hotword_pct") is not None)
                else "—"
            )
            self._l_tree.insert(
                "", "end", iid=iid,
                values=(r["name"], size_cell, "%.1fs" % float(r.get("boot_s", 0.0)), speed_cell, pass_cell, aa_cell, hw_cell),
            )

        self._refresh_tree_stars()
        recos = recos or {}
        rf = recos.get("reco_fast") or ""
        ra = recos.get("reco_accurate") or ""
        if not rows:
            self._l_reco_var.set(i18n.t("bc_llm_empty_hint"))
        elif rf and ra and rf == ra:
            self._l_reco_var.set(i18n.t("sem_bench_reco_both_same") % rf)
        elif rf and ra:
            self._l_reco_var.set(i18n.t("sem_bench_reco_split") % (rf, ra))
        elif rf or ra:
            self._l_reco_var.set(i18n.t("bench_reco") % (rf or ra))
        else:
            self._l_reco_var.set(i18n.t("sem_bench_reco_none"))

        default_iid = None
        target = ra or rf
        for iid, r in self._llm_row_map.items():
            if target and r.get("name") == target:
                default_iid = iid
                break
        if default_iid is None and self._llm_row_map:
            default_iid = next(iter(self._llm_row_map))
        if default_iid:
            self._l_tree.selection_set(default_iid)
            self._l_tree.focus(default_iid)
            self._l_render_detail(self._llm_row_map[default_iid])
        else:
            self._l_render_detail(None)

    def _sort_llm_tree(self, col):
        rows = list((self._llm_last_result or {}).get("results") or [])
        if not rows:
            return
        desc_default = col in ("pass_rate", "anti_answer", "hotwords")
        rev = (not self._llm_sort["rev"]) if self._llm_sort["col"] == col else desc_default
        self._llm_sort = {"col": col, "rev": rev}

        def _val(r):
            if col == "model":
                return r.get("name", "").lower()
            if col == "size":
                return float(r.get("model_mb") or 0.0)
            if col == "boot":
                return float(r.get("boot_s") or 99.0)
            if col == "speed":
                return float(r.get("p95_s") or 99.0)
            if col == "pass_rate":
                return float(r.get("pass_rate_pct") or -1.0)
            if col == "hotwords":
                return float(r["hotword_pct"]) if r.get("hotword_pct") is not None else -1.0
            return int(r.get("anti_answer_passed") or -1)

        if col == "model":
            rows.sort(key=lambda r: _val(r), reverse=rev)
        else:
            rows.sort(key=lambda r: (0 if r.get("ok") else 1, -_val(r) if rev else _val(r)))
        self._populate_llm_tree(rows, self._llm_last_result)

    def _l_on_select(self, _ev=None):
        sel = self._l_tree.selection()
        if sel and sel[0] in self._llm_row_map:
            self._l_render_detail(self._llm_row_map[sel[0]])

    def _l_render_detail(self, row):
        self._llm_selected_row = row
        can_switch = bool(row and row.get("ok") and row.get("path") and semantic_mod._is_valid_gguf_file(row["path"]))
        sem_on = bool(getattr(pipeline, "SEMANTIC_POLISH", False))
        try:
            self._l_switch_btn.config(
                text=i18n.t("bench_switch_btn") if sem_on else i18n.t("sem_bench_switch_enable_btn"),
                state="normal" if can_switch else "disabled",
            )
        except Exception:
            pass
        txt = self._l_detail_txt
        txt.config(state="normal")
        txt.delete("1.0", "end")
        if not row:
            self._l_detail_hdr_var.set(i18n.t("sem_bench_detail_empty"))
            txt.config(state="disabled")
            return
        if not row.get("ok"):
            self._l_detail_hdr_var.set(i18n.t("sem_bench_detail_header_fail") % row["name"])
        else:
            self._l_detail_hdr_var.set(
                i18n.t("sem_bench_detail_header")
                % (
                    row["name"],
                    float(row.get("p50_s", 0.0)),
                    float(row.get("p95_s", 0.0)),
                    float(row.get("avg_tps", 0.0)),
                    int(row.get("anti_answer_passed", 0)),
                    int(row.get("anti_answer_total", 4)),
                    int(row.get("think_leaks", 0)),
                )
            )
        cases = list(row.get("cases") or []) + list(row.get("hotword_cases") or [])
        if not cases:
            txt.insert("end", str(row.get("error") or i18n.t("sem_speed_fail")) + "\n", "diff")
            txt.config(state="disabled")
            return
        lang = i18n.current_lang()
        ordered = sorted(cases, key=lambda c: (0 if not c.get("ok") else 1, 0 if c.get("is_hotword") else 1, c.get("id", "")))
        for c in ordered:
            cname = c.get("label_zh") if lang == "zh" else c.get("label_en")
            ok_flag = bool(c.get("ok"))
            tag_lbl = i18n.t("sem_bench_case_pass") if ok_flag else i18n.t("sem_bench_case_fail")
            hdr_line = "[%s · %s] %.2fs" % (tag_lbl, cname or c.get("kind", ""), float(c.get("dt_s", 0.0)))
            if not ok_flag and c.get("reasons"):
                human = self.ctrl._format_sem_reasons(c["reasons"])
                hdr_line += ("  (%s)" % ("；".join(human) if lang == "zh" else "; ".join(human)))
            is_format_only = (
                not ok_flag
                and bool(c.get("reasons"))
                and all(r in ("missing_question_mark", "missing_multiline_list") for r in c["reasons"])
            )
            hdr_tag = "case_hdr" if ok_flag else ("warn_hdr" if is_format_only else "fail_hdr")
            txt.insert("end", hdr_line + "\n", hdr_tag)
            txt.insert("end", "  " + i18n.t("sem_bench_detail_in"), "muted")
            txt.insert("end", (c.get("in") or "") + "\n")
            txt.insert("end", "  " + i18n.t("sem_bench_detail_out"), "muted")
            txt.insert("end", (c.get("out") or "-") + "\n\n", "" if ok_flag else "diff")
        txt.config(state="disabled")

    def _l_switch_selected(self):
        row = self._llm_selected_row
        if not row or not row.get("path"):
            return
        bench_cache.stop_wav_playback()
        self.ctrl._select_llm_model(row["path"], auto_enable=True)
        # 切换后绝不关窗，刷新 ★ 与底部生效条
        self.refresh_active_badges()
