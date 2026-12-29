# -*- coding: utf-8 -*-
"""离线语义整理提示词编辑与默认提示词审阅窗口（非置顶单实例、双 Tab、热生效、零脚本依赖）。

核心交互不变量：
  1. 打开/编辑/保存提示词窗口绝不锁全局听写热键，且保存后保持窗口打开，方便立刻按热键实测效果；
  2. Tab 1「当前编辑」拆分系统提示词与少样本示例，内置严格校验（保护 -c 4096 预算与标签成对）；
  3. Tab 2「默认提示词（只读）」始终展示不可修改的软件内置默认提示词，支持拖拽复制、一键「复制默认提示词」及差异状态对比；
  4. 脏状态 `is_dirty()` 按当前文本值与上次加载/保存快照精确对比（撤回原值即清脏），未保存时关闭或重载必弹确认；
  5. 语义单测或组合评测运行期间拦截保存/恢复/重载，防中途漂移污染评测结果；外部坏文件重载绝不覆盖当前编辑内容；
  6. 所有模态确认/报错弹窗均先调用 `ctrl._schedule_poll()` 续约事件泵并显式绑定 `parent=self.win`。
"""
import os
from pathlib import Path
import subprocess
import tkinter as tk
from tkinter import messagebox, ttk

from template import i18n
import semantic as semantic_mod


def format_prompt_error(code):
    """将 semantic.py 的校验/解析错误码转为友好的中英文提示文案。"""
    c = str(code or "").strip()
    if c == "empty_system_prompt":
        return i18n.t("pe_err_empty_sys")
    if c == "system_prompt_too_long":
        return i18n.t("pe_err_sys_too_long") % semantic_mod.MAX_SYSTEM_PROMPT_CHARS
    if c == "forbidden_think_tag":
        return i18n.t("pe_err_forbidden_think")
    if c == "reserved_section_tag_in_body":
        return i18n.t("pe_err_reserved_tag")
    if c in ("unpaired_few_shot_in", "unpaired_few_shot_out"):
        return i18n.t("pe_err_fs_unpaired")
    if c in ("empty_few_shot_in", "empty_few_shot_out", "empty_few_shot_pair"):
        return i18n.t("pe_err_fs_empty_item")
    if c == "few_shot_item_too_long":
        return i18n.t("pe_err_fs_item_too_long") % semantic_mod.MAX_FEW_SHOT_ITEM_CHARS
    if c == "too_many_few_shot_turns":
        return i18n.t("pe_err_fs_too_many") % semantic_mod.MAX_FEW_SHOT_TURNS
    if c in (
        "unexpected_text_before_few_shot_tag",
        "unexpected_text_before_system_prompt",
        "missing_system_prompt_tag",
        "duplicate_system_prompt_tag",
        "few_shot_before_system_prompt",
        "invalid_few_shot_pair",
    ):
        return i18n.t("pe_err_file_syntax") % c
    if c == "prompt_file_too_large":
        return i18n.t("pe_err_file_too_large") % (semantic_mod.MAX_PROMPT_FILE_BYTES // 1024)
    return i18n.t("pe_err_generic") % (c or "unknown")


def _norm_editor_text(raw):
    return (raw or "").replace("\r\n", "\n").replace("\r", "\n").strip()


class PromptEditorWindow:
    """单实例离线语义提示词编辑与默认提示词审阅窗口（由 Controller 持有）。"""

    def __init__(self, ctrl, prompt_path=None):
        self.ctrl = ctrl
        self._prompt_path = Path(prompt_path) if prompt_path is not None else semantic_mod.semantic_prompt_path()
        self._closed = False
        self._modal_open = False
        self._suppress_mod = False
        self._saved_snapshot = ("", "")

        self.win = tk.Toplevel(ctrl.overlay.root)
        self.win.title(i18n.t("pe_title"))
        self.win.resizable(True, True)
        self.win.protocol("WM_DELETE_WINDOW", self.close)
        self.win.bind("<Escape>", self._on_escape)
        self.win.bind("<Destroy>", self._on_destroy)

        self._status_var = tk.StringVar(value="")
        self._path_var = tk.StringVar(value=i18n.t("pe_path_hint") % str(self._prompt_path))
        self._char_var = tk.StringVar(value="")
        self._fs_var = tk.StringVar(value="")
        self._diff_var = tk.StringVar(value="")
        self._msg_var = tk.StringVar(value="")

        self._build_ui()
        self._load_initial_from_active()
        self._finalize_geometry()

        # 供无头 UI 回归测试访问的确定性句柄
        self.win._prompt_editor_state = {
            "window": self,
            "notebook": self._nb,
            "sys_txt": self._sys_txt,
            "fs_txt": self._fs_txt,
            "default_txt": self._default_txt,
            "status_var": self._status_var,
            "diff_var": self._diff_var,
            "char_var": self._char_var,
            "fs_var": self._fs_var,
            "msg_var": self._msg_var,
            "open_btn": self._open_btn,
            "reload_btn": self._reload_btn,
            "reset_btn": self._reset_btn,
            "save_btn": self._save_btn,
            "close_btn": self._close_btn,
            "copy_default_btn": self._copy_default_btn,
            "is_dirty": self.is_dirty,
            "save_and_apply": self.save_and_apply,
            "restore_default": self.restore_default,
            "reload_from_file": self.reload_from_file,
            "copy_default": self.copy_default,
            "open_local_file": self.open_local_file,
            "close": self.close,
        }

    # ---------- 布局构建 ----------

    def _build_ui(self):
        # 顶部状态与路径说明栏
        hdr = tk.Frame(self.win, bg="#EEF3F8", bd=0)
        hdr.pack(fill="x", padx=0, pady=0)
        self._status_lbl = tk.Label(
            hdr,
            textvariable=self._status_var,
            font=("Microsoft YaHei", 9, "bold"),
            bg="#EEF3F8",
            fg="#1F3A5F",
            anchor="w",
            justify="left",
            wraplength=720,
            padx=12,
            pady=6,
        )
        self._status_lbl.pack(fill="x")
        tk.Label(
            hdr,
            textvariable=self._path_var,
            font=("Microsoft YaHei", 8),
            bg="#EEF3F8",
            fg="#52606D",
            anchor="w",
            justify="left",
            wraplength=720,
            padx=12,
            pady=0,
        ).pack(fill="x", pady=(0, 6))

        # 底部操作区先按 side="bottom" 锚定，杜绝 Notebook 内容偏高时把底部按钮挤出可视区
        self._btn_bar = tk.Frame(self.win)
        self._btn_bar.pack(side="bottom", fill="x", padx=10, pady=(4, 10))

        left_box = tk.Frame(self._btn_bar)
        left_box.pack(side="left")
        self._open_btn = tk.Button(
            left_box,
            text=i18n.t("pe_btn_open_file"),
            command=self.open_local_file,
            padx=10,
            pady=4,
        )
        self._open_btn.pack(side="left")
        self._reload_btn = tk.Button(
            left_box,
            text=i18n.t("pe_btn_reload"),
            command=self.reload_from_file,
            padx=10,
            pady=4,
        )
        self._reload_btn.pack(side="left", padx=(8, 0))

        right_box = tk.Frame(self._btn_bar)
        right_box.pack(side="right")
        self._reset_btn = tk.Button(
            right_box,
            text=i18n.t("pe_btn_restore_default"),
            command=self.restore_default,
            padx=10,
            pady=4,
        )
        self._reset_btn.pack(side="left")
        self._save_btn = tk.Button(
            right_box,
            text=i18n.t("pe_btn_save"),
            command=self.save_and_apply,
            bg="#1F5FBF",
            fg="#FFFFFF",
            activebackground="#174999",
            activeforeground="#FFFFFF",
            padx=12,
            pady=4,
        )
        self._save_btn.pack(side="left", padx=(8, 0))
        self._close_btn = tk.Button(
            right_box,
            text=i18n.t("pe_btn_close"),
            command=self.close,
            padx=10,
            pady=4,
        )
        self._close_btn.pack(side="left", padx=(8, 0))

        self._msg_lbl = tk.Label(
            self.win,
            textvariable=self._msg_var,
            font=("Microsoft YaHei", 8),
            fg="#1B6E2D",
            anchor="w",
            padx=12,
        )
        self._msg_lbl.pack(side="bottom", fill="x")

        ttk.Separator(self.win, orient="horizontal").pack(side="bottom", fill="x", padx=10, pady=(2, 4))

        # 中部 2-Tab Notebook（填满剩余空间，缩放窗口时不挤压底部按钮栏）
        self._nb = ttk.Notebook(self.win)
        self._nb.pack(side="top", fill="both", expand=True, padx=10, pady=(8, 6))

        tab_edit = ttk.Frame(self._nb)
        tab_default = ttk.Frame(self._nb)
        self._nb.add(tab_edit, text=i18n.t("pe_tab_edit"))
        self._nb.add(tab_default, text=i18n.t("pe_tab_default"))

        self._build_tab_edit(tab_edit)
        self._build_tab_default(tab_default)

    def _build_tab_edit(self, parent):
        parent.columnconfigure(0, weight=1)
        parent.rowconfigure(1, weight=6)
        parent.rowconfigure(3, weight=4)

        # 系统提示词标题 + 实时字数
        sys_hdr = tk.Frame(parent)
        sys_hdr.grid(row=0, column=0, sticky="ew", padx=8, pady=(8, 2))
        tk.Label(
            sys_hdr,
            text=i18n.t("pe_lbl_system_prompt"),
            font=("Microsoft YaHei", 9, "bold"),
            fg="#1F1F1F",
            anchor="w",
        ).pack(side="left")
        self._char_lbl = tk.Label(
            sys_hdr,
            textvariable=self._char_var,
            font=("Microsoft YaHei", 8),
            fg="#5F6B76",
            anchor="e",
        )
        self._char_lbl.pack(side="right")

        sys_wrap = tk.Frame(parent)
        sys_wrap.grid(row=1, column=0, sticky="nsew", padx=8, pady=(0, 6))
        sys_sb = ttk.Scrollbar(sys_wrap, orient="vertical")
        self._sys_txt = tk.Text(
            sys_wrap,
            height=8,
            wrap="word",
            font=("Microsoft YaHei", 9),
            bg="#FFFFFF",
            fg="#1F1F1F",
            bd=1,
            relief="solid",
            undo=True,
            maxundo=-1,
            yscrollcommand=sys_sb.set,
        )
        sys_sb.config(command=self._sys_txt.yview)
        sys_sb.pack(side="right", fill="y")
        self._sys_txt.pack(side="left", fill="both", expand=True)
        self._sys_txt.bind("<<Modified>>", self._on_text_modified)
        self._sys_txt.bind("<KeyRelease>", self._on_text_key_release)

        # 少样本标题 + 实时组数/语法提示
        fs_hdr = tk.Frame(parent)
        fs_hdr.grid(row=2, column=0, sticky="ew", padx=8, pady=(2, 2))
        tk.Label(
            fs_hdr,
            text=i18n.t("pe_lbl_few_shot"),
            font=("Microsoft YaHei", 9, "bold"),
            fg="#1F1F1F",
            anchor="w",
        ).pack(side="left")
        self._fs_lbl = tk.Label(
            fs_hdr,
            textvariable=self._fs_var,
            font=("Microsoft YaHei", 8),
            fg="#5F6B76",
            anchor="e",
        )
        self._fs_lbl.pack(side="right")

        fs_wrap = tk.Frame(parent)
        fs_wrap.grid(row=3, column=0, sticky="nsew", padx=8, pady=(0, 6))
        fs_sb = ttk.Scrollbar(fs_wrap, orient="vertical")
        self._fs_txt = tk.Text(
            fs_wrap,
            height=6,
            wrap="word",
            font=("Microsoft YaHei", 9),
            bg="#FFFFFF",
            fg="#1F1F1F",
            bd=1,
            relief="solid",
            undo=True,
            maxundo=-1,
            yscrollcommand=fs_sb.set,
        )
        fs_sb.config(command=self._fs_txt.yview)
        fs_sb.pack(side="right", fill="y")
        self._fs_txt.pack(side="left", fill="both", expand=True)
        self._fs_txt.bind("<<Modified>>", self._on_text_modified)
        self._fs_txt.bind("<KeyRelease>", self._on_text_key_release)

    def _build_tab_default(self, parent):
        top = tk.Frame(parent)
        top.pack(fill="x", padx=8, pady=(8, 4))
        self._diff_lbl = tk.Label(
            top,
            textvariable=self._diff_var,
            font=("Microsoft YaHei", 9, "bold"),
            fg="#5F6B76",
            anchor="w",
        )
        self._diff_lbl.pack(side="left")
        self._copy_default_btn = tk.Button(
            top,
            text=i18n.t("pe_btn_copy_default"),
            command=self.copy_default,
            padx=10,
            pady=2,
        )
        self._copy_default_btn.pack(side="right")

        tk.Label(
            parent,
            text=i18n.t("pe_default_readonly_note"),
            font=("Microsoft YaHei", 8),
            fg="#5F6B76",
            anchor="w",
            justify="left",
        ).pack(fill="x", padx=8, pady=(0, 4))

        wrap = tk.Frame(parent)
        wrap.pack(fill="both", expand=True, padx=8, pady=(0, 8))
        sb = ttk.Scrollbar(wrap, orient="vertical")
        self._default_txt = tk.Text(
            wrap,
            wrap="word",
            font=("Microsoft YaHei", 9),
            bg="#F3F5F7",
            fg="#2C353D",
            bd=1,
            relief="solid",
            yscrollcommand=sb.set,
        )
        sb.config(command=self._default_txt.yview)
        sb.pack(side="right", fill="y")
        self._default_txt.pack(side="left", fill="both", expand=True)

        default_full = (
            "[SYSTEM_PROMPT]\n"
            + semantic_mod.DEFAULT_SYSTEM_PROMPT
            + "\n\n"
            + semantic_mod.format_few_shot_turns_for_editor(semantic_mod.DEFAULT_FEW_SHOT_TURNS)
        )
        self._default_txt.insert("1.0", default_full)
        self._default_txt.config(state="disabled")
        # 允许用户在只读框内拖拽选中并 Ctrl+C 复制
        self._default_txt.bind("<Button-1>", lambda _e: self._default_txt.focus_set(), add="+")

    def _finalize_geometry(self):
        self.win.update_idletasks()
        # 保障中/英文 5 个底部按钮均零裁切
        req_bar = 0
        try:
            kids = self._btn_bar.winfo_children()
            req_bar = sum(k.winfo_reqwidth() for k in kids) + 48
        except Exception:
            req_bar = 760
        min_w = max(760, req_bar)
        min_h = 540
        init_w = max(840, min_w)
        init_h = 620
        self.win.minsize(min_w, min_h)
        try:
            sw = self.win.winfo_screenwidth()
            sh = self.win.winfo_screenheight()
            x = max(0, (sw - init_w) // 2)
            y = max(0, (sh - init_h) // 2)
            self.win.geometry(f"{init_w}x{init_h}+{x}+{y}")
        except Exception:
            self.win.geometry(f"{init_w}x{init_h}")

    # ---------- 状态同步与精确脏检测 ----------

    def _get_sys_raw(self):
        return self._sys_txt.get("1.0", "end-1c").replace("\r\n", "\n").replace("\r", "\n")

    def _get_fs_raw(self):
        return self._fs_txt.get("1.0", "end-1c").replace("\r\n", "\n").replace("\r", "\n")

    def _set_editor_texts(self, sys_text, fs_text, mark_clean=True):
        self._suppress_mod = True
        try:
            self._sys_txt.delete("1.0", "end")
            self._sys_txt.insert("1.0", sys_text or "")
            self._sys_txt.edit_modified(False)
            self._fs_txt.delete("1.0", "end")
            self._fs_txt.insert("1.0", fs_text or "")
            self._fs_txt.edit_modified(False)
            if mark_clean:
                self._saved_snapshot = (self._get_sys_raw(), self._get_fs_raw())
        finally:
            self._suppress_mod = False
        self._refresh_live_indicators()

    def is_dirty(self):
        """按当前文本值精确比对上次加载/保存快照（撤回原值立即返回 False）。"""
        if self._closed:
            return False
        try:
            return (self._get_sys_raw(), self._get_fs_raw()) != self._saved_snapshot
        except Exception:
            return False

    def _current_matches_default(self):
        try:
            sys_cur = _norm_editor_text(self._get_sys_raw())
            if sys_cur != semantic_mod.DEFAULT_SYSTEM_PROMPT:
                return False
            fs_cur = semantic_mod.parse_few_shot_text(self._get_fs_raw())
            return fs_cur == tuple(semantic_mod.DEFAULT_FEW_SHOT_TURNS)
        except Exception:
            return False

    def _on_text_modified(self, ev=None):
        if ev is not None and ev.widget is not None:
            try:
                ev.widget.edit_modified(False)
            except Exception:
                pass
        if not self._suppress_mod:
            self._refresh_live_indicators()

    def _on_text_key_release(self, _ev=None):
        if not self._suppress_mod:
            self._refresh_live_indicators()

    def _refresh_live_indicators(self):
        if self._closed:
            return
        sys_clean = _norm_editor_text(self._get_sys_raw())
        sys_len = len(sys_clean)
        max_sys = semantic_mod.MAX_SYSTEM_PROMPT_CHARS
        self._char_var.set(i18n.t("pe_char_count") % (sys_len, max_sys))
        bad_sys = (
            sys_len == 0
            or sys_len > max_sys
            or "<think" in sys_clean.lower()
            or "</think>" in sys_clean.lower()
        )
        try:
            self._char_lbl.config(fg="#B91C1C" if bad_sys else "#5F6B76")
        except Exception:
            pass

        fs_raw = self._get_fs_raw()
        try:
            turns = semantic_mod.parse_few_shot_text(fs_raw)
            self._fs_var.set(i18n.t("pe_fs_count") % (len(turns), semantic_mod.MAX_FEW_SHOT_TURNS))
            self._fs_lbl.config(fg="#5F6B76")
        except ValueError as exc:
            self._fs_var.set(i18n.t("pe_fs_invalid_inline") % format_prompt_error(str(exc)))
            try:
                self._fs_lbl.config(fg="#B91C1C")
            except Exception:
                pass

        if self._current_matches_default():
            self._diff_var.set(i18n.t("pe_diff_same"))
            try:
                self._diff_lbl.config(fg="#5F6B76")
            except Exception:
                pass
        else:
            self._diff_var.set(i18n.t("pe_diff_custom"))
            try:
                self._diff_lbl.config(fg="#B45309")
            except Exception:
                pass

        dirty = self.is_dirty()
        try:
            base_title = i18n.t("pe_title")
            self.win.title((base_title + " *") if dirty else base_title)
        except Exception:
            pass

    def _update_header_status(self, cfg):
        src = cfg.get("source", "default")
        if src == "fallback":
            err_txt = format_prompt_error(cfg.get("error", ""))
            self._status_var.set(i18n.t("pe_status_fallback") % err_txt)
            try:
                self._status_lbl.config(fg="#B91C1C")
            except Exception:
                pass
        elif src == "custom":
            same_as_def = (
                cfg.get("system_prompt") == semantic_mod.DEFAULT_SYSTEM_PROMPT
                and tuple(cfg.get("few_shot_turns") or ()) == tuple(semantic_mod.DEFAULT_FEW_SHOT_TURNS)
            )
            if same_as_def:
                self._status_var.set(i18n.t("pe_status_custom_same"))
                try:
                    self._status_lbl.config(fg="#1F3A5F")
                except Exception:
                    pass
            else:
                self._status_var.set(i18n.t("pe_status_custom"))
                try:
                    self._status_lbl.config(fg="#1B6E2D")
                except Exception:
                    pass
        else:
            self._status_var.set(i18n.t("pe_status_default"))
            try:
                self._status_lbl.config(fg="#1F3A5F")
            except Exception:
                pass

    def _set_feedback(self, text, is_error=False):
        self._msg_var.set(text or "")
        try:
            self._msg_lbl.config(fg="#B91C1C" if is_error else "#1B6E2D")
        except Exception:
            pass

    def _load_initial_from_active(self):
        cfg = semantic_mod.load_active_prompt_config(path=self._prompt_path)
        self._update_header_status(cfg)
        fs_txt = semantic_mod.format_few_shot_turns_for_editor(cfg.get("few_shot_turns"))
        self._set_editor_texts(cfg.get("system_prompt", ""), fs_txt, mark_clean=True)

    # ---------- 互斥与弹窗保护 ----------

    def _schedule_poll(self):
        fn = getattr(self.ctrl, "_schedule_poll", None)
        if callable(fn):
            try:
                fn()
            except Exception:
                pass

    def _is_prompt_bench_busy(self):
        return bool(
            getattr(self.ctrl, "_bench_running", False)
            and getattr(self.ctrl, "_bench_kind", None) in ("semantic", "combo")
        )

    def _ask_yesno(self, title, body):
        if self._modal_open:
            return False
        self._modal_open = True
        try:
            self._schedule_poll()
            return bool(messagebox.askyesno(title, body, parent=self.win))
        finally:
            self._modal_open = False

    def _show_error(self, title, body):
        if self._modal_open:
            return
        self._modal_open = True
        try:
            self._schedule_poll()
            messagebox.showerror(title, body, parent=self.win)
        finally:
            self._modal_open = False

    def _show_info(self, title, body):
        if self._modal_open:
            return
        self._modal_open = True
        try:
            self._schedule_poll()
            messagebox.showinfo(title, body, parent=self.win)
        finally:
            self._modal_open = False

    def _notify_ctrl_changed(self):
        fn = getattr(self.ctrl, "_on_prompt_config_changed", None)
        if callable(fn):
            fn()

    # ---------- 用户动作 ----------

    def open_local_file(self):
        """若本地文件尚不存在则按默认提示词生成带注释模板，并用系统编辑器打开（便于用户或 AI 调优）。"""
        try:
            p = semantic_mod.ensure_prompt_file(path=self._prompt_path, lang=i18n.current_lang())
            try:
                os.startfile(str(p))
            except Exception:
                subprocess.Popen(["notepad.exe", str(p)])
            cfg = semantic_mod.load_active_prompt_config(path=self._prompt_path)
            self._update_header_status(cfg)
            self._set_feedback(i18n.t("pe_msg_file_opened"))
            return True
        except Exception as exc:
            self._show_error(i18n.t("pe_title"), format_prompt_error(str(exc)))
            return False

    def reload_from_file(self):
        """从磁盘重载提示词；若文件格式非法则弹窗报错且绝不覆盖当前编辑缓冲区。"""
        if self._is_prompt_bench_busy():
            self._show_info(i18n.t("pe_title"), i18n.t("pe_busy_bench"))
            return False

        p = self._prompt_path
        parsed = None
        if p.is_file():
            try:
                st = os.stat(p)
                if st.st_size > semantic_mod.MAX_PROMPT_FILE_BYTES:
                    raise ValueError("prompt_file_too_large")
                raw = p.read_text(encoding="utf-8-sig")
                parsed = semantic_mod.parse_prompt_file_text(raw)
            except Exception as exc:
                # 严格保护：坏文件先报错且绝不覆盖当前编辑框已有草稿
                err_msg = format_prompt_error(str(exc))
                self._show_error(i18n.t("pe_title"), i18n.t("pe_err_reload_corrupt") % err_msg)
                self._set_feedback(i18n.t("pe_err_reload_corrupt") % err_msg, is_error=True)
                return False

        if self.is_dirty():
            if not self._ask_yesno(i18n.t("pe_title"), i18n.t("pe_confirm_discard_reload")):
                return False

        semantic_mod.invalidate_prompt_config_cache()
        cfg = semantic_mod.load_active_prompt_config(path=p)
        self._update_header_status(cfg)
        if parsed is None:
            fs_txt = semantic_mod.format_few_shot_turns_for_editor(cfg.get("few_shot_turns"))
            self._set_editor_texts(cfg.get("system_prompt", ""), fs_txt, mark_clean=True)
            self._notify_ctrl_changed()
            self._set_feedback(i18n.t("pe_msg_reloaded_default"))
        else:
            fs_txt = semantic_mod.format_few_shot_turns_for_editor(parsed["few_shot_turns"])
            self._set_editor_texts(parsed["system_prompt"], fs_txt, mark_clean=True)
            self._notify_ctrl_changed()
            self._set_feedback(i18n.t("pe_msg_reloaded_custom"))
        return True

    def save_and_apply(self):
        """严格校验并原子写入自定义提示词文件，立即热同步至常驻 LLM、托盘与评测中心，且保持窗口打开。"""
        if self._is_prompt_bench_busy():
            self._show_info(i18n.t("pe_title"), i18n.t("pe_busy_bench"))
            return False

        sys_raw = self._get_sys_raw()
        fs_raw = self._get_fs_raw()
        try:
            turns = semantic_mod.parse_few_shot_text(fs_raw)
            sys_clean, norm_turns = semantic_mod.validate_prompt_values(sys_raw, turns)
            cfg = semantic_mod.save_custom_prompt(
                sys_clean,
                norm_turns,
                path=self._prompt_path,
                lang=i18n.current_lang(),
            )
            if cfg.get("source") != "custom":
                raise ValueError(cfg.get("error") or "invalid_saved_prompt")
        except Exception as exc:
            err_msg = format_prompt_error(str(exc))
            self._show_error(i18n.t("pe_title"), err_msg)
            self._set_feedback(err_msg, is_error=True)
            return False

        norm_fs_txt = semantic_mod.format_few_shot_turns_for_editor(norm_turns)
        self._set_editor_texts(sys_clean, norm_fs_txt, mark_clean=True)
        self._update_header_status(cfg)
        self._notify_ctrl_changed()
        self._set_feedback(i18n.t("pe_msg_saved"))
        return True

    def restore_default(self):
        """恢复默认提示词：删除本地覆写文件，回归不可变内置基准并立即热同步。"""
        if self._is_prompt_bench_busy():
            self._show_info(i18n.t("pe_title"), i18n.t("pe_busy_bench"))
            return False
        if not self._ask_yesno(i18n.t("pe_title"), i18n.t("pe_confirm_restore")):
            return False
        try:
            cfg = semantic_mod.reset_custom_prompt(path=self._prompt_path)
        except Exception as exc:
            err_msg = format_prompt_error(str(exc))
            self._show_error(i18n.t("pe_title"), err_msg)
            self._set_feedback(err_msg, is_error=True)
            return False

        fs_txt = semantic_mod.format_few_shot_turns_for_editor(cfg.get("few_shot_turns"))
        self._set_editor_texts(cfg.get("system_prompt", ""), fs_txt, mark_clean=True)
        self._update_header_status(cfg)
        self._notify_ctrl_changed()
        self._set_feedback(i18n.t("pe_msg_restored"))
        return True

    def copy_default(self):
        """一键复制不可变默认提示词全文到剪贴板（方便发给 AI 作为调优基准）。"""
        try:
            content = semantic_mod.serialize_prompt_file_text(
                semantic_mod.DEFAULT_SYSTEM_PROMPT,
                semantic_mod.DEFAULT_FEW_SHOT_TURNS,
                lang=i18n.current_lang(),
            )
            self.win.clipboard_clear()
            self.win.clipboard_append(content)
            self.win.update_idletasks()
            self._set_feedback(i18n.t("pe_msg_copied_default"))
            return True
        except Exception as exc:
            self._set_feedback(format_prompt_error(str(exc)), is_error=True)
            return False

    # ---------- 窗口生命周期 ----------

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
        try:
            self.win.deiconify()
            self.win.lift()
            self.win.focus_force()
        except Exception:
            pass

    def _on_escape(self, _ev=None):
        self.close()

    def _on_destroy(self, ev):
        if ev.widget is self.win:
            self._closed = True
            if getattr(self.ctrl, "_prompt_editor_win", None) is self:
                self.ctrl._prompt_editor_win = None

    def close(self, _ev=None, force=False):
        if self._closed:
            return True
        if not force and self.is_dirty():
            if not self._ask_yesno(i18n.t("pe_title"), i18n.t("pe_confirm_discard_close")):
                return False
        self._closed = True
        if getattr(self.ctrl, "_prompt_editor_win", None) is self:
            self.ctrl._prompt_editor_win = None
        try:
            if self.win.winfo_exists():
                self.win.destroy()
        except Exception:
            pass
        return True
