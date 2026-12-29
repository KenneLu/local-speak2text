# -*- coding: utf-8 -*-
"""模型目录迁移向导窗口（非置顶单实例、异步目录扫描、实时防嵌套预览、流式进度条与 SHA-256 校验反馈）。

交互不变量：
  1. 打开/浏览迁移窗口不锁听写热键；仅点击「开始迁移」并预检通过后置位 `ctrl._migrating_models = True`；
  2. 弹原生目录选择框或取消确认框前先调用 `ctrl._schedule_poll()` 并设重入锁，避免主事件泵冻结；
  3. 进度条区域采用固定两行文案位 + 自适应 `winfo_reqheight()` 紧贴内容高度，无底部大片留白与跳动；
  4. 迁移成功但旧目录含被外部程序占用的残留文件时，提供一键「打开原目录」按钮，绝不回滚已生效的新目录。
"""
import gc
import os
from pathlib import Path
import shutil
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from template import i18n
import bench_cache
import bench_center
import model_migrator as mm
import pipeline
import semantic as semantic_mod


def middle_truncate(text, max_chars=54):
    """超长路径/文件名中间截断，保留首尾识别信息。"""
    s = str(text or "")
    if len(s) <= max_chars or max_chars < 10:
        return s
    keep_left = max(4, (max_chars - 3) // 2)
    keep_right = max(4, max_chars - 3 - keep_left)
    return s[:keep_left] + "..." + s[-keep_right:]


def _format_eta(seconds):
    if seconds is None:
        return ""
    s = max(0, int(round(float(seconds))))
    if s < 60:
        return i18n.t("mig_eta_sec") % s
    mins, rem = divmod(s, 60)
    return i18n.t("mig_eta_min_sec") % (mins, rem)


def _format_plan_error(plan):
    code = str(plan.get("error_code") or "")
    detail = str(plan.get("error_detail") or "")
    extra = plan.get("error_extra") or {}
    if code == "no_selection":
        return i18n.t("mig_err_no_selection")
    if code == "empty_target":
        return i18n.t("mig_err_empty_target")
    if code == "invalid_target":
        return i18n.t("mig_err_invalid_target") % detail
    if code == "reparse_in_source":
        return i18n.t("mig_err_reparse_source") % detail
    if code == "reparse_in_target":
        return i18n.t("mig_err_reparse_target") % detail
    if code == "same_path":
        return i18n.t("mig_err_same_path") % detail
    if code == "nested_path":
        return i18n.t("mig_err_nested_path")
    if code == "target_collision":
        return i18n.t("mig_err_target_collision")
    if code == "target_not_empty":
        return i18n.t("mig_err_target_not_empty") % detail
    if code == "insufficient_space":
        need_s = mm.format_bytes(extra.get("needed_bytes", 0))
        free_s = mm.format_bytes(extra.get("free_bytes", 0))
        return i18n.t("mig_err_insufficient_space") % (need_s, free_s)
    if code == "target_not_writable":
        return i18n.t("mig_err_not_writable") % detail
    if code == "verify_hash_mismatch":
        return i18n.t("mig_err_verify_mismatch") % detail
    if code == "verify_file_mismatch":
        return i18n.t("mig_err_verify_files")
    if code == "source_changed":
        return i18n.t("mig_err_source_changed")
    return i18n.t("mig_err_generic") % (detail or code)


class ModelMigratorWindow:
    """单实例模型目录迁移向导（由 Controller 持有）。"""

    def __init__(
        self,
        ctrl,
        asr_src=None,
        llm_src=None,
        cache_path=None,
        disk_usage_fn=None,
        chunk_size=mm.DEFAULT_CHUNK_SIZE,
        _post_copy_hook=None,
        skip_cancel_confirm=False,
    ):
        self.ctrl = ctrl
        self._asr_src = os.path.normpath(os.path.abspath(str(asr_src or ctrl._active_models_dir())))
        self._llm_src = os.path.normpath(os.path.abspath(str(llm_src or ctrl._llm_models_dir())))
        self._cache_path = cache_path
        self._disk_usage_fn = disk_usage_fn
        self._chunk_size = chunk_size
        self._post_copy_hook = _post_copy_hook
        self._skip_cancel_confirm = bool(skip_cancel_confirm)

        self._closed = False
        self._running = False
        self._browsing = False
        self._confirming_cancel = False
        self._cancel_ev = None
        self._cleanup_warning_dirs = []
        self._scan_done_ev = threading.Event()
        self._scan_info = {"asr": None, "llm": None}

        self.win = tk.Toplevel(ctrl.overlay.root)
        self.win.title(i18n.t("mig_title"))
        self.win.resizable(False, False)

        self._asr_var = tk.BooleanVar(value=True)
        self._llm_var = tk.BooleanVar(value=True)
        self._target_var = tk.StringVar(value="")
        self._delete_source_var = tk.BooleanVar(value=True)

        self._asr_info_var = tk.StringVar(value=i18n.t("mig_scanning"))
        self._llm_info_var = tk.StringVar(value=i18n.t("mig_scanning"))
        self._preview_var = tk.StringVar(value=i18n.t("mig_preview_placeholder"))
        self._space_var = tk.StringVar(value="")
        self._status_var = tk.StringVar(value=i18n.t("mig_status_idle"))
        self._detail_var = tk.StringVar(value="")
        self._current_full_file = ""

        self._build_ui()

        self.win.protocol("WM_DELETE_WINDOW", self._on_close_or_cancel)
        self.win.bind("<Escape>", self._on_escape)
        self.win.bind("<Destroy>", self._on_destroy)
        self.win.bind("<FocusOut>", self._on_focus_out, add="+")
        self.win.bind("<Unmap>", self._on_focus_out, add="+")

        self.win.update_idletasks()
        win_w = 620
        sw = self.win.winfo_screenwidth()
        sh = self.win.winfo_screenheight()
        req_h = min(max(self.win.winfo_reqheight(), 360), max(360, sh - 80))
        self.win.geometry(
            "%dx%d+%d+%d" % (win_w, req_h, max(20, (sw - win_w) // 2), max(30, (sh - req_h) // 3))
        )

        self._expose_state(req_h)
        self._start_async_scan()

    def exists(self):
        if self._closed:
            return False
        try:
            return bool(self.win.winfo_exists())
        except Exception:
            return False

    def bring_to_front(self):
        if not self.exists():
            return
        if not self._running:
            new_asr = os.path.normpath(os.path.abspath(str(self.ctrl._active_models_dir())))
            new_llm = os.path.normpath(os.path.abspath(str(self.ctrl._llm_models_dir())))
            if new_asr != self._asr_src or new_llm != self._llm_src:
                self._asr_src = new_asr
                self._llm_src = new_llm
                try:
                    self._asr_path_lbl.config(text=middle_truncate(self._asr_src, 72))
                    self._llm_path_lbl.config(text=middle_truncate(self._llm_src, 72))
                except Exception:
                    pass
                self._scan_done_ev.clear()
                self._start_async_scan()
        try:
            self.win.deiconify()
            self.win.lift()
            self.win.focus_force()
        except Exception:
            pass

    def _build_ui(self):
        body = tk.Frame(self.win)
        body.pack(fill="both", expand=True, padx=16, pady=(12, 8))

        # 顶部简介
        tk.Label(
            body, text=i18n.t("mig_intro"), font=("Microsoft YaHei", 9),
            fg="#3C4856", justify="left", anchor="w", wraplength=584,
        ).pack(fill="x", pady=(0, 8))

        # 1. 待迁移模型目录区
        src_box = tk.LabelFrame(body, text=i18n.t("mig_sec_source"), font=("Microsoft YaHei", 9, "bold"))
        src_box.pack(fill="x", pady=(0, 8))

        # ASR 行
        asr_row = tk.Frame(src_box)
        asr_row.pack(fill="x", padx=10, pady=(6, 2))
        self._asr_cb = tk.Checkbutton(
            asr_row, text=i18n.t("mig_kind_asr"), variable=self._asr_var,
            command=self._refresh_preview, font=("Microsoft YaHei", 9, "bold"), anchor="w",
        )
        self._asr_cb.pack(side="left")
        tk.Label(
            asr_row, textvariable=self._asr_info_var, font=("Microsoft YaHei", 9),
            fg="#1F3A5F", anchor="w",
        ).pack(side="left", padx=(6, 0))
        self._asr_path_lbl = tk.Label(
            src_box, text=middle_truncate(self._asr_src, 72), font=("Microsoft YaHei", 8),
            fg="#5F6B76", anchor="w",
        )
        self._asr_path_lbl.pack(fill="x", padx=(28, 10), pady=(0, 4))
        bench_center._HoverTooltip.attach(self._asr_path_lbl, lambda: self._asr_src)

        # LLM 行
        llm_row = tk.Frame(src_box)
        llm_row.pack(fill="x", padx=10, pady=(2, 2))
        self._llm_cb = tk.Checkbutton(
            llm_row, text=i18n.t("mig_kind_llm"), variable=self._llm_var,
            command=self._refresh_preview, font=("Microsoft YaHei", 9, "bold"), anchor="w",
        )
        self._llm_cb.pack(side="left")
        tk.Label(
            llm_row, textvariable=self._llm_info_var, font=("Microsoft YaHei", 9),
            fg="#1F3A5F", anchor="w",
        ).pack(side="left", padx=(6, 0))
        self._llm_path_lbl = tk.Label(
            src_box, text=middle_truncate(self._llm_src, 72), font=("Microsoft YaHei", 8),
            fg="#5F6B76", anchor="w",
        )
        self._llm_path_lbl.pack(fill="x", padx=(28, 10), pady=(0, 8))
        bench_center._HoverTooltip.attach(self._llm_path_lbl, lambda: self._llm_src)

        # 2. 目标目录选择 + 智能防嵌套预览
        dst_box = tk.LabelFrame(body, text=i18n.t("mig_sec_target"), font=("Microsoft YaHei", 9, "bold"))
        dst_box.pack(fill="x", pady=(0, 8))

        pick_row = tk.Frame(dst_box)
        pick_row.pack(fill="x", padx=10, pady=(8, 6))
        self._target_entry = tk.Entry(
            pick_row, textvariable=self._target_var, font=("Microsoft YaHei", 9),
        )
        self._target_entry.pack(side="left", fill="x", expand=True, padx=(0, 8))
        self._browse_btn = tk.Button(
            pick_row, text=i18n.t("mig_btn_browse"), command=self._on_browse, padx=12, pady=2,
        )
        self._browse_btn.pack(side="right")
        self._target_var.trace_add("write", lambda *_a: self._refresh_preview())

        preview_frame = tk.Frame(dst_box, bg="#F4F6F9", bd=1, relief="solid")
        preview_frame.pack(fill="x", padx=10, pady=(0, 6))
        self._preview_lbl = tk.Label(
            preview_frame, textvariable=self._preview_var, font=("Microsoft YaHei", 8),
            bg="#F4F6F9", fg="#1F2937", justify="left", anchor="nw", wraplength=548, padx=8, pady=6,
            height=2,
        )
        self._preview_lbl.pack(fill="x")

        self._space_lbl = tk.Label(
            dst_box, textvariable=self._space_var, font=("Microsoft YaHei", 8),
            fg="#3C4856", justify="left", anchor="nw", wraplength=564, height=2,
        )
        self._space_lbl.pack(fill="x", padx=10, pady=(0, 6))

        # 3. 安全校验与原目录清理选项
        opt_row = tk.Frame(body)
        opt_row.pack(fill="x", pady=(0, 4))
        self._del_cb = tk.Checkbutton(
            opt_row, text=i18n.t("mig_chk_delete_source"), variable=self._delete_source_var,
            font=("Microsoft YaHei", 9), anchor="w",
        )
        self._del_cb.pack(anchor="w")
        tk.Label(
            body, text=i18n.t("mig_safety_note"), font=("Microsoft YaHei", 8),
            fg="#5F6B76", justify="left", anchor="w", wraplength=584,
        ).pack(fill="x", pady=(0, 8))

        # 4. 固定高度进度区（零跳动）
        prog_box = tk.Frame(body)
        prog_box.pack(fill="x", pady=(0, 2))
        self._pbar = ttk.Progressbar(prog_box, orient="horizontal", mode="determinate", maximum=100)
        self._pbar.pack(fill="x", pady=(0, 6))
        self._pbar["value"] = 0

        self._status_lbl = tk.Label(
            prog_box, textvariable=self._status_var, font=("Microsoft YaHei", 9, "bold"),
            fg="#1F3A5F", justify="left", anchor="nw", wraplength=584, height=2,
        )
        self._status_lbl.pack(fill="x")
        bench_center._HoverTooltip.attach(self._status_lbl, lambda: self._current_full_file)

        self._detail_lbl = tk.Label(
            prog_box, textvariable=self._detail_var, font=("Microsoft YaHei", 8),
            fg="#5F6B76", justify="left", anchor="nw", wraplength=584, height=2,
        )
        self._detail_lbl.pack(fill="x", pady=(2, 0))

        # 5. 底部分割线 + 右对齐按钮栏
        ttk.Separator(self.win, orient="horizontal").pack(fill="x", padx=16)
        btn_bar = tk.Frame(self.win)
        btn_bar.pack(fill="x", padx=16, pady=(10, 12))
        self._btn_bar = btn_bar

        self._open_old_btn = tk.Button(
            btn_bar, text=i18n.t("mig_btn_open_old"), command=self._on_open_old_dirs, padx=10, pady=3,
        )
        # 默认隐藏，仅在清理旧目录遇到文件锁告警时展示

        self._cancel_btn = tk.Button(
            btn_bar, text=i18n.t("help_close"), command=self._on_close_or_cancel, padx=14, pady=3,
        )
        self._cancel_btn.pack(side="right")
        self._start_btn = tk.Button(
            btn_bar, text=i18n.t("mig_btn_start"), command=self._on_start, padx=14, pady=3,
        )
        self._start_btn.pack(side="right", padx=(0, 8))

    def _expose_state(self, req_h):
        self.win._migrator_state = {
            "window": self,
            "asr_var": self._asr_var,
            "llm_var": self._llm_var,
            "target_var": self._target_var,
            "delete_source_var": self._delete_source_var,
            "asr_info_var": self._asr_info_var,
            "llm_info_var": self._llm_info_var,
            "preview_var": self._preview_var,
            "space_var": self._space_var,
            "status_var": self._status_var,
            "detail_var": self._detail_var,
            "pbar": self._pbar,
            "btn_bar": self._btn_bar,
            "start_btn": self._start_btn,
            "cancel_btn": self._cancel_btn,
            "browse_btn": self._browse_btn,
            "open_old_btn": self._open_old_btn,
            "apply_done": self._apply_done,
            "scan_done_event": self._scan_done_ev,
            "req_height": req_h,
            "set_target": lambda p: self._target_var.set(str(p)),
            "refresh_preview": self._refresh_preview,
            "start_migration": self._on_start,
            "cancel_migration": self._on_close_or_cancel,
            "close": self.close,
        }

    def _start_async_scan(self):
        def _worker():
            asr_info = mm.inspect_model_dir(
                self._asr_src,
                kind="asr",
                count_models_fn=lambda p: len(pipeline.iter_model_dirs(p)),
            )
            llm_info = mm.inspect_model_dir(
                self._llm_src,
                kind="llm",
                count_models_fn=lambda p: len(semantic_mod.list_llm_models("", llm_dir=p)),
            )
            self._scan_info["asr"] = asr_info
            self._scan_info["llm"] = llm_info
            self._scan_done_ev.set()
            # 严禁在后台线程触碰任何 Tk API，统一经 ctrl.ui_q 封送回 Tk 主线程
            try:
                self.ctrl.ui_q.put(("migration_scan_done", self))
            except Exception:
                pass

        threading.Thread(target=_worker, name="model-migrator-scan", daemon=True).start()

    @staticmethod
    def _format_dir_summary(info):
        if info is None:
            return i18n.t("mig_scanning")
        if info.get("has_reparse_point"):
            return i18n.t("mig_dir_reparse_warn")
        if info.get("error"):
            return i18n.t("mig_dir_scan_err")
        if info.get("is_empty") or not info.get("exists"):
            return i18n.t("mig_dir_empty_preset")
        mc = int(info.get("model_count") or 0)
        sz = mm.format_bytes(info.get("total_bytes") or 0)
        fc = int(info.get("file_count") or 0)
        if mc > 0:
            return i18n.t("mig_dir_summary_models") % (mc, sz)
        return i18n.t("mig_dir_summary_files") % (fc, sz)

    def _apply_scan_results(self):
        if not self.exists():
            return
        self._asr_info_var.set(self._format_dir_summary(self._scan_info.get("asr")))
        self._llm_info_var.set(self._format_dir_summary(self._scan_info.get("llm")))
        self._refresh_preview()

    def _selected_items(self):
        items = []
        if self._asr_var.get():
            items.append({"kind": "asr", "src": self._asr_src})
        if self._llm_var.get():
            items.append({"kind": "llm", "src": self._llm_src})
        return items

    def _refresh_preview(self):
        if not self.exists():
            return
        items = self._selected_items()
        raw_target = self._target_var.get().strip()
        if not items:
            self._preview_var.set(i18n.t("mig_err_no_selection"))
            self._space_var.set("")
            return
        if not raw_target:
            self._preview_var.set(i18n.t("mig_preview_placeholder"))
            self._space_var.set("")
            return
        if not os.path.isabs(raw_target):
            self._preview_var.set(i18n.t("mig_err_invalid_target") % raw_target)
            self._space_lbl.config(fg="#B91C1C")
            self._space_var.set("")
            return

        dst_map = mm.resolve_target_dirs([it["kind"] for it in items], raw_target)
        lines = []
        if "asr" in dst_map:
            lines.append(i18n.t("mig_preview_asr") % middle_truncate(dst_map["asr"], 58))
        if "llm" in dst_map:
            lines.append(i18n.t("mig_preview_llm") % middle_truncate(dst_map["llm"], 58))
        self._preview_var.set("\n".join(lines))

        # 实时磁盘可用空间估算
        anchor = mm._nearest_existing_ancestor(raw_target)
        if anchor is None or not anchor.exists():
            self._space_lbl.config(fg="#B91C1C")
            self._space_var.set(i18n.t("mig_err_invalid_target") % raw_target)
            return

        tot_b = 0
        for it in items:
            inf = self._scan_info.get(it["kind"])
            if inf:
                tot_b += int(inf.get("total_bytes") or 0)
        req_b = (
            int(tot_b * (1.0 + mm.DEFAULT_SPACE_MARGIN_RATIO)) + mm.DEFAULT_SPACE_MARGIN_BYTES
            if tot_b > 0
            else 0
        )
        try:
            du_fn = self._disk_usage_fn or shutil.disk_usage
            free_b = int(du_fn(str(anchor)).free)
        except OSError as exc:
            self._space_lbl.config(fg="#B91C1C")
            self._space_var.set(i18n.t("mig_err_not_writable") % str(exc))
            return

        if tot_b == 0:
            self._space_lbl.config(fg="#0F766E")
            self._space_var.set(i18n.t("mig_space_preset_only") % mm.format_bytes(free_b))
        elif free_b < req_b:
            self._space_lbl.config(fg="#B91C1C")
            self._space_var.set(
                i18n.t("mig_err_insufficient_space") % (mm.format_bytes(req_b), mm.format_bytes(free_b))
            )
        else:
            self._space_lbl.config(fg="#0F766E")
            self._space_var.set(
                i18n.t("mig_space_ok") % (mm.format_bytes(free_b), mm.format_bytes(req_b))
            )

    def _on_browse(self):
        if self._running or self._browsing:
            return
        self._browsing = True
        try:
            if hasattr(self.ctrl, "_schedule_poll"):
                self.ctrl._schedule_poll()
            init_dir = self._target_var.get().strip()
            if not init_dir or not os.path.isdir(init_dir):
                init_dir = str(Path(self._asr_src).anchor or "C:\\")
            chosen = filedialog.askdirectory(
                title=i18n.t("mig_browse_title"),
                initialdir=init_dir,
                parent=self.win,
            )
            if chosen:
                self._target_var.set(os.path.normpath(chosen))
        finally:
            self._browsing = False

    def _set_controls_running(self, running):
        self._running = bool(running)
        st = "disabled" if running else "normal"
        for w in (self._asr_cb, self._llm_cb, self._target_entry, self._browse_btn, self._del_cb, self._start_btn):
            try:
                w.config(state=st)
            except Exception:
                pass
        try:
            self._cancel_btn.config(
                text=i18n.t("mig_btn_cancel") if running else i18n.t("help_close"),
                state="normal",
            )
        except Exception:
            pass

    def _on_start(self):
        if self._running:
            return
        # 先快速只读拦截明显并发忙态，再做磁盘预检
        busy_key = self.ctrl._migration_busy_key() if hasattr(self.ctrl, "_migration_busy_key") else None
        if busy_key:
            self._status_lbl.config(fg="#B91C1C")
            self._status_var.set(i18n.t(busy_key))
            return

        items = self._selected_items()
        target_root = self._target_var.get().strip()
        plan = mm.plan_migration(
            items,
            target_root,
            disk_usage_fn=self._disk_usage_fn,
        )
        if not plan.get("ok"):
            self._status_lbl.config(fg="#B91C1C")
            self._status_var.set(_format_plan_error(plan))
            self._detail_var.set("")
            return

        # 原子抢占迁移互斥锁（在 _state_lock 内二次复核全部并发态，消灭 plan_migration 窗口期的 TOCTOU）
        if hasattr(self.ctrl, "_try_begin_migration"):
            busy_key = self.ctrl._try_begin_migration()
            if busy_key:
                self._status_lbl.config(fg="#B91C1C")
                self._status_var.set(i18n.t(busy_key))
                return
        else:
            with self.ctrl._state_lock:
                self.ctrl._migrating_models = True

        # 隐藏上一次的清理告警按钮
        self._cleanup_warning_dirs = []
        try:
            self._open_old_btn.pack_forget()
        except Exception:
            pass

        self._cancel_ev = threading.Event()
        self.ctrl._migrator_cancel_ev = self._cancel_ev
        self._set_controls_running(True)
        self._pbar["value"] = 2
        self._status_lbl.config(fg="#1F3A5F")
        self._status_var.set(i18n.t("mig_phase_preparing"))
        self._detail_var.set("")

        delete_src = bool(self._delete_source_var.get())
        self.ctrl._run_migration_worker(
            plan=plan,
            delete_source=delete_src,
            cancel_event=self._cancel_ev,
            on_progress=self._post_progress,
            on_done=self._post_done,
            cache_path=self._cache_path,
            chunk_size=self._chunk_size,
            _post_copy_hook=self._post_copy_hook,
        )

    def _post_progress(self, payload):
        # 严禁在后台线程调用 win.winfo_exists / win.after，统一走 ctrl.ui_q 封送回 Tk 主线程
        try:
            self.ctrl.ui_q.put(("migration_progress", self, dict(payload)))
        except Exception:
            pass

    def _apply_progress(self, p):
        if not self.exists():
            return
        if self._cancel_ev is not None and self._cancel_ev.is_set():
            return
        phase = p.get("phase", "")
        pct = float(p.get("percent") or 0.0)
        done_b = int(p.get("done_bytes") or 0)
        tot_b = int(p.get("total_bytes") or 0)
        speed_bps = float(p.get("speed_bps") or 0.0)
        eta_s = p.get("eta_s")
        cur_file = str(p.get("current_file") or "")
        self._current_full_file = cur_file

        self._pbar["value"] = max(2, min(100, int(round(pct))))
        short_file = middle_truncate(cur_file, 44) if cur_file else ""
        if phase == "copy":
            if short_file:
                self._status_var.set(i18n.t("mig_phase_copy_file") % (int(round(pct)), short_file))
            else:
                self._status_var.set(i18n.t("mig_phase_copy") % int(round(pct)))
        elif phase == "verify":
            if short_file:
                self._status_var.set(i18n.t("mig_phase_verify_file") % (int(round(pct)), short_file))
            else:
                self._status_var.set(i18n.t("mig_phase_verify") % int(round(pct)))
        elif phase == "commit":
            self._status_var.set(i18n.t("mig_phase_commit"))
        elif phase == "cleanup":
            self._status_var.set(i18n.t("mig_phase_cleanup"))
        elif phase == "done":
            self._status_var.set(i18n.t("mig_phase_done"))

        if tot_b > 0 and phase in ("copy", "verify"):
            parts = ["%s / %s" % (mm.format_bytes(done_b), mm.format_bytes(tot_b))]
            if speed_bps > 0:
                parts.append("%s/s" % mm.format_bytes(speed_bps))
            eta_txt = _format_eta(eta_s)
            if eta_txt:
                parts.append(eta_txt)
            self._detail_var.set(" · ".join(parts))

    def _post_done(self, result):
        # _on_migration_done 已在 Tk 主线程上执行，直接更新 UI
        self._apply_done(dict(result))

    def _apply_done(self, result):
        if not self.exists():
            return
        self._set_controls_running(False)
        self._cancel_ev = None
        self._current_full_file = ""

        if result.get("cancelled"):
            self._pbar["value"] = 0
            self._status_lbl.config(fg="#5F6B76")
            self._status_var.set(i18n.t("mig_status_cancelled"))
            self._detail_var.set("")
            return

        if not result.get("ok"):
            self._pbar["value"] = 0
            self._status_lbl.config(fg="#B91C1C")
            self._status_var.set(_format_plan_error({
                "error_code": result.get("error_code", ""),
                "error_detail": result.get("error", ""),
            }))
            self._detail_var.set(i18n.t("mig_abort_intact_note"))
            return

        self._pbar["value"] = 100
        # 刷新窗口内展示的当前路径为新目录，并清空目标输入框防止误点二次同路径迁移
        for m in result.get("migrated") or ():
            if m["kind"] == "asr":
                self._asr_src = m["dst"]
                self._asr_path_lbl.config(text=middle_truncate(self._asr_src, 72))
            elif m["kind"] == "llm":
                self._llm_src = m["dst"]
                self._llm_path_lbl.config(text=middle_truncate(self._llm_src, 72))
        self._target_var.set("")

        warns = list(result.get("cleanup_warnings") or ())
        if warns:
            self._cleanup_warning_dirs = [w["src"] for w in warns if w.get("src")]
            self._status_lbl.config(fg="#B45309")
            self._status_var.set(i18n.t("mig_status_done_cleanup_warn"))
            self._detail_var.set(i18n.t("mig_cleanup_warn_detail") % len(warns))
            try:
                self._open_old_btn.pack(side="left")
            except Exception:
                pass
        else:
            self._status_lbl.config(fg="#0F766E")
            self._status_var.set(i18n.t("mig_status_done_ok"))
            self._detail_var.set(i18n.t("mig_done_elapsed") % float(result.get("elapsed_s") or 0.0))

        self._scan_done_ev.clear()
        self._start_async_scan()

    def _on_open_old_dirs(self):
        for d in self._cleanup_warning_dirs:
            if d and os.path.isdir(d):
                self.ctrl._open_folder_safe(d)

    def _on_escape(self, _ev=None):
        self._on_close_or_cancel()
        return "break"

    def _on_focus_out(self, _ev=None):
        bench_center._HoverTooltip.hide_all()

    def _on_close_or_cancel(self, _ev=None):
        if self._running:
            if self._cancel_ev is not None and self._cancel_ev.is_set():
                return
            if not self._skip_cancel_confirm:
                if self._confirming_cancel:
                    return
                self._confirming_cancel = True
                try:
                    if hasattr(self.ctrl, "_schedule_poll"):
                        self.ctrl._schedule_poll()
                    go = messagebox.askyesno(
                        i18n.t("mig_title"),
                        i18n.t("mig_confirm_cancel"),
                        parent=self.win,
                    )
                finally:
                    self._confirming_cancel = False
                if not go:
                    return
            if self._cancel_ev is not None:
                self._cancel_ev.set()
            self._status_lbl.config(fg="#5F6B76")
            self._status_var.set(i18n.t("mig_status_cancelling"))
            try:
                self._cancel_btn.config(state="disabled")
            except Exception:
                pass
            return
        self.close()

    def close(self):
        if self._closed:
            return
        self._closed = True
        bench_center._HoverTooltip.hide_all()
        if getattr(self.ctrl, "_migrator_win", None) is self:
            self.ctrl._migrator_win = None
        try:
            if self.win.winfo_exists():
                self.win.destroy()
        except Exception:
            pass

    def _on_destroy(self, ev):
        if ev.widget is self.win:
            self._closed = True
            bench_center._HoverTooltip.hide_all()
            if getattr(self.ctrl, "_migrator_win", None) is self:
                self.ctrl._migrator_win = None
