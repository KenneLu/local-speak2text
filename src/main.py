# -*- coding: utf-8 -*-
"""local-speak2text 主程序（本地离线语音转文字）：托盘版。

用法:
  python main.py             源码运行（保留控制台输出）
  local-speak2text.exe              打包运行（右下角托盘常驻）
  local-speak2text.exe --smoke      冒烟测试，结果写入 exe 同目录 smoke.log

热键（默认，可在托盘「快捷键设置…」中自定义）:
  按住右 Ctrl      按住说话，实时出字，松手后文字键入当前窗口（含防误触与松手瞬断续录）
  左 Ctrl+空格     切换持续模式：一直说话一直出字，再次按下结束并键入
  Esc             取消本次听写（不键入）
"""
import ctypes
from ctypes import wintypes
import gc
import json
import os
import queue
import subprocess
import sys
import tempfile
import threading
import time
import tkinter as tk
import traceback
from pathlib import Path
from tkinter import filedialog, font as tkfont, messagebox, ttk

import pystray

from template import config_kit, i18n, log_kit, temp_kit, tray_kit, update_ui   # noqa: E402
from template.appconfig import APP_ID, APP_NAME, ICON_DRAW, VERSION   # noqa: E402
from app_params import COLOR_IDLE, COLOR_RECORDING   # noqa: E402
from template.autostart import is_autostart_enabled, migrate_autostart, set_autostart
from template.paths import (LOG_DIR, RUN_DIR, UPDATE_DIR,
                           USER_DATA_DIR, hold_exe_delete_guard)
from template.update_helper import (check_update, download_and_prepare,
                                   launch_pending_cmd, pending_cmd,
                                   pop_failed_update_note,
                                   sweep_stale_update_dirs, update_ready)
import bench_cache
import bench_center
import bench_suite
import combo_bench
import hotkeys
from keyboard_hook import KeyboardHook
import model_migrator
import model_migrator_ui
import prompt_editor_ui
import semantic as semantic_mod
import semantic_bench
# ⚠️ `MODEL_DIR` / `MODEL_NAME` 有意**不**在这里 from-import：`from ... import X` 绑的是
# **导入那一刻的静态副本**，而 `pipeline.load_config()` 之后重绑的是 `pipeline.MODEL_DIR`。
# 两者一旦不同步，用户就会看到"换了模型目录、对话框还开在旧目录、通知还印旧目录"。
# 需要它们时一律现取：`pipeline.MODEL_DIR`。
import pipeline
from pipeline import (
    AsrEngine,
    CONFIG_PATH,
    Pipeline,
    load_config,
    set_auto_gain,
    set_mic_gain_db,
    run_benchmark,
)

WINDOW_WIDTH = 680
WINDOW_HEIGHT = 104          # 初始浮窗高度（约 3 行），会随内容自动生长
MIN_TEXT_LINES = 3           # 浮窗最小行数
MAX_TEXT_LINES = 12          # 浮窗最大行数；超过后内部滚动，总高不超过屏幕

user32 = ctypes.windll.user32
VK_CONTROL = 0x11
VK_RCONTROL = hotkeys.VK_RCONTROL
VK_LCONTROL = hotkeys.VK_LCONTROL
VK_SPACE = hotkeys.VK_SPACE
VK_ESCAPE = hotkeys.VK_ESCAPE
VK_V = 0x56
KEYEVENTF_KEYUP = 0x0002

# 64 位安全 Win32 常量与签名声明（用于浮窗无焦点显示与多屏工作区定位）
GA_ROOT = 2
GWL_EXSTYLE = -20
WS_EX_NOACTIVATE = 0x08000000
WS_EX_TOOLWINDOW = 0x00000080
SW_SHOWNOACTIVATE = 4
HWND_TOPMOST = -1
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOACTIVATE = 0x0010
SWP_FRAMECHANGED = 0x0020
MONITOR_DEFAULTTONEAREST = 2


class _MONITORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", wintypes.RECT),
        ("rcWork", wintypes.RECT),
        ("dwFlags", wintypes.DWORD),
    ]


_get_window_long = getattr(user32, "GetWindowLongPtrW", user32.GetWindowLongW)
_set_window_long = getattr(user32, "SetWindowLongPtrW", user32.SetWindowLongW)
try:
    user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
    user32.GetAncestor.restype = wintypes.HWND
    _get_window_long.argtypes = [wintypes.HWND, ctypes.c_int]
    _get_window_long.restype = ctypes.c_ssize_t
    _set_window_long.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t]
    _set_window_long.restype = ctypes.c_ssize_t
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.ShowWindow.restype = wintypes.BOOL
    user32.SetWindowPos.argtypes = [
        wintypes.HWND,
        ctypes.c_ssize_t,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.UINT,
    ]
    user32.SetWindowPos.restype = wintypes.BOOL
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL
    user32.MonitorFromPoint.argtypes = [wintypes.POINT, wintypes.DWORD]
    user32.MonitorFromPoint.restype = wintypes.HMONITOR
    user32.GetMonitorInfoW.argtypes = [wintypes.HMONITOR, ctypes.POINTER(_MONITORINFO)]
    user32.GetMonitorInfoW.restype = wintypes.BOOL
except Exception:
    pass

# 使用私有 WinDLL 实例读取前景窗口，绝不篡改全局 ctypes.windll.user32.GetForegroundWindow.restype
_USER32_FG = None
try:
    _USER32_FG = ctypes.WinDLL("user32")
    _USER32_FG.GetForegroundWindow.argtypes = []
    _USER32_FG.GetForegroundWindow.restype = ctypes.c_size_t
except Exception:
    _USER32_FG = None


def _get_foreground_hwnd():
    """读取当前前台焦点窗口句柄（64 位安全整型，NULL 返回 0，用于收尾防误贴保护）。"""
    try:
        fn = _USER32_FG.GetForegroundWindow if _USER32_FG is not None else user32.GetForegroundWindow
        return int(fn() or 0)
    except Exception:
        return 0

DEBUG = os.environ.get("LST_DEBUG", "") == "1"

def dprint(*args):
    if DEBUG:
        print(*args, flush=True)


# ---------- 运行日志（log_kit） ----------

_LOG_HANDLE = None
_LOG_INIT_ERROR = None          # None = 正常；非 None = 惰性初始化失败的原因（启动失败文案会据此说明）
_LAST_CRASH = {"kind": "", "text": ""}   # 最近一次未捕获异常（托盘线程的失败详情靠它带进弹窗）


def _noop_log(*parts):
    """print 形态的无操作日志（日志初始化失败后的退化实现）。"""
    return None


def _noop_open_log_dir():
    return None


def _log_handle():
    """惰性初始化：守卫/异常钩子在 main() 之前也可能要记日志。

    初始化**只尝试一次**：失败后缓存无操作闭包，避免每个 log 调用都重试一次注定失败的
    IO（受限环境里日志目录可能永远建不出来）。失败方向为放行——日志永远不能把主流程弄死。
    """
    global _LOG_HANDLE, _LOG_INIT_ERROR
    if _LOG_HANDLE is None:
        try:
            handle = log_kit.make_logger(LOG_DIR)
            init_err = getattr(log_kit, "LAST_INIT_ERROR", "")
            if init_err:
                raise RuntimeError(init_err)
            _LOG_HANDLE = handle
        except Exception as exc:
            _LOG_INIT_ERROR = exc
            try:
                print("log init failed: %s" % exc, file=sys.stderr, flush=True)
            except Exception:
                pass
            _LOG_HANDLE = (_noop_log, _noop_open_log_dir)
    return _LOG_HANDLE


def log(*parts):
    """写一行 INFO，**print 形态**（可变参数，空格拼接）。

    形态必须与模板件的调用方式一致：`tray_kit` / `autostart` / `update_helper` 都按
    print 形态调用（`log("downloading", stem)`、`log("update staged:", staged, "->", target)`），
    单参包装会在模板件内部直接 TypeError。
    拼接后**只传一个字符串**给 log_kit，因此对单参闭包与可变参 print 形态都成立。
    日志失败静默——日志永远不能把主流程弄死。
    """
    try:
        _log_handle()[0](" ".join(str(p) for p in parts))
    except Exception:
        pass


def open_log_dir():
    """托盘「打开日志目录」的落地动作。

    失败静默：日志链路坏掉时，这个托盘动作也不该把托盘线程弄死。
    """
    try:
        _log_handle()[1]()
    except Exception:
        pass


def crash_log(text):
    """崩溃兜底：未捕获异常/启动失败写 ``<LOG_DIR>\\crash\\crash-<时间戳>-<随机>.log``
    （一件一文件，保留 10 份），返回实际写入路径（全失败返回 None）。

    走模板标准件 temp_kit：首选 ``<LOG_DIR>\\crash\\``；**首选不可写时**兜底到
    ``%TEMP%\\<APP_ID>\\crash\\``（工具目录下，**不是** ``%TEMP%`` 根），并**打印警告**。
    兜底目录**显式排除在 sweep 之外**（证据不能删）。
    失败方向：宁可少一份日志，也不能在崩溃处理路径上再抛第二个异常（旧实现只吞
    OSError，异常对象/路径不是 OSError 时照样把异常钩子弄死）。
    """
    try:
        return temp_kit.write_crash_log("crash", str(text), directory=LOG_DIR / "crash")
    except Exception:  # noqa: BLE001 - 崩溃路径绝不能再抛
        return None


def _last_crash_text():
    """最近一次未捕获异常的文本（没有时返回空串）。"""
    return _LAST_CRASH["text"]


def _install_excepthooks():
    """主线程 + 所有线程的未捕获异常：写 crash_log（打包后这才是唯一可见出口）。"""

    def dump(kind, exc, tb):
        text = "%s: %s\n%s" % (kind, exc, "".join(traceback.format_exception(exc)))
        _LAST_CRASH["kind"] = kind
        _LAST_CRASH["text"] = text
        crash_log(text)
        log("CRASH " + text.splitlines()[0])

    old_sys = sys.excepthook

    def sys_hook(t, v, tb):
        try:
            dump("sys.excepthook", v, tb)
        except Exception:
            pass
        try:
            # 链回默认钩子；--noconsole 打包后 stderr 可能不存在，连这一步也不许抛。
            old_sys(t, v, tb)
        except Exception:
            pass
    sys.excepthook = sys_hook

    def thread_hook(args):
        try:
            dump("thread %s" % getattr(args, "name", "?"), args.exc_value, None)
        except Exception:
            pass
    threading.excepthook = thread_hook


# ---------- 单实例（tray_kit；本文件只留 --smoke 的合法性探针） ----------

# 命名内核对象：命名空间前缀 `Local\` 之后**不允许再出现反斜杠**。
# 1.2.0~1.4.0 写成 r"Local\%s\SingleInstance"（多一个反斜杠）→ CreateMutexW 返回
# NULL + err=3(ERROR_PATH_NOT_FOUND)，而旧代码把 NULL 当"已有实例"→ 每次启动都误报
# "已在运行"，工具完全打不开。运行期守卫改由 tray_kit 派生同名互斥体；
# test_single_instance 会真实占用一次、再用本名字探测，把「派生名 == 本名字」钉死。
MUTEX_NAME = r"Local\%s-single-instance" % APP_ID


# 说明：探针已收敛到模板 tray_kit 2.2.0 的 `mutex_name_is_valid(app_id, mutex_name)`——
# 它与守卫共用同一份命名判据 `mutex_name_ok()`（此处不再保留第二份定义）。
# MUTEX_NAME 仍留在本文件：--smoke 显式把名字交给探针，同时也被 test_single_instance
# 用来断言"派生名 == 这个名字"。


# ---------- 重复启动移交（show.request，复用模板 tray_kit） ----------
SHOW_REQUEST_PATH = tray_kit.make_show_request_path(USER_DATA_DIR)
_TRAY_ICON = None   # 常驻实例的托盘（消费 show.request 弹气泡用；main() 里赋值）


def _notify_already_running():
    log("duplicate launch requested a notification; notifying")
    icon = _TRAY_ICON
    if icon is not None:
        try:
            icon.notify(i18n.t("notify_already_running", APP_NAME), APP_NAME)
        except Exception as exc:
            log("already-running notify failed: %s" % exc)


def request_show_notification():
    """第二实例：经 tray_kit 写入 show.request 请常驻实例提示，失败仅记日志。"""
    ok = tray_kit.request_show_existing(
        SHOW_REQUEST_PATH.parent,
        payload=time.strftime("%Y-%m-%dT%H:%M:%S\n"),
        log=log,
    )
    if ok:
        log("duplicate launch: asked the resident instance to notify (%s)" % SHOW_REQUEST_PATH)
    return ok


def consume_show_request():
    """常驻实例侧：经 tray_kit 消费一次 show.request 并弹托盘提示。"""
    return tray_kit.consume_show_request(SHOW_REQUEST_PATH, _notify_already_running, log=log)


def clear_stale_show_request():
    """启动获得单实例锁后经 tray_kit 清理陈旧 show.request。"""
    return tray_kit.clear_stale_show_request(SHOW_REQUEST_PATH.parent, log=log)


def show_watch_loop(stop_event, beat=1.0):
    """经 tray_kit 按节拍轮询消费重复启动移交请求（与 quit_watch_loop 并行）。"""
    tray_kit.show_watch_loop(
        stop_event, SHOW_REQUEST_PATH, _notify_already_running, log=log, beat=beat,
    )


# ---------- 配置（config_kit 线程安全原子读写） ----------


def load_config_dict():
    return config_kit.load_json_config(CONFIG_PATH)


def save_config_dict(cfg):
    """经模板 config_kit 原子写配置，自动保留磁盘已有未知键。"""
    data = dict(cfg) if isinstance(cfg, dict) else {}
    config_kit.save_json_config(CONFIG_PATH, data, merge_existing=True)


def update_repo():
    """更新源（`config.json:update_repo`，owner/repo）——运行时可配，空串 = 未配置。

    ⚠️ 必须在**调用侧**拦下"未配置"：模板 `update_helper` 的 `repo=` 缺省会回退到
    `appconfig` 的 `REPO` 常量（= 出厂默认），直接传空串会把"用户删了 update_repo"
    静默变成"照常去查出厂默认仓库"，`update_no_repo` 这条用户可见文案将永不出现
    （三重用户可见支撑之一）。所以空串在此返回，由调用方决定：
    手动检查报 `update_no_repo`，后台启动检查静默跳过。
    """
    return str(load_config_dict().get("update_repo", "") or "").strip()


# ---------- 开机自启（autostart；AUTOSTART_TARGET = "runtime" 指向当前运行目录） ----------

# ---------- 托盘图标 ----------

from template.tray_icons import tray_icons


def _update_dialog_icon():
    """统一更新弹窗标题栏图标（本工具自己的 48px 状态图）。"""
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parents[1]))
    candidate = base / "resources" / "icons" / "default" / "48.png"
    return str(candidate) if candidate.is_file() else None


# menu_is_open 探测器已随 tray_kit 2.3.0 下沉模板，此处不再内联。


class Tray:
    """托盘：菜单可整体重建（语言切换后文案生效），更新状态用属性开关。"""

    def __init__(self, controller):
        self.controller = controller
        # 更新状态**不在这里存副本**：唯一写入点是 update_helper 的 _PUBLISHED，
        # 菜单可用性一律现取 `update_ready()`（消灭"两处状态"）。
        self.status_text = i18n.t("tray_loading") % APP_NAME  # 菜单第①段信息行
        self._idle_title = self.status_text
        self._stop = threading.Event()
        self._ready = threading.Event()   # 托盘窗口真的立起来了（pystray setup 回调置位）
        #签名变了才重建菜单，菜单开着时推迟——根治右键菜单突然失焦
        self._menu_sig = tray_kit.MenuSignature(
            self.rebuild, menu_is_open=tray_kit.menu_is_open, log=log)
        tray_icons.init()
        self.icon = pystray.Icon(
            APP_NAME,
            tray_icons.get("idle"),
            i18n.t("tray_loading") % APP_NAME,
            self._build_menu(),
        )
        tray_icons.bind(self.icon, "idle")

    def _models_dir(self):
        ctrl = getattr(self, "controller", None)
        if ctrl is not None and hasattr(ctrl, "_active_models_dir"):
            return ctrl._active_models_dir()
        return pipeline.resolve_asr_models_dir()

    def _llm_base_dir(self):
        return str(getattr(pipeline, "BASE_DIR", RUN_DIR))

    def _llm_models_dir(self):
        ctrl = getattr(self, "controller", None)
        if ctrl is not None and hasattr(ctrl, "_llm_models_dir"):
            return ctrl._llm_models_dir()
        return pipeline.resolve_llm_models_dir()

    def _make_select_action(self, target_dir):
        def _action(icon, item):
            self._select_model(target_dir)
        return _action

    def _make_checked_fn(self, norm_path):
        def _checked(_item):
            return (
                bool(getattr(pipeline, "MODEL_DIR", ""))
                and os.path.normcase(os.path.abspath(pipeline.MODEL_DIR)) == norm_path
            )
        return _checked

    def _make_select_llm_action(self, target_file):
        def _action(icon, item):
            self._select_llm_model(target_file)
        return _action

    def _make_llm_checked_fn(self, norm_path):
        def _checked(_item):
            active = semantic_mod.resolve_active_llm_model(
                self._llm_base_dir(),
                getattr(pipeline, "SEMANTIC_MODEL_PATH", ""),
                llm_dir=self._llm_models_dir(),
            )
            return bool(active) and os.path.normcase(os.path.abspath(active)) == norm_path
        return _checked

    @staticmethod
    def _format_gguf_label(stem, size_mb):
        if size_mb >= 1024.0:
            return "%s (%.1f GB)" % (stem, size_mb / 1024.0)
        return "%s (%.0f MB)" % (stem, size_mb)

    def _build_model_submenu(self):
        models = pipeline.list_models_cached(self._models_dir())
        cur_dir = getattr(pipeline, "MODEL_DIR", "") or ""
        cur_norm = os.path.normcase(os.path.abspath(cur_dir)) if cur_dir else ""
        cur_asr_lang = str(getattr(pipeline, "ASR_LANGUAGE", "zh") or "zh")
        cur_ui_lang = i18n.current_lang()
        items = []
        listed_norms = set()
        if models:
            for name, full_path, mtype in models:
                norm_p = os.path.normcase(os.path.abspath(full_path))
                listed_norms.add(norm_p)
                badge = bench_cache.get_tray_asr_badge(name, mtype, asr_language=cur_asr_lang, lang=cur_ui_lang)
                hw_tag = (
                    i18n.t("tray_hw_native_tag")
                    if pipeline.model_supports_native_hotwords(mtype)
                    else i18n.t("tray_hw_none_tag")
                )
                label = "%s [%s] · %s" % (name, pipeline.format_model_type(mtype), hw_tag)
                if badge:
                    label = "%s · %s" % (label, badge)
                items.append(
                    pystray.MenuItem(
                        label,
                        self._make_select_action(full_path),
                        checked=self._make_checked_fn(norm_p),
                        radio=True,
                    )
                )
        # 若当前通过「选择其他目录…」启用了外部模型目录，顶部补齐勾选状态避免菜单全空勾
        if cur_norm and cur_norm not in listed_norms and os.path.isdir(cur_dir):
            ext_type = pipeline._detect_model_type(cur_dir)
            if ext_type in pipeline.MODEL_REQUIREMENTS:
                ext_name = os.path.basename(os.path.normpath(cur_dir))
                ext_badge = bench_cache.get_tray_asr_badge(ext_name, ext_type, asr_language=cur_asr_lang, lang=cur_ui_lang)
                ext_hw = (
                    i18n.t("tray_hw_native_tag")
                    if pipeline.model_supports_native_hotwords(ext_type)
                    else i18n.t("tray_hw_none_tag")
                )
                ext_label = "%s [%s] · %s" % (ext_name, pipeline.format_model_type(ext_type), ext_hw)
                if ext_badge:
                    ext_label = "%s · %s" % (ext_label, ext_badge)
                items.insert(
                    0,
                    pystray.MenuItem(
                        ext_label,
                        self._make_select_action(cur_dir),
                        checked=self._make_checked_fn(cur_norm),
                        radio=True,
                    ),
                )
        if not items:
            items.append(pystray.MenuItem(i18n.t("menu_models_empty"), None, enabled=False))
        items.append(pystray.Menu.SEPARATOR)
        asr_lang_title = i18n.t("menu_asr_lang_submenu") % self._format_asr_lang_short(cur_asr_lang)
        items.append(pystray.MenuItem(asr_lang_title, self._build_asr_lang_submenu()))
        items.append(pystray.Menu.SEPARATOR)
        items.append(pystray.MenuItem(i18n.t("menu_refresh_models"), self._refresh_models))
        items.append(pystray.MenuItem(i18n.t("menu_choose_model"), self._choose_model))
        items.append(pystray.MenuItem(i18n.t("menu_open_asr_dir"), self._open_asr_dir))
        return pystray.Menu(*items)

    @staticmethod
    def _format_asr_lang_short(code):
        c = str(code or "zh").strip().lower()
        key = {
            "zh": "asr_lang_short_zh",
            "auto": "asr_lang_short_auto",
            "en": "asr_lang_short_en",
        }.get(c)
        return i18n.t(key) if key else c

    def _make_select_asr_lang_action(self, code):
        def _action(icon, item):
            self._select_asr_language(code)
        return _action

    def _make_asr_lang_checked_fn(self, code):
        def _checked(_item):
            return str(getattr(pipeline, "ASR_LANGUAGE", "zh") or "zh").strip().lower() == code
        return _checked

    def _build_asr_lang_submenu(self):
        return pystray.Menu(
            pystray.MenuItem(
                i18n.t("asr_lang_opt_zh"),
                self._make_select_asr_lang_action("zh"),
                checked=self._make_asr_lang_checked_fn("zh"),
                radio=True,
            ),
            pystray.MenuItem(
                i18n.t("asr_lang_opt_auto"),
                self._make_select_asr_lang_action("auto"),
                checked=self._make_asr_lang_checked_fn("auto"),
                radio=True,
            ),
            pystray.MenuItem(
                i18n.t("asr_lang_opt_en"),
                self._make_select_asr_lang_action("en"),
                checked=self._make_asr_lang_checked_fn("en"),
                radio=True,
            ),
        )

    def _build_llm_submenu(self):
        base_dir = self._llm_base_dir()
        llm_dir = self._llm_models_dir()
        models = semantic_mod.list_llm_models_cached(base_dir, llm_dir=llm_dir)
        active_file = semantic_mod.resolve_active_llm_model(
            base_dir, getattr(pipeline, "SEMANTIC_MODEL_PATH", ""), llm_dir=llm_dir
        )
        cur_norm = os.path.normcase(os.path.abspath(active_file)) if active_file else ""
        items = [
            pystray.MenuItem(
                i18n.t("menu_semantic_enable"),
                self._toggle_semantic_polish,
                checked=lambda item: bool(load_config_dict().get("semantic_polish", False)),
            ),
            pystray.Menu.SEPARATOR,
        ]
        model_items = []
        listed_norms = set()
        cur_prompt_sig = semantic_bench.current_prompt_sig()
        for stem, full_path, size_mb in models:
            norm_p = os.path.normcase(os.path.abspath(full_path))
            listed_norms.add(norm_p)
            badge = bench_cache.get_tray_llm_badge(stem, expected_prompt_sig=cur_prompt_sig)
            lbl = self._format_gguf_label(stem, size_mb) + ((" · " + badge) if badge else "")
            model_items.append(
                pystray.MenuItem(
                    lbl,
                    self._make_select_llm_action(full_path),
                    checked=self._make_llm_checked_fn(norm_p),
                    radio=True,
                )
            )
        # 若用户通过「选择其他模型文件…」指向外部目录的 .gguf，顶部补齐勾选状态
        if cur_norm and cur_norm not in listed_norms and semantic_mod._is_valid_gguf_file(active_file):
            try:
                ext_p = Path(active_file)
                ext_mb = round(ext_p.stat().st_size / (1024.0 * 1024.0), 1)
                ext_badge = bench_cache.get_tray_llm_badge(ext_p.stem, expected_prompt_sig=cur_prompt_sig)
                ext_lbl = self._format_gguf_label(ext_p.stem, ext_mb) + ((" · " + ext_badge) if ext_badge else "")
                model_items.insert(
                    0,
                    pystray.MenuItem(
                        ext_lbl,
                        self._make_select_llm_action(active_file),
                        checked=self._make_llm_checked_fn(cur_norm),
                        radio=True,
                    ),
                )
            except OSError:
                pass
        if not model_items:
            model_items.append(pystray.MenuItem(i18n.t("menu_llm_models_empty"), None, enabled=False))
        items.extend(model_items)
        items.append(pystray.Menu.SEPARATOR)
        items.append(pystray.MenuItem(i18n.t("menu_refresh_llm_models"), self._refresh_llm_models))
        items.append(pystray.MenuItem(i18n.t("menu_choose_llm_model"), self._choose_llm_model))
        items.append(pystray.MenuItem(i18n.t("menu_open_llm_dir"), self._open_llm_dir))
        items.append(pystray.Menu.SEPARATOR)
        items.append(pystray.MenuItem(i18n.t("menu_edit_semantic_prompt"), self._edit_semantic_prompt))
        return pystray.Menu(*items)

    @staticmethod
    def _format_gain_db(db):
        val = int(db)
        if val > 0:
            return "+%d dB" % val
        return "%d dB" % val

    def _make_select_gain_action(self, db):
        def _action(icon, item):
            self._select_mic_gain(db)
        return _action

    def _make_gain_checked_fn(self, db):
        def _checked(_item):
            return int(getattr(pipeline, "MIC_GAIN_DB", 0)) == int(db)
        return _checked

    def _build_mic_gain_submenu(self):
        items = [
            pystray.MenuItem(i18n.t("menu_mic_gain_calibrate"), self._open_mic_gain_wizard),
            pystray.Menu.SEPARATOR,
        ]
        for db in pipeline.MIC_GAIN_DB_OPTIONS:
            lbl = self._format_gain_db(db)
            if db == 0:
                lbl = i18n.t("menu_mic_gain_default_fmt") % lbl
            items.append(
                pystray.MenuItem(
                    lbl,
                    self._make_select_gain_action(db),
                    checked=self._make_gain_checked_fn(db),
                    radio=True,
                )
            )
        return pystray.Menu(*items)

    def _build_menu(self):
        """house 标准七段式：信息 → 更新 → 默认入口 → 业务（对称双引擎+共享工具）→ 打开 → 偏好 → 退出。"""
        sem_on = bool(load_config_dict().get("semantic_polish", False))
        llm_title = i18n.t("menu_llm_submenu_on") if sem_on else i18n.t("menu_llm_submenu")
        cur_db = int(getattr(pipeline, "MIC_GAIN_DB", 0))
        gain_title = i18n.t("menu_mic_gain_submenu") % self._format_gain_db(cur_db)
        return pystray.Menu(
            # ① 信息区（只读）
            pystray.MenuItem(lambda _item: "%s v%s" % (APP_NAME, VERSION), None, enabled=False),
            pystray.MenuItem(lambda _item: self.status_text, None, enabled=False),
            pystray.Menu.SEPARATOR,
            # ② 更新区
            pystray.MenuItem(i18n.t("menu_check_update"), self._check_update),
            pystray.MenuItem(
                i18n.t("menu_update_now"),
                self._apply_update,
                enabled=lambda item: update_ready() is not None and getattr(sys, "frozen", False),
            ),
            pystray.Menu.SEPARATOR,
            # ③ 默认入口（双击托盘）：使用指引
            pystray.MenuItem(i18n.t("menu_help"), self._show_help, default=True),
            pystray.Menu.SEPARATOR,
            # ④ 业务区（5 项：语音模型 / 语义整理 / 一体化模型评测中心 / 共享热词 / 共享 AI 一键导入）
            pystray.MenuItem(i18n.t("menu_asr_submenu"), self._build_model_submenu()),
            pystray.MenuItem(llm_title, self._build_llm_submenu()),
            pystray.MenuItem(i18n.t("menu_bench_center"), self._open_bench_center),
            pystray.MenuItem(i18n.t("menu_edit_hotwords"), self._edit_hotwords),
            pystray.MenuItem(i18n.t("menu_copy_model_prompt"), self._copy_model_prompt),
            pystray.Menu.SEPARATOR,
            # ⑤ 打开区
            pystray.MenuItem(i18n.t("menu_open_logs"), self._open_logs),
            pystray.MenuItem(i18n.t("menu_migrate_models"), self._open_model_migrator),
            pystray.Menu.SEPARATOR,
            # ⑥ 偏好区
            pystray.MenuItem(gain_title, self._build_mic_gain_submenu()),
            pystray.MenuItem(i18n.t("menu_hotkeys"), self._open_hotkeys),
            pystray.MenuItem(
                i18n.t("menu_autostart"),
                self._toggle_autostart,
                checked=lambda item: is_autostart_enabled(),
            ),
            pystray.MenuItem(i18n.t("menu_language"), self._toggle_language),
            pystray.Menu.SEPARATOR,
            # ⑦ 退出（恒最后）
            pystray.MenuItem(i18n.t("menu_quit"), self._quit),
        )

    def rebuild(self):
        """强制重建菜单（MenuSignature 的落地动作）。"""
        try:
            self.icon.menu = self._build_menu()
            self.icon.update_menu()
        except Exception:
            pass

    def _menu_signature(self):
        """菜单上会"显示出来"的状态；只有它变了才值得重建（首槽固定语言、末槽固定状态文案）。"""
        models_dir = self._models_dir()
        models_sig = tuple(
            (name, mtype) for name, _p, mtype in pipeline.list_models_cached(models_dir)
        )
        cur_model = (
            os.path.normcase(os.path.abspath(pipeline.MODEL_DIR))
            if getattr(pipeline, "MODEL_DIR", "")
            else ""
        )
        base_dir = self._llm_base_dir()
        llm_dir = self._llm_models_dir()
        llm_models_sig = tuple(
            (stem, size_mb) for stem, _p, size_mb in semantic_mod.list_llm_models_cached(base_dir, llm_dir=llm_dir)
        )
        active_llm = semantic_mod.resolve_active_llm_model(
            base_dir, getattr(pipeline, "SEMANTIC_MODEL_PATH", ""), llm_dir=llm_dir
        )
        cur_llm = os.path.normcase(os.path.abspath(active_llm)) if active_llm else ""
        cfg = load_config_dict()
        return (
            i18n.current_lang(),
            update_ready() is not None and getattr(sys, "frozen", False),
            int(getattr(pipeline, "MIC_GAIN_DB", 0)),
            str(getattr(pipeline, "ASR_LANGUAGE", "zh") or "zh"),
            bool(cfg.get("semantic_polish", False)),
            is_autostart_enabled(),
            os.path.normcase(os.path.abspath(models_dir)) if models_dir else "",
            models_sig,
            cur_model,
            os.path.normcase(os.path.abspath(llm_dir)) if llm_dir else "",
            llm_models_sig,
            cur_llm,
            bench_cache.cache_stamp_for_tray(),
            semantic_mod.prompt_file_stamp(),
            getattr(self, "status_text", ""),
        )

    def refresh(self):
        """签名驱动重画：菜单开着时自动推迟，由 _menu_refresh_loop 补画。"""
        sig = getattr(self, "_menu_sig", None)
        if sig is not None:
            sig.update(self._menu_signature())

    def _menu_refresh_loop(self):
        """1.5s 补画拍：只补"菜单开着时被推迟"的重画（tray_kit 三循环之②）。"""
        while not self._stop.wait(1.5):
            try:
                self.refresh()
                self._menu_sig.flush_deferred()
            except Exception:
                pass

    def start(self):
        # 自定义 setup：pystray 只有在**窗口创建成功后**（_mark_ready 才投递队列）才会
        # 调度它。于是 `_ready` 事件 = "托盘窗口真的立起来了"；受限终端/沙箱里
        # run_detached 的失败发生在其内部线程（无法在本线程 except），只能同步地观测
        # 这个就绪信号；异常本身由 threading.excepthook 记进 crash.log。
        self.icon.run_detached(setup=self._on_ready)
        threading.Thread(target=self._menu_refresh_loop, daemon=True).start()

    def _on_ready(self, icon):
        # 传了自定义 setup 后 pystray 不再自动 visible=True（见 run_detached 文档）。
        icon.visible = True
        self._ready.set()

    def wait_ready(self, timeout):
        """等托盘窗口真正就绪；True = 就绪，False = 超时（调用方转成可读启动失败）。"""
        return self._ready.wait(timeout)

    def stop(self):
        self._stop.set()
        try:
            self.icon.stop()
        except Exception:
            pass

    def notify(self, msg, title=APP_NAME):
        try:
            self.icon.notify(msg, title)
        except Exception:
            pass

    def set_title(self, text):
        self.status_text = text  # 同步到菜单第①段信息行
        self._idle_title = text
        try:
            self.icon.title = text
        except Exception:
            pass
        self.refresh()

    def set_recording(self, recording):
        try:
            tray_icons.set_state("recording" if recording else "idle")
            idle_title = getattr(self, "_idle_title", None) or (i18n.t("tray_idle") % APP_NAME)
            self.icon.title = (
                i18n.t("tray_recording") % APP_NAME if recording else idle_title
            )
        except Exception:
            pass

    def _toggle_autostart(self, icon, item):
        enabled = not is_autostart_enabled()
        try:
            set_autostart(enabled)
        except OSError as exc:
            log("toggle autostart failed: %s" % exc)
            self.notify(i18n.t("notify_autostart_failed") % exc)
            self.refresh()
            return
        self.notify(i18n.t("notify_autostart_on") if enabled else i18n.t("notify_autostart_off"))
        self.refresh()

    def _select_mic_gain(self, db):
        new_db = max(-10, min(30, int(db)))
        try:
            save_config_dict({"mic_gain_db": new_db})
        except Exception as exc:
            log("save mic_gain_db failed: %s" % exc)
            self.notify(i18n.t("notify_gain_save_failed") % exc)
            self.refresh()
            return
        set_mic_gain_db(new_db)
        ctrl = getattr(self, "controller", None)
        if ctrl is not None:
            try:
                ctrl.ui_q.put(("mic_gain_changed", new_db))
            except Exception:
                pass
        self.notify(i18n.t("notify_mic_gain_set") % self._format_gain_db(new_db))
        self.refresh()

    def _open_mic_gain_wizard(self, icon, item):
        self.controller.ui_q.put(("open_mic_gain_wizard",))

    def _toggle_language(self, icon, item):
        new_lang = "en" if i18n.current_lang() == "zh" else "zh"
        i18n.init(new_lang)
        try:
            save_config_dict({"language": new_lang})
        except Exception as exc:
            log("save language failed: %s" % exc)
        ctrl = self.controller
        if ctrl is not None:
            if getattr(ctrl, "_model_switching", False):
                self.set_title(
                    i18n.t("tray_switching_model")
                    % (APP_NAME, getattr(ctrl, "_model_switching_name", ""))
                )
            elif ctrl.engine is not None:
                self.set_title(i18n.t("tray_ready") % (APP_NAME, ctrl.engine.model_type))
            elif getattr(ctrl, "_model_load_failed", False):
                self.set_title(i18n.t("tray_load_failed") % APP_NAME)
            else:
                self.set_title(i18n.t("tray_loading") % APP_NAME)
            if getattr(ctrl, "active", False) or getattr(ctrl, "_polishing_wait", False):
                try:
                    self.icon.title = i18n.t("tray_recording") % APP_NAME
                except Exception:
                    pass
                try:
                    ctrl.ui_q.put(("refresh_status_lang",))
                except Exception:
                    pass
            try:
                ctrl.ui_q.put(("refresh_prompt_editor_lang",))
            except Exception:
                pass
        self.notify(i18n.t("notify_lang_switched"))
        self.refresh()

    def _check_update(self, icon, item):
        """统一检查更新流程（模板 update_ui 1.3.0）：防重入、去双气泡、错误与勿扰必达提示、写主日志。"""
        cur_lang = i18n.current_lang()

        def check():
            repo = update_repo()
            if not repo:
                return {"newer": False, "latest": "",
                        "error": i18n.t("update_no_repo")}
            return check_update(VERSION, force=True, repo=repo, lang=cur_lang, log=log)

        update_ui.run_check_flow(
            check,
            lambda message: self.controller.ui_q.put(("update_message", message)),
            VERSION,
            lang=cur_lang,
            app_name=APP_NAME,
            on_dialog=lambda title, msg, kind: self.controller.ui_q.put(
                ("update_check_dialog", title, msg, kind)
            ),
            on_result=lambda _result: self.controller.ui_q.put(("update_checked",)),
            log=log,
        )
    def _apply_update(self, icon, item):
        if not getattr(sys, "frozen", False):
            return
        latest = update_ready()
        if not latest:
            return
        # 统一更新弹窗在 Tk 线程上跑（Controller.poll 派发）；这里只投事件。
        self.controller.ui_q.put(("update_dialog", latest))

    def _toggle_semantic_polish(self, icon, item):
        self.controller.ui_q.put(("toggle_semantic",))

    def _select_model(self, model_dir):
        self.controller.ui_q.put(("select_model", model_dir))

    def _select_asr_language(self, lang_code):
        self.controller.ui_q.put(("select_asr_language", lang_code))

    def _open_custom_voice_dialog(self, icon, item):
        self.controller.ui_q.put(("open_custom_voice_dialog",))

    def _open_bench_center(self, icon, item):
        self.controller.ui_q.put(("open_bench_center", None))

    def _refresh_models(self, icon, item):
        self.controller.ui_q.put(("refresh_models",))

    def _open_asr_dir(self, icon, item):
        self.controller.ui_q.put(("open_asr_dir",))

    def _select_llm_model(self, model_file):
        self.controller.ui_q.put(("select_llm_model", model_file))

    def _refresh_llm_models(self, icon, item):
        self.controller.ui_q.put(("refresh_llm_models",))

    def _choose_llm_model(self, icon, item):
        self.controller.ui_q.put(("choose_llm_model",))

    def _open_llm_dir(self, icon, item):
        self.controller.ui_q.put(("open_llm_dir",))

    def _edit_semantic_prompt(self, icon, item):
        self.controller.ui_q.put(("edit_semantic_prompt",))

    def _start_semantic_benchmark(self, icon, item):
        self.controller.ui_q.put(("semantic_benchmark_start",))

    def _edit_hotwords(self, icon, item):
        self.controller.ui_q.put(("edit_hotwords",))

    def _choose_model(self, icon, item):
        self.controller.ui_q.put(("choose_model",))

    def _show_help(self, icon, item):
        self.controller.ui_q.put(("help",))

    def _copy_model_prompt(self, icon, item):
        self.controller.ui_q.put(("copy_model_prompt",))

    def _start_benchmark(self, icon, item):
        self.controller.ui_q.put(("benchmark_start",))

    def _open_hotkeys(self, icon, item):
        self.controller.ui_q.put(("open_hotkeys",))

    def _open_logs(self, icon, item):
        open_log_dir()

    def _open_model_migrator(self, icon, item):
        self.controller.ui_q.put(("open_model_migrator",))

    def _quit(self, icon, item):
        # 托盘点「退出」不直接退：走 UI 线程的二次确认（队列封送）
        self.controller.ui_q.put(("quit_confirm",))


# ---------- 浮窗 ----------

class Overlay:
    """始终置顶、不抢焦点的小浮窗，显示识别文字。

    文字变多时自动增高（底部锚定、向上生长），最高到 MAX_TEXT_LINES 行，
    超过部分在浮窗内部滚动，始终只显示最新内容且不超出屏幕。
    """

    def __init__(self):
        self.root = tk.Tk()
        self.root.withdraw()
        self._app_icon_refs = []
        try:
            from PIL import ImageTk
            refs = [ImageTk.PhotoImage(ICON_DRAW(sz), master=self.root) for sz in (48, 32, 16)]
            self.root.iconphoto(True, *refs)
            self._app_icon_refs = refs
        except Exception:
            pass
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", True)
        self._no_activate()

        self.status = tk.Label(
            self.root,
            text="",
            font=("Microsoft YaHei", 10),
            bg="#EEF1F4",
            fg="#5F6B76",
            anchor="w",
            padx=10,
        )
        self.status.pack(fill="x")

        self.text = tk.Text(
            self.root,
            width=56,
            height=MIN_TEXT_LINES,
            wrap="char",
            font=("Microsoft YaHei", 13),
            bg="#FFFFFF",
            fg="#1F1F1F",
            bd=0,
            highlightthickness=1,
            highlightbackground="#C8CDD3",
            insertwidth=0,
            state="disabled",
        )
        self.text.pack(fill="both", expand=True)
        self.text.tag_configure("live", foreground="#8A9199")
        self.text.tag_configure("raw", foreground="#4A6572")
        self.text.tag_configure("polished", foreground="#1F1F1F")

        self._line_h = int(
            tkfont.Font(font=self.text.cget("font")).metrics("linespace")
        )
        self._anchor_bottom = None  # 当前会话浮窗底边的屏幕 Y；None=未显示
        self._anchor_x = None       # 当前会话浮窗左边缘的屏幕 X；None=未显示
        self._work_rect = None      # 当前会话所在显示器的 rcWork 工作区 (l, t, r, b)
        self.text.bind("<Configure>", self._on_text_resize)

    def _root_hwnd(self):
        wid = self.root.winfo_id()
        try:
            root_hwnd = user32.GetAncestor(wintypes.HWND(wid), GA_ROOT)
            if root_hwnd:
                return int(root_hwnd)
        except Exception:
            pass
        return int(wid)

    def _no_activate(self):
        try:
            self.root.update_idletasks()
            hwnd = self._root_hwnd()
            ex = int(_get_window_long(wintypes.HWND(hwnd), GWL_EXSTYLE))
            _set_window_long(
                wintypes.HWND(hwnd),
                GWL_EXSTYLE,
                ex | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW,
            )
            user32.SetWindowPos(
                wintypes.HWND(hwnd),
                HWND_TOPMOST,
                0,
                0,
                0,
                0,
                SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_FRAMECHANGED,
            )
        except Exception:
            pass

    # ---------- 尺寸与位置 ----------

    def _monitor_work_area(self, px, py):
        """读取光标所在显示器的 rcWork 工作区（支持多屏负坐标并自动避开任务栏）。"""
        try:
            pt = wintypes.POINT(int(px), int(py))
            hmon = user32.MonitorFromPoint(pt, MONITOR_DEFAULTTONEAREST)
            if hmon:
                mi = _MONITORINFO()
                mi.cbSize = ctypes.sizeof(_MONITORINFO)
                if user32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
                    rc = mi.rcWork
                    if rc.right > rc.left and rc.bottom > rc.top:
                        return (int(rc.left), int(rc.top), int(rc.right), int(rc.bottom))
        except Exception:
            pass
        return (0, 0, int(self.root.winfo_screenwidth()), int(self.root.winfo_screenheight()))

    def _calc_height(self, lines):
        """按实测状态栏需求高度动态计算浮窗总高，适配不同 DPI 缩放。"""
        try:
            self.status.update_idletasks()
            status_h = max(int(self.status.winfo_reqheight()), 20)
        except Exception:
            status_h = max(WINDOW_HEIGHT - MIN_TEXT_LINES * self._line_h - 2, 20)
        return int(lines) * self._line_h + status_h + 2

    def _place(self, width, height):
        """把浮窗放到光标所在显示器工作区内，底边锚定在上次的位置（向上生长）。"""
        if self._work_rect is None:
            px = self.root.winfo_pointerx()
            py = self.root.winfo_pointery()
            self._work_rect = self._monitor_work_area(px, py)
        else:
            px = self.root.winfo_pointerx()
            py = self.root.winfo_pointery()
        wl, wt, wr, wb = self._work_rect
        eff_w = min(int(width), max(200, (wr - wl) - 16))
        if self._anchor_x is None:
            self._anchor_x = min(max(px - 12, wl + 8), wr - eff_w - 8)
        bottom = self._anchor_bottom
        if bottom is None:
            y = py + 26
            bottom = min(y + height, wb - 8)
            self._anchor_bottom = bottom
        y = min(max(bottom - height, wt + 8), wb - height - 8)
        # Windows Tk 几何语法：负坐标须写成 +-200+100，不能用单减号（单减号表示距右/底边缘）
        self.root.geometry(f"{eff_w}x{height}+{self._anchor_x}+{y}")

    def _line_count(self):
        """当前内容实际占用的行数（按换行符和自动换行折算）。"""
        self.text.update_idletasks()
        try:
            return int(self.text.count("1.0", "end", "displaylines")[0])
        except Exception:
            return int(self.text.index("end-1c").split(".")[0])

    def _fit(self):
        """按内容行数调整浮窗高度：行数增加向上生长，行数减少向下收缩。"""
        lines = min(max(self._line_count(), MIN_TEXT_LINES), MAX_TEXT_LINES)
        old_lines = int(self.text.cget("height"))
        if lines == old_lines:
            return
        self.text.config(height=lines)
        height = self._calc_height(lines)
        self._place(WINDOW_WIDTH, height)

    def _on_text_resize(self, _ev):
        # 窗口实际渲染尺寸可能和估算略有出入，用真实行高修正一次锚点
        if self._anchor_bottom is not None and self.root.winfo_ismapped():
            max_bottom = (
                self._work_rect[3] - 8
                if self._work_rect is not None
                else self.root.winfo_screenheight() - 8
            )
            self._anchor_bottom = min(
                self.root.winfo_rooty() + self.root.winfo_height(),
                max_bottom,
            )

    def is_visible(self):
        try:
            if self.root.winfo_ismapped():
                return True
            hwnd = self._root_hwnd()
            return bool(user32.IsWindowVisible(wintypes.HWND(hwnd)))
        except Exception:
            return False

    def show(self, mode):
        self._anchor_bottom = None
        self._anchor_x = None
        self._work_rect = None
        self.text.config(height=MIN_TEXT_LINES)
        self._place(WINDOW_WIDTH, self._calc_height(MIN_TEXT_LINES))
        self.root.update_idletasks()
        self._no_activate()
        try:
            hwnd = self._root_hwnd()
            user32.ShowWindow(wintypes.HWND(hwnd), SW_SHOWNOACTIVATE)
            user32.SetWindowPos(
                wintypes.HWND(hwnd),
                HWND_TOPMOST,
                0,
                0,
                0,
                0,
                SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE,
            )
        except Exception:
            self.root.deiconify()
        self.root.update_idletasks()

    def hide(self):
        self.root.withdraw()
        self._anchor_bottom = None
        self._anchor_x = None
        self._work_rect = None

    def set_status(self, text):
        self.status.config(text=text)

    def set_text(self, committed, live):
        prev_bottom = self._anchor_bottom
        self.text.config(state="normal")
        self.text.delete("1.0", "end")
        if committed:
            self.text.insert("end", committed, "polished")
        if live:
            self.text.insert("end", live, "live")
        self.text.config(state="disabled")
        self._fit()
        # 内容更新后钉住可见部分的末尾：始终看得到最新文字
        self.text.see("end")
        if prev_bottom is not None:
            self._anchor_bottom = prev_bottom

    def set_segments(self, segments, live):
        """按三态渲染有序分句（live 浅灰 #8A9199 / raw 蓝灰 #4A6572 / polished 纯黑 #1F1F1F）。"""
        prev_bottom = self._anchor_bottom
        self.text.config(state="normal")
        self.text.delete("1.0", "end")
        acc = ""
        for seg_text, seg_state in segments:
            s = (seg_text or "").strip()
            if not s:
                continue
            tag = "raw" if seg_state == "raw" else "polished"
            if acc and pipeline.needs_segment_space(acc, s):
                self.text.insert("end", " ", tag)
                acc += " " + s
            else:
                acc += s
            self.text.insert("end", s, tag)
        live_s = (live or "").strip()
        if live_s:
            if acc and pipeline.needs_segment_space(acc, live_s):
                self.text.insert("end", " ", "live")
            self.text.insert("end", live_s, "live")
        self.text.config(state="disabled")
        self._fit()
        self.text.see("end")
        if prev_bottom is not None:
            self._anchor_bottom = prev_bottom

    def quit(self):
        self.root.destroy()


_HOLD_IDLE = "IDLE"
_HOLD_ARMING = "ARMING"
_HOLD_RECORDING = "RECORDING"
_HOLD_RELEASE_GRACE = "RELEASE_GRACE"
_HOLD_FINISHING = "FINISHING"
_MODAL_EVENTS = frozenset({
    "quit_confirm", "choose_model", "choose_llm_model", "update_dialog", "update_check_dialog"
})


class Controller:
    def __init__(self, overlay, engine):
        self.overlay = overlay
        self.engine = engine
        self.pipe = None
        self.active = False
        self.hold = False
        self.finishing = False
        self.monitor_thread = None
        self.committed = ""
        self.committed_segs = {}
        self.live = ""
        self.last_seg = 0
        self._live_seg = 0
        self._speech_detected = False
        self._recognizing_shown = False
        self._polishing_wait = False
        self._polishing_wait_sid = 0
        self._polishing_char_count = 0
        self._delivered_sid = 0
        self._cancelled_sid = 0
        self._semantic_gen = 0
        self._hotwords_stamp = None
        self._prompt_stamp = None
        self._asr_hw_stamp = self._hotwords_file_stamp()
        self._last_hw_poll_t = 0.0
        self._start_hwnd = 0
        self.polisher = None
        self.ui_q = queue.Queue()
        self.on_finish = None
        self.notify = None
        self.on_state_change = None
        self.hook_started = False
        self.exit_requested = False
        self.tray = None
        self.quit_apply_update = True   # 退出确认框勾选项的最终值（默认沿用既有行为）
        self._model_load_failed = False
        self._model_switching = False
        self._model_switching_name = ""
        self._model_switch_gen = 0
        self._help_win = None
        self._bench_running = False
        self._bench_kind = None
        self._bench_in_center = False
        self._bench_center = None
        self._bench_center_last_tab = None
        self._pending_combo_llm = None
        self._bench_resume_semantic = False
        self._bench_win = None
        self._bench_result_win = None
        self._sem_bench_result_win = None
        self._bench_cancel_ev = None
        self._bench_bg = False
        self._hotkeys_win = None
        self._hotkeys_capture_handler = None
        self._quit_dialog_open = False
        self._choose_model_open = False
        self._choose_llm_open = False
        self._modal_msg_open = False
        self._calibrating_gain = False
        self._gain_cal_win = None
        self._gain_calibrator = None
        self._recording_custom_sample = False
        self._custom_voice_win = None
        self._custom_voice_recorder = None
        self._migrating_models = False
        self._migrator_win = None
        self._prompt_editor_win = None
        self._migrator_cancel_ev = None
        self._migrator_thread = None
        self._poll_scheduled = False
        self._state_lock = threading.RLock()
        self._pending_mode = None
        self._session_id = 0
        self._hold_state = _HOLD_IDLE
        self._hold_gen = 0
        self._hold_timer = None
        self._hold_phys_down = False
        self._hold_cancelled_until_up = False
        self._hold_rearm_pending = False
        self._phys_down_vks = set()
        self._grace_entered_at = 0.0
        self._toggle_trigger_latched = False
        self._capture_cb = None
        self._action_q = queue.Queue()
        self._action_stop = threading.Event()
        self._action_thread = None
        self._update_lock = threading.Lock()
        self._update_in_progress = False
        settings = hotkeys.load_hotkey_settings(load_config_dict(), log=log)
        self.hold_spec = settings["hold_spec"]
        self.toggle_spec = settings["toggle_spec"]
        self.hold_tap_ms = settings["hold_tap_ms"]
        self.hold_release_debounce_ms = settings["hold_release_debounce_ms"]
        self.hook = KeyboardHook(on_down=self._on_down, on_up=self._on_up)

    def hotkey_labels(self, lang=None):
        """返回当前 (按住热键显示名, 持续切换热键显示名)。"""
        cur_lang = lang or i18n.current_lang()
        with self._state_lock:
            hold_spec = self.hold_spec
            toggle_spec = self.toggle_spec
        return (
            hotkeys.format_hotkey(hold_spec, cur_lang),
            hotkeys.format_hotkey(toggle_spec, cur_lang),
        )

    def apply_hotkey_settings(self, hold_spec, toggle_spec, hold_tap_ms, hold_release_debounce_ms):
        """热重载内存中的双热键与防抖配置（须先通过合法性与冲突校验）。"""
        hotkeys.validate_hotkey_pair(hold_spec, toggle_spec)
        tap_ms, _ = hotkeys.clamp_debounce_ms(hold_tap_ms, hotkeys.DEFAULT_HOLD_TAP_MS)
        grace_ms, _ = hotkeys.clamp_debounce_ms(
            hold_release_debounce_ms, hotkeys.DEFAULT_HOLD_RELEASE_DEBOUNCE_MS
        )
        with self._state_lock:
            self._cancel_hold_timer_locked()
            self._hold_gen += 1
            self.hold_spec = hold_spec
            self.toggle_spec = toggle_spec
            self.hold_tap_ms = tap_ms
            self.hold_release_debounce_ms = grace_ms
            self._hold_phys_down = False
            self._hold_cancelled_until_up = False
            self._hold_rearm_pending = False
            self._phys_down_vks.clear()
            self._grace_entered_at = 0.0
            self._toggle_trigger_latched = False
            if not self.active:
                self._hold_state = _HOLD_IDLE

    def start_hook(self):
        """启动全局键盘钩子；失败时记录 Win32 错误码并弹托盘告警。"""
        ok = bool(self.hook.start())
        self.hook_started = ok
        if not ok:
            err = getattr(self.hook, "last_error", 0)
            log("keyboard hook start failed (winerror=%s)" % err)
            if self.notify:
                self.notify(i18n.t("notify_hook_failed") % err)
        return ok

    def _cancel_hold_timer_locked(self):
        timer = self._hold_timer
        self._hold_timer = None
        if timer is not None:
            try:
                timer.cancel()
            except Exception:
                pass

    def _start_hold_timer_locked(self, delay_ms, callback, gen):
        self._cancel_hold_timer_locked()
        timer = threading.Timer(max(delay_ms, 0) / 1000.0, callback, args=(gen,))
        timer.daemon = True
        self._hold_timer = timer
        timer.start()

    def _is_vk_down(self, vk):
        try:
            return bool(user32.GetAsyncKeyState(vk) & 0x8000)
        except Exception:
            return False

    def _active_modifiers(self):
        mods = set()
        for mvk in hotkeys.MOD_VKS:
            if self._is_vk_down(mvk):
                mods.add(mvk)
        return frozenset(mods)

    def _is_spec_vk_down_locked(self, spec, vk, exclude_vk=None):
        """判断热键组成键 vk 是否处于物理按下态（须持 _state_lock 调用）。

        Windows WH_KEYBOARD_LL 吞掉的按键不会置位 GetAsyncKeyState，因此被吞触发键
        必须以钩子维护的 _phys_down_vks 为准；未吞键（单修饰键或组合修饰键）则用
        GetAsyncKeyState 兜底（同时通过 exclude_vk 避开 WM_KEYUP 回调内键表更新滞后）。
        """
        if exclude_vk is not None and vk == exclude_vk:
            return False
        if spec.should_swallow() and vk == spec.trigger_vk:
            return vk in self._phys_down_vks
        return self._is_vk_down(vk)

    def _ready_notify_text(self, model_type, lang=None):
        """按实际启用的热键动态生成就绪通知文案，避免禁用态出现机械拼接。"""
        with self._state_lock:
            has_hold = self.hold_spec is not None
            has_toggle = self.toggle_spec is not None
        hold_lbl, toggle_lbl = self.hotkey_labels(lang)
        if has_hold:
            return i18n.t("notify_ready", hold=hold_lbl, model=model_type)
        if has_toggle:
            return i18n.t("notify_ready_toggle", toggle=toggle_lbl, model=model_type)
        return i18n.t("notify_ready_disabled", model=model_type)

    def _is_hold_spec_pressed(self, exclude_vk=None):
        with self._state_lock:
            spec = self.hold_spec
            if spec is None:
                return False
            return all(
                self._is_spec_vk_down_locked(spec, vk, exclude_vk=exclude_vk)
                for vk in spec.all_vks
            )

    def _any_hold_key_down_locked(self, exclude_vk=None):
        spec = self.hold_spec
        if spec is None:
            return False
        return any(
            self._is_spec_vk_down_locked(spec, vk, exclude_vk=exclude_vk)
            for vk in spec.all_vks
        )

    def _ensure_action_worker(self):
        with self._state_lock:
            if self._action_thread is not None and self._action_thread.is_alive():
                return
            self._action_stop.clear()
            self._action_thread = threading.Thread(
                target=self._action_loop, name="hotkey-action", daemon=True
            )
            self._action_thread.start()

    def _post_action(self, kind, *args):
        """把耗时的音频打开/停流动作投到工作线程，避免阻塞低级键盘钩子回调。"""
        self._ensure_action_worker()
        self._action_q.put((kind, args))

    def _action_loop(self):
        while not self._action_stop.is_set():
            try:
                item = self._action_q.get(timeout=0.2)
            except queue.Empty:
                continue
            if item is None or self._action_stop.is_set():
                break
            kind, args = item
            try:
                if kind == "start":
                    mode, use_audio = args
                    self.start(mode, use_audio=use_audio)
                elif kind == "finish":
                    (cancel,) = args
                    self.finish(cancel=cancel)
            except Exception as exc:
                log("hotkey action %s failed: %s" % (kind, exc))
                if kind == "start":
                    with self._state_lock:
                        if not self.active:
                            self._cancel_hold_timer_locked()
                            self._hold_state = _HOLD_IDLE
                    self.ui_q.put(("error", str(exc)))
            finally:
                if kind == "start":
                    with self._state_lock:
                        self._pending_mode = None

    def stop_worker(self):
        with self._state_lock:
            self._cancel_hold_timer_locked()
            self._hold_gen += 1
            self._phys_down_vks.clear()
            self._capture_cb = None
        self._action_stop.set()
        self._action_q.put(None)
        with self._state_lock:
            thread = self._action_thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=1.0)

    # ---------- 键盘钩子与五态防抖机 ----------

    def _on_hold_arm_timeout(self, gen):
        should_start = False
        with self._state_lock:
            if (
                self._hold_state != _HOLD_ARMING
                or self._hold_gen != gen
                or not self._hold_phys_down
                or self._hold_cancelled_until_up
            ):
                return
            self._hold_timer = None
            if self.active or self._pending_mode is not None:
                self._hold_state = _HOLD_IDLE
                return
            self._hold_state = _HOLD_RECORDING
            self._pending_mode = "hold"
            should_start = True
        if should_start:
            self._post_action("start", "hold", True)

    def _on_hold_grace_timeout(self, gen):
        should_finish = False
        with self._state_lock:
            if self._hold_state != _HOLD_RELEASE_GRACE or self._hold_gen != gen:
                return
            self._hold_timer = None
            should_finish = (
                (self.active and self.hold and not self.finishing)
                or self._pending_mode == "hold"
            )
            self._hold_state = _HOLD_FINISHING if should_finish else _HOLD_IDLE
        if should_finish:
            self._post_action("finish", False)

    def _handle_hold_release_locked(self):
        """统一按住模式松手入口（由 _on_up 与 _monitor_hold_release 共用）。返回待投递动作或 None。"""
        if self._hold_state == _HOLD_ARMING:
            self._cancel_hold_timer_locked()
            self._hold_gen += 1
            self._hold_state = _HOLD_IDLE
            return None
        if self._hold_state == _HOLD_RECORDING:
            if self.hold_release_debounce_ms <= 0:
                self._cancel_hold_timer_locked()
                self._hold_gen += 1
                self._hold_state = _HOLD_FINISHING
                return ("finish", False)
            self._hold_gen += 1
            gen = self._hold_gen
            self._hold_state = _HOLD_RELEASE_GRACE
            self._grace_entered_at = time.monotonic()
            self._start_hold_timer_locked(
                self.hold_release_debounce_ms, self._on_hold_grace_timeout, gen
            )
            return None
        if self._hold_state == _HOLD_IDLE and (
            (self.active and self.hold and not self.finishing)
            or self._pending_mode == "hold"
        ):
            if self.hold_release_debounce_ms <= 0:
                self._hold_state = _HOLD_FINISHING
                return ("finish", False)
            self._hold_gen += 1
            gen = self._hold_gen
            self._hold_state = _HOLD_RELEASE_GRACE
            self._grace_entered_at = time.monotonic()
            self._start_hold_timer_locked(
                self.hold_release_debounce_ms, self._on_hold_grace_timeout, gen
            )
        return None

    def _on_down(self, vk, injected):
        if injected:
            return False
        dprint(f"[hook] down vk={vk:#x}")
        active_mods = self._active_modifiers()

        # 录键态：暂停全部录音与取消触发，仅封送物理按键给设置窗
        with self._state_lock:
            cap_cb = self._capture_cb
        if cap_cb is not None:
            try:
                cap_cb("down", vk, active_mods)
            except Exception:
                pass
            return vk not in hotkeys.MOD_VKS

        action = None
        swallow = False
        with self._state_lock:
            self._phys_down_vks.add(vk)
            if self._calibrating_gain or self._recording_custom_sample or self._migrating_models:
                return False
            hold_spec = self.hold_spec
            toggle_spec = self.toggle_spec

            # ① Esc 全局最高优先级：任意非空闲态（含语义收尾等待期）立即取消全部定时并同步取消；
            # 仅当按住热键此刻仍物理按着时才置锁存，避免宽限/收尾期（键已抬起）误锁下一次全新按住
            if vk == VK_ESCAPE:
                has_session = (
                    self.active
                    or self._pending_mode is not None
                    or self._hold_state != _HOLD_IDLE
                    or self._polishing_wait
                )
                if has_session:
                    self._cancel_hold_timer_locked()
                    self._hold_gen += 1
                    hold_vks = hold_spec.all_vks if hold_spec is not None else frozenset()
                    any_hold_down = self._hold_phys_down or bool(
                        self._phys_down_vks & hold_vks
                    )
                    if any_hold_down:
                        self._hold_cancelled_until_up = True
                    self._hold_rearm_pending = False
                    was_live = self.active or self._pending_mode is not None or self._polishing_wait
                    self._hold_state = _HOLD_IDLE
                    if was_live:
                        action = ("finish", True)
                    swallow = True

            # ② 单修饰按住热键在 ARMING 期内叠按其他任意键（如右 Ctrl+C）：撤回起录并原样透传
            if (
                not swallow
                and hold_spec is not None
                and self._hold_state == _HOLD_ARMING
                and hold_spec.is_single_mod
                and vk != hold_spec.trigger_vk
            ):
                self._cancel_hold_timer_locked()
                self._hold_gen += 1
                self._hold_state = _HOLD_IDLE
                self._hold_cancelled_until_up = True
                self._hold_rearm_pending = False

            # ③ 按住说话热键匹配（含 RELEASE_GRACE 宽限内续录与 FINISHING 快速双击意向）
            if not swallow and hold_spec is not None and (
                hold_spec.matches_down(vk, active_mods)
                or (
                    self._hold_state == _HOLD_RELEASE_GRACE
                    and hold_spec.matches_repress_down(
                        vk,
                        active_mods,
                        lambda k: self._is_spec_vk_down_locked(hold_spec, k),
                    )
                )
            ):
                # 绝不吞任何修饰键，仅在触发键自身被配置为吞键时返回 True
                swallow = (
                    hold_spec.should_swallow()
                    and vk == hold_spec.trigger_vk
                    and vk not in hotkeys.MOD_VKS
                )
                if self._hold_cancelled_until_up:
                    pass
                elif self._hold_state == _HOLD_RELEASE_GRACE:
                    self._cancel_hold_timer_locked()
                    self._hold_gen += 1
                    self._hold_phys_down = True
                    self._hold_state = _HOLD_RECORDING
                elif self._hold_phys_down:
                    pass
                elif self.finishing or self._polishing_wait:
                    # 收尾识别/语义整理期间任何按键或松手均不打断当前处理，仅记录按住续录意向
                    self._hold_phys_down = True
                    self._hold_rearm_pending = True
                elif (
                    self._hold_state == _HOLD_IDLE
                    and not self.active
                    and not self.finishing
                    and not self._polishing_wait
                    and self._pending_mode is None
                ):
                    self._hold_phys_down = True
                    self._hold_gen += 1
                    gen = self._hold_gen
                    if self.hold_tap_ms <= 0:
                        self._hold_state = _HOLD_RECORDING
                        self._pending_mode = "hold"
                        action = ("start", "hold", True)
                    else:
                        self._hold_state = _HOLD_ARMING
                        self._start_hold_timer_locked(
                            self.hold_tap_ms, self._on_hold_arm_timeout, gen
                        )

            # ④ 持续模式切换热键（精确修饰键集合匹配 + 抬起锁存，收尾/整理期吞键保护不打断且不泄漏切输入法）
            elif not swallow and toggle_spec is not None and toggle_spec.matches_down(vk, active_mods):
                if self._toggle_trigger_latched:
                    swallow = True
                elif self.finishing or self._polishing_wait:
                    self._toggle_trigger_latched = True
                    swallow = True
                else:
                    if self.active and not self.hold and not self.finishing:
                        self._toggle_trigger_latched = True
                        action = ("finish", False)
                        swallow = True
                    elif (
                        not self.active
                        and not self.finishing
                        and not self._polishing_wait
                        and self._pending_mode is None
                        and self._hold_state == _HOLD_IDLE
                    ):
                        self._toggle_trigger_latched = True
                        self._pending_mode = "cont"
                        action = ("start", "cont", True)
                        swallow = True

        if action is not None:
            self._post_action(*action)
        return swallow

    def _on_up(self, vk, injected):
        if injected:
            return False
        dprint(f"[hook] up vk={vk:#x}")

        with self._state_lock:
            self._phys_down_vks.discard(vk)
            cap_cb = self._capture_cb
        if cap_cb is not None:
            try:
                cap_cb("up", vk, self._active_modifiers())
            except Exception:
                pass
            return False

        action = None
        with self._state_lock:
            if self.toggle_spec is not None and vk == self.toggle_spec.trigger_vk:
                self._toggle_trigger_latched = False

            if self.hold_spec is not None and vk in self.hold_spec.all_vks:
                self._hold_phys_down = False
                self._hold_rearm_pending = False
                if self._hold_cancelled_until_up:
                    # 排除正在抬起的 vk 自身，避开 WH_KEYBOARD_LL WM_KEYUP 内 GetAsyncKeyState 滞后
                    if not self._any_hold_key_down_locked(exclude_vk=vk):
                        self._hold_cancelled_until_up = False
                else:
                    action = self._handle_hold_release_locked()

        if action is not None:
            self._post_action(*action)
        return False

    # ---------- 会话控制 ----------

    def start(self, mode, use_audio=True):
        dprint(f"[ctrl] start mode={mode}")
        switching_busy = False
        start_hwnd = _get_foreground_hwnd()
        with self._state_lock:
            if self._model_switching:
                if mode == "hold" and not self.active:
                    self._cancel_hold_timer_locked()
                    self._hold_state = _HOLD_IDLE
                switching_busy = True
            elif (
                self.active
                or self.engine is None
                or self._polishing_wait
                or self._calibrating_gain
                or self._recording_custom_sample
                or self._migrating_models
            ):
                if mode == "hold" and not self.active:
                    self._cancel_hold_timer_locked()
                    self._hold_state = _HOLD_IDLE
                return
            else:
                self._session_id += 1
                sid = self._session_id
                self._start_hwnd = start_hwnd
                pipe = Pipeline(self.engine, self.ui_q, session_id=sid)
        if switching_busy:
            if self.notify:
                self.notify(i18n.t("notify_model_switching_busy"))
            return
        self._sync_polisher_hotwords()
        if not pipe.start(mode, use_audio=use_audio):
            with self._state_lock:
                if mode == "hold" and self._session_id == sid and not self.active:
                    self._cancel_hold_timer_locked()
                    self._hold_state = _HOLD_IDLE
            return
        with self._state_lock:
            if self.active or self._session_id != sid:
                pipe.finish(cancel=True)
                return
            self.pipe = pipe
            self.active = True
            self.hold = mode == "hold"
            self.finishing = False
            self.committed = ""
            self.committed_segs = {}
            self.live = ""
            self.last_seg = 0
            self._live_seg = 0
            self._speech_detected = False
            self._recognizing_shown = False
            self._polishing_wait = False
            self._polishing_wait_sid = 0
            if mode == "hold" and self._hold_state == _HOLD_IDLE:
                self._hold_state = _HOLD_RECORDING
        self._set_recording(True)
        self.ui_q.put(("session", sid, ("show_ui", mode)))
        if mode == "hold" and use_audio:
            self.monitor_thread = threading.Thread(
                target=self._monitor_hold_release, args=(sid,), daemon=True
            )
            self.monitor_thread.start()

    def _is_hold_session_running(self, sid):
        with self._state_lock:
            return (
                self.active and self.hold and not self.finishing
                and self._session_id == sid
            )

    def _on_monitor_release(self, sid):
        action = None
        with self._state_lock:
            if (
                not self.active
                or not self.hold
                or self.finishing
                or self._session_id != sid
            ):
                return
            if self._hold_state == _HOLD_RECORDING:
                self._hold_phys_down = False
                action = self._handle_hold_release_locked()
        if action is not None:
            self._post_action(*action)

    def _on_monitor_repress(self, sid):
        with self._state_lock:
            if (
                not self.active
                or not self.hold
                or self.finishing
                or self._session_id != sid
                or self._hold_cancelled_until_up
            ):
                return
            if self._hold_state == _HOLD_RELEASE_GRACE:
                # 刚入宽限前 30ms 内跳过监控回弹，避开 WM_KEYUP 尚未返回前 GetAsyncKeyState 瞬时滞后
                if time.monotonic() - self._grace_entered_at < 0.03:
                    return
                self._cancel_hold_timer_locked()
                self._hold_gen += 1
                self._hold_phys_down = True
                self._hold_state = _HOLD_RECORDING

    def _monitor_hold_release(self, sid):
        """真机兜底监控线程：检测到抬起后统一走 RELEASE_GRACE，并存活至会话进入 FINISHING 或结束。"""
        time.sleep(0.05)
        while self._is_hold_session_running(sid):
            pressed = self._is_hold_spec_pressed()
            if not pressed:
                self._on_monitor_release(sid)
            else:
                self._on_monitor_repress(sid)
            time.sleep(0.01)

    def finish(self, cancel=False):
        polisher_to_cancel = None
        pipe = None
        cancel_sid = None
        was_polishing = False
        with self._state_lock:
            if cancel:
                has_live = self.active or self.pipe is not None or self._polishing_wait
                if not has_live:
                    if self._hold_state != _HOLD_IDLE:
                        self._cancel_hold_timer_locked()
                        self._hold_gen += 1
                        self._hold_state = _HOLD_IDLE
                    return
                was_polishing = bool(self._polishing_wait)
                cancel_sid = self._polishing_wait_sid if was_polishing and self._polishing_wait_sid else self._session_id
                self._cancelled_sid = cancel_sid
                self._cancel_hold_timer_locked()
                self._hold_gen += 1
                self._hold_state = _HOLD_IDLE
                pipe = self.pipe
                polisher_to_cancel = self.polisher
                self.active = False
                self.hold = False
                self.finishing = False
                self._polishing_wait = False
                self._polishing_wait_sid = 0
                self._polishing_char_count = 0
                self.pipe = None
            else:
                if not self.active or self.pipe is None:
                    return
                if self.finishing:
                    return
                pipe = self.pipe
                self._cancel_hold_timer_locked()
                self.finishing = True
                is_hold_mode = bool(self.hold)
                grace_ms = int(self.hold_release_debounce_ms)
                if self.hold:
                    self._hold_state = _HOLD_FINISHING
        if cancel:
            if polisher_to_cancel is not None:
                polisher_to_cancel.cancel_session(cancel_sid)
            if pipe is not None:
                pipe.finish(cancel=True)
            if was_polishing:
                # 无论 polisher 是否为 None 或 pipe 早已发送 finish，均补投取消收尾确保浮窗立即复位
                self.ui_q.put(("session", cancel_sid, ("polish_finish", True)))
        else:
            # 持续模式或按住宽限 <150ms 时补足非阻塞尾音排空，防止 WASAPI 硬件缓冲最后 ~100ms 尾音被掐断
            base_drain = float(getattr(pipeline, "DEFAULT_FINISH_TAIL_DRAIN_SECONDS", 0.15))
            if is_hold_mode:
                drain_s = max(0.0, base_drain - max(0, grace_ms) / 1000.0)
            else:
                drain_s = base_drain
            try:
                pipe.finish(cancel=False, tail_drain_s=drain_s)
            except TypeError:
                pipe.finish(cancel=False)

    # ---------- 事件处理 ----------

    def _reset_session_ui(self, expected_sid=None, defer_rearm=False):
        """收尾复位当前会话状态与浮窗；若新会话已切换则跳过，避免误清活跃会话。

        defer_rearm=True 时返回是否需要续录（由调用方在 type_text 完成后再投递 start，
        避免新会话浮窗与上一段 Ctrl+V 粘贴并发重叠）。
        """
        rearm = False
        with self._state_lock:
            if expected_sid is not None and self._session_id != expected_sid:
                return False
            self._cancel_hold_timer_locked()
            self.active = False
            self.hold = False
            self.finishing = False
            self.committed = ""
            self.committed_segs = {}
            self.live = ""
            self.last_seg = 0
            self._live_seg = 0
            self._speech_detected = False
            self._recognizing_shown = False
            self._polishing_wait = False
            self._polishing_wait_sid = 0
            self._polishing_char_count = 0
            self._start_hwnd = 0
            self.pipe = None
            if (
                self._hold_rearm_pending
                and self._hold_phys_down
                and not self._hold_cancelled_until_up
                and self._pending_mode is None
            ):
                self._hold_rearm_pending = False
                self._hold_state = _HOLD_RECORDING
                self._pending_mode = "hold"
                rearm = True
            elif self._hold_state in (_HOLD_RECORDING, _HOLD_RELEASE_GRACE, _HOLD_FINISHING):
                self._hold_state = _HOLD_IDLE
        try:
            self.overlay.hide()
        except Exception:
            pass
        try:
            self._set_recording(False)
        except Exception:
            pass
        if rearm and not defer_rearm:
            self._post_action("start", "hold", True)
        return rearm if defer_rearm else True

    def _schedule_poll(self):
        if self.exit_requested or self._poll_scheduled:
            return
        self._poll_scheduled = True
        try:
            self.overlay.root.after(40, self.poll)
        except Exception:
            self._poll_scheduled = False

    def poll(self):
        self._poll_scheduled = False
        try:
            while True:
                ev = self.ui_q.get_nowait()
                ev_kind = ev[0] if ev else None
                if ev_kind in _MODAL_EVENTS:
                    # 模态弹窗会进入嵌套 wait_window 事件循环；提前续约 poll 避免队列冻结
                    self._schedule_poll()
                try:
                    self._handle(ev)
                except Exception as exc:
                    if ev and ev[0] == "session" and len(ev) >= 3 and ev[2]:
                        ev_sid = ev[1]
                        inner_kind = ev[2][0]
                    else:
                        ev_sid = None
                        inner_kind = ev[0] if ev else None
                    log("ui event handler failed (%r): %s" % (inner_kind, exc))
                    if inner_kind in ("finish", "polish_finish", "error"):
                        self._reset_session_ui(expected_sid=ev_sid)
                if ev_kind in _MODAL_EVENTS:
                    break
        except queue.Empty:
            pass
        finally:
            self._maybe_auto_reload_asr_hotwords()
            self._schedule_poll()

    def _maybe_auto_reload_asr_hotwords(self):
        """当活跃 ASR 模型原生支持热词且 hotwords.txt 发生改动时，在完全空闲期自动后台重载生效。"""
        now = time.monotonic()
        if now - getattr(self, "_last_hw_poll_t", 0.0) < 2.0:
            return
        self._last_hw_poll_t = now
        if self.exit_requested:
            return
        eng = getattr(self, "engine", None)
        if eng is None or not pipeline.model_supports_native_hotwords(getattr(eng, "model_type", "")):
            return
        stamp = self._hotwords_file_stamp()
        if stamp == getattr(self, "_asr_hw_stamp", None):
            return
        if (
            self._is_dictation_busy()
            or self._is_mic_dialog_busy()
            or getattr(self, "_model_switching", False)
            or getattr(self, "_bench_running", False)
            or getattr(self, "_migrating_models", False)
        ):
            return
        self._asr_hw_stamp = stamp
        new_terms = tuple(pipeline.load_hotwords())
        old_terms = tuple(getattr(eng, "hotwords", ()) or ())
        if new_terms == old_terms:
            return
        mdir = getattr(eng, "model_dir", "") or ""
        if not mdir or not os.path.isdir(mdir):
            return
        log("hotwords file updated for native ASR (%s): %d -> %d term(s); reloading in background" % (
            eng.model_type, len(old_terms), len(new_terms),
        ))
        if self.notify:
            self.notify(i18n.t("notify_hotwords_asr_reloading"))
        self._switch_model_dir(mdir)

    def _listening_status_text(self, mode, speech_detected=False):
        hold_lbl, toggle_lbl = self.hotkey_labels()
        if mode == "hold":
            key = "status_listening_hold_speech" if speech_detected else "status_listening_hold"
            return i18n.t(key, hold=hold_lbl)
        key = "status_listening_cont_speech" if speech_detected else "status_listening_cont"
        return i18n.t(key, toggle=toggle_lbl)

    @staticmethod
    def _polishing_status_text(char_count=0):
        n = int(char_count or 0)
        if n > 0:
            return i18n.t("status_polishing_chars") % n
        return i18n.t("status_polishing")

    def _joined_committed_text(self):
        if self.committed_segs:
            return pipeline.join_segments(
                [self.committed_segs[k]["text"] for k in sorted(self.committed_segs)]
            )
        return self.committed

    def _render_overlay_text(self):
        self.committed = self._joined_committed_text()
        live_disp = (self.live or "").strip()
        if self.committed_segs and hasattr(self.overlay, "set_segments"):
            ordered = [
                (self.committed_segs[k]["text"], self.committed_segs[k]["state"])
                for k in sorted(self.committed_segs)
            ]
            self.overlay.set_segments(ordered, live_disp)
            return
        if live_disp and pipeline.needs_segment_space(self.committed, live_disp):
            live_disp = " " + live_disp
        self.overlay.set_text(self.committed, live_disp)

    def _semantic_enabled_and_ready(self):
        return (
            bool(getattr(pipeline, "SEMANTIC_POLISH", False))
            and self.polisher is not None
            and self.polisher.is_ready()
        )

    def _hotwords_file_stamp(self):
        p = pipeline.hotwords_path()
        try:
            st = os.stat(p)
            return (True, st.st_mtime_ns, st.st_size)
        except OSError:
            return (False, 0, 0)

    def _sync_polisher_hotwords(self, force=False):
        """按 hotwords.txt 与 semantic_prompt.txt 的 mtime_ns 双戳轻量热刷新 LLM 提示词与词表（未变时 100% 命中 KV 缓存）。"""
        pol = getattr(self, "polisher", None)
        if pol is None:
            return
        hw_stamp = self._hotwords_file_stamp()
        p_stamp = semantic_mod.prompt_file_stamp()
        if not force and hw_stamp == self._hotwords_stamp and p_stamp == getattr(self, "_prompt_stamp", None):
            return
        self._hotwords_stamp = hw_stamp
        self._prompt_stamp = p_stamp
        entries = pipeline.load_hotword_entries()
        pcfg = semantic_mod.load_active_prompt_config(log=log)
        pol.update_prompt_and_hotwords(
            entries,
            system_prompt=pcfg["system_prompt"],
            few_shot_turns=pcfg["few_shot_turns"],
        )
        eng = getattr(self, "engine", None)
        asr_native = bool(eng is not None and pipeline.model_supports_native_hotwords(getattr(eng, "model_type", "")))
        log(
            "semantic prompt & hotwords synced to LLM: prompt=%s(%d chars, %d few_shots), hotwords=%d (asr_native=%s, llm_active=True)"
            % (
                pcfg.get("source", "default"),
                len(pcfg.get("system_prompt") or ""),
                len(pcfg.get("few_shot_turns") or ()),
                len(entries),
                asr_native,
            )
        )

    def _build_polisher(self, gen):
        def _on_polish_result(sid, seg_id, text, status):
            self.ui_q.put(("session", sid, ("polish", seg_id, text, status)))

        def _on_degrade(reason):
            self.ui_q.put(("semantic_degraded", gen, reason))

        self._hotwords_stamp = self._hotwords_file_stamp()
        self._prompt_stamp = semantic_mod.prompt_file_stamp()
        entries = pipeline.load_hotword_entries()
        pcfg = semantic_mod.load_active_prompt_config(log=log)
        eng = getattr(self, "engine", None)
        asr_native = bool(eng is not None and pipeline.model_supports_native_hotwords(getattr(eng, "model_type", "")))
        log(
            "LLM polisher initialized: prompt=%s(%d chars, %d few_shots), hotwords=%d (asr_native=%s)"
            % (
                pcfg.get("source", "default"),
                len(pcfg.get("system_prompt") or ""),
                len(pcfg.get("few_shot_turns") or ()),
                len(entries),
                asr_native,
            )
        )
        return semantic_mod.SemanticPolisher(
            base_dir=pipeline.BASE_DIR,
            llm_dir=self._llm_models_dir(),
            server_path=pipeline.SEMANTIC_SERVER_PATH,
            model_path=pipeline.SEMANTIC_MODEL_PATH,
            threads=pipeline.SEMANTIC_THREADS,
            n_gpu_layers=getattr(pipeline, "SEMANTIC_N_GPU_LAYERS", 0),
            seg_timeout=pipeline.SEMANTIC_SEG_TIMEOUT,
            finish_timeout=pipeline.SEMANTIC_FINISH_TIMEOUT,
            hotwords=entries,
            system_prompt=pcfg["system_prompt"],
            few_shot_turns=pcfg["few_shot_turns"],
            on_result=_on_polish_result,
            on_degrade=_on_degrade,
            log=log,
        )

    def init_semantic_if_enabled(self):
        """启动期若配置开启了离线语义整理，校验资产并后台异步预热（不阻断纯 ASR）。"""
        if not bool(getattr(pipeline, "SEMANTIC_POLISH", False)):
            return False
        assets = semantic_mod.find_llm_assets(
            pipeline.BASE_DIR,
            pipeline.SEMANTIC_SERVER_PATH,
            pipeline.SEMANTIC_MODEL_PATH,
            llm_dir=self._llm_models_dir(),
        )
        if not assets["ok"]:
            log("semantic_polish enabled in config but llm-modules assets missing: %s" % assets["missing"])
            try:
                save_config_dict({"semantic_polish": False})
                load_config()
            except Exception:
                pass
            if self.tray is not None and hasattr(self.tray, "refresh"):
                self.tray.refresh()
            if self.notify:
                self.notify(
                    i18n.t("notify_semantic_missing_assets")
                    % (assets["llm_dir"], ", ".join(assets["missing"]))
                )
            return False
        self._semantic_gen += 1
        gen = self._semantic_gen
        self.polisher = self._build_polisher(gen)
        return self.polisher.start_warmup(
            on_ready=lambda g=gen: self.ui_q.put(("semantic_ready", g)),
            on_fail=lambda err, g=gen: self.ui_q.put(("semantic_degraded", g, err)),
        )

    def shutdown_semantic(self):
        self._semantic_gen += 1
        pol = self.polisher
        self.polisher = None
        if pol is not None:
            try:
                pol.shutdown()
            except Exception:
                pass

    def _show_modal_box(self, box_fn, title, message):
        """安全弹出同步 messagebox：防重入堆叠、显式传 parent、退出守卫并在阻塞前续约 poll 事件泵。"""
        if getattr(self, "exit_requested", False) or getattr(self, "_modal_msg_open", False):
            return
        self._modal_msg_open = True
        try:
            # 同步模态窗会进入嵌套 Win32 消息循环；必须提前续约 poll 避免主事件队列冻结
            self._schedule_poll()
            try:
                box_fn(title, message, parent=self.overlay.root)
            except TypeError:
                box_fn(title, message)
            except tk.TclError:
                pass
        finally:
            self._modal_msg_open = False

    def _is_dictation_busy(self):
        with self._state_lock:
            return bool(
                self.active
                or self._pending_mode is not None
                or self._hold_state != _HOLD_IDLE
                or self._polishing_wait
            )

    def _is_calibrating_gain(self):
        lock = getattr(self, "_state_lock", None)
        if lock is not None:
            with lock:
                return bool(getattr(self, "_calibrating_gain", False))
        return bool(getattr(self, "_calibrating_gain", False))

    def _is_recording_custom_voice(self):
        lock = getattr(self, "_state_lock", None)
        if lock is not None:
            with lock:
                return bool(getattr(self, "_recording_custom_sample", False))
        return bool(getattr(self, "_recording_custom_sample", False))

    def _is_mic_dialog_busy(self):
        lock = getattr(self, "_state_lock", None)
        if lock is not None:
            with lock:
                return bool(
                    getattr(self, "_calibrating_gain", False)
                    or getattr(self, "_recording_custom_sample", False)
                )
        return bool(
            getattr(self, "_calibrating_gain", False)
            or getattr(self, "_recording_custom_sample", False)
        )

    def _mic_dialog_busy_key(self):
        if self._is_recording_custom_voice():
            return "notify_busy_custom_voice"
        return "notify_busy_calibrating"

    @staticmethod
    def _format_sem_reasons(reasons):
        """把 semantic_bench 的内部状态码翻译为面向非技术用户的双语人话短语。"""
        out = []
        for raw in (reasons or []):
            r = str(raw or "")
            if r == "reasoning_leak":
                out.append(i18n.t("sem_reason_reasoning_leak"))
            elif r == "think_tag_leak":
                out.append(i18n.t("sem_reason_think_tag_leak"))
            elif r == "transcript_tag_leak":
                out.append(i18n.t("sem_reason_transcript_tag_leak"))
            elif r == "empty_output":
                out.append(i18n.t("sem_reason_empty_output"))
            elif r == "code_block":
                out.append(i18n.t("sem_reason_code_block"))
            elif r == "chat_prefix":
                out.append(i18n.t("sem_reason_chat_prefix"))
            elif r == "missing_question_mark":
                out.append(i18n.t("sem_reason_missing_qmark"))
            elif r == "missing_multiline_list":
                out.append(i18n.t("sem_reason_missing_list"))
            elif r.startswith("length_bloat:") and ">" in r:
                a, b = r.split(":", 1)[1].split(">", 1)
                out.append(i18n.t("sem_reason_length_bloat") % (a, b))
            elif r.startswith("length_drop:") and "<" in r:
                a, b = r.split(":", 1)[1].split("<", 1)
                out.append(i18n.t("sem_reason_length_drop") % (a, b))
            elif r.startswith("missing:"):
                out.append(i18n.t("sem_reason_missing") % r.split(":", 1)[1])
            elif r.startswith("forbidden:"):
                out.append(i18n.t("sem_reason_forbidden") % r.split(":", 1)[1])
            elif r.startswith("exc:"):
                out.append(i18n.t("sem_reason_exc") % r.split(":", 1)[1][:60])
            elif r:
                out.append(r)
        return out

    def _toggle_semantic_polish(self):
        if self._is_dictation_busy():
            if self.notify:
                self.notify(i18n.t("notify_busy_recording"))
            if self.tray is not None and hasattr(self.tray, "refresh"):
                self.tray.refresh()
            return
        if self._is_mic_dialog_busy():
            if self.notify:
                self.notify(i18n.t(self._mic_dialog_busy_key()))
            if self.tray is not None and hasattr(self.tray, "refresh"):
                self.tray.refresh()
            return
        if getattr(self, "_model_switching", False):
            if self.notify:
                self.notify(i18n.t("notify_model_switching_busy"))
            if self.tray is not None and hasattr(self.tray, "refresh"):
                self.tray.refresh()
            return
        if self._bench_running:
            if self.notify:
                self.notify(i18n.t("notify_busy_benchmark"))
            if self.tray is not None and hasattr(self.tray, "refresh"):
                self.tray.refresh()
            return
        if getattr(self, "_migrating_models", False):
            if self.notify:
                self.notify(i18n.t("notify_busy_migrating"))
            if self.tray is not None and hasattr(self.tray, "refresh"):
                self.tray.refresh()
            return
        cfg = load_config_dict()
        want_on = not bool(cfg.get("semantic_polish", False))
        if not want_on:
            try:
                save_config_dict({"semantic_polish": False})
                load_config()
            except Exception as exc:
                log("save semantic_polish off failed: %s" % exc)
            self.shutdown_semantic()
            if self.notify:
                self.notify(i18n.t("notify_semantic_off"))
            if self.tray is not None and hasattr(self.tray, "refresh"):
                self.tray.refresh()
            bc = getattr(self, "_bench_center", None)
            if bc is not None and bc.exists():
                bc.refresh_active_badges()
            return

        # 开启前先校验 llm-modules 资产是否齐全，缺失则拦截勾选并给出清晰安装指引
        assets = semantic_mod.find_llm_assets(
            pipeline.BASE_DIR,
            pipeline.SEMANTIC_SERVER_PATH,
            pipeline.SEMANTIC_MODEL_PATH,
            llm_dir=self._llm_models_dir(),
        )
        if not assets["ok"]:
            if self.notify:
                self.notify(
                    i18n.t("notify_semantic_missing_assets")
                    % (assets["llm_dir"], ", ".join(assets["missing"]))
                )
            if self.tray is not None and hasattr(self.tray, "refresh"):
                self.tray.refresh()
            return
        try:
            save_config_dict({"semantic_polish": True})
            load_config()
        except Exception as exc:
            log("save semantic_polish on failed: %s" % exc)
            if self.notify:
                self.notify(i18n.t("notify_semantic_failed") % exc)
            if self.tray is not None and hasattr(self.tray, "refresh"):
                self.tray.refresh()
            return
        self.shutdown_semantic()
        gen = self._semantic_gen
        self.polisher = self._build_polisher(gen)
        if self.notify:
            self.notify(i18n.t("notify_semantic_warming"))
        if self.tray is not None and hasattr(self.tray, "refresh"):
            self.tray.refresh()
        bc = getattr(self, "_bench_center", None)
        if bc is not None and bc.exists():
            bc.refresh_active_badges()
        self.polisher.start_warmup(
            on_ready=lambda g=gen: self.ui_q.put(("semantic_ready", g)),
            on_fail=lambda err, g=gen: self.ui_q.put(("semantic_degraded", g, err)),
        )

    def _on_semantic_degraded(self, gen, reason):
        if gen is not None and gen != self._semantic_gen:
            log("drop stale semantic_degraded event (gen=%s cur=%s)" % (gen, self._semantic_gen))
            return
        if not bool(getattr(pipeline, "SEMANTIC_POLISH", False)) and self.polisher is None:
            return
        log("semantic polish auto-disabled: %s" % reason)
        try:
            save_config_dict({"semantic_polish": False})
            load_config()
        except Exception:
            pass
        self.shutdown_semantic()
        if self.tray is not None and hasattr(self.tray, "refresh"):
            self.tray.refresh()
        if self.notify:
            self.notify(i18n.t("notify_semantic_degraded") % reason)

    def _deliver_final_text(self, ev_sid, cancel):
        with self._state_lock:
            if ev_sid is not None:
                if self._session_id != ev_sid or self._delivered_sid == ev_sid:
                    return
                if ev_sid == self._cancelled_sid:
                    cancel = True
                self._delivered_sid = ev_sid
            if self.exit_requested:
                cancel = True
            start_hwnd = self._start_hwnd
        text = "" if cancel else pipeline.join_segments([self._joined_committed_text(), self.live])
        # 先隐藏浮窗复位状态，再做焦点窗口核对并决定自动粘贴或仅复制剪贴板；
        # 若存在快速双击续录意向，须等粘贴完成后再起录避免与 Ctrl+V 并发
        should_rearm = self._reset_session_ui(expected_sid=ev_sid, defer_rearm=True)
        try:
            if text:
                cur_hwnd = _get_foreground_hwnd()
                # start_hwnd 非 0 时，无论切至其他窗口还是切到无前景窗口（0）均跳过自动粘贴防误贴
                focus_changed = bool(start_hwnd and cur_hwnd != start_hwnd)
                if focus_changed:
                    log("foreground window changed (%s -> %s); copying to clipboard without auto-paste" % (start_hwnd, cur_hwnd))
                    if copy_text_only(text):
                        if self.notify:
                            self.notify(i18n.t("notify_focus_changed_copied"))
                    elif self.notify:
                        self.notify(i18n.t("notify_paste_failed"))
                else:
                    if not type_text(text) and self.notify:
                        self.notify(i18n.t("notify_paste_failed"))
            if self.on_finish is not None:
                cb = self.on_finish
                self.on_finish = None
                cb(text)
        finally:
            if should_rearm:
                do_start = False
                with self._state_lock:
                    if (
                        self._hold_phys_down
                        and self._hold_state in (_HOLD_RECORDING, _HOLD_RELEASE_GRACE)
                        and self._pending_mode == "hold"
                        and not self._hold_cancelled_until_up
                    ):
                        do_start = True
                    else:
                        if self._pending_mode == "hold":
                            self._pending_mode = None
                        if not self.active:
                            self._hold_state = _HOLD_IDLE
                if do_start:
                    self._post_action("start", "hold", True)

    def _handle(self, ev):
        kind = ev[0]
        ev_sid = None
        if kind == "session":
            _, sid, inner = ev
            with self._state_lock:
                cur_sid = self._session_id
            if sid != cur_sid:
                dprint(f"[ui] drop stale session event {inner[0]} sid={sid} cur={cur_sid}")
                return
            ev_sid = sid
            ev = inner
            kind = ev[0]
        dprint(f"[ui] event {kind}")
        if kind == "show_ui":
            mode = ev[1]
            self._speech_detected = False
            self._recognizing_shown = False
            self._polishing_wait = False
            self._polishing_wait_sid = 0
            self._polishing_char_count = 0
            if not self._start_hwnd:
                self._start_hwnd = _get_foreground_hwnd()
            self.overlay.show(mode)
            self.overlay.set_status(self._listening_status_text(mode, speech_detected=False))
            self.overlay.set_text("", "")
        elif kind == "refresh_status_lang":
            with self._state_lock:
                is_active = self.active
                is_hold = self.hold
                is_polishing = self._polishing_wait
                pol_chars = self._polishing_char_count
            if (is_active or is_polishing) and getattr(self.overlay, "is_visible", lambda: False)():
                if is_polishing:
                    self.overlay.set_status(self._polishing_status_text(pol_chars))
                elif self._recognizing_shown:
                    self.overlay.set_status(i18n.t("status_recognizing"))
                else:
                    self.overlay.set_status(
                        self._listening_status_text(
                            "hold" if is_hold else "cont",
                            speech_detected=self._speech_detected,
                        )
                    )
        elif kind == "speech_detected":
            self._speech_detected = True
            with self._state_lock:
                is_active = self.active
                is_hold = self.hold
                is_finishing = self.finishing
            if is_active and not is_finishing and not self._recognizing_shown:
                self.overlay.set_status(
                    self._listening_status_text("hold" if is_hold else "cont", speech_detected=True)
                )
        elif kind == "recognizing":
            self._recognizing_shown = True
            with self._state_lock:
                is_active = self.active
            if is_active:
                self.overlay.set_status(i18n.t("status_recognizing"))
        elif kind == "clear_live":
            self.live = ""
            self._live_seg = 0
            self._render_overlay_text()
        elif kind == "status":
            self.overlay.set_status(ev[1])
        elif kind == "live":
            _, seg_id, text = ev
            if seg_id > self.last_seg:
                # 防止新段刚开口时的空串预览提前闪空上一段尚未定稿的预览文字
                if not text and self.live and self._live_seg > self.last_seg and seg_id > self._live_seg:
                    return
                self._live_seg = seg_id
                self.live = text
                self._render_overlay_text()
        elif kind == "commit":
            _, seg_id, text = ev
            if seg_id > self.last_seg:
                self.last_seg = seg_id
                use_sem = self._semantic_enabled_and_ready()
                seg_clean = (text or "").strip()
                if seg_clean:
                    # 录音期间只做实时呈现，不按 0.7s 碎片逐段拆送 LLM；待收尾时整段全局统一整理
                    self.committed_segs[seg_id] = {
                        "raw": seg_clean,
                        "text": seg_clean,
                        "state": "raw" if use_sem else "polished",
                    }
                if self._live_seg <= seg_id:
                    self.live = ""
                    self._live_seg = 0
                self._render_overlay_text()
                with self._state_lock:
                    is_still_listening = self.active and not self.finishing
                    is_hold = self.hold
                if is_still_listening and not self.live and not self._recognizing_shown:
                    self._speech_detected = False
                    self.overlay.set_status(
                        self._listening_status_text("hold" if is_hold else "cont", speech_detected=False)
                    )
        elif kind == "polish":
            with self._state_lock:
                if ev_sid is not None and (ev_sid == self._delivered_sid or ev_sid == self._cancelled_sid):
                    return
            _, seg_id, polished_text, _status = ev
            if seg_id == 0:
                prev_raw = pipeline.join_segments([self._joined_committed_text(), self.live])
                cleaned = (polished_text or prev_raw).strip() or prev_raw
                self.committed_segs = {
                    0: {"raw": prev_raw, "text": cleaned, "state": "polished"}
                }
                self.live = ""
                self._live_seg = 0
                self._render_overlay_text()
            else:
                entry = self.committed_segs.get(seg_id)
                if entry is not None:
                    entry["text"] = (polished_text or entry["raw"]).strip() or entry["raw"]
                    entry["state"] = "polished"
                    self._render_overlay_text()
        elif kind == "polish_finish":
            cancel = bool(ev[1])
            with self._state_lock:
                self._polishing_wait = False
                self._polishing_wait_sid = 0
                self._polishing_char_count = 0
            self._deliver_final_text(ev_sid, cancel=cancel)
        elif kind == "error":
            pol_to_cancel = None
            with self._state_lock:
                if ev_sid is not None and self._session_id != ev_sid:
                    return
                err_sid = ev_sid if ev_sid is not None else self._session_id
                self._cancel_hold_timer_locked()
                self._hold_state = _HOLD_IDLE
                self.active = False
                self.hold = False
                self.finishing = False
                self._polishing_wait = False
                self._polishing_wait_sid = 0
                self._polishing_char_count = 0
                self._start_hwnd = 0
                self.committed = ""
                self.committed_segs = {}
                self.live = ""
                self.pipe = None
                pol_to_cancel = self.polisher
            if pol_to_cancel is not None:
                pol_to_cancel.cancel_session(err_sid)
            was_visible = getattr(self.overlay, "is_visible", lambda: True)()
            if not was_visible:
                try:
                    self.overlay.show("error")
                except Exception:
                    pass
                if self.notify:
                    try:
                        self.notify(ev[1])
                    except Exception:
                        pass
            self.overlay.set_status(i18n.t("status_error_prefix") + ev[1])
            self.overlay.set_text("", "")

            def _hide_if_same():
                with self._state_lock:
                    same = self._session_id == err_sid and not self.active
                if same:
                    try:
                        self.overlay.hide()
                    except Exception:
                        pass

            self.overlay.root.after(2500, _hide_if_same)
            self._set_recording(False)
        elif kind == "finish":
            cancel = bool(ev[1])
            sid_cur = ev_sid if ev_sid is not None else self._session_id
            with self._state_lock:
                if self.exit_requested or (ev_sid is not None and ev_sid == self._cancelled_sid):
                    cancel = True
            if cancel:
                if self.polisher is not None:
                    self.polisher.cancel_session(sid_cur)
                self._deliver_final_text(ev_sid, cancel=True)
                return

            full_raw = pipeline.join_segments([self._joined_committed_text(), self.live])
            if (
                full_raw
                and self._semantic_enabled_and_ready()
                and self.polisher is not None
            ):
                # 整段合并统一送 LLM 全局整理（解决 0.7s 切碎导致孤立「额」、前后不联想与列表割裂问题）
                pol = self.polisher
                should_wait = False
                if pol.has_pending(sid_cur):
                    should_wait = True
                else:
                    with self._state_lock:
                        still_valid = (
                            not self.exit_requested
                            and (ev_sid is None or ev_sid != self._cancelled_sid)
                        )
                    if still_valid and pol.submit(sid_cur, 0, full_raw):
                        should_wait = True
                if should_wait:
                    aborted_mid = False
                    char_cnt = len(full_raw)
                    with self._state_lock:
                        if self.exit_requested or (ev_sid is not None and ev_sid == self._cancelled_sid):
                            aborted_mid = True
                        else:
                            self._polishing_wait = True
                            self._polishing_wait_sid = sid_cur
                            self._polishing_char_count = char_cnt
                    if aborted_mid:
                        pol.cancel_session(sid_cur)
                        self._deliver_final_text(ev_sid, cancel=True)
                        return
                    try:
                        self.overlay.set_status(self._polishing_status_text(char_cnt))
                    except Exception:
                        pass
                    pol.finish_session(
                        sid_cur,
                        lambda s, was_cancelled: self.ui_q.put(("session", s, ("polish_finish", was_cancelled))),
                    )
                    return
            self._deliver_final_text(ev_sid, cancel=False)
        elif kind == "mic_gain_changed":
            win_cal = getattr(self, "_gain_cal_win", None)
            if win_cal is not None:
                try:
                    st_cal = getattr(win_cal, "_cal_state", None)
                    if win_cal.winfo_exists() and st_cal and not st_cal["calibrator"].is_running():
                        st_cal["status_var"].set(
                            i18n.t("mic_cal_status_idle") % Tray._format_gain_db(ev[1])
                        )
                except Exception:
                    pass
            bc = getattr(self, "_bench_center", None)
            if bc is not None and bc.exists():
                bc.refresh_active_badges()
        elif kind == "open_mic_gain_wizard":
            self._open_mic_gain_wizard()
        elif kind == "open_custom_voice_dialog":
            self._open_custom_voice_dialog()
        elif kind == "open_bench_center":
            self.open_bench_center(initial_tab=ev[1] if len(ev) > 1 else None)
        elif kind == "open_model_migrator":
            self.open_model_migrator()
        elif kind == "migration_scan_done":
            win_obj = ev[1]
            if win_obj is not None and win_obj.exists():
                win_obj._apply_scan_results()
        elif kind == "migration_progress":
            win_obj = ev[1]
            if win_obj is not None and win_obj.exists():
                win_obj._apply_progress(ev[2])
        elif kind == "migration_done":
            self._on_migration_done(ev[1], ev[2], ev[3], ev[4], ev[5], ev[6])
        elif kind == "select_asr_language":
            self._select_asr_language(ev[1])
        elif kind == "toggle_semantic":
            self._toggle_semantic_polish()
        elif kind == "semantic_ready":
            gen = ev[1] if len(ev) > 1 else None
            if (gen is None or gen == self._semantic_gen) and bool(getattr(pipeline, "SEMANTIC_POLISH", False)):
                if self.notify:
                    self.notify(i18n.t("notify_semantic_ready"))
                if self.tray is not None and hasattr(self.tray, "refresh"):
                    self.tray.refresh()
                bc = getattr(self, "_bench_center", None)
                if bc is not None and bc.exists():
                    bc.refresh_active_badges()
        elif kind == "semantic_degraded":
            if len(ev) >= 3:
                self._on_semantic_degraded(ev[1], ev[2])
            else:
                self._on_semantic_degraded(None, ev[1])
            bc = getattr(self, "_bench_center", None)
            if bc is not None and bc.exists():
                bc.refresh_active_badges()
        elif kind == "choose_model":
            self._choose_model_dir()
        elif kind == "select_model":
            self._switch_model_dir(ev[1])
        elif kind == "refresh_models":
            self._refresh_models()
        elif kind == "open_asr_dir":
            self._open_asr_dir()
        elif kind == "select_llm_model":
            self._select_llm_model(ev[1], auto_enable=False)
        elif kind == "refresh_llm_models":
            self._refresh_llm_models()
        elif kind == "choose_llm_model":
            self._choose_llm_model()
        elif kind == "open_llm_dir":
            self._open_llm_dir()
        elif kind == "edit_semantic_prompt":
            self.open_prompt_editor()
        elif kind == "refresh_prompt_editor_lang":
            self._refresh_prompt_editor_lang()
        elif kind == "edit_hotwords":
            self._edit_hotwords()
        elif kind == "model_switch_done":
            self._on_model_switch_done(ev[1], ev[2], ev[3], ev[4])
        elif kind == "open_hotkeys":
            self._open_hotkeys_dialog()
        elif kind == "hotkey_capture":
            handler = self._hotkeys_capture_handler
            if handler is not None:
                handler(ev[1], ev[2], ev[3])
        elif kind == "rebuild_tray":
            if self.tray is not None and hasattr(self.tray, "refresh"):
                self.tray.refresh()
        elif kind == "update_found":
            # 状态已由 check_update 发布；这里只需重建菜单让"下载并更新"亮起来。
            if self.tray is not None and hasattr(self.tray, "refresh"):
                self.tray.refresh()
            self.notify(i18n.t("update_new") % (ev[1], VERSION))
        elif kind == "update_status":
            self.notify(ev[1])
        elif kind == "update_dialog":
            self._run_update_dialog(ev[1])
        elif kind == "update_message":
            self.notify(ev[1])
        elif kind == "update_check_dialog":
            self._show_update_check_dialog(ev[1], ev[2], ev[3])
        elif kind == "update_checked":
            if self.tray is not None and hasattr(self.tray, "refresh"):
                self.tray.refresh()
        elif kind == "help":
            self._show_help_dialog()
        elif kind == "copy_model_prompt":
            self._copy_model_prompt()
        elif kind == "benchmark_start":
            self._start_benchmark()
        elif kind == "semantic_benchmark_start":
            self._start_semantic_benchmark()
        elif kind == "benchmark_progress":
            self._bench_progress(ev[1], ev[2])
        elif kind == "benchmark_detail":
            self._bench_detail_progress(ev[1])
        elif kind == "benchmark_done":
            self._bench_done(ev[1])
        elif kind == "asr_hotword_benchmark_done":
            self._asr_hotword_bench_done(ev[1])
        elif kind == "semantic_benchmark_done":
            self._semantic_bench_done(ev[1])
        elif kind == "combo_benchmark_done":
            self._combo_bench_done(ev[1])
        elif kind == "quit_confirm":
            self._confirm_quit()
        elif kind == "exit":
            self.exit_requested = True
            self.overlay.root.quit()

    def _show_update_check_dialog(self, title, message, kind, _retries=0):
        """在唯一 Tk 主线程展示检查更新结果/限频兜底窗；听写或收尾忙态时单句柄去重延后 300ms 防抢焦点。"""
        if getattr(self, "exit_requested", False):
            return
        prev_after = getattr(self, "_update_check_dialog_after", None)
        if prev_after is not None and getattr(self, "overlay", None) is not None:
            try:
                self.overlay.root.after_cancel(prev_after)
            except Exception:
                pass
            self._update_check_dialog_after = None
        if self._is_dictation_busy():
            if _retries < 100 and getattr(self, "overlay", None) is not None:
                try:
                    self._update_check_dialog_after = self.overlay.root.after(
                        300,
                        lambda: self._show_update_check_dialog(title, message, kind, _retries + 1),
                    )
                except Exception:
                    self._update_check_dialog_after = None
            return
        box_fn = messagebox.showwarning if kind == "error" else messagebox.showinfo
        self._show_modal_box(box_fn, title, message)

    def _run_update_dialog(self, latest):
        """统一更新弹窗（模板 update_ui）：进度 → 已完成 → 立即更新/稍后更新。"""
        if not getattr(sys, "frozen", False):
            log("update skipped: non-frozen runtime")
            return
        with self._state_lock:
            if getattr(self, "_migrating_models", False):
                if self.notify:
                    self.notify(i18n.t("notify_busy_migrating"))
                return
            with self._update_lock:
                if self._update_in_progress:
                    log("update dialog already in progress; ignoring re-entry")
                    return
                self._update_in_progress = True
        try:
            repo = update_repo()
            if not repo:
                self.notify(i18n.t("update_no_repo"))
                return

            def download(progress):
                download_and_prepare(latest, RUN_DIR, UPDATE_DIR, log=log,
                                     repo=repo, progress=progress)
                return pending_cmd()

            try:
                decision = update_ui.run_download_dialog(
                    download, lang=i18n.current_lang(), app_name=APP_NAME,
                    parent=self.overlay.root, log=log, icon=_update_dialog_icon())
            except Exception as exc:  # noqa: BLE001
                log("update dialog failed: %s" % exc)
                self.notify(i18n.t("update_download_fail") % exc)
                return
            if decision == "apply":
                if not pending_cmd():
                    log("update: apply requested but no pending script exists")
                    return
                self.quit_apply_update = True
                self.exit_requested = True
                self.overlay.root.quit()
            elif decision == "later":
                if not pending_cmd():
                    log("update: dialog closed without pending script")
                    return
                self.quit_apply_update = True
                log("update: user chose later; applies on next exit")
                self.notify(i18n.t("update_ready_restart"))
        finally:
            with self._update_lock:
                self._update_in_progress = False

    def _show_help_dialog(self):
        existing = getattr(self, "_help_win", None)
        if existing is not None:
            try:
                if existing.winfo_exists():
                    existing.deiconify()
                    existing.lift()
                    existing.focus_force()
                    return
            except Exception:
                pass
            self._help_win = None

        hold_lbl, toggle_lbl = self.hotkey_labels()
        top = tk.Toplevel(self.overlay.root)
        top.title(i18n.t("help_title"))
        top.geometry("680x560")
        self._help_win = top

        body_frame = tk.Frame(top)
        body_frame.pack(fill="both", expand=True, padx=10, pady=(10, 4))
        sb = ttk.Scrollbar(body_frame, orient="vertical")
        txt = tk.Text(
            body_frame, wrap="word", font=("Microsoft YaHei", 10),
            bd=0, highlightthickness=0, insertwidth=0, yscrollcommand=sb.set,
        )
        sb.config(command=txt.yview)
        sb.pack(side="right", fill="y")
        txt.pack(side="left", fill="both", expand=True)
        txt.insert("1.0", i18n.t("help_body", hold=hold_lbl, toggle=toggle_lbl))
        txt.config(state="disabled")

        def _close(_ev=None):
            self._help_win = None
            try:
                top.destroy()
            except Exception:
                pass

        top.protocol("WM_DELETE_WINDOW", _close)
        top.bind("<Escape>", _close)
        top.bind("<Destroy>", lambda ev: setattr(self, "_help_win", None) if ev.widget is top else None)
        top.update_idletasks()
        sw, sh = top.winfo_screenwidth(), top.winfo_screenheight()
        top.geometry("+%d+%d" % ((sw - 680) // 2, max(40, (sh - 560) // 3)))
        btn = tk.Button(top, text=i18n.t("help_close"), command=_close, width=12)
        btn.pack(pady=(0, 10))
        try:
            top.focus_force()
        except Exception:
            pass

    def close_gain_calibration(self):
        """安全停止并关闭麦克风增益校准窗（应用退出或取消时调用，绝不遗留录音流句柄）。"""
        cal = getattr(self, "_gain_calibrator", None)
        self._gain_calibrator = None
        if cal is not None:
            try:
                cal.stop()
            except Exception:
                pass
        with self._state_lock:
            self._calibrating_gain = False
        win = getattr(self, "_gain_cal_win", None)
        self._gain_cal_win = None
        if win is not None:
            try:
                st = getattr(win, "_cal_state", None)
                if st and st.get("cancel_timers"):
                    st["cancel_timers"]()
                if win.winfo_exists():
                    win.destroy()
            except Exception:
                pass

    def _open_mic_gain_wizard(self, calibrator_factory=None):
        """隐私零录音麦克风增益自动校准向导（仅实时统计音量电平，绝不录音或落盘）。"""
        existing = getattr(self, "_gain_cal_win", None)
        if existing is not None:
            try:
                if existing.winfo_exists():
                    existing.deiconify()
                    existing.lift()
                    existing.focus_force()
                    return
            except Exception:
                pass
            self._gain_cal_win = None

        if self._is_dictation_busy():
            if self.notify:
                self.notify(i18n.t("notify_busy_recording"))
            return
        if self._is_recording_custom_voice():
            if self.notify:
                self.notify(i18n.t("notify_busy_custom_voice"))
            return
        if self._bench_running:
            if self.notify:
                self.notify(i18n.t("notify_busy_benchmark"))
            return
        if getattr(self, "_model_switching", False):
            if self.notify:
                self.notify(i18n.t("notify_model_switching_busy"))
            return
        if getattr(self, "_migrating_models", False):
            if self.notify:
                self.notify(i18n.t("notify_busy_migrating"))
            return

        with self._state_lock:
            self._calibrating_gain = True

        try:
            calibrator = calibrator_factory() if calibrator_factory is not None else pipeline.MicGainCalibrator()
            self._gain_calibrator = calibrator

            win = tk.Toplevel(self.overlay.root)
            win.title(i18n.t("mic_cal_title"))
            win.resizable(False, False)
            self._gain_cal_win = win
        except Exception:
            self._gain_calibrator = None
            self._gain_cal_win = None
            with self._state_lock:
                self._calibrating_gain = False
            raise

        timers = {"meter": None, "auto_stop": None}

        def _cancel_timers():
            for k in ("meter", "auto_stop"):
                tid = timers.get(k)
                timers[k] = None
                if tid is not None:
                    try:
                        win.after_cancel(tid)
                    except Exception:
                        pass

        body = tk.Frame(win)
        body.pack(fill="x", padx=16, pady=(14, 10))

        tk.Label(
            body, text=i18n.t("mic_cal_intro"), font=("Microsoft YaHei", 9),
            fg="#3C4856", justify="left", anchor="w", wraplength=428,
        ).pack(fill="x", pady=(0, 8))

        sample_frame = tk.Frame(body, bg="#F4F6F9", bd=1, relief="solid")
        sample_frame.pack(fill="x", pady=(0, 10))
        tk.Label(
            sample_frame, text=i18n.t("mic_cal_sample_text"),
            font=("Microsoft YaHei", 11, "bold"),
            bg="#F4F6F9", fg="#1F2937", justify="left", anchor="w",
            wraplength=404, padx=12, pady=10,
        ).pack(fill="x")

        meter_row = tk.Frame(body)
        meter_row.pack(fill="x", pady=(0, 8))
        tk.Label(
            meter_row, text=i18n.t("mic_cal_meter_label"), font=("Microsoft YaHei", 9),
            fg="#5F6B76", anchor="w",
        ).pack(side="left", padx=(0, 8))
        meter = ttk.Progressbar(meter_row, orient="horizontal", mode="determinate", maximum=100)
        meter.pack(side="left", fill="x", expand=True)
        meter["value"] = 0

        cur_db = int(getattr(pipeline, "MIC_GAIN_DB", 0))
        status_var = tk.StringVar(value=i18n.t("mic_cal_status_idle") % Tray._format_gain_db(cur_db))
        status_lbl = tk.Label(
            body, textvariable=status_var, font=("Microsoft YaHei", 9),
            fg="#1F3A5F", justify="left", anchor="nw", wraplength=428, height=2,
        )
        status_lbl.pack(fill="x")

        ttk.Separator(win, orient="horizontal").pack(fill="x", padx=16)

        btn_bar = tk.Frame(win)
        btn_bar.pack(fill="x", padx=16, pady=(10, 12))

        def _poll_meter():
            timers["meter"] = None
            if not calibrator.is_running():
                return
            try:
                if not win.winfo_exists():
                    return
                meter["value"] = int(round(calibrator.current_level() * 100))
                timers["meter"] = win.after(40, _poll_meter)
            except Exception:
                pass

        def _finish_capture(auto_timeout=False):
            _cancel_timers()
            res = calibrator.stop_and_recommend()
            try:
                meter["value"] = 0
                action_btn.config(text=i18n.t("mic_cal_btn_start"))
            except Exception:
                pass
            if not res.get("ok"):
                status_lbl.config(fg="#B91C1C")
                status_var.set(i18n.t("mic_cal_status_too_quiet"))
                return
            rec_db = int(res["recommended_db"])
            try:
                save_config_dict({"mic_gain_db": rec_db})
            except Exception as exc:
                log("save calibrated mic_gain_db failed: %s" % exc)
                status_lbl.config(fg="#B91C1C")
                status_var.set(i18n.t("notify_gain_save_failed") % exc)
                return
            set_mic_gain_db(rec_db)
            db_str = Tray._format_gain_db(rec_db)
            status_lbl.config(fg="#0F766E")
            key = "mic_cal_status_done_timeout" if auto_timeout else "mic_cal_status_done"
            status_var.set(i18n.t(key) % db_str)
            if self.tray is not None and hasattr(self.tray, "refresh"):
                self.tray.refresh()
            if self.notify:
                self.notify(i18n.t("notify_mic_gain_calibrated") % db_str)

        def _toggle_capture():
            if calibrator.is_running():
                _finish_capture(auto_timeout=False)
                return
            ok_start, err = calibrator.start()
            if not ok_start:
                status_lbl.config(fg="#B91C1C")
                err_txt = i18n.t("err_mic_open") if err == "mic_open_failed" else i18n.t("err_mic_start", e=err)
                status_var.set(err_txt)
                return
            status_lbl.config(fg="#1F3A5F")
            status_var.set(i18n.t("mic_cal_status_listening"))
            action_btn.config(text=i18n.t("mic_cal_btn_stop"))
            _cancel_timers()
            timers["meter"] = win.after(40, _poll_meter)
            # 15 秒自动停麦上限，避免用户点击开始后走开导致麦克风常开
            timers["auto_stop"] = win.after(15000, lambda: _finish_capture(auto_timeout=True))

        def _close(_ev=None):
            _cancel_timers()
            try:
                calibrator.stop()
            except Exception:
                pass
            if self._gain_calibrator is calibrator:
                self._gain_calibrator = None
            with self._state_lock:
                self._calibrating_gain = False
            if self._gain_cal_win is win:
                self._gain_cal_win = None
            try:
                if win.winfo_exists():
                    win.destroy()
            except Exception:
                pass

        close_btn = tk.Button(btn_bar, text=i18n.t("help_close"), command=_close, padx=12, pady=3)
        close_btn.pack(side="right")
        action_btn = tk.Button(btn_bar, text=i18n.t("mic_cal_btn_start"), command=_toggle_capture, padx=14, pady=3)
        action_btn.pack(side="right", padx=(0, 8))

        win.protocol("WM_DELETE_WINDOW", _close)
        win.bind("<Escape>", _close)
        win.bind("<Destroy>", lambda ev: _close() if ev.widget is win else None)

        win.update_idletasks()
        win_w = 460
        req_h = max(win.winfo_reqheight(), 200)
        sw, sh = win.winfo_screenwidth(), win.winfo_screenheight()
        win.geometry("%dx%d+%d+%d" % (win_w, req_h, max(20, (sw - win_w) // 2), max(40, (sh - req_h) // 3)))

        win._cal_state = {
            "calibrator": calibrator,
            "meter": meter,
            "status_var": status_var,
            "action_btn": action_btn,
            "close_btn": close_btn,
            "toggle_capture": _toggle_capture,
            "finish_capture": _finish_capture,
            "cancel_timers": _cancel_timers,
            "close": _close,
            "req_height": req_h,
        }

    def close_custom_voice_recorder(self):
        """安全停止并关闭个人真声评测样本录制窗（应用退出或取消时释放麦克风与互斥锁）。"""
        rec = getattr(self, "_custom_voice_recorder", None)
        self._custom_voice_recorder = None
        if rec is not None:
            try:
                rec.stop()
            except Exception:
                pass
        with self._state_lock:
            self._recording_custom_sample = False
        win = getattr(self, "_custom_voice_win", None)
        self._custom_voice_win = None
        if win is not None:
            try:
                st = getattr(win, "_voice_state", None)
                if st and st.get("cancel_timers"):
                    st["cancel_timers"]()
                if win.winfo_exists():
                    win.destroy()
            except Exception:
                pass

    def _open_custom_voice_dialog(self, recorder_factory=None, custom_dir=None):
        """单实例个人真声样本录制窗：显式本地落盘隐私提示、开始/结束录音、一键清空与重测联动。"""
        existing = getattr(self, "_custom_voice_win", None)
        if existing is not None:
            try:
                if existing.winfo_exists():
                    existing.deiconify()
                    existing.lift()
                    existing.focus_force()
                    return
            except Exception:
                pass
            self._custom_voice_win = None

        if self._is_dictation_busy():
            if self.notify:
                self.notify(i18n.t("notify_busy_recording"))
            return
        if self._is_calibrating_gain():
            if self.notify:
                self.notify(i18n.t("notify_busy_calibrating"))
            return
        if self._bench_running:
            if self.notify:
                self.notify(i18n.t("notify_busy_benchmark"))
            return
        if getattr(self, "_model_switching", False):
            if self.notify:
                self.notify(i18n.t("notify_model_switching_busy"))
            return
        if getattr(self, "_migrating_models", False):
            if self.notify:
                self.notify(i18n.t("notify_busy_migrating"))
            return

        with self._state_lock:
            self._recording_custom_sample = True

        cdir = Path(custom_dir) if custom_dir is not None else bench_suite.default_custom_bench_dir()
        try:
            recorder = recorder_factory() if recorder_factory is not None else pipeline.CustomVoiceRecorder()
            self._custom_voice_recorder = recorder
            win = tk.Toplevel(self.overlay.root)
            win.title(i18n.t("custom_voice_title"))
            win.resizable(False, False)
            self._custom_voice_win = win
        except Exception:
            self._custom_voice_recorder = None
            self._custom_voice_win = None
            with self._state_lock:
                self._recording_custom_sample = False
            raise

        timers = {"meter": None, "auto_stop": None}

        def _cancel_timers():
            for k in ("meter", "auto_stop"):
                tid = timers.get(k)
                timers[k] = None
                if tid is not None:
                    try:
                        win.after_cancel(tid)
                    except Exception:
                        pass

        body = tk.Frame(win)
        body.pack(fill="x", padx=16, pady=(12, 8))

        # 显式琥珀色本地录音隐私提示条（与零录音麦克风增益校准严格区隔）
        banner = tk.Frame(body, bg="#FEF3C7", bd=1, relief="solid")
        banner.pack(fill="x", pady=(0, 10))
        banner_lbl = tk.Label(
            banner,
            text=i18n.t("custom_voice_privacy_banner") % str(cdir),
            font=("Microsoft YaHei", 9),
            bg="#FEF3C7", fg="#92400E",
            justify="left", anchor="w", wraplength=472, padx=10, pady=8,
        )
        banner_lbl.pack(fill="x")

        tk.Label(
            body, text=i18n.t("custom_voice_ref_label"),
            font=("Microsoft YaHei", 9, "bold"), fg="#1F2937", anchor="w",
        ).pack(fill="x", pady=(0, 4))

        ref_txt = tk.Text(
            body, height=3, width=54, wrap="word",
            font=("Microsoft YaHei", 10), bg="#FFFFFF", fg="#1F1F1F",
            bd=1, relief="solid",
        )
        ref_txt.pack(fill="x", pady=(0, 10))
        ref_txt.insert("1.0", i18n.t("custom_voice_default_ref"))

        meter_row = tk.Frame(body)
        meter_row.pack(fill="x", pady=(0, 6))
        tk.Label(
            meter_row, text=i18n.t("custom_voice_meter_label"),
            font=("Microsoft YaHei", 9), fg="#5F6B76", anchor="w",
        ).pack(side="left", padx=(0, 8))
        meter = ttk.Progressbar(meter_row, orient="horizontal", mode="determinate", maximum=100)
        meter.pack(side="left", fill="x", expand=True)
        meter["value"] = 0
        dur_var = tk.StringVar(value="0.0s / 30s")
        tk.Label(
            meter_row, textvariable=dur_var, font=("Microsoft YaHei", 9),
            fg="#5F6B76", width=11, anchor="e",
        ).pack(side="right", padx=(8, 0))

        count_var = tk.StringVar(value="")
        cur_gain_txt = Tray._format_gain_db(int(getattr(pipeline, "MIC_GAIN_DB", 0)))
        status_var = tk.StringVar(value=i18n.t("custom_voice_status_idle") % cur_gain_txt)

        def _refresh_count():
            cnt = bench_suite.count_custom_bench_samples(custom_dir=cdir)
            count_var.set(i18n.t("custom_voice_count_fmt") % cnt)
            try:
                clear_btn.config(state="normal" if cnt > 0 else "disabled")
            except Exception:
                pass
            return cnt

        tk.Label(
            body, textvariable=count_var, font=("Microsoft YaHei", 9, "bold"),
            fg="#0F766E", anchor="w",
        ).pack(fill="x", pady=(0, 4))

        status_lbl = tk.Label(
            body, textvariable=status_var, font=("Microsoft YaHei", 9),
            fg="#1F3A5F", justify="left", anchor="nw", wraplength=490, height=2,
        )
        status_lbl.pack(fill="x")

        ttk.Separator(win, orient="horizontal").pack(fill="x", padx=16)

        btn_bar = tk.Frame(win)
        btn_bar.pack(fill="x", padx=16, pady=(10, 12))

        def _poll_meter():
            timers["meter"] = None
            if not recorder.is_running():
                return
            try:
                if not win.winfo_exists():
                    return
                meter["value"] = int(round(recorder.current_level() * 100))
                dur_var.set("%.1fs / 30s" % recorder.elapsed_seconds())
                if recorder.is_capped():
                    _finish_record(auto_timeout=True)
                    return
                timers["meter"] = win.after(40, _poll_meter)
            except Exception:
                pass

        def _finish_record(auto_timeout=False):
            _cancel_timers()
            samples, dur = recorder.stop_and_get_samples()
            try:
                meter["value"] = 0
                dur_var.set("%.1fs / 30s" % dur)
                rec_btn.config(text=i18n.t("custom_voice_btn_start"))
                ref_txt.config(state="normal")
            except Exception:
                pass
            ref_val = ref_txt.get("1.0", "end").strip()
            if not ref_val:
                status_lbl.config(fg="#B91C1C")
                status_var.set(i18n.t("custom_voice_err_empty_ref"))
                return
            try:
                saved_path, saved_dur = bench_suite.save_custom_bench_sample(samples, ref_val, custom_dir=cdir)
            except ValueError:
                status_lbl.config(fg="#B91C1C")
                status_var.set(i18n.t("custom_voice_err_too_short"))
                return
            except Exception as exc:
                log("save custom voice sample failed: %s" % exc)
                status_lbl.config(fg="#B91C1C")
                status_var.set(i18n.t("custom_voice_err_save") % exc)
                return
            cnt = _refresh_count()
            status_lbl.config(fg="#0F766E")
            key = "custom_voice_status_saved_timeout" if auto_timeout else "custom_voice_status_saved"
            status_var.set(i18n.t(key) % (Path(saved_path).name, saved_dur, cnt))

        def _toggle_record():
            if recorder.is_running():
                _finish_record(auto_timeout=False)
                return
            if not ref_txt.get("1.0", "end").strip():
                status_lbl.config(fg="#B91C1C")
                status_var.set(i18n.t("custom_voice_err_empty_ref"))
                return
            ok_s, err = recorder.start()
            if not ok_s:
                status_lbl.config(fg="#B91C1C")
                err_txt = i18n.t("err_mic_open") if err == "mic_open_failed" else i18n.t("err_mic_start", e=err)
                status_var.set(err_txt)
                return
            ref_txt.config(state="disabled")
            status_lbl.config(fg="#1F3A5F")
            status_var.set(i18n.t("custom_voice_status_recording"))
            rec_btn.config(text=i18n.t("custom_voice_btn_stop"))
            _cancel_timers()
            timers["meter"] = win.after(40, _poll_meter)
            timers["auto_stop"] = win.after(30500, lambda: _finish_record(auto_timeout=True))

        def _open_dir():
            self._open_folder_safe(str(cdir))

        def _clear_all(confirm=True):
            if recorder.is_running():
                recorder.stop()
                _cancel_timers()
                try:
                    meter["value"] = 0
                    rec_btn.config(text=i18n.t("custom_voice_btn_start"))
                    ref_txt.config(state="normal")
                except Exception:
                    pass
            cnt = bench_suite.count_custom_bench_samples(custom_dir=cdir)
            if cnt <= 0:
                return
            if confirm:
                try:
                    go = messagebox.askyesno(
                        i18n.t("custom_voice_title"),
                        i18n.t("custom_voice_clear_confirm") % cnt,
                        parent=win,
                    )
                except Exception:
                    go = True
                if not go:
                    return
            removed = bench_suite.clear_custom_bench_samples(custom_dir=cdir)
            _refresh_count()
            status_lbl.config(fg="#1F3A5F")
            status_var.set(i18n.t("custom_voice_status_cleared") % removed)

        def _close(_ev=None):
            _cancel_timers()
            try:
                recorder.stop()
            except Exception:
                pass
            if self._custom_voice_recorder is recorder:
                self._custom_voice_recorder = None
            with self._state_lock:
                self._recording_custom_sample = False
            if self._custom_voice_win is win:
                self._custom_voice_win = None
            try:
                if win.winfo_exists():
                    win.destroy()
            except Exception:
                pass

        def _rerun_benchmark():
            # 必须先停止录制并释放麦克风互斥锁再启动测速，避免 _bench_precheck 自拦截
            _close()
            self._start_benchmark()

        open_btn = tk.Button(btn_bar, text=i18n.t("custom_voice_btn_open_dir"), command=_open_dir, padx=8, pady=3)
        open_btn.pack(side="left")
        clear_btn = tk.Button(btn_bar, text=i18n.t("custom_voice_btn_clear"), command=_clear_all, padx=8, pady=3)
        clear_btn.pack(side="left", padx=(6, 0))

        close_btn = tk.Button(btn_bar, text=i18n.t("help_close"), command=_close, padx=10, pady=3)
        close_btn.pack(side="right")
        rerun_btn = tk.Button(btn_bar, text=i18n.t("custom_voice_btn_rerun"), command=_rerun_benchmark, padx=10, pady=3)
        rerun_btn.pack(side="right", padx=(0, 6))
        rec_btn = tk.Button(btn_bar, text=i18n.t("custom_voice_btn_start"), command=_toggle_record, padx=12, pady=3)
        rec_btn.pack(side="right", padx=(0, 6))

        _refresh_count()

        win.protocol("WM_DELETE_WINDOW", _close)
        win.bind("<Escape>", _close)
        win.bind("<Destroy>", lambda ev: _close() if ev.widget is win else None)

        win.update_idletasks()
        win_w = max(530, win.winfo_reqwidth() + 16)
        wrap_w = max(472, win_w - 58)
        try:
            banner_lbl.config(wraplength=wrap_w)
            status_lbl.config(wraplength=wrap_w + 18)
        except Exception:
            pass
        win.update_idletasks()
        req_h = max(win.winfo_reqheight(), 280)
        sw, sh = win.winfo_screenwidth(), win.winfo_screenheight()
        win.geometry("%dx%d+%d+%d" % (win_w, req_h, max(20, (sw - win_w) // 2), max(40, (sh - req_h) // 3)))

        win._voice_state = {
            "recorder": recorder,
            "custom_dir": cdir,
            "ref_txt": ref_txt,
            "meter": meter,
            "status_var": status_var,
            "count_var": count_var,
            "open_btn": open_btn,
            "rec_btn": rec_btn,
            "clear_btn": clear_btn,
            "rerun_btn": rerun_btn,
            "close_btn": close_btn,
            "win_w": win_w,
            "toggle_record": _toggle_record,
            "finish_record": _finish_record,
            "clear_all": _clear_all,
            "rerun_benchmark": _rerun_benchmark,
            "cancel_timers": _cancel_timers,
            "close": _close,
        }

    def _open_hotkeys_dialog(self):
        """单实例「快捷键设置…」弹窗：支持录键期防自激、合法与冲突校验、毫秒微调与热生效。"""
        with self._state_lock:
            busy = (
                self.active
                or self._pending_mode is not None
                or self._hold_state != _HOLD_IDLE
                or self._polishing_wait
            )
            cal_busy = bool(
                getattr(self, "_calibrating_gain", False)
                or getattr(self, "_recording_custom_sample", False)
            )
            cal_key = "notify_busy_custom_voice" if getattr(self, "_recording_custom_sample", False) else "notify_busy_calibrating"
            mig_busy = bool(getattr(self, "_migrating_models", False))
        if busy:
            if self.notify:
                self.notify(i18n.t("notify_busy_recording"))
            return
        if cal_busy:
            if self.notify:
                self.notify(i18n.t(cal_key))
            return
        if mig_busy:
            if self.notify:
                self.notify(i18n.t("notify_busy_migrating"))
            return

        existing = self._hotkeys_win
        if existing is not None:
            try:
                if existing.winfo_exists():
                    existing.lift()
                    existing.focus_force()
                    return
            except Exception:
                pass
            self._hotkeys_win = None

        win = tk.Toplevel(self.overlay.root)
        win.title(i18n.t("hotkeys_title"))
        win.resizable(False, False)
        win.attributes("-topmost", True)
        self._hotkeys_win = win

        lang = i18n.current_lang()
        draft = {
            "hold": self.hold_spec,
            "toggle": self.toggle_spec,
            "capturing": None,
            "pending_mod": None,
            "other_pressed": False,
        }

        hint_lbl = tk.Label(
            win,
            text=i18n.t("hotkeys_hint"),
            font=("Microsoft YaHei", 9),
            fg="#5F6B76",
            justify="left",
            anchor="w",
        )
        hint_lbl.pack(fill="x", padx=16, pady=(12, 8))

        form = tk.Frame(win)
        form.pack(fill="x", padx=16, pady=4)

        hold_var = tk.StringVar(value=hotkeys.format_hotkey(draft["hold"], lang))
        toggle_var = tk.StringVar(value=hotkeys.format_hotkey(draft["toggle"], lang))
        tap_var = tk.StringVar(value=str(self.hold_tap_ms))
        grace_var = tk.StringVar(value=str(self.hold_release_debounce_ms))
        err_var = tk.StringVar(value="")

        def _set_msg(text, is_error=True):
            err_var.set(text)
            try:
                err_lbl.config(fg="#C0392B" if is_error else "#5F6B76")
            except Exception:
                pass

        def _stop_capture(restore_text=True):
            role = draft["capturing"]
            draft["capturing"] = None
            draft["pending_mod"] = None
            draft["other_pressed"] = False
            with self._state_lock:
                self._capture_cb = None
            self._hotkeys_capture_handler = None
            if restore_text and role is not None:
                if role == "hold":
                    hold_var.set(hotkeys.format_hotkey(draft["hold"], lang))
                else:
                    toggle_var.set(hotkeys.format_hotkey(draft["toggle"], lang))

        def _handle_capture(ev_kind, vk, active_mods):
            role = draft["capturing"]
            if role is None:
                return
            var = hold_var if role == "hold" else toggle_var
            if ev_kind == "down":
                if vk == hotkeys.VK_ESCAPE:
                    _stop_capture(restore_text=True)
                    # 无修饰单按 Esc 正常取消录键不报红字；带修饰尝试绑定 Esc 组合时提示保留键
                    if active_mods:
                        _set_msg(i18n.t("hotkeys_err_esc"), is_error=True)
                    else:
                        _set_msg("", is_error=False)
                    return
                if vk in hotkeys.MOD_VKS:
                    if (
                        draft["pending_mod"] == vk
                        and not draft["other_pressed"]
                        and not (active_mods - {vk})
                    ):
                        # 按住单修饰键超过系统重复延迟时的自动重复按下，保持单修饰待提交态
                        var.set(hotkeys.format_mods_preview(active_mods | {vk}, lang))
                        return
                    if draft["pending_mod"] is None and not (active_mods - {vk}):
                        draft["pending_mod"] = vk
                        draft["other_pressed"] = False
                    else:
                        draft["other_pressed"] = True
                    var.set(hotkeys.format_mods_preview(active_mods | {vk}, lang))
                    return
                draft["other_pressed"] = True
                draft["pending_mod"] = None
                try:
                    spec = hotkeys.build_hotkey_spec(active_mods, vk, role=role)
                except hotkeys.HotkeyError as exc:
                    _stop_capture(restore_text=True)
                    _set_msg(i18n.t(exc.i18n_key), is_error=True)
                    return
                draft[role] = spec
                _stop_capture(restore_text=False)
                var.set(hotkeys.format_hotkey(spec, lang))
                _sync_hold_ms_state()
                _set_msg("", is_error=False)
            elif ev_kind == "up":
                if (
                    draft["pending_mod"] is not None
                    and vk == draft["pending_mod"]
                    and not draft["other_pressed"]
                ):
                    draft["pending_mod"] = None
                    try:
                        spec = hotkeys.build_hotkey_spec(frozenset(), vk, role=role)
                    except hotkeys.HotkeyError as exc:
                        _stop_capture(restore_text=True)
                        _set_msg(i18n.t(exc.i18n_key), is_error=True)
                        return
                    draft[role] = spec
                    _stop_capture(restore_text=False)
                    var.set(hotkeys.format_hotkey(spec, lang))
                    _sync_hold_ms_state()
                    _set_msg("", is_error=False)
                elif vk in hotkeys.MOD_VKS:
                    rem = active_mods - {vk}
                    var.set(
                        hotkeys.format_mods_preview(rem, lang)
                        if rem
                        else i18n.t("hotkeys_capturing")
                    )

        def _clear_slot(role):
            _stop_capture(restore_text=True)
            draft[role] = None
            (hold_var if role == "hold" else toggle_var).set(hotkeys.format_hotkey(None, lang))
            _sync_hold_ms_state()
            _set_msg("", is_error=False)

        def _begin_capture(role):
            _stop_capture(restore_text=True)
            _set_msg("", is_error=False)
            draft["capturing"] = role
            draft["pending_mod"] = None
            draft["other_pressed"] = False
            (hold_var if role == "hold" else toggle_var).set(i18n.t("hotkeys_capturing"))
            self._hotkeys_capture_handler = _handle_capture
            with self._state_lock:
                self._capture_cb = lambda k, v, m: self.ui_q.put(("hotkey_capture", k, v, m))

        tk.Label(form, text=i18n.t("hotkeys_hold_label"), font=("Microsoft YaHei", 10),
                 anchor="w").grid(row=0, column=0, sticky="w", pady=5)
        hold_btn = tk.Button(
            form, textvariable=hold_var, width=22, relief="sunken", bg="#FFFFFF",
            font=("Microsoft YaHei", 10), command=lambda: _begin_capture("hold"),
        )
        hold_btn.grid(row=0, column=1, sticky="ew", padx=(8, 0), pady=5)
        hold_clear_btn = tk.Button(
            form, text=i18n.t("hotkeys_clear"), width=6,
            font=("Microsoft YaHei", 9), command=lambda: _clear_slot("hold"),
        )
        hold_clear_btn.grid(row=0, column=2, padx=(6, 0), pady=5)

        tk.Label(form, text=i18n.t("hotkeys_toggle_label"), font=("Microsoft YaHei", 10),
                 anchor="w").grid(row=1, column=0, sticky="w", pady=5)
        toggle_btn = tk.Button(
            form, textvariable=toggle_var, width=22, relief="sunken", bg="#FFFFFF",
            font=("Microsoft YaHei", 10), command=lambda: _begin_capture("toggle"),
        )
        toggle_btn.grid(row=1, column=1, sticky="ew", padx=(8, 0), pady=5)
        toggle_clear_btn = tk.Button(
            form, text=i18n.t("hotkeys_clear"), width=6,
            font=("Microsoft YaHei", 9), command=lambda: _clear_slot("toggle"),
        )
        toggle_clear_btn.grid(row=1, column=2, padx=(6, 0), pady=5)

        tk.Label(form, text=i18n.t("hotkeys_tap_label"), font=("Microsoft YaHei", 10),
                 anchor="w").grid(row=2, column=0, sticky="w", pady=5)
        tap_entry = tk.Entry(form, textvariable=tap_var, width=10, font=("Microsoft YaHei", 10))
        tap_entry.grid(row=2, column=1, sticky="w", padx=(8, 0), pady=5)

        tk.Label(form, text=i18n.t("hotkeys_grace_label"), font=("Microsoft YaHei", 10),
                 anchor="w").grid(row=3, column=0, sticky="w", pady=5)
        grace_entry = tk.Entry(form, textvariable=grace_var, width=10, font=("Microsoft YaHei", 10))
        grace_entry.grid(row=3, column=1, sticky="w", padx=(8, 0), pady=5)

        def _sync_hold_ms_state():
            st_val = "normal" if draft["hold"] is not None else "disabled"
            for _e in (tap_entry, grace_entry):
                try:
                    _e.config(state=st_val)
                except Exception:
                    pass

        _sync_hold_ms_state()

        # 点击或聚焦同一弹窗内的毫秒输入框或清除按钮时立即退出录键态，避免输入数字被全局钩子吞掉
        for _entry in (tap_entry, grace_entry):
            _entry.bind("<FocusIn>", lambda _ev: _stop_capture(restore_text=True))
            _entry.bind("<Button-1>", lambda _ev: _stop_capture(restore_text=True))
        for _clr in (hold_clear_btn, toggle_clear_btn):
            _clr.bind("<FocusIn>", lambda _ev: _stop_capture(restore_text=True))

        err_lbl = tk.Label(
            win, textvariable=err_var, fg="#C0392B",
            font=("Microsoft YaHei", 9), justify="left", anchor="w", wraplength=450,
        )
        err_lbl.pack(fill="x", padx=16, pady=(4, 6))

        def _parse_strict_ms(text):
            raw = text.strip()
            if not raw or not raw.isdigit():
                return None
            val = int(raw)
            if val < hotkeys.MIN_DEBOUNCE_MS or val > hotkeys.MAX_DEBOUNCE_MS:
                return None
            return val

        def _reset_defaults():
            _stop_capture(restore_text=False)
            draft["hold"] = hotkeys.parse_hotkey(hotkeys.DEFAULT_HOLD_HOTKEY, role="hold")
            draft["toggle"] = hotkeys.parse_hotkey(hotkeys.DEFAULT_TOGGLE_HOTKEY, role="toggle")
            hold_var.set(hotkeys.format_hotkey(draft["hold"], lang))
            toggle_var.set(hotkeys.format_hotkey(draft["toggle"], lang))
            tap_var.set(str(hotkeys.DEFAULT_HOLD_TAP_MS))
            grace_var.set(str(hotkeys.DEFAULT_HOLD_RELEASE_DEBOUNCE_MS))
            _sync_hold_ms_state()
            _set_msg(i18n.t("hotkeys_reset_hint"), is_error=False)

        def _close():
            _stop_capture(restore_text=False)
            self._hotkeys_win = None
            try:
                win.destroy()
            except Exception:
                pass

        def _save():
            _stop_capture(restore_text=True)
            with self._state_lock:
                still_busy = (
                    self.active
                    or self._pending_mode is not None
                    or self._hold_state != _HOLD_IDLE
                )
            if still_busy:
                _set_msg(i18n.t("notify_busy_recording"), is_error=True)
                return
            if draft["hold"] is None:
                tap_ms = _parse_strict_ms(tap_var.get())
                grace_ms = _parse_strict_ms(grace_var.get())
                if tap_ms is None:
                    tap_ms = self.hold_tap_ms
                if grace_ms is None:
                    grace_ms = self.hold_release_debounce_ms
            else:
                tap_ms = _parse_strict_ms(tap_var.get())
                grace_ms = _parse_strict_ms(grace_var.get())
                if tap_ms is None or grace_ms is None:
                    _set_msg(i18n.t("hotkeys_err_ms_range"), is_error=True)
                    return
            try:
                hotkeys.validate_hotkey_pair(draft["hold"], draft["toggle"])
            except hotkeys.HotkeyError as exc:
                _set_msg(i18n.t(exc.i18n_key), is_error=True)
                return
            hold_canonical = draft["hold"].canonical if draft["hold"] is not None else ""
            toggle_canonical = draft["toggle"].canonical if draft["toggle"] is not None else ""
            try:
                save_config_dict({
                    "hotkey_hold": hold_canonical,
                    "hotkey_toggle": toggle_canonical,
                    "hold_tap_ms": tap_ms,
                    "hold_release_debounce_ms": grace_ms,
                })
            except Exception as exc:
                log("save hotkeys failed: %s" % exc)
                _set_msg(i18n.t("hotkeys_save_failed") % exc, is_error=True)
                return
            self.apply_hotkey_settings(draft["hold"], draft["toggle"], tap_ms, grace_ms)
            hold_lbl, toggle_lbl = self.hotkey_labels()
            both_disabled = draft["hold"] is None and draft["toggle"] is None
            _close()
            if self.notify:
                if both_disabled:
                    self.notify(i18n.t("hotkeys_disabled_saved"))
                else:
                    self.notify(i18n.t("hotkeys_saved", hold=hold_lbl, toggle=toggle_lbl))

        def _on_escape(_ev=None):
            if draft["capturing"] is not None:
                _stop_capture(restore_text=True)
                _set_msg("", is_error=False)
                return "break"
            _close()
            return "break"

        def _on_focus_out(_ev=None):
            if draft["capturing"] is None:
                return

            def _check_lost():
                try:
                    if not win.winfo_exists():
                        _stop_capture(restore_text=False)
                        return
                    focused = win.focus_get()
                    if focused is None or focused.winfo_toplevel() is not win:
                        _stop_capture(restore_text=True)
                except Exception:
                    _stop_capture(restore_text=False)

            try:
                win.after_idle(_check_lost)
            except Exception:
                _stop_capture(restore_text=False)

        btn_bar = tk.Frame(win)
        btn_bar.pack(fill="x", padx=16, pady=(4, 14))
        reset_btn = tk.Button(btn_bar, text=i18n.t("hotkeys_reset"), command=_reset_defaults, width=11)
        reset_btn.pack(side="left")
        cancel_btn = tk.Button(btn_bar, text=i18n.t("hotkeys_cancel"), command=_close, width=9)
        cancel_btn.pack(side="right")
        save_btn = tk.Button(btn_bar, text=i18n.t("hotkeys_save"), command=_save, width=9)
        save_btn.pack(side="right", padx=(0, 8))
        for _b in (reset_btn, cancel_btn, save_btn):
            _b.bind("<FocusIn>", lambda _ev: _stop_capture(restore_text=True))

        def _on_tk_key(ev_kind, ev):
            if draft["capturing"] is None or self.hook_started:
                return None
            vk = hotkeys.tk_event_to_vk(getattr(ev, "keysym", ""), getattr(ev, "keycode", 0))
            if vk:
                _handle_capture(ev_kind, vk, self._active_modifiers())
            return "break"

        for _cap_w in (win, hold_btn, toggle_btn):
            _cap_w.bind("<KeyPress>", lambda ev: _on_tk_key("down", ev))
            _cap_w.bind("<KeyRelease>", lambda ev: _on_tk_key("up", ev))
        win.bind("<Escape>", _on_escape)
        win.bind("<FocusOut>", _on_focus_out)
        win.protocol("WM_DELETE_WINDOW", _close)
        win.bind("<Destroy>", lambda ev: _stop_capture(restore_text=False) if ev.widget is win else None)

        # 暴露内部钩子便于无头自动化测试
        win._hotkeys_state = {
            "draft": draft,
            "hold_var": hold_var,
            "toggle_var": toggle_var,
            "tap_var": tap_var,
            "grace_var": grace_var,
            "err_var": err_var,
            "tap_entry": tap_entry,
            "grace_entry": grace_entry,
            "clear_slot": _clear_slot,
            "begin_capture": _begin_capture,
            "stop_capture": _stop_capture,
            "handle_capture": _handle_capture,
            "reset_defaults": _reset_defaults,
            "save": _save,
            "close": _close,
        }

        win.update_idletasks()
        sw, sh = win.winfo_screenwidth(), win.winfo_screenheight()
        ww, wh = win.winfo_reqwidth(), win.winfo_reqheight()
        win.geometry("+%d+%d" % ((sw - ww) // 2, max(40, (sh - wh) // 3)))
        try:
            win.focus_force()
        except Exception:
            pass

    def _active_models_dir(self):
        """解析当前生效的语音模型根目录（显式配置 > 生效模型父目录 > 数据目录默认 > 旧安装目录）。"""
        return pipeline.resolve_asr_models_dir()

    def _llm_models_dir(self):
        """解析当前生效的离线语义模型根目录（显式配置 > 数据目录默认 > 旧安装目录）。"""
        return pipeline.resolve_llm_models_dir()

    def _migration_busy_key_locked(self):
        """在已持有 `_state_lock` 时原子检查所有互斥态（固定锁序 `_state_lock -> _update_lock`）。"""
        if (
            self.active
            or self._pending_mode is not None
            or self._hold_state != _HOLD_IDLE
            or self._polishing_wait
        ):
            return "notify_busy_recording"
        if getattr(self, "_recording_custom_sample", False):
            return "notify_busy_custom_voice"
        if getattr(self, "_calibrating_gain", False):
            return "notify_busy_calibrating"
        if getattr(self, "_bench_running", False):
            return "notify_busy_benchmark"
        if getattr(self, "_model_switching", False):
            return "notify_model_switching_busy"
        if getattr(self, "_migrating_models", False):
            return "notify_busy_migrating"
        with self._update_lock:
            if self._update_in_progress:
                return "notify_busy_updating"
        return None

    def _migration_busy_key(self):
        """检查是否存在阻止启动模型目录迁移的并发操作；空闲返回 None。"""
        with self._state_lock:
            return self._migration_busy_key_locked()

    def _try_begin_migration(self):
        """在 `_state_lock` 内原子复核全部互斥态并置位 `_migrating_models = True`；被拒返回 i18n 键。"""
        with self._state_lock:
            busy = self._migration_busy_key_locked()
            if busy is not None:
                return busy
            self._migrating_models = True
            return None

    def open_model_migrator(
        self,
        asr_src=None,
        llm_src=None,
        cache_path=None,
        disk_usage_fn=None,
        chunk_size=model_migrator.DEFAULT_CHUNK_SIZE,
        _post_copy_hook=None,
        skip_cancel_confirm=False,
    ):
        """打开或置前单实例模型目录迁移向导（浏览不锁热键，仅点击开始迁移后置位互斥锁）。"""
        existing = getattr(self, "_migrator_win", None)
        if existing is not None and existing.exists():
            existing.bring_to_front()
            return existing
        win = model_migrator_ui.ModelMigratorWindow(
            self,
            asr_src=asr_src,
            llm_src=llm_src,
            cache_path=cache_path,
            disk_usage_fn=disk_usage_fn,
            chunk_size=chunk_size,
            _post_copy_hook=_post_copy_hook,
            skip_cancel_confirm=skip_cancel_confirm,
        )
        self._migrator_win = win
        return win

    def close_model_migrator(self):
        """应用退出时协作取消正在运行的迁移、等待后台线程安全收敛清暂存，再销毁迁移窗口。"""
        ev = getattr(self, "_migrator_cancel_ev", None)
        if ev is not None:
            try:
                ev.set()
            except Exception:
                pass
        t = getattr(self, "_migrator_thread", None)
        if t is not None and t.is_alive() and t is not threading.current_thread():
            try:
                t.join(timeout=5.0)
            except Exception:
                pass
        self._migrator_thread = None
        win = getattr(self, "_migrator_win", None)
        self._migrator_win = None
        if win is not None:
            try:
                win.close()
            except Exception:
                pass

    def open_prompt_editor(self, prompt_path=None):
        """打开或置前单实例离线语义提示词编辑与出厂默认审阅窗口（绝不锁听写热键）。"""
        existing = getattr(self, "_prompt_editor_win", None)
        if existing is not None and existing.exists():
            existing.bring_to_front()
            return existing
        win = prompt_editor_ui.PromptEditorWindow(self, prompt_path=prompt_path)
        self._prompt_editor_win = win
        return win

    def close_prompt_editor(self, force=True):
        win = getattr(self, "_prompt_editor_win", None)
        self._prompt_editor_win = None
        if win is not None:
            try:
                win.close(force=force)
            except Exception:
                pass

    def _refresh_prompt_editor_lang(self):
        """切换语言时仅当编辑器无未保存草稿才无缝重绘，保护用户编辑中的文本。"""
        win = getattr(self, "_prompt_editor_win", None)
        if win is None or not win.exists():
            return
        if win.is_dirty():
            return
        pp = getattr(win, "_prompt_path", None)
        self.close_prompt_editor(force=True)
        self.open_prompt_editor(prompt_path=pp)

    def _on_prompt_config_changed(self):
        """提示词保存/还原/重载后统一热同步：常驻 LLM + 托盘菜单 + 评测中心 Tab 4 / Tab 2。"""
        if getattr(self, "polisher", None) is not None and hasattr(self, "_sync_polisher_hotwords"):
            self._sync_polisher_hotwords(force=True)
        if getattr(self, "tray", None) is not None and hasattr(self.tray, "refresh"):
            self.tray.refresh()
        bc = getattr(self, "_bench_center", None)
        if bc is not None and bc.exists():
            try:
                bc.refresh_llm_view()
                bc.refresh_combo_selectors()
                if getattr(bc, "_combo_selected_row", None) is not None:
                    bc._c_render_detail(bc._combo_selected_row)
            except Exception:
                pass

    def _run_migration_worker(
        self,
        plan,
        delete_source=True,
        cancel_event=None,
        on_progress=None,
        on_done=None,
        cache_path=None,
        chunk_size=model_migrator.DEFAULT_CHUNK_SIZE,
        _post_copy_hook=None,
    ):
        """在后台线程执行模型目录迁移，阶段三前释放模型句柄，提交后重载引擎并回传主线程刷新。"""
        state = {
            "unloaded": False,
            "had_engine": False,
            "was_semantic_on": False,
            "new_engine": None,
            "eng_error": None,
        }

        def _before_commit():
            bench_cache.stop_wav_playback()
            state["was_semantic_on"] = bool(getattr(pipeline, "SEMANTIC_POLISH", False))
            self.shutdown_semantic()
            with self._state_lock:
                old_eng = self.engine
                state["had_engine"] = (old_eng is not None)
                self.engine = None
                state["unloaded"] = True
            del old_eng
            gc.collect()

        def _commit_config(committed_plan):
            cfg = load_config_dict()
            patch = model_migrator.build_migrated_config_patch(
                cfg, committed_plan["items"], base_dir=pipeline.BASE_DIR
            )
            save_config_dict(patch)
            renames = [(it["src"], it["dst"]) for it in committed_plan["items"]]
            try:
                bench_cache.rewrite_cached_paths(renames, cache_path=cache_path)
            except Exception as exc:
                log("rewrite bench cache paths after migration failed: %s" % exc)
            load_config()
            pipeline.invalidate_models_cache()
            semantic_mod.invalidate_llm_models_cache()

        def _reload_asr():
            if not state["unloaded"]:
                return
            if os.path.isdir(pipeline.MODEL_DIR):
                try:
                    state["new_engine"] = AsrEngine()
                except Exception as exc:
                    state["eng_error"] = str(exc)
                    log("reload ASR engine after migration failed: %s" % exc)

        def _after_commit(_committed_plan):
            _reload_asr()

        def _on_abort():
            load_config()
            _reload_asr()

        def _worker():
            plan_dict = plan if isinstance(plan, dict) else {}
            plan_items = [it for it in (plan_dict.get("items") or ()) if isinstance(it, dict)]
            plan_files = sum(int(it.get("file_count") or 0) for it in plan_items)
            if not plan_files:
                plan_files = int(plan_dict.get("total_files", 0) or 0)
            plan_bytes = int(plan_dict.get("total_bytes", 0) or 0) or sum(
                int(it.get("total_bytes") or 0) for it in plan_items
            )
            plan_summary = ", ".join(
                f"{it.get('kind', '?')}:{it.get('src', '')}->{it.get('dst', '')}"
                for it in plan_items
            )
            start_parts = [
                "model migration start:",
                f"items={len(plan_items)}",
                f"files={plan_files}",
                f"bytes={plan_bytes}",
                f"delete_source={bool(delete_source)}",
            ]
            if plan_summary:
                start_parts.append(plan_summary)
            log(*start_parts)
            try:
                result = model_migrator.execute_migration(
                    plan,
                    delete_source=delete_source,
                    cancel_event=cancel_event,
                    progress_cb=on_progress,
                    before_commit_cb=_before_commit,
                    commit_config_cb=_commit_config,
                    after_commit_cb=_after_commit,
                    on_abort_cb=_on_abort,
                    chunk_size=chunk_size,
                    _post_copy_hook=_post_copy_hook,
                )
            except Exception as exc:
                result = {
                    "ok": False,
                    "cancelled": False,
                    "committed": False,
                    "error_code": "io_error",
                    "error": str(exc),
                    "migrated": [],
                    "cleanup_warnings": [],
                    "elapsed_s": 0.0,
                }
            res_dict = result if isinstance(result, dict) else {}
            mig_list = [m for m in (res_dict.get("migrated") or ()) if isinstance(m, dict)]
            mig_files = sum(int(m.get("files", 0) or 0) for m in mig_list)
            mig_bytes = sum(int(m.get("bytes", 0) or 0) for m in mig_list)
            status_str = (
                "ok"
                if res_dict.get("ok")
                else ("cancelled" if res_dict.get("cancelled") else (res_dict.get("error_code") or "failed"))
            )
            done_parts = [
                "model migration done:",
                f"status={status_str}",
                f"committed={bool(res_dict.get('committed'))}",
                f"items={len(mig_list)}",
                f"files={mig_files}",
                f"bytes={mig_bytes}",
                f"elapsed={float(res_dict.get('elapsed_s', 0.0) or 0.0):.2f}s",
                f"cleanup_warnings={len(res_dict.get('cleanup_warnings') or ())}",
            ]
            if res_dict.get("error"):
                done_parts.append(f"error={res_dict.get('error')}")
            log(*done_parts)
            self.ui_q.put((
                "migration_done",
                result,
                state["unloaded"],
                state["new_engine"],
                state["eng_error"],
                state["was_semantic_on"],
                on_done,
            ))

        t = threading.Thread(target=_worker, name="model-migrator", daemon=True)
        self._migrator_thread = t
        t.start()

    def _on_migration_done(self, result, unloaded, new_engine, eng_error, was_semantic_on, on_done):
        with self._state_lock:
            self._migrating_models = False
            self._migrator_cancel_ev = None
            self._migrator_thread = None
            if unloaded:
                self.engine = new_engine
                self._model_load_failed = (new_engine is None and eng_error is not None)

        tray = getattr(self, "tray", None)
        if unloaded and tray is not None:
            if new_engine is not None:
                tray.set_title(i18n.t("tray_ready") % (APP_NAME, new_engine.model_type))
            elif eng_error is not None:
                tray.set_title(i18n.t("tray_load_failed") % APP_NAME)

        if (
            unloaded
            and was_semantic_on
            and bool(getattr(pipeline, "SEMANTIC_POLISH", False))
            and not self.exit_requested
        ):
            self.init_semantic_if_enabled()

        if tray is not None and hasattr(tray, "refresh"):
            tray.refresh()
        bc = getattr(self, "_bench_center", None)
        if bc is not None and bc.exists():
            try:
                bc.refresh_asr_view()
                bc.refresh_llm_view()
                bc.refresh_combo_selectors()
                bc.refresh_combo_view()
                bc.refresh_active_badges()
            except Exception:
                pass

        if callable(on_done):
            try:
                on_done(result)
            except Exception:
                pass

        if result.get("ok") and self.notify:
            if result.get("cleanup_warnings"):
                self.notify(i18n.t("notify_migration_done_warn"))
            else:
                self.notify(i18n.t("notify_migration_done"))

    def _copy_model_prompt(self):
        body = (
            i18n.t("copy_prompt_body")
            .replace("<MODELS_DIR>", self._active_models_dir())
            .replace("<LLM_DIR>", self._llm_models_dir())
            .replace("<CONFIG_PATH>", str(CONFIG_PATH))
        )
        try:
            import pyperclip
            pyperclip.copy(body)
            self.notify(i18n.t("copy_prompt_copied"))
        except Exception as e:
            self.notify(i18n.t("copy_prompt_fail") % e)

    def cancel_benchmark(self):
        """通知正在后台运行的模型测速线程协作中止。"""
        ev = getattr(self, "_bench_cancel_ev", None)
        if ev is not None:
            try:
                ev.set()
            except Exception:
                pass

    def _open_bench_progress_window(self, title, init_step, init_eta, cancel_ev):
        """统一测速进度窗（ASR 与 LLM 共用）：固定 2 行文案位防跳动 + 自适应内容高度 + 右对齐按钮栏。"""
        win = tk.Toplevel(self.overlay.root)
        win.title(title)
        win.resizable(False, False)

        step_var = tk.StringVar(value=init_step)
        eta_var = tk.StringVar(value=init_eta)

        body = tk.Frame(win)
        body.pack(fill="x", padx=16, pady=(14, 10))

        step_lbl = tk.Label(
            body, textvariable=step_var, font=("Microsoft YaHei", 10),
            justify="left", anchor="nw", wraplength=428, height=2,
        )
        step_lbl.pack(fill="x", pady=(0, 6))

        pbar = ttk.Progressbar(body, orient="horizontal", mode="determinate", maximum=100)
        pbar.pack(fill="x", pady=(0, 8))
        pbar["value"] = 2

        eta_lbl = tk.Label(
            body, textvariable=eta_var, font=("Microsoft YaHei", 9),
            fg="#3C4856", justify="left", anchor="w",
        )
        eta_lbl.pack(fill="x", pady=(0, 4))

        hint_lbl = tk.Label(
            body, text=i18n.t("bench_hint_close_cancel"), font=("Microsoft YaHei", 8),
            fg="#6B7682", justify="left", anchor="w", wraplength=428,
        )
        hint_lbl.pack(fill="x")

        ttk.Separator(win, orient="horizontal").pack(fill="x", padx=16)

        btn_bar = tk.Frame(win)
        btn_bar.pack(fill="x", padx=16, pady=(10, 12))

        def _run_in_bg():
            if cancel_ev.is_set():
                return
            self._bench_bg = True
            try:
                win.withdraw()
            except Exception:
                pass

        def _cancel_bench(_ev=None):
            cancel_ev.set()
            step_var.set(i18n.t("bench_cancelling"))
            eta_var.set("")
            for _b in (bg_btn, cancel_btn):
                try:
                    _b.config(state="disabled")
                except Exception:
                    pass
            try:
                win.withdraw()
            except Exception:
                pass

        cancel_btn = tk.Button(
            btn_bar, text=i18n.t("bench_cancel_btn"), command=_cancel_bench, padx=12, pady=3
        )
        cancel_btn.pack(side="right")
        bg_btn = tk.Button(
            btn_bar, text=i18n.t("bench_bg_btn"), command=_run_in_bg, padx=12, pady=3
        )
        bg_btn.pack(side="right", padx=(0, 8))

        win.protocol("WM_DELETE_WINDOW", _cancel_bench)
        win.bind("<Escape>", _cancel_bench)
        win.update_idletasks()
        win_w = 460
        req_h = max(win.winfo_reqheight(), 150)
        sw, sh = win.winfo_screenwidth(), win.winfo_screenheight()
        win.geometry("%dx%d+%d+%d" % (win_w, req_h, max(20, (sw - win_w) // 2), max(40, (sh - req_h) // 3)))
        win._bench_state = {
            "cancel_ev": cancel_ev,
            "step_var": step_var,
            "eta_var": eta_var,
            "pbar": pbar,
            "bg_btn": bg_btn,
            "cancel_btn": cancel_btn,
            "req_height": req_h,
            "cancel": _cancel_bench,
            "run_in_background": _run_in_bg,
        }
        return win

    def open_bench_center(self, initial_tab=None, recorder_factory=None, custom_dir=None, cache_path=None):
        """打开或置前单实例一体化模型评测中心（非置顶、不锁听写热键；支持记忆上次停留页签与智能落页）。"""
        existing = getattr(self, "_bench_center", None)
        if existing is not None and existing.exists():
            existing.bring_to_front(initial_tab)
            return existing
        resolved_tab = initial_tab
        if not resolved_tab:
            resolved_tab = getattr(self, "_bench_center_last_tab", None)
        if not resolved_tab:
            try:
                cache_data = bench_cache.load_bench_cache(cache_path)
                if isinstance(cache_data.get("combo"), dict) and cache_data["combo"].get("results"):
                    resolved_tab = "combo"
                else:
                    resolved_tab = "asr"
            except Exception:
                resolved_tab = "asr"
        bc = bench_center.BenchCenterWindow(
            self,
            initial_tab=resolved_tab,
            recorder_factory=recorder_factory,
            custom_dir=custom_dir,
            cache_path=cache_path,
        )
        self._bench_center = bc
        return bc

    def close_bench_center(self):
        """安全关闭评测中心窗口并同步停播试听音频。"""
        bench_cache.stop_wav_playback()
        bc = getattr(self, "_bench_center", None)
        self._bench_center = None
        if bc is not None:
            try:
                bc.close()
            except Exception:
                pass

    def _apply_combo_llm_step(self, llm_path):
        """组合切换的第二步（ASR 已就位后调用）：开启并切到目标 GGUF，或关闭离线语义整理（纯 ASR）。"""
        if llm_path is None:
            try:
                save_config_dict({"semantic_polish": False})
                load_config()
            except Exception as exc:
                log("apply_combo disable semantic failed: %s" % exc)
            self.shutdown_semantic()
            if self.tray is not None and hasattr(self.tray, "refresh"):
                self.tray.refresh()
            if self.notify:
                self.notify(i18n.t("notify_combo_applied_plain"))
            bc = getattr(self, "_bench_center", None)
            if bc is not None and bc.exists():
                bc.refresh_active_badges()
            return True
        ok = self._select_llm_model(llm_path, auto_enable=True)
        bc = getattr(self, "_bench_center", None)
        if bc is not None and bc.exists():
            bc.refresh_active_badges()
        return ok

    def apply_combo(self, asr_dir, llm_path=None):
        """一键应用「ASR + LLM」或「纯 ASR（llm_path=None）」组合；异步串行编排绝不自阻。"""
        if not asr_dir or not os.path.isdir(asr_dir):
            return False
        bench_cache.stop_wav_playback()
        if self._is_dictation_busy():
            if self.notify:
                self.notify(i18n.t("notify_busy_recording"))
            return False
        if self._is_mic_dialog_busy():
            if self.notify:
                self.notify(i18n.t(self._mic_dialog_busy_key()))
            return False
        if getattr(self, "_model_switching", False):
            if self.notify:
                self.notify(i18n.t("notify_model_switching_busy"))
            return False
        if self._bench_running:
            if self.notify:
                self.notify(i18n.t("notify_busy_benchmark"))
            return False
        if getattr(self, "_migrating_models", False):
            if self.notify:
                self.notify(i18n.t("notify_busy_migrating"))
            return False

        # 先完成 LLM 资产预检，防止 ASR 切了一半才发现缺少 llama-server / GGUF
        if llm_path is not None:
            if not semantic_mod._is_valid_gguf_file(llm_path):
                if self.notify:
                    self.notify(i18n.t("notify_llm_invalid_file") % llm_path)
                return False
            base_dir = str(getattr(pipeline, "BASE_DIR", RUN_DIR))
            assets = semantic_mod.find_llm_assets(
                base_dir,
                server_path=getattr(pipeline, "SEMANTIC_SERVER_PATH", ""),
                model_path=llm_path,
                llm_dir=self._llm_models_dir(),
            )
            if not assets["ok"]:
                if self.notify:
                    self.notify(
                        i18n.t("notify_semantic_missing_assets")
                        % (assets["llm_dir"], ", ".join(assets["missing"]))
                    )
                return False

        cur_dir = getattr(pipeline, "MODEL_DIR", "") or ""
        same_asr = (
            bool(cur_dir)
            and os.path.normcase(os.path.abspath(cur_dir)) == os.path.normcase(os.path.abspath(asr_dir))
            and getattr(self, "engine", None) is not None
        )
        if same_asr:
            return self._apply_combo_llm_step(llm_path)

        with self._state_lock:
            self._pending_combo_llm = None
        ok = self._switch_model_dir(asr_dir)
        if not ok:
            return False
        # 同步路径（无 ui_q 测试桩）已完成 ASR 切换；异步路径由 _on_model_switch_done 按 gen 接续执行第二步
        if not getattr(self, "_model_switching", False):
            return self._apply_combo_llm_step(llm_path)
        with self._state_lock:
            self._pending_combo_llm = (self._model_switch_gen, llm_path)
        return True

    def _bench_precheck(self, target_kind):
        """ASR / 语义 / 组合测速共用前置互斥检查；返回 True 表示允许继续启动。"""
        if self._bench_running:
            cancel_ev = getattr(self, "_bench_cancel_ev", None)
            if cancel_ev is not None and cancel_ev.is_set():
                if self.notify:
                    self.notify(i18n.t("bench_cancelling"))
                return False
            if self._bench_kind == target_kind:
                if getattr(self, "_bench_in_center", False):
                    bc = getattr(self, "_bench_center", None)
                    if bc is not None and bc.exists():
                        self._bench_bg = False
                        bc.bring_to_front()
                        return False
                win = getattr(self, "_bench_win", None)
                if win is not None:
                    try:
                        if win.winfo_exists():
                            self._bench_bg = False
                            win.deiconify()
                            win.lift()
                            return False
                    except Exception:
                        pass
            if self.notify:
                self.notify(i18n.t("bench_already_running"))
            return False
        with self._state_lock:
            rec_busy = (
                self.active
                or self._pending_mode is not None
                or self._hold_state != _HOLD_IDLE
                or self._polishing_wait
            )
        if rec_busy:
            if self.notify:
                self.notify(i18n.t("notify_busy_recording"))
            return False
        if self._is_mic_dialog_busy():
            if self.notify:
                self.notify(i18n.t(self._mic_dialog_busy_key()))
            return False
        if getattr(self, "_model_switching", False):
            if self.notify:
                self.notify(i18n.t("notify_model_switching_busy"))
            return False
        if getattr(self, "_migrating_models", False):
            if self.notify:
                self.notify(i18n.t("notify_busy_migrating"))
            return False
        return True

    def _persist_asr_bench_cache(self, result, mode="all", custom_dir=None, cache_path=None, custom_v_sig=None):
        if not isinstance(result, dict) or not result.get("has_accuracy") or result.get("error") or result.get("cancelled"):
            return
        rows = result.get("results") or []
        if not rows:
            return
        asr_lang = str(getattr(pipeline, "ASR_LANGUAGE", "zh") or "zh")
        num_threads = int(getattr(pipeline, "NUM_THREADS_CFG", 8))
        hw_sig = bench_cache.hotwords_fingerprint(pipeline.load_hotwords())
        builtin_hw_sig = bench_cache.hotwords_fingerprint([])
        vad_sig = bench_cache.vad_settings_fingerprint(pipeline.current_vad_settings())
        try:
            if mode in ("all", "builtin_only") and result.get("suite_version"):
                b_rows = []
                for r in rows:
                    if r.get("field_accuracy_pct") is None and r.get("accuracy_pct") is None:
                        continue
                    br = dict(r)
                    br["cases"] = [c for c in (r.get("cases") or []) if not c.get("is_custom")]
                    br["custom_accuracy_pct"] = None
                    br["custom_count"] = 0
                    b_rows.append(br)
                if b_rows:
                    bench_cache.update_asr_builtin_cache(
                        b_rows,
                        suite_version=result.get("suite_version", ""),
                        asr_language=asr_lang,
                        num_threads=num_threads,
                        hotwords_sig=builtin_hw_sig,
                        cache_path=cache_path,
                    )
            if mode in ("all", "custom_only") and int(result.get("custom_count", 0)) > 0:
                if custom_v_sig is not None:
                    v_sig = str(custom_v_sig)
                else:
                    v_lib = bench_cache.load_voice_library(
                        custom_dir=custom_dir, lang=i18n.current_lang(), cache_path=cache_path
                    )
                    v_sig = bench_cache.voice_cases_signature(v_lib, scope_filter=("both",))
                c_rows = []
                for r in rows:
                    if r.get("custom_accuracy_pct") is None:
                        continue
                    cr = dict(r)
                    cr["cases"] = [c for c in (r.get("cases") or []) if c.get("is_custom")]
                    c_rows.append(cr)
                if c_rows:
                    bench_cache.update_asr_custom_cache(
                        c_rows,
                        custom_asr_sig=v_sig,
                        asr_language=asr_lang,
                        num_threads=num_threads,
                        vad_sig=vad_sig,
                        hotwords_sig=hw_sig,
                        cache_path=cache_path,
                    )
        except Exception as exc:
            log("persist asr bench cache failed: %s" % exc)

    def _start_asr_benchmark(self, mode="all", force_retest=False, custom_dir=None, cache_path=None):
        """由评测中心 Tab 3 发起的 ASR 单测（支持仅真声 / 缓存复用内置集 / 全部重测）。"""
        if not self._bench_precheck("asr"):
            return
        bench_cache.stop_wav_playback()
        self._bench_running = True
        self._bench_kind = "asr"
        self._bench_in_center = True
        self._bench_bg = False
        cancel_ev = threading.Event()
        self._bench_cancel_ev = cancel_ev

        bc = getattr(self, "_bench_center", None)
        if bc is not None and bc.exists():
            bc.set_running_state(True, i18n.t("bench_running"))
        models_dir = self._active_models_dir()
        asr_lang = str(getattr(pipeline, "ASR_LANGUAGE", "zh") or "zh")
        num_threads = int(getattr(pipeline, "NUM_THREADS_CFG", 8))
        builtin_hw_sig = bench_cache.hotwords_fingerprint([])
        cur_ui_lang = i18n.current_lang()
        # 在测速启动瞬间快照真声库指纹，杜绝测速完成时读到新内容而毒化缓存
        snap_v_sig = ""
        if mode in ("all", "custom_only"):
            try:
                v_lib0 = bench_cache.load_voice_library(
                    custom_dir=custom_dir, lang=cur_ui_lang, cache_path=cache_path
                )
                snap_v_sig = bench_cache.voice_cases_signature(v_lib0, scope_filter=("both",))
            except Exception:
                snap_v_sig = ""

        def detail_cb(payload):
            self.ui_q.put(("benchmark_detail", payload))

        def worker():
            try:
                cached_map = None
                if not force_retest and mode in ("all", "builtin_only"):
                    try:
                        mver = bench_suite.load_manifest().get("suite_version", "")
                        mlist = pipeline.iter_model_dirs(models_dir)
                        cached_map = bench_cache.get_valid_asr_builtin_map(
                            mlist,
                            suite_version=mver,
                            asr_language=asr_lang,
                            num_threads=num_threads,
                            hotwords_sig=builtin_hw_sig,
                            cache_path=cache_path,
                        )
                    except Exception:
                        cached_map = None
                custom_cases = None
                if mode in ("all", "custom_only"):
                    custom_cases = bench_cache.load_runnable_voice_cases(
                        custom_dir=custom_dir, scope_filter=("both",), lang=cur_ui_lang, cache_path=cache_path
                    )
                result = run_benchmark(
                    models_dir,
                    cancel_event=cancel_ev,
                    use_suite=True,
                    on_detail_progress=detail_cb,
                    custom_dir=custom_dir,
                    mode=mode,
                    cached_builtin_map=cached_map,
                    custom_cases=custom_cases,
                    cache_path=cache_path,
                    use_voice_cache=True,
                    force_voice_retest=force_retest,
                )
                if (
                    isinstance(result, dict)
                    and mode == "all"
                    and force_retest
                    and not result.get("error")
                    and not result.get("cancelled")
                    and not cancel_ev.is_set()
                ):
                    hw_res = pipeline.run_asr_hotword_benchmark(
                        models_dir,
                        cancel_event=cancel_ev,
                        on_detail_progress=detail_cb,
                        cached_map=None,
                    )
                    if isinstance(hw_res, dict) and not hw_res.get("error") and not hw_res.get("cancelled"):
                        result["_hotword_result"] = hw_res
            except Exception as exc:
                result = {"error": str(exc)}
            if isinstance(result, dict):
                result["_in_center"] = True
                result["_mode"] = mode
                result["_custom_dir"] = custom_dir
                result["_cache_path"] = cache_path
                result["_custom_v_sig"] = snap_v_sig
            self.ui_q.put(("benchmark_done", result))

        threading.Thread(target=worker, name="asr-benchmark-center", daemon=True).start()

    def _start_asr_hotword_benchmark(self, force_retest=True, cache_path=None):
        """由评测中心 Tab 3 发起的独立模拟热词专项评测（与常规实战集零交叉，无原生热词标「不支持」）。"""
        if not self._bench_precheck("asr"):
            return
        bench_cache.stop_wav_playback()
        self._bench_running = True
        self._bench_kind = "asr_hotword"
        self._bench_in_center = True
        self._bench_bg = False
        cancel_ev = threading.Event()
        self._bench_cancel_ev = cancel_ev

        bc = getattr(self, "_bench_center", None)
        if bc is not None and bc.exists():
            bc.set_running_state(True, i18n.t("bc_asr_hw_running"))
        models_dir = self._active_models_dir()
        asr_lang = str(getattr(pipeline, "ASR_LANGUAGE", "zh") or "zh")
        num_threads = int(getattr(pipeline, "NUM_THREADS_CFG", 8))

        def detail_cb(payload):
            self.ui_q.put(("benchmark_detail", payload))

        def worker():
            try:
                cached_map = None
                if not force_retest:
                    try:
                        hw_ver = bench_suite.load_hotword_manifest().get("suite_version", "")
                        mlist = pipeline.iter_model_dirs(models_dir)
                        cached_map = bench_cache.get_valid_asr_hotword_map(
                            mlist,
                            suite_version=hw_ver,
                            asr_language=asr_lang,
                            num_threads=num_threads,
                            cache_path=cache_path,
                        )
                    except Exception:
                        cached_map = None
                result = pipeline.run_asr_hotword_benchmark(
                    models_dir,
                    cancel_event=cancel_ev,
                    on_detail_progress=detail_cb,
                    cached_map=cached_map,
                )
            except Exception as exc:
                result = {"error": str(exc), "results": []}
            if isinstance(result, dict):
                result["_cache_path"] = cache_path
            self.ui_q.put(("asr_hotword_benchmark_done", result))

        threading.Thread(target=worker, name="asr-hotword-benchmark", daemon=True).start()

    def _finish_asr_hotword_bench_ui(self, result):
        if self.exit_requested:
            return
        if self._is_dictation_busy():
            try:
                self.overlay.root.after(300, lambda r=result: self._finish_asr_hotword_bench_ui(r))
            except Exception:
                pass
            return
        bc = getattr(self, "_bench_center", None)
        if bc is not None and bc.exists():
            bc.set_running_state(False)
        err = result.get("error")
        if err:
            self._bench_show_error(result)
            return
        if not result.get("results"):
            self._show_modal_box(messagebox.showinfo, i18n.t("bench_title"), i18n.t("bench_no_models"))
            return
        try:
            bench_cache.update_asr_hotword_cache(
                result["results"],
                suite_version=result.get("suite_version", "1.0.0"),
                asr_language=str(getattr(pipeline, "ASR_LANGUAGE", "zh") or "zh"),
                num_threads=int(getattr(pipeline, "NUM_THREADS_CFG", 8)),
                cache_path=result.get("_cache_path"),
            )
        except Exception as exc:
            log("persist asr hotword bench cache failed: %s" % exc)
        if self.tray is not None and hasattr(self.tray, "refresh"):
            self.tray.refresh()
        if bc is not None and bc.exists():
            bc.bring_to_front("asr")
            bc.refresh_asr_view()
            bc.refresh_combo_selectors()

    def _asr_hotword_bench_done(self, result):
        self._bench_running = False
        self._bench_kind = None
        self._bench_in_center = False
        self._bench_bg = False
        cancel_ev = self._bench_cancel_ev
        self._bench_cancel_ev = None
        was_cancelled = bool(result.get("cancelled")) or (cancel_ev is not None and cancel_ev.is_set())
        bc = getattr(self, "_bench_center", None)
        if bc is not None and bc.exists():
            bc.set_running_state(False)
        if was_cancelled:
            log("asr hotword benchmark cancelled by user")
            return
        self._finish_asr_hotword_bench_ui(result)

    def _start_llm_benchmark_center(self, force_retest=False, cache_path=None):
        """由评测中心 Tab 4 发起的 LLM 24 题单测（默认自动复用有效缓存，只补测新模型）。"""
        if not self._bench_precheck("semantic"):
            return
        bench_cache.stop_wav_playback()
        base_dir = str(getattr(pipeline, "BASE_DIR", RUN_DIR))
        llm_dir = self._llm_models_dir()
        assets = semantic_mod.find_llm_assets(
            base_dir,
            server_path=getattr(pipeline, "SEMANTIC_SERVER_PATH", ""),
            model_path=getattr(pipeline, "SEMANTIC_MODEL_PATH", ""),
            llm_dir=llm_dir,
        )
        if not assets["ok"]:
            self._show_modal_box(
                messagebox.showinfo,
                i18n.t("sem_bench_title"),
                i18n.t("notify_semantic_missing_assets")
                % (assets["llm_dir"], ", ".join(assets["missing"])),
            )
            return

        self._bench_resume_semantic = bool(getattr(pipeline, "SEMANTIC_POLISH", False))
        if self.polisher is not None:
            self.shutdown_semantic()

        self._bench_running = True
        self._bench_kind = "semantic"
        self._bench_in_center = True
        self._bench_bg = False
        cancel_ev = threading.Event()
        self._bench_cancel_ev = cancel_ev

        bc = getattr(self, "_bench_center", None)
        if bc is not None and bc.exists():
            bc.set_running_state(True, i18n.t("sem_bench_running"))

        threads = int(getattr(pipeline, "SEMANTIC_THREADS", 8))
        ngl = int(getattr(pipeline, "SEMANTIC_N_GPU_LAYERS", 0))
        srv_path = getattr(pipeline, "SEMANTIC_SERVER_PATH", "")
        cfg_model = getattr(pipeline, "SEMANTIC_MODEL_PATH", "")
        resolved_srv = assets.get("server") or srv_path
        prompt_snap = semantic_mod.load_active_prompt_config(log=log)
        prompt_sig = semantic_bench.current_prompt_sig(prompt_snap)

        def detail_cb(payload):
            self.ui_q.put(("benchmark_detail", payload))

        def worker():
            try:
                cached_map = None
                if not force_retest:
                    llms = semantic_mod.list_llm_models(base_dir, llm_dir=llm_dir)
                    cached_map = bench_cache.get_valid_llm_builtin_map(
                        llms,
                        server_path=resolved_srv,
                        threads=threads,
                        n_gpu_layers=ngl,
                        prompt_sig=prompt_sig,
                        case_count=len(semantic_bench.TEST_CASES),
                        cache_path=cache_path,
                    )
                result = semantic_bench.run_semantic_benchmark(
                    base_dir,
                    server_path=srv_path,
                    configured_model_path=cfg_model,
                    threads=threads,
                    n_gpu_layers=ngl,
                    cancel_event=cancel_ev,
                    on_detail_progress=detail_cb,
                    cached_map=cached_map,
                    llm_dir=llm_dir,
                    prompt_snapshot=prompt_snap,
                )
            except Exception as exc:
                result = {"error": str(exc)}
            if isinstance(result, dict):
                result["_in_center"] = True
                result["_server_path"] = resolved_srv
                result["_prompt_sig"] = prompt_sig
                result["_cache_path"] = cache_path
            self.ui_q.put(("semantic_benchmark_done", result))

        threading.Thread(target=worker, name="semantic-benchmark-center", daemon=True).start()

    def _start_combo_benchmark(
        self, asr_models, llm_models, cases, include_plain_asr=True, force_redecode_asr=False, cache_path=None
    ):
        """由评测中心 Tab 2 发起的两阶段 O(M + N) 端到端 ASR × LLM 组合评测（复用统一真声解码通道）。"""
        if not self._bench_precheck("combo"):
            return
        bench_cache.stop_wav_playback()
        base_dir = str(getattr(pipeline, "BASE_DIR", RUN_DIR))
        llm_dir = self._llm_models_dir()
        srv_resolved = ""
        if llm_models:
            assets = semantic_mod.find_llm_assets(
                base_dir,
                server_path=getattr(pipeline, "SEMANTIC_SERVER_PATH", ""),
                model_path=llm_models[0][1],
                llm_dir=llm_dir,
            )
            if not assets.get("server"):
                self._show_modal_box(
                    messagebox.showinfo,
                    i18n.t("bc_title"),
                    i18n.t("notify_semantic_missing_assets") % (assets["llm_dir"], "llama-server.exe"),
                )
                return
            srv_resolved = assets["server"]

        self._bench_resume_semantic = bool(llm_models) and bool(getattr(pipeline, "SEMANTIC_POLISH", False))
        if llm_models and self.polisher is not None:
            self.shutdown_semantic()

        self._bench_running = True
        self._bench_kind = "combo"
        self._bench_in_center = True
        self._bench_bg = False
        cancel_ev = threading.Event()
        self._bench_cancel_ev = cancel_ev

        bc = getattr(self, "_bench_center", None)
        if bc is not None and bc.exists():
            bc.set_running_state(True, i18n.t("bc_combo_running"))

        threads = int(getattr(pipeline, "SEMANTIC_THREADS", 8))
        ngl = int(getattr(pipeline, "SEMANTIC_N_GPU_LAYERS", 0))
        hotwords = pipeline.load_hotword_entries()
        prompt_snap = semantic_mod.load_active_prompt_config(log=log)

        def detail_cb(payload):
            self.ui_q.put(("benchmark_detail", payload))

        def worker():
            try:
                result = combo_bench.run_combo_benchmark(
                    asr_models=asr_models,
                    llm_models=llm_models,
                    cases=cases,
                    include_plain_asr=include_plain_asr,
                    server_path=srv_resolved,
                    threads=threads,
                    n_gpu_layers=ngl,
                    hotwords=hotwords,
                    cancel_event=cancel_ev,
                    on_detail_progress=detail_cb,
                    cache_path=cache_path,
                    use_voice_cache=True,
                    force_redecode_asr=force_redecode_asr,
                    prompt_snapshot=prompt_snap,
                )
            except Exception as exc:
                result = {"error": str(exc), "results": []}
            if isinstance(result, dict):
                result["_cache_path"] = cache_path
            self.ui_q.put(("combo_benchmark_done", result))

        threading.Thread(target=worker, name="combo-benchmark", daemon=True).start()

    def _finish_combo_bench_ui(self, result, resume, was_cancelled):
        if self.exit_requested:
            return
        if self._is_dictation_busy():
            try:
                self.overlay.root.after(
                    300, lambda r=result, rs=resume, wc=was_cancelled: self._finish_combo_bench_ui(r, rs, wc)
                )
            except Exception:
                pass
            return
        if resume and bool(getattr(pipeline, "SEMANTIC_POLISH", False)) and not self.exit_requested:
            self.init_semantic_if_enabled()

        bc = getattr(self, "_bench_center", None)
        if bc is not None and bc.exists():
            bc.set_running_state(False)
        if was_cancelled:
            log("combo benchmark cancelled by user")
            return
        err = result.get("error")
        if err:
            self._show_modal_box(messagebox.showerror, i18n.t("bc_title"), i18n.t("bench_failed") % err)
            return
        cache_path = result.get("_cache_path")
        clean_res = {k: v for k, v in result.items() if not str(k).startswith("_")}
        try:
            bench_cache.update_combo_cache(clean_res, cache_path=cache_path)
        except Exception as exc:
            log("persist combo bench cache failed: %s" % exc)
        if bc is not None and bc.exists():
            bc.bring_to_front("combo")
            bc.on_combo_result(clean_res)
            # 组合评测已自动将 scope='both' 真声解码投影回写 asr_custom，顺带刷新 Tab 3 本人真声列
            bc.refresh_asr_view()
        if self.tray is not None and hasattr(self.tray, "refresh"):
            self.tray.refresh()

    def _combo_bench_done(self, result):
        self._bench_running = False
        self._bench_kind = None
        self._bench_in_center = False
        self._bench_bg = False
        resume = bool(self._bench_resume_semantic)
        self._bench_resume_semantic = False
        cancel_ev = self._bench_cancel_ev
        self._bench_cancel_ev = None
        was_cancelled = bool(result.get("cancelled")) or (cancel_ev is not None and cancel_ev.is_set())
        self._finish_combo_bench_ui(result, resume, was_cancelled)

    def _start_benchmark(self):
        if not self._bench_precheck("asr"):
            return

        self._bench_running = True
        self._bench_kind = "asr"
        self._bench_bg = False
        cancel_ev = threading.Event()
        self._bench_cancel_ev = cancel_ev

        win = self._open_bench_progress_window(
            i18n.t("bench_title"),
            i18n.t("bench_running"),
            i18n.t("bench_eta_preparing"),
            cancel_ev,
        )
        self._bench_win = win
        models_dir = self._active_models_dir()

        def progress_cb(kind, name):
            self.ui_q.put(("benchmark_progress", kind, name))

        def detail_cb(payload):
            self.ui_q.put(("benchmark_detail", payload))

        def worker():
            try:
                result = run_benchmark(
                    models_dir,
                    progress_cb,
                    cancel_event=cancel_ev,
                    use_suite=True,
                    on_detail_progress=detail_cb,
                )
            except Exception as e:
                result = {"error": str(e)}
            self.ui_q.put(("benchmark_done", result))

        threading.Thread(target=worker, name="asr-benchmark", daemon=True).start()

    def _start_semantic_benchmark(self):
        if not self._bench_precheck("semantic"):
            return
        base_dir = str(getattr(pipeline, "BASE_DIR", RUN_DIR))
        llm_dir = self._llm_models_dir()
        assets = semantic_mod.find_llm_assets(
            base_dir,
            server_path=getattr(pipeline, "SEMANTIC_SERVER_PATH", ""),
            model_path=getattr(pipeline, "SEMANTIC_MODEL_PATH", ""),
            llm_dir=llm_dir,
        )
        if not assets["ok"]:
            self._show_modal_box(
                messagebox.showinfo,
                i18n.t("sem_bench_title"),
                i18n.t("notify_semantic_missing_assets")
                % (assets["llm_dir"], ", ".join(assets["missing"])),
            )
            return

        # 方案一并发安全：测速前临时停掉常驻 llama-server 释放算力与内存，不改磁盘配置，收尾自动恢复
        self._bench_resume_semantic = bool(getattr(pipeline, "SEMANTIC_POLISH", False))
        if self.polisher is not None:
            self.shutdown_semantic()

        self._bench_running = True
        self._bench_kind = "semantic"
        self._bench_bg = False
        cancel_ev = threading.Event()
        self._bench_cancel_ev = cancel_ev

        win = self._open_bench_progress_window(
            i18n.t("sem_bench_title"),
            i18n.t("sem_bench_running"),
            i18n.t("sem_bench_eta_preparing"),
            cancel_ev,
        )
        self._bench_win = win
        threads = int(getattr(pipeline, "SEMANTIC_THREADS", 8))
        ngl = int(getattr(pipeline, "SEMANTIC_N_GPU_LAYERS", 0))
        srv_path = getattr(pipeline, "SEMANTIC_SERVER_PATH", "")
        cfg_model = getattr(pipeline, "SEMANTIC_MODEL_PATH", "")
        prompt_snap = semantic_mod.load_active_prompt_config(log=log)
        prompt_sig = semantic_bench.current_prompt_sig(prompt_snap)

        def detail_cb(payload):
            self.ui_q.put(("benchmark_detail", payload))

        def worker():
            try:
                result = semantic_bench.run_semantic_benchmark(
                    base_dir,
                    server_path=srv_path,
                    configured_model_path=cfg_model,
                    threads=threads,
                    n_gpu_layers=ngl,
                    cancel_event=cancel_ev,
                    on_detail_progress=detail_cb,
                    llm_dir=llm_dir,
                    prompt_snapshot=prompt_snap,
                )
            except Exception as exc:
                result = {"error": str(exc)}
            if isinstance(result, dict):
                result["_prompt_sig"] = prompt_sig
            self.ui_q.put(("semantic_benchmark_done", result))

        threading.Thread(target=worker, name="semantic-benchmark", daemon=True).start()

    def _bench_progress(self, kind, name):
        win = getattr(self, "_bench_win", None)
        if win is not None and win.winfo_exists():
            # 进度窗已接入详细进度（_bench_detail_progress）时不再用旧单行文案覆写 step_var
            if getattr(win, "_bench_state", None) is not None:
                return
            try:
                kids = win.winfo_children()
                if kids:
                    kids[0].config(text=i18n.t("bench_working") % name)
            except Exception:
                pass

    def _bench_detail_progress(self, payload):
        if getattr(self, "_bench_in_center", False):
            bc = getattr(self, "_bench_center", None)
            if bc is not None and bc.exists():
                bc.update_progress(payload)
            return
        win = getattr(self, "_bench_win", None)
        if win is None:
            return
        try:
            if not win.winfo_exists():
                return
        except Exception:
            return
        st = getattr(win, "_bench_state", None)
        if st is None or st["cancel_ev"].is_set():
            return
        phase = payload.get("phase", "")
        frac = float(payload.get("fraction") or 0.0)
        st["pbar"]["value"] = max(2, min(100, int(round(frac * 100))))
        elapsed = int(round(float(payload.get("elapsed_s") or 0.0)))
        eta = payload.get("eta_s")
        if phase == "suite":
            st["step_var"].set(i18n.t("bench_running"))
            st["eta_var"].set(i18n.t("bench_eta_preparing"))
        elif phase == "load":
            st["step_var"].set(
                i18n.t("bench_step_load")
                % (payload.get("model_idx", 1), max(1, payload.get("model_total", 1)), payload.get("model_name", ""))
            )
            if eta is not None:
                st["eta_var"].set(i18n.t("bench_eta_line") % (elapsed, max(1, int(round(float(eta))))))
        elif phase == "case":
            cur_lang = i18n.current_lang()
            case_lbl = (
                payload.get("case_label_zh")
                if cur_lang == "zh"
                else payload.get("case_label_en")
            ) or payload.get("case_label", "")
            st["step_var"].set(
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
                st["eta_var"].set(i18n.t("bench_eta_line") % (elapsed, max(0, int(round(float(eta))))))

    def _finish_bench_ui(self, result):
        if self.exit_requested:
            return
        if self._is_dictation_busy():
            # 后台边用边测完成时若恰逢听写/整理中，延后弹窗以免抢前台焦点触发防误贴拒贴
            try:
                self.overlay.root.after(300, lambda r=result: self._finish_bench_ui(r))
            except Exception:
                pass
            return
        in_center = bool(result.get("_in_center"))
        bc = getattr(self, "_bench_center", None)
        if in_center and bc is not None and bc.exists():
            bc.set_running_state(False)
        if result.get("error"):
            self._bench_show_error(result)
            return
        if not result.get("results"):
            self._show_modal_box(messagebox.showinfo, i18n.t("bench_title"), i18n.t("bench_no_models"))
            return
        self._persist_asr_bench_cache(
            result,
            mode=result.get("_mode", "all"),
            custom_dir=result.get("_custom_dir"),
            cache_path=result.get("_cache_path"),
            custom_v_sig=result.get("_custom_v_sig"),
        )
        hw_res = result.get("_hotword_result")
        if isinstance(hw_res, dict) and hw_res.get("results"):
            try:
                bench_cache.update_asr_hotword_cache(
                    hw_res["results"],
                    suite_version=hw_res.get("suite_version", "1.0.0"),
                    asr_language=str(getattr(pipeline, "ASR_LANGUAGE", "zh") or "zh"),
                    num_threads=int(getattr(pipeline, "NUM_THREADS_CFG", 8)),
                    cache_path=result.get("_cache_path"),
                )
            except Exception as exc:
                log("persist asr hotword cache from all-mode failed: %s" % exc)
        if self.tray is not None and hasattr(self.tray, "refresh"):
            self.tray.refresh()
        if in_center:
            if bc is not None and bc.exists():
                bc.bring_to_front("asr")
                bc.on_asr_result(result)
                bc.refresh_combo_selectors()
            return
        if bc is not None and bc.exists():
            bc.refresh_asr_view()
            bc.refresh_combo_selectors()
        self._show_bench_result(result)

    def _bench_done(self, result):
        self._bench_running = False
        self._bench_kind = None
        in_center = bool(result.get("_in_center")) or bool(getattr(self, "_bench_in_center", False))
        self._bench_in_center = False
        self._bench_bg = False
        cancel_ev = self._bench_cancel_ev
        self._bench_cancel_ev = None
        was_cancelled = bool(result.get("cancelled")) or (cancel_ev is not None and cancel_ev.is_set())
        win = self._bench_win
        if win is not None:
            try:
                if win.winfo_exists():
                    win.destroy()
            except Exception:
                pass
            self._bench_win = None
        if in_center:
            bc = getattr(self, "_bench_center", None)
            if bc is not None and bc.exists():
                bc.set_running_state(False)
        if was_cancelled:
            log("benchmark cancelled by user")
            return
        self._finish_bench_ui(result)

    def _finish_semantic_bench_ui(self, result, resume, was_cancelled):
        if self.exit_requested:
            return
        if self._is_dictation_busy():
            try:
                self.overlay.root.after(
                    300, lambda r=result, rs=resume, wc=was_cancelled: self._finish_semantic_bench_ui(r, rs, wc)
                )
            except Exception:
                pass
            return
        # 恢复常驻离线语义整理（测速前暂停过且仍处于开启态）
        if resume and bool(getattr(pipeline, "SEMANTIC_POLISH", False)) and not self.exit_requested:
            self.init_semantic_if_enabled()

        in_center = bool(result.get("_in_center"))
        bc = getattr(self, "_bench_center", None)
        if in_center and bc is not None and bc.exists():
            bc.set_running_state(False)

        if was_cancelled:
            log("semantic benchmark cancelled by user")
            return
        err = result.get("error")
        if err:
            if err in ("no_server", "no_models"):
                missing = "llama-server.exe" if err == "no_server" else "*.gguf"
                self._show_modal_box(
                    messagebox.showinfo,
                    i18n.t("sem_bench_title"),
                    i18n.t("notify_semantic_missing_assets") % (result.get("llm_dir", self._llm_models_dir()), missing),
                )
            else:
                self._show_modal_box(messagebox.showerror, i18n.t("sem_bench_title"), i18n.t("bench_failed") % err)
            return
        if not result.get("results"):
            self._show_modal_box(
                messagebox.showinfo,
                i18n.t("sem_bench_title"),
                i18n.t("notify_semantic_missing_assets") % (result.get("llm_dir", self._llm_models_dir()), "*.gguf"),
            )
            return
        # 落盘缓存供评测中心与托盘徽标复用
        try:
            srv_p = result.get("_server_path") or (
                semantic_mod.find_llm_assets(
                    str(getattr(pipeline, "BASE_DIR", RUN_DIR)),
                    server_path=getattr(pipeline, "SEMANTIC_SERVER_PATH", ""),
                    model_path=getattr(pipeline, "SEMANTIC_MODEL_PATH", ""),
                    llm_dir=self._llm_models_dir(),
                ).get("server")
                or ""
            )
            p_sig = result.get("_prompt_sig") or semantic_bench.current_prompt_sig()
            bench_cache.update_llm_builtin_cache(
                result.get("results") or [],
                server_path=srv_p,
                threads=int(result.get("threads", getattr(pipeline, "SEMANTIC_THREADS", 8))),
                n_gpu_layers=int(result.get("n_gpu_layers", getattr(pipeline, "SEMANTIC_N_GPU_LAYERS", 0))),
                prompt_sig=p_sig,
                case_count=int(result.get("case_count", len(semantic_bench.TEST_CASES))),
                cache_path=result.get("_cache_path"),
            )
        except Exception as exc:
            log("persist llm bench cache failed: %s" % exc)
        if self.tray is not None and hasattr(self.tray, "refresh"):
            self.tray.refresh()
        if in_center:
            if bc is not None and bc.exists():
                bc.bring_to_front("llm")
                bc.on_llm_result(result)
            return
        if bc is not None and bc.exists():
            bc.refresh_llm_view()
        self._show_semantic_bench_result(result)

    def _semantic_bench_done(self, result):
        self._bench_running = False
        self._bench_kind = None
        in_center = bool(result.get("_in_center")) or bool(getattr(self, "_bench_in_center", False))
        self._bench_in_center = False
        self._bench_bg = False
        resume = bool(self._bench_resume_semantic)
        self._bench_resume_semantic = False
        cancel_ev = self._bench_cancel_ev
        self._bench_cancel_ev = None
        was_cancelled = bool(result.get("cancelled")) or (cancel_ev is not None and cancel_ev.is_set())
        win = self._bench_win
        if win is not None:
            try:
                if win.winfo_exists():
                    win.destroy()
            except Exception:
                pass
            self._bench_win = None
        if in_center:
            bc = getattr(self, "_bench_center", None)
            if bc is not None and bc.exists():
                bc.set_running_state(False)
        self._finish_semantic_bench_ui(result, resume, was_cancelled)

    def _bench_show_error(self, result):
        if result.get("error") == "no_audio":
            self._show_modal_box(messagebox.showinfo, i18n.t("bench_title"), i18n.t("bench_no_audio"))
        else:
            self._show_modal_box(
                messagebox.showerror,
                i18n.t("bench_title"),
                i18n.t("bench_failed") % result.get("error"),
            )

    def _show_bench_result(self, result):
        prev = getattr(self, "_bench_result_win", None)
        if prev is not None:
            try:
                if prev.winfo_exists():
                    prev.destroy()
            except Exception:
                pass
            self._bench_result_win = None

        rows = list(result.get("results") or [])
        has_acc = bool(result.get("has_accuracy"))
        lang = i18n.current_lang()

        top = tk.Toplevel(self.overlay.root)
        top.title(i18n.t("bench_result_title"))
        self._bench_result_win = top

        def _close(_ev=None):
            self._bench_result_win = None
            try:
                top.destroy()
            except Exception:
                pass

        top.protocol("WM_DELETE_WINDOW", _close)
        top.bind("<Escape>", _close)
        top.bind("<Destroy>", lambda ev: setattr(self, "_bench_result_win", None) if ev.widget is top else None)

        tree = None
        detail_hdr_var = tk.StringVar(value=i18n.t("bench_detail_empty"))
        detail_txt = None
        selected_row = {"row": None}

        if has_acc:
            cols = ("model", "type", "field_acc", "accuracy", "punct", "speed", "load")
            heads = (
                i18n.t("bench_col_model"),
                i18n.t("bench_col_type"),
                i18n.t("bench_col_field_acc"),
                i18n.t("bench_col_accuracy"),
                i18n.t("bench_col_punct"),
                i18n.t("bench_col_speed"),
                i18n.t("bench_col_load"),
            )
            widths = (205, 120, 85, 80, 70, 175, 60)
        else:
            cols = ("model", "type", "load", "rtf_short", "rtf_long", "verdict")
            heads = (
                i18n.t("bench_col_model"),
                i18n.t("bench_col_type"),
                i18n.t("bench_col_load"),
                i18n.t("bench_col_rtf_short"),
                i18n.t("bench_col_rtf_long"),
                i18n.t("bench_col_verdict"),
            )
            widths = (220, 100, 70, 85, 85, 85)

        row_map = {}
        try:
            frame = tk.Frame(top)
            frame.pack(fill="x", padx=12, pady=(12, 6))
            tree_sb = ttk.Scrollbar(frame, orient="vertical")
            tree = ttk.Treeview(
                frame, columns=cols, show="headings",
                height=min(max(len(rows), 2), 8), selectmode="browse",
                yscrollcommand=tree_sb.set,
            )
            tree_sb.config(command=tree.yview)
            for cid, head, w in zip(cols, heads, widths):
                tree.heading(cid, text=head)
                tree.column(cid, width=w, anchor="w")
            for idx, r in enumerate(rows):
                iid = "r%d" % idx
                row_map[iid] = r
                if has_acc:
                    tier_key = r.get("speed_tier") or bench_suite.speed_tier_key(r.get("rtf_long", 0), r.get("ok", False))
                    tier_txt = i18n.t(tier_key)
                    speed_cell = (
                        "%s (RTF %.2f)" % (tier_txt, float(r.get("rtf_long", 0.0)))
                        if r.get("ok")
                        else tier_txt
                    )
                    f_val = r.get("field_accuracy_pct")
                    if f_val is None:
                        f_val = r.get("accuracy_pct")
                    field_cell = (
                        "%.1f%%" % float(f_val)
                        if r.get("ok") and f_val is not None
                        else "-"
                    )
                    acc_cell = (
                        "%.1f%%" % float(r["accuracy_pct"])
                        if r.get("ok") and r.get("accuracy_pct") is not None
                        else "-"
                    )
                    punct_cell = (
                        "%.1f%%" % float(r["punct_pct"])
                        if r.get("ok") and r.get("punct_pct") is not None
                        else "-"
                    )
                    vals = (r["name"], pipeline.format_model_type(r["type"]), field_cell, acc_cell, punct_cell, speed_cell, r["load_s"])
                else:
                    if not r.get("ok"):
                        verdict = i18n.t("bench_verdict_fail")
                    elif r.get("rtf_long", 0) >= 1.0:
                        verdict = i18n.t("bench_verdict_slow")
                    else:
                        verdict = i18n.t("bench_verdict_ok")
                    vals = (r["name"], pipeline.format_model_type(r["type"]), r["load_s"], r["rtf_short"], r["rtf_long"], verdict)
                tree.insert("", "end", iid=iid, values=vals)
            tree_sb.pack(side="right", fill="y")
            tree.pack(side="left", fill="x", expand=True)
        except Exception:
            tree = None

        custom_cnt = int(result.get("custom_count", 0))
        if result.get("suite_version"):
            info = i18n.t("bench_audio_info") % (
                result.get("suite_version", ""),
                int(result.get("case_count", 0)),
                float(result.get("audio_sec", 0)),
                float(result.get("long_sec", 0)),
            )
            if custom_cnt > 0:
                info += i18n.t("bench_custom_count_note") % custom_cnt
        else:
            info = i18n.t("bench_audio_info_legacy") % (
                float(result.get("audio_sec", 0)),
                float(result.get("long_sec", 0)),
            )
        reco_fast = result.get("reco_fast") or ""
        reco_acc = result.get("reco_accurate") or ""
        rows_by_name = {r.get("name"): r for r in rows}

        def _reco_suffix(mname):
            mr = rows_by_name.get(mname) or {}
            notes_p = []
            rtf_v = float(mr.get("rtf_long", 0.0) or 0.0)
            wait_10s = mr.get("est_wait_10s")
            if wait_10s is None:
                wait_10s = round(10.0 * rtf_v, 1)
            if float(wait_10s) >= 2.0:
                notes_p.append(i18n.t("bench_wait_10s_note") % float(wait_10s))
            pp = mr.get("punct_pct")
            if pp is not None and float(pp) < 30.0:
                notes_p.append(i18n.t("bench_nopunct_tip"))
            return ("（" + "；".join(notes_p) + "）" if lang == "zh" else " (" + "; ".join(notes_p) + ")") if notes_p else ""

        if has_acc and (reco_fast or reco_acc):
            if reco_fast and reco_acc and reco_fast == reco_acc:
                info += "\n" + (i18n.t("bench_reco_both_same") % reco_acc) + _reco_suffix(reco_acc)
            elif reco_acc and reco_fast:
                info += "\n" + (i18n.t("bench_reco_split") % (reco_acc + _reco_suffix(reco_acc), reco_fast + _reco_suffix(reco_fast)))
            else:
                pick = reco_acc or reco_fast
                info += "\n" + (i18n.t("bench_reco") % pick) + _reco_suffix(pick)
        elif result.get("reco"):
            info += "\n" + i18n.t("bench_reco") % result["reco"]
        else:
            info += "\n" + i18n.t("bench_reco_none")

        lbl = tk.Label(top, text=info, font=("Microsoft YaHei", 10, "bold"), justify="left", anchor="w", wraplength=780)
        lbl.pack(fill="x", padx=12, pady=(2, 4))

        if has_acc:
            hdr_lbl = tk.Label(
                top, textvariable=detail_hdr_var, font=("Microsoft YaHei", 9),
                fg="#1F3A5F", justify="left", anchor="w",
            )
            hdr_lbl.pack(fill="x", padx=12, pady=(4, 2))
            det_frame = tk.Frame(top)
            det_frame.pack(fill="both", expand=True, padx=12, pady=(0, 6))
            det_sb = ttk.Scrollbar(det_frame, orient="vertical")
            detail_txt = tk.Text(
                det_frame, height=11, wrap="word", font=("Microsoft YaHei", 9),
                bg="#FAFAFB", fg="#1F1F1F", bd=1, relief="solid",
                yscrollcommand=det_sb.set, state="disabled",
            )
            det_sb.config(command=detail_txt.yview)
            det_sb.pack(side="right", fill="y")
            detail_txt.pack(side="left", fill="both", expand=True)
            detail_txt.tag_configure("case_hdr", foreground="#1F3A5F", font=("Microsoft YaHei", 9, "bold"))
            detail_txt.tag_configure("custom_hdr", foreground="#0F766E", font=("Microsoft YaHei", 9, "bold"))
            detail_txt.tag_configure("diff", foreground="#C0392B", background="#FDECEC")
            detail_txt.tag_configure("muted", foreground="#5F6B76")

        expl = tk.Label(
            top, text=i18n.t("bench_explain"), font=("Microsoft YaHei", 9),
            fg="#5F6B76", justify="left", anchor="w", wraplength=780,
        )
        expl.pack(fill="x", padx=12, pady=(2, 6))

        btn_bar = tk.Frame(top)
        btn_bar.pack(fill="x", padx=12, pady=(2, 12))

        def _switch_selected():
            row = selected_row["row"]
            if not row or not row.get("path"):
                return
            target = row["path"]
            if self._switch_model_dir(target):
                _close()

        switch_btn = tk.Button(
            btn_bar, text=i18n.t("bench_switch_btn"),
            command=_switch_selected, state="disabled", width=20,
        )
        switch_btn.pack(side="left")
        voice_btn = None
        if has_acc:
            voice_btn = tk.Button(
                btn_bar, text=i18n.t("bench_record_custom_btn"),
                command=lambda: self._open_custom_voice_dialog(), padx=10,
            )
            voice_btn.pack(side="left", padx=(8, 0))
        close_btn = tk.Button(btn_bar, text=i18n.t("help_close"), command=_close, width=12)
        close_btn.pack(side="right")

        def _render_detail(row):
            selected_row["row"] = row
            can_switch = bool(row and row.get("ok") and row.get("path") and os.path.isdir(row.get("path", "")))
            try:
                switch_btn.config(state="normal" if can_switch else "disabled")
            except Exception:
                pass
            if detail_txt is None:
                return
            detail_txt.config(state="normal")
            detail_txt.delete("1.0", "end")
            if not row:
                detail_hdr_var.set(i18n.t("bench_detail_empty"))
                detail_txt.config(state="disabled")
                return
            wait_10s = row.get("est_wait_10s")
            if wait_10s is None:
                wait_10s = round(10.0 * float(row.get("rtf_long", 0.0) or 0.0), 1)
            detail_hdr_var.set(i18n.t("bench_detail_header") % (row["name"], float(wait_10s)))
            cases = list(row.get("cases") or [])
            if not cases:
                err_msg = row.get("error") or i18n.t("bench_verdict_fail")
                detail_txt.insert("end", str(err_msg) + "\n", "diff")
            # 优先展示本人真声 -> 困难实战工况 -> 清晰基线
            ordered_cases = sorted(
                cases,
                key=lambda c: (0 if c.get("is_custom") else (1 if c.get("is_field") else 2)),
            )
            for c in ordered_cases:
                cname = c.get("label_zh") if lang == "zh" else c.get("label_en")
                acc_s = ("%.1f%%" % c["accuracy_pct"]) if c.get("accuracy_pct") is not None else "-"
                pnc_s = ("%.1f%%" % c["punct_pct"]) if c.get("punct_pct") is not None else "-"
                hdr_tag = "custom_hdr" if c.get("is_custom") else "case_hdr"
                prefix = (i18n.t("bench_tag_custom") + " ") if c.get("is_custom") else (
                    (i18n.t("bench_tag_field") + " ") if c.get("is_field") else ""
                )
                acc_lbl = i18n.t("bench_col_accuracy").rstrip("% ").strip()
                pnc_lbl = i18n.t("bench_col_punct").rstrip("% ").strip()
                detail_txt.insert(
                    "end",
                    "%s[%s] RTF %.2f | %s %s | %s %s\n"
                    % (prefix, cname or c.get("id", ""), float(c.get("rtf", 0.0)),
                       acc_lbl, acc_s,
                       pnc_lbl, pnc_s),
                    hdr_tag,
                )
                ref = c.get("ref", "")
                hyp = c.get("hyp", "")
                if ref and hyp:
                    ref_spans, hyp_spans = bench_suite.diff_transcript_spans(ref, hyp)
                    detail_txt.insert("end", "  " + i18n.t("bench_detail_ref"), "muted")
                    for tag, seg_txt in ref_spans:
                        detail_txt.insert("end", seg_txt, "diff" if tag == "diff" else "")
                    detail_txt.insert("end", "\n")
                    detail_txt.insert("end", "  " + i18n.t("bench_detail_hyp"), "muted")
                    for tag, seg_txt in hyp_spans:
                        detail_txt.insert("end", seg_txt, "diff" if tag == "diff" else "")
                    detail_txt.insert("end", "\n\n")
                else:
                    detail_txt.insert("end", "  " + i18n.t("bench_detail_ref"), "muted")
                    detail_txt.insert("end", ref + "\n")
                    detail_txt.insert("end", "  " + i18n.t("bench_detail_hyp"), "muted")
                    detail_txt.insert("end", (hyp or "-") + "\n\n", "diff" if not hyp else "")
            detail_txt.config(state="disabled")

        def _select_row(iid):
            if tree is not None and iid in row_map:
                tree.selection_set(iid)
                tree.focus(iid)
                _render_detail(row_map[iid])

        if tree is not None:
            def _on_select(_ev=None):
                sel = tree.selection()
                if sel and sel[0] in row_map:
                    _render_detail(row_map[sel[0]])
            tree.bind("<<TreeviewSelect>>", _on_select)
            # 准确度优先：默认选中实战最准推荐模型（无则取第一行）
            default_iid = None
            target_name = result.get("reco_accurate") or result.get("reco") or ""
            for iid, r in row_map.items():
                if target_name and r.get("name") == target_name:
                    default_iid = iid
                    break
            if default_iid is None and row_map:
                default_iid = next(iter(row_map))
            if default_iid is not None:
                _select_row(default_iid)

        top._result_state = {
            "tree": tree,
            "detail_text": detail_txt,
            "voice_btn": voice_btn,
            "rows": rows,
            "row_map": row_map,
            "select_row": _select_row,
            "switch_selected": _switch_selected,
            "close": _close,
        }
        top.update_idletasks()
        sw, sh = top.winfo_screenwidth(), top.winfo_screenheight()
        ww = max(820 if has_acc else 660, top.winfo_reqwidth())
        wh = max(570 if has_acc else 340, top.winfo_reqheight())
        top.geometry("%dx%d+%d+%d" % (min(ww, sw - 40), min(wh, sh - 80), max(20, (sw - ww) // 2), max(30, (sh - wh) // 3)))

    def _show_semantic_bench_result(self, result):
        prev = getattr(self, "_sem_bench_result_win", None)
        if prev is not None:
            try:
                if prev.winfo_exists():
                    prev.destroy()
            except Exception:
                pass
            self._sem_bench_result_win = None

        rows = list(result.get("results") or [])
        lang = i18n.current_lang()

        top = tk.Toplevel(self.overlay.root)
        top.title(i18n.t("sem_bench_result_title"))
        self._sem_bench_result_win = top

        def _close(_ev=None):
            self._sem_bench_result_win = None
            try:
                top.destroy()
            except Exception:
                pass

        top.protocol("WM_DELETE_WINDOW", _close)
        top.bind("<Escape>", _close)
        top.bind("<Destroy>", lambda ev: setattr(self, "_sem_bench_result_win", None) if ev.widget is top else None)

        cols = ("model", "size", "boot", "speed", "pass_rate", "anti_answer")
        heads = (
            i18n.t("bench_col_model"),
            i18n.t("sem_bench_col_size"),
            i18n.t("bench_col_load"),
            i18n.t("sem_bench_col_speed"),
            i18n.t("sem_bench_col_pass"),
            i18n.t("sem_bench_col_anti_answer"),
        )
        widths = (225, 75, 60, 175, 105, 95)

        row_map = {}
        selected_row = {"row": None}
        tree = None
        try:
            frame = tk.Frame(top)
            frame.pack(fill="x", padx=12, pady=(12, 6))
            tree_sb = ttk.Scrollbar(frame, orient="vertical")
            tree = ttk.Treeview(
                frame, columns=cols, show="headings",
                height=min(max(len(rows), 2), 8), selectmode="browse",
                yscrollcommand=tree_sb.set,
            )
            tree_sb.config(command=tree.yview)
            for cid, head, w in zip(cols, heads, widths):
                tree.heading(cid, text=head)
                tree.column(cid, width=w, anchor="w")
            for idx, r in enumerate(rows):
                iid = "s%d" % idx
                row_map[iid] = r
                mb = float(r.get("model_mb") or 0.0)
                size_cell = ("%.1f GB" % (mb / 1024.0)) if mb >= 1024.0 else ("%.0f MB" % mb)
                tier_key = r.get("speed_tier") or semantic_bench.semantic_speed_tier_key(r.get("p95_s", 0.0), r.get("ok", False))
                tier_txt = i18n.t(tier_key)
                speed_cell = (
                    "%s (%.2fs)" % (tier_txt, float(r.get("p95_s", 0.0)))
                    if r.get("ok")
                    else tier_txt
                )
                default_case_cnt = len(semantic_bench.TEST_CASES)
                pass_cell = (
                    "%d/%d (%.0f%%)" % (int(r.get("passed", 0)), int(r.get("total", default_case_cnt)), float(r.get("pass_rate_pct", 0.0)))
                    if r.get("ok")
                    else "-"
                )
                aa_cell = (
                    "%d/%d" % (int(r.get("anti_answer_passed", 0)), int(r.get("anti_answer_total", 4)))
                    if r.get("ok")
                    else "-"
                )
                vals = (r["name"], size_cell, "%.1fs" % float(r.get("boot_s", 0.0)), speed_cell, pass_cell, aa_cell)
                tree.insert("", "end", iid=iid, values=vals)
            tree_sb.pack(side="right", fill="y")
            tree.pack(side="left", fill="x", expand=True)
        except Exception:
            tree = None

        default_case_cnt = len(semantic_bench.TEST_CASES)
        ngl_cfg = int(result.get("n_gpu_layers", 0))
        if ngl_cfg != 0:
            ngl_lbl = "all" if ngl_cfg < 0 else str(ngl_cfg)
            info = i18n.t("sem_bench_info_gpu") % (
                int(result.get("case_count", default_case_cnt)),
                int(result.get("threads", 8)),
                ngl_lbl,
            )
            if any(r.get("ok") and int(r.get("effective_n_gpu_layers", ngl_cfg)) == 0 for r in rows):
                info += i18n.t("sem_bench_gpu_fallback_note")
        else:
            info = i18n.t("sem_bench_info") % (
                int(result.get("case_count", default_case_cnt)),
                int(result.get("threads", 8)),
            )
        reco_fast = result.get("reco_fast") or ""
        reco_acc = result.get("reco_accurate") or ""
        if reco_fast and reco_acc and reco_fast == reco_acc:
            info += "\n" + i18n.t("sem_bench_reco_both_same") % reco_fast
        elif reco_fast and reco_acc:
            info += "\n" + i18n.t("sem_bench_reco_split") % (reco_fast, reco_acc)
        elif reco_fast or reco_acc:
            info += "\n" + i18n.t("bench_reco") % (reco_fast or reco_acc)
        else:
            info += "\n" + i18n.t("sem_bench_reco_none")

        tk.Label(top, text=info, font=("Microsoft YaHei", 10, "bold"), justify="left", anchor="w").pack(
            fill="x", padx=12, pady=(2, 4)
        )

        detail_hdr_var = tk.StringVar(value=i18n.t("sem_bench_detail_empty"))
        tk.Label(
            top, textvariable=detail_hdr_var, font=("Microsoft YaHei", 9),
            fg="#1F3A5F", justify="left", anchor="w",
        ).pack(fill="x", padx=12, pady=(4, 2))

        det_frame = tk.Frame(top)
        det_frame.pack(fill="both", expand=True, padx=12, pady=(0, 6))
        det_sb = ttk.Scrollbar(det_frame, orient="vertical")
        detail_txt = tk.Text(
            det_frame, height=11, wrap="word", font=("Microsoft YaHei", 9),
            bg="#FAFAFB", fg="#1F1F1F", bd=1, relief="solid",
            yscrollcommand=det_sb.set, state="disabled",
        )
        det_sb.config(command=detail_txt.yview)
        det_sb.pack(side="right", fill="y")
        detail_txt.pack(side="left", fill="both", expand=True)
        detail_txt.tag_configure("case_hdr", foreground="#1F3A5F", font=("Microsoft YaHei", 9, "bold"))
        detail_txt.tag_configure("fail_hdr", foreground="#B91C1C", font=("Microsoft YaHei", 9, "bold"))
        detail_txt.tag_configure("diff", foreground="#C0392B", background="#FDECEC")
        detail_txt.tag_configure("muted", foreground="#5F6B76")

        tk.Label(
            top, text=i18n.t("sem_bench_explain"), font=("Microsoft YaHei", 9),
            fg="#5F6B76", justify="left", anchor="w", wraplength=740,
        ).pack(fill="x", padx=12, pady=(2, 6))

        btn_bar = tk.Frame(top)
        btn_bar.pack(fill="x", padx=12, pady=(2, 12))

        def _switch_selected():
            row = selected_row["row"]
            if not row or not row.get("path"):
                return
            if self._select_llm_model(row["path"], auto_enable=True):
                _close()

        sem_already_on = bool(getattr(pipeline, "SEMANTIC_POLISH", False))
        btn_label = i18n.t("bench_switch_btn") if sem_already_on else i18n.t("sem_bench_switch_enable_btn")
        switch_btn = tk.Button(
            btn_bar, text=btn_label, command=_switch_selected, state="disabled", padx=12, pady=3
        )
        switch_btn.pack(side="left")
        tk.Button(btn_bar, text=i18n.t("help_close"), command=_close, padx=12, pady=3).pack(side="right")

        def _render_detail(row):
            selected_row["row"] = row
            can_switch = bool(row and row.get("ok") and row.get("path") and semantic_mod._is_valid_gguf_file(row["path"]))
            try:
                switch_btn.config(state="normal" if can_switch else "disabled")
            except Exception:
                pass
            detail_txt.config(state="normal")
            detail_txt.delete("1.0", "end")
            if not row:
                detail_hdr_var.set(i18n.t("sem_bench_detail_empty"))
                detail_txt.config(state="disabled")
                return
            if not row.get("ok"):
                detail_hdr_var.set(i18n.t("sem_bench_detail_header_fail") % row["name"])
            else:
                detail_hdr_var.set(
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
            cases = list(row.get("cases") or [])
            if not cases:
                err_msg = row.get("error") or i18n.t("sem_speed_fail")
                detail_txt.insert("end", str(err_msg) + "\n", "diff")
            # 未通过用例置顶显示，并将原因码译为面向非技术用户的双语人话短语
            ordered = sorted(cases, key=lambda c: (0 if not c.get("ok") else 1, c.get("id", "")))
            for c in ordered:
                cname = c.get("label_zh") if lang == "zh" else c.get("label_en")
                ok_flag = bool(c.get("ok"))
                tag_lbl = i18n.t("sem_bench_case_pass") if ok_flag else i18n.t("sem_bench_case_fail")
                hdr_line = "[%s · %s] %.2fs" % (tag_lbl, cname or c.get("kind", ""), float(c.get("dt_s", 0.0)))
                if not ok_flag and c.get("reasons"):
                    human_reasons = self._format_sem_reasons(c["reasons"])
                    hdr_line += "  (%s)" % "；".join(human_reasons) if lang == "zh" else "  (%s)" % "; ".join(human_reasons)
                detail_txt.insert("end", hdr_line + "\n", "case_hdr" if ok_flag else "fail_hdr")
                detail_txt.insert("end", "  " + i18n.t("sem_bench_detail_in"), "muted")
                detail_txt.insert("end", (c.get("in") or "") + "\n")
                detail_txt.insert("end", "  " + i18n.t("sem_bench_detail_out"), "muted")
                detail_txt.insert("end", (c.get("out") or "-") + "\n\n", "" if ok_flag else "diff")
            detail_txt.config(state="disabled")

        def _select_row(iid):
            if tree is not None and iid in row_map:
                tree.selection_set(iid)
                tree.focus(iid)
                _render_detail(row_map[iid])

        if tree is not None:
            def _on_select(_ev=None):
                sel = tree.selection()
                if sel and sel[0] in row_map:
                    _render_detail(row_map[sel[0]])
            tree.bind("<<TreeviewSelect>>", _on_select)
            default_iid = None
            target_name = result.get("reco_fast") or result.get("reco_accurate") or ""
            for iid, r in row_map.items():
                if target_name and r.get("name") == target_name:
                    default_iid = iid
                    break
            if default_iid is None and row_map:
                default_iid = next(iter(row_map))
            if default_iid is not None:
                _select_row(default_iid)

        top._result_state = {
            "tree": tree,
            "detail_text": detail_txt,
            "switch_btn": switch_btn,
            "rows": rows,
            "row_map": row_map,
            "select_row": _select_row,
            "switch_selected": _switch_selected,
            "close": _close,
        }
        top.update_idletasks()
        sw, sh = top.winfo_screenwidth(), top.winfo_screenheight()
        ww = max(780, top.winfo_reqwidth())
        wh = max(560, top.winfo_reqheight())
        top.geometry("%dx%d+%d+%d" % (min(ww, sw - 40), min(wh, sh - 80), max(20, (sw - ww) // 2), max(30, (sh - wh) // 3)))

    def _confirm_quit(self):
        """退出二次确认（tray_kit.confirm_quit_dialog）。

        旧内联版没有 <Escape> 绑定——GUI 实测按 Esc 关不掉弹窗；模板版有。
        降级链（禁止跳过确认）：富对话框 → 原生 askyesno → 链路不可用时放行退出。
        勾选项 = 退出后是否自动安装已下载的更新；勾选动作即落盘（点取消也留存）。

        三态必须分开（与 dsh/ocx 的 `_decide_quit` 同形）：
          None              → 弹窗链路整个不可用（**不是**用户作答）⇒ 放行退出，
                              且 `quit_apply_update = False`（**不沿用已存勾选**）
          {"go": False}     → 用户明确取消（Esc / 关窗 / 「取消」）⇒ 不退出
          {"go": True, ...} → 用户确认 ⇒ 退出，并按已存勾选决定是否应用更新
        两条边界都要守住：
          *「不可用 ⇒ 放行」**不等于**「默认 go=True」——确认框没被拆掉时问到就听用户的；
          *「不可用 ⇒ 放行退出」**也不等于**「不可用时照用户上次的勾选执行副作用」——
            用户这次没被问过，就必须选"保住现场"的那一侧（dsh/ocx 末级硬编码 False）。
        依据：tray_kit.confirm_quit_dialog 的 docstring 第 161 行说「取消返回 None」，
        但实现里取消只 destroy，result 保持 `{"go": False, ...}`，第 220 行
        `return result or None` 因此**恒为 dict**——取消不会被误当成「链路不可用」，
        这正是三态能分开的前提。（该 docstring 与实现不符，已上报模板侧。）
        """
        if getattr(self, "_migrating_models", False):
            self._show_modal_box(
                messagebox.showwarning,
                i18n.t("mig_title"),
                i18n.t("mig_quit_blocked"),
            )
            return
        if getattr(self, "_quit_dialog_open", False):
            return
        self._quit_dialog_open = True
        try:
            cfg = load_config_dict()
            checked = bool(cfg.get("quit_apply_update", True))

            def _persist(value):
                c = load_config_dict()
                c["quit_apply_update"] = bool(value)
                save_config_dict(c)

            # 本函数由 ui_q 的 "quit_confirm" 事件在 Tk 线程上派发（见 poll），所以
            # confirm_quit_dialog 可直接拿 self.overlay.root 当 parent，无需 ui_post 封送。
            choice = None
            try:
                # 2.0.2：弹窗全部用户可见文案经参数注入 i18n 词条（模板不再硬编码中文）
                choice = tray_kit.confirm_quit_dialog(
                    APP_NAME, i18n.t("quit_confirm_cleanup"), checked,
                    parent=self.overlay.root, on_change=_persist,
                    title=i18n.t("quit_confirm_title"),
                    body_text=i18n.t("quit_confirm_body"),
                    confirm_text=i18n.t("quit_confirm_yes"),
                    cancel_text=i18n.t("quit_confirm_no"))
            except Exception as exc:
                log("quit dialog failed (%s: %s); falling back to native confirm"
                    % (type(exc).__name__, exc))
                try:
                    go = messagebox.askyesno(APP_NAME, i18n.t("quit_confirm_body"),
                                             parent=self.overlay.root)
                    choice = {"go": bool(go), "stop_service": checked}
                except Exception as exc2:
                    # Tk 运行时缺失 / 会话不可交互：这**不是**用户作答，交给下面 None 分支放行。
                    log("native confirm failed (%s: %s)" % (type(exc2).__name__, exc2))
                    choice = None
            if choice is None:
                log("quit confirm unavailable; quitting WITHOUT applying the pending update")
                self.quit_apply_update = False
                self.ui_q.put(("exit",))
                return
            if not choice.get("go"):
                log("quit cancelled by user")
                return
            # 勾选状态已随勾选动作落盘；记住最终值供退出收尾决定是否执行更新替换
            self.quit_apply_update = bool(load_config_dict().get("quit_apply_update", True))
            self.ui_q.put(("exit",))
        finally:
            self._quit_dialog_open = False

    def _set_recording(self, recording):
        if self.on_state_change:
            self.on_state_change(recording)

    def _refresh_models(self):
        pipeline.invalidate_models_cache()
        models = pipeline.list_models_cached(self._active_models_dir(), force=True)
        tray = getattr(self, "tray", None)
        if tray is not None and hasattr(tray, "refresh"):
            tray.refresh()
        if getattr(self, "notify", None):
            self.notify(i18n.t("notify_models_refreshed") % len(models))

    def _open_folder_safe(self, path_str):
        try:
            p = Path(path_str)
            p.mkdir(parents=True, exist_ok=True)
            try:
                os.startfile(str(p))
            except Exception:
                subprocess.Popen(["explorer.exe", str(p)])
        except Exception as exc:
            log("open folder failed (%s): %s" % (path_str, exc))
            if getattr(self, "notify", None):
                self.notify(str(exc))

    def _open_asr_dir(self):
        self._open_folder_safe(self._active_models_dir())

    def _open_llm_dir(self):
        self._open_folder_safe(self._llm_models_dir())

    def _refresh_llm_models(self):
        semantic_mod.invalidate_llm_models_cache()
        models = semantic_mod.list_llm_models_cached(
            str(getattr(pipeline, "BASE_DIR", RUN_DIR)),
            llm_dir=self._llm_models_dir(),
        )
        tray = getattr(self, "tray", None)
        if tray is not None and hasattr(tray, "refresh"):
            tray.refresh()
        if getattr(self, "notify", None):
            self.notify(i18n.t("notify_llm_models_refreshed") % len(models))

    def _select_llm_model(self, chosen_file, auto_enable=False):
        if not chosen_file:
            return False
        bench_cache.stop_wav_playback()
        if self._is_dictation_busy():
            if self.notify:
                self.notify(i18n.t("notify_busy_recording"))
            return False
        if self._is_mic_dialog_busy():
            if self.notify:
                self.notify(i18n.t(self._mic_dialog_busy_key()))
            return False
        if getattr(self, "_model_switching", False):
            if self.notify:
                self.notify(i18n.t("notify_model_switching_busy"))
            return False
        if self._bench_running:
            if self.notify:
                self.notify(i18n.t("notify_busy_benchmark"))
            return False
        if getattr(self, "_migrating_models", False):
            if self.notify:
                self.notify(i18n.t("notify_busy_migrating"))
            return False
        if not semantic_mod._is_valid_gguf_file(chosen_file):
            if self.notify:
                self.notify(i18n.t("notify_llm_invalid_file") % chosen_file)
            return False

        norm_file = os.path.normpath(os.path.abspath(str(chosen_file)))
        stem = Path(norm_file).stem
        base_dir = str(getattr(pipeline, "BASE_DIR", RUN_DIR))
        want_active = bool(getattr(pipeline, "SEMANTIC_POLISH", False)) or bool(auto_enable)

        if want_active:
            assets = semantic_mod.find_llm_assets(
                base_dir,
                server_path=getattr(pipeline, "SEMANTIC_SERVER_PATH", ""),
                model_path=norm_file,
                llm_dir=self._llm_models_dir(),
            )
            if not assets["ok"]:
                if self.notify:
                    self.notify(
                        i18n.t("notify_semantic_missing_assets")
                        % (assets["llm_dir"], ", ".join(assets["missing"]))
                    )
                return False

        # 位于程序目录内部时保存便携相对路径，移动绿色目录不丢模型指向（双边 resolve 消弭 Windows 8.3 短名差异）
        try:
            rel_candidate = Path(norm_file).resolve().relative_to(Path(base_dir).resolve())
            saved_model_path = rel_candidate.as_posix()
        except ValueError:
            saved_model_path = norm_file

        patch = {"semantic_model_path": saved_model_path}
        if auto_enable:
            patch["semantic_polish"] = True
        try:
            save_config_dict(patch)
            load_config()
        except Exception as exc:
            log("save semantic_model_path failed: %s" % exc)
            if self.notify:
                self.notify(i18n.t("notify_semantic_failed") % exc)
            return False

        semantic_mod.invalidate_llm_models_cache()
        tray = getattr(self, "tray", None)
        if tray is not None and hasattr(tray, "refresh"):
            tray.refresh()

        if not want_active:
            # 语义整理当前处于关闭态：只记住选定模型并提示，不擅自拉起 500MB+ 子进程
            if self.notify:
                self.notify(i18n.t("notify_llm_selected_off") % stem)
            bc = getattr(self, "_bench_center", None)
            if bc is not None and bc.exists():
                bc.refresh_active_badges()
            return True

        self.shutdown_semantic()
        gen = self._semantic_gen
        self.polisher = self._build_polisher(gen)
        if self.notify:
            self.notify(i18n.t("notify_llm_switching") % stem)
        bc = getattr(self, "_bench_center", None)
        if bc is not None and bc.exists():
            bc.refresh_active_badges()
        self.polisher.start_warmup(
            on_ready=lambda g=gen: self.ui_q.put(("semantic_ready", g)),
            on_fail=lambda err, g=gen: self.ui_q.put(("semantic_degraded", g, err)),
        )
        return True

    def _choose_llm_model(self):
        if self._is_dictation_busy():
            if self.notify:
                self.notify(i18n.t("notify_busy_recording"))
            return
        if self._is_mic_dialog_busy():
            if self.notify:
                self.notify(i18n.t(self._mic_dialog_busy_key()))
            return
        if getattr(self, "_model_switching", False):
            if self.notify:
                self.notify(i18n.t("notify_model_switching_busy"))
            return
        if self._bench_running:
            if self.notify:
                self.notify(i18n.t("notify_busy_benchmark"))
            return
        if getattr(self, "_migrating_models", False):
            if self.notify:
                self.notify(i18n.t("notify_busy_migrating"))
            return
        if getattr(self, "_choose_llm_open", False):
            return
        self._choose_llm_open = True
        try:
            llm_dir = self._llm_models_dir()
            initial = llm_dir if os.path.isdir(llm_dir) else str(getattr(pipeline, "BASE_DIR", RUN_DIR))
            chosen = filedialog.askopenfilename(
                title=i18n.t("menu_choose_llm_model_title"),
                initialdir=initial,
                filetypes=[("GGUF Model", "*.gguf"), ("All Files", "*.*")],
            )
            if not chosen:
                return
            self._select_llm_model(chosen, auto_enable=False)
        finally:
            self._choose_llm_open = False

    def _edit_hotwords(self):
        try:
            hw_path = pipeline.ensure_hotwords_template(lang=i18n.current_lang(), ensure_guide=True)
            try:
                os.startfile(str(hw_path))
            except Exception:
                subprocess.Popen(["notepad.exe", str(hw_path)])
            if getattr(self, "notify", None):
                eng = getattr(self, "engine", None)
                mtype = getattr(eng, "model_type", "") if eng is not None else ""
                asr_native = bool(mtype and pipeline.model_supports_native_hotwords(mtype))
                sem_on = bool(getattr(pipeline, "SEMANTIC_POLISH", False))
                if sem_on and asr_native:
                    msg = i18n.t("notify_hotwords_opened_both")
                elif sem_on and mtype and not asr_native:
                    msg = i18n.t("notify_hotwords_opened_semantic_fallback") % pipeline.format_model_type(mtype)
                elif sem_on:
                    msg = i18n.t("notify_hotwords_opened_semantic")
                elif asr_native:
                    msg = i18n.t("notify_hotwords_opened_native_only")
                else:
                    msg = i18n.t("notify_hotwords_opened")
                    if mtype:
                        msg += "\n" + i18n.t("notify_hotwords_no_native") % mtype
                self.notify(msg)
        except Exception as exc:
            log("open hotwords failed: %s" % exc)
            if getattr(self, "notify", None):
                self.notify(str(exc))

    def _commit_switched_engine(self, chosen, new_engine):
        cfg = load_config_dict()
        cfg["model_dir"] = os.path.normpath(chosen)
        save_config_dict(cfg)
        load_config()
        pipeline.invalidate_models_cache()
        self.engine = new_engine
        if hasattr(self, "_hotwords_file_stamp"):
            self._asr_hw_stamp = self._hotwords_file_stamp()
        self._model_load_failed = False
        hw_terms = pipeline.load_hotwords()
        asr_native = pipeline.model_supports_native_hotwords(new_engine.model_type)
        log("model switched: %s (hotwords=%d, asr_native=%s, llm_active=%s)" % (
            new_engine.model_type, len(hw_terms), asr_native, bool(getattr(pipeline, "SEMANTIC_POLISH", False)),
        ))
        if getattr(self, "polisher", None) is not None and hasattr(self, "_sync_polisher_hotwords"):
            self._sync_polisher_hotwords(force=True)
        vad_rt = pipeline.get_vad_runtime()
        vad_rt.ensure_initialized(pipeline.current_vad_settings(), log=log)
        vad_fallback = vad_rt.consume_fallback_reason()
        if not getattr(self, "hook_started", False):
            start_hook_fn = getattr(self, "start_hook", None)
            if callable(start_hook_fn):
                start_hook_fn()
            elif getattr(self, "hook", None) is not None:
                self.hook_started = bool(self.hook.start())
        tray = getattr(self, "tray", None)
        if tray is not None:
            tray.set_title(i18n.t("tray_ready") % (APP_NAME, new_engine.model_type))
        if getattr(self, "notify", None):
            # 现取：通知里印的必须是刚生效的那个目录（`load_config()` 已在上面跑过）
            msg = i18n.t("notify_model_updated") % (pipeline.MODEL_DIR, new_engine.model_type)
            if vad_fallback:
                msg += "\n" + i18n.t("notify_vad_fallback_rms")
            if (
                pipeline.load_hotwords()
                and not pipeline.model_supports_native_hotwords(new_engine.model_type)
                and not bool(getattr(pipeline, "SEMANTIC_POLISH", False))
            ):
                msg += "\n" + i18n.t("notify_hotwords_no_native") % new_engine.model_type
            self.notify(msg)

    def _on_model_switch_done(self, gen, chosen, new_engine, error):
        pending_combo = None
        lock = getattr(self, "_state_lock", None)
        if lock is not None:
            with lock:
                if gen != getattr(self, "_model_switch_gen", 0):
                    return
                self._model_switching = False
                self._model_switching_name = ""
                pc = getattr(self, "_pending_combo_llm", None)
                self._pending_combo_llm = None
                if pc is not None and pc[0] == gen:
                    pending_combo = pc
        else:
            if gen != getattr(self, "_model_switch_gen", 0):
                return
            self._model_switching = False
            self._model_switching_name = ""
            pc = getattr(self, "_pending_combo_llm", None)
            self._pending_combo_llm = None
            if pc is not None and pc[0] == gen:
                pending_combo = pc
        if error or new_engine is None:
            tray = getattr(self, "tray", None)
            if tray is not None:
                if getattr(self, "engine", None) is not None:
                    tray.set_title(i18n.t("tray_ready") % (APP_NAME, self.engine.model_type))
                elif getattr(self, "_model_load_failed", False):
                    tray.set_title(i18n.t("tray_load_failed") % APP_NAME)
                else:
                    tray.set_title(i18n.t("tray_idle") % APP_NAME)
            if getattr(self, "notify", None):
                self.notify(i18n.t("notify_model_failed") % (error or "unknown"))
            bc = getattr(self, "_bench_center", None)
            if bc is not None and bc.exists():
                bc.refresh_active_badges()
            return
        Controller._commit_switched_engine(self, chosen, new_engine)
        if pending_combo is not None:
            self._apply_combo_llm_step(pending_combo[1])
        bc = getattr(self, "_bench_center", None)
        if bc is not None and bc.exists():
            bc.refresh_active_badges()

    def _select_asr_language(self, lang_code):
        """切换语音识别语言提示（zh/auto/en）：落盘并仅在当前为 SenseVoice/Whisper 时后台热重载。"""
        if self._is_dictation_busy():
            if self.notify:
                self.notify(i18n.t("notify_busy_recording"))
            if self.tray is not None and hasattr(self.tray, "refresh"):
                self.tray.refresh()
            return False
        if self._is_mic_dialog_busy():
            if self.notify:
                self.notify(i18n.t(self._mic_dialog_busy_key()))
            if self.tray is not None and hasattr(self.tray, "refresh"):
                self.tray.refresh()
            return False
        if self._bench_running:
            if self.notify:
                self.notify(i18n.t("notify_busy_benchmark"))
            if self.tray is not None and hasattr(self.tray, "refresh"):
                self.tray.refresh()
            return False
        if getattr(self, "_model_switching", False):
            if self.notify:
                self.notify(i18n.t("notify_model_switching_busy"))
            if self.tray is not None and hasattr(self.tray, "refresh"):
                self.tray.refresh()
            return False
        if getattr(self, "_migrating_models", False):
            if self.notify:
                self.notify(i18n.t("notify_busy_migrating"))
            if self.tray is not None and hasattr(self.tray, "refresh"):
                self.tray.refresh()
            return False
        norm = str(lang_code or "").strip().lower()
        if norm not in pipeline.VALID_ASR_LANGUAGES:
            return False
        cur_lang = str(getattr(pipeline, "ASR_LANGUAGE", "zh") or "zh").strip().lower()
        if norm == cur_lang and str(load_config_dict().get("asr_language", "") or "").strip().lower() == norm:
            return True
        try:
            save_config_dict({"asr_language": norm})
        except Exception as exc:
            log("save asr_language failed: %s" % exc)
            if self.notify:
                self.notify(i18n.t("notify_asr_lang_save_failed") % exc)
            return False
        pipeline.set_asr_language(norm)
        tray = getattr(self, "tray", None)
        if tray is not None and hasattr(tray, "refresh"):
            tray.refresh()
        bc = getattr(self, "_bench_center", None)
        if bc is not None and bc.exists():
            bc.refresh_asr_view()
        lang_label = Tray._format_asr_lang_short(norm)
        eng = getattr(self, "engine", None)
        if eng is not None and pipeline.model_uses_asr_language(getattr(eng, "model_type", "")):
            if self.notify:
                self.notify(i18n.t("notify_asr_lang_reloading") % lang_label)
            return self._switch_model_dir(getattr(eng, "model_dir", pipeline.MODEL_DIR))
        if self.notify:
            self.notify(i18n.t("notify_asr_lang_saved_other") % lang_label)
        return True

    def _switch_model_dir(self, chosen):
        if not chosen:
            return False
        bench_cache.stop_wav_playback()
        ui_q = getattr(self, "ui_q", None)
        lock = getattr(self, "_state_lock", None)
        busy_key = None
        gen = 0
        target_name = os.path.basename(os.path.normpath(chosen))
        if lock is not None:
            with lock:
                if (
                    getattr(self, "active", False)
                    or getattr(self, "_pending_mode", None) is not None
                    or getattr(self, "_hold_state", _HOLD_IDLE) != _HOLD_IDLE
                    or getattr(self, "_polishing_wait", False)
                ):
                    busy_key = "notify_busy_recording"
                elif getattr(self, "_calibrating_gain", False):
                    busy_key = "notify_busy_calibrating"
                elif getattr(self, "_recording_custom_sample", False):
                    busy_key = "notify_busy_custom_voice"
                elif getattr(self, "_bench_running", False):
                    busy_key = "notify_busy_benchmark"
                elif getattr(self, "_model_switching", False):
                    busy_key = "notify_model_switching_busy"
                elif getattr(self, "_migrating_models", False):
                    busy_key = "notify_busy_migrating"
                elif ui_q is not None:
                    self._model_switching = True
                    self._model_switching_name = target_name
                    self._model_switch_gen = getattr(self, "_model_switch_gen", 0) + 1
                    gen = self._model_switch_gen
        else:
            if (
                getattr(self, "active", False)
                or getattr(self, "_pending_mode", None) is not None
                or getattr(self, "_hold_state", _HOLD_IDLE) != _HOLD_IDLE
                or getattr(self, "_polishing_wait", False)
            ):
                busy_key = "notify_busy_recording"
            elif getattr(self, "_calibrating_gain", False):
                busy_key = "notify_busy_calibrating"
            elif getattr(self, "_recording_custom_sample", False):
                busy_key = "notify_busy_custom_voice"
            elif getattr(self, "_bench_running", False):
                busy_key = "notify_busy_benchmark"
            elif getattr(self, "_model_switching", False):
                busy_key = "notify_model_switching_busy"
            elif getattr(self, "_migrating_models", False):
                busy_key = "notify_busy_migrating"
            elif ui_q is not None:
                self._model_switching = True
                self._model_switching_name = target_name
                self._model_switch_gen = getattr(self, "_model_switch_gen", 0) + 1
                gen = self._model_switch_gen

        if busy_key is not None:
            if getattr(self, "notify", None):
                self.notify(i18n.t(busy_key))
            return False

        if ui_q is None:
            # 无头/单测最小桩对象没有 ui_q：同步加载以保持向后兼容
            try:
                new_engine = AsrEngine(model_dir=chosen)
            except Exception as e:
                if getattr(self, "notify", None):
                    self.notify(i18n.t("notify_model_failed") % e)
                return False
            Controller._commit_switched_engine(self, chosen, new_engine)
            return True

        tray = getattr(self, "tray", None)
        if tray is not None:
            tray.set_title(i18n.t("tray_switching_model") % (APP_NAME, target_name))

        def _worker():
            try:
                eng = AsrEngine(model_dir=chosen)
                ui_q.put(("model_switch_done", gen, chosen, eng, None))
            except Exception as exc:
                log("background model switch failed (%s): %s" % (chosen, exc))
                ui_q.put(("model_switch_done", gen, chosen, None, str(exc)))

        threading.Thread(target=_worker, name="model-switch", daemon=True).start()
        return True

    def _choose_model_dir(self):
        if (
            getattr(self, "active", False)
            or getattr(self, "_pending_mode", None) is not None
            or getattr(self, "_hold_state", _HOLD_IDLE) != _HOLD_IDLE
            or getattr(self, "_polishing_wait", False)
        ):
            if getattr(self, "notify", None):
                self.notify(i18n.t("notify_busy_recording"))
            return
        if getattr(self, "_calibrating_gain", False):
            if getattr(self, "notify", None):
                self.notify(i18n.t("notify_busy_calibrating"))
            return
        if getattr(self, "_recording_custom_sample", False):
            if getattr(self, "notify", None):
                self.notify(i18n.t("notify_busy_custom_voice"))
            return
        if getattr(self, "_bench_running", False):
            if getattr(self, "notify", None):
                self.notify(i18n.t("notify_busy_benchmark"))
            return
        if getattr(self, "_model_switching", False):
            if getattr(self, "notify", None):
                self.notify(i18n.t("notify_model_switching_busy"))
            return
        if getattr(self, "_migrating_models", False):
            if getattr(self, "notify", None):
                self.notify(i18n.t("notify_busy_migrating"))
            return
        if getattr(self, "_choose_model_open", False):
            return
        self._choose_model_open = True
        try:
            # 现取：对话框的初始目录必须是**此刻**的模型目录，不是导入期的快照
            current = pipeline.MODEL_DIR
            initial = current if os.path.isdir(current) else os.path.dirname(os.path.abspath(current))
            chosen = filedialog.askdirectory(title=i18n.t("menu_choose_model_title"), initialdir=initial)
            if not chosen:
                return
            Controller._switch_model_dir(self, chosen)
        finally:
            self._choose_model_open = False


def copy_text_only(text):
    """仅将文字复制到剪贴板（不发 Ctrl+V），供焦点窗口切换保护使用；瞬时占用时短重试。"""
    if not text:
        return False
    import pyperclip

    last_exc = None
    for attempt in range(3):
        try:
            pyperclip.copy(text)
            return True
        except Exception as exc:
            last_exc = exc
            if attempt < 2:
                time.sleep(0.05)
    log("clipboard copy failed after retries: %s" % last_exc)
    return False


def type_text(text):
    """剪贴板 + Ctrl+V 把文字键入当前窗口；剪贴板瞬时占用时短重试且不外抛。"""
    if not copy_text_only(text):
        return False
    time.sleep(0.06)
    try:
        user32.keybd_event(VK_CONTROL, 0, 0, 0)
        user32.keybd_event(VK_V, 0, 0, 0)
        user32.keybd_event(VK_V, 0, KEYEVENTF_KEYUP, 0)
        user32.keybd_event(VK_CONTROL, 0, KEYEVENTF_KEYUP, 0)
        return True
    except Exception as exc:
        log("paste keystroke injection failed: %s" % exc)
        return False


# ---------- 启动失败可读化 ----------
# 受限终端 / 沙箱 / 远程会话里，托盘窗口与 Tk 浮窗都可能建不起来。旧实现让异常冒到
# __main__，--noconsole 打包后只剩一段英文 traceback（用户既读不懂也拷不走）。统一转成：
# best-effort 崩溃日志 + MessageBoxW 可读提示 + 退出码 2；无头入口不弹窗。
_HEADLESS_ARGS = frozenset({"--smoke", "--quit", "--autotest"})
TRAY_READY_TIMEOUT = 8.0   # 秒；托盘窗口在这个时间内没就绪就按启动失败处理


def _message_box(text, title=None):
    """MessageBoxW 兜底；没有桌面/没有 user32 时静默失败（不能反过来崩）。"""
    try:
        ctypes.windll.user32.MessageBoxW(None, text, title or APP_NAME, 0x10)
        return True
    except Exception:
        return False


def _readable_failure_text(headline, detail):
    """启动失败的用户可读文案（含"照着做"的提示 + 可复制给维护者的详情尾部）。"""
    lines = [
        headline,
        "",
        i18n.t("gui_failed_reason"),
        i18n.t("gui_failed_hint_explorer"),
        i18n.t("gui_failed_hint_restart"),
    ]
    if _LOG_INIT_ERROR is not None:
        lines.extend(["", i18n.t("log_dir_unwritable_note")])
    lines.extend(["", i18n.t("failure_detail_hint"), str(detail or "")[-1500:]])
    return "\n".join(lines)


def _show_startup_failure(text):
    """启动失败提示：尽力留证据 + 人话弹窗；本身绝不能抛。"""
    try:
        written = crash_log(text)
        if written is not None:
            log("startup failure log written: %s" % written)
    except Exception:
        pass
    try:
        print(text, file=sys.stderr, flush=True)
    except Exception:
        pass
    if _HEADLESS_ARGS.intersection(sys.argv):
        return      # 构建/CI/诊断入口没有人看弹窗，弹了只会把流水线挂住
    try:
        _message_box(text, i18n.t("startup_failure_title"))
    except Exception:
        pass


def _start_tray(ctrl):
    """建托盘并等它真正就绪；返回 (tray, None) 或 (None, 失败详情)。

    两层失败都收在这里：
      * `Tray()` / `start()` 的**同步**异常（构造、线程启动）；
      * `run_detached()` 内部线程里的失败（实测形态：受限环境 ChangeWindowMessageFilterEx
        拒绝访问 → OSError WinError 5）。后者无法在本线程 except，只能由"就绪事件超时"
        观测到；详情从 threading.excepthook 记下的最近一次崩溃里取。
    """
    try:
        tray = Tray(ctrl)
        tray.start()
    except Exception:
        return None, traceback.format_exc()
    wait_ready = getattr(tray, "wait_ready", None)
    # 替身/其它后端没有就绪信号 ⇒ 视为已就绪（真实 Tray 恒有）。
    if callable(wait_ready) and not wait_ready(TRAY_READY_TIMEOUT):
        try:
            tray.stop()
        except Exception:
            pass
        detail = _last_crash_text() or (
            "tray did not become ready within %.1f s" % TRAY_READY_TIMEOUT)
        return None, detail
    return tray, None


def main_entry():
    """`__main__` 的唯一入口：启动期任何未捕获异常 → 可读提示 + 退出码 2。

    已在 main() 内单独处理的两类（窗口/托盘）不会走到这里；本函数兜住其余
    启动期意外，保证冻结的 noconsole exe 不再把英文 traceback 甩给用户。
    """
    try:
        return main()
    except Exception as exc:
        detail = traceback.format_exc()
        log("fatal startup error:\n" + detail)
        _show_startup_failure(
            _readable_failure_text(i18n.t("startup_failed_headline", exc), detail))
        return 2


def main():
    global _TRAY_ICON
    _install_excepthooks()
    # i18n 先于单实例守卫初始化：提示文案（托盘气泡/启动失败弹窗）要出正确的语言
    i18n.init(i18n.load_language_from_config(CONFIG_PATH))
    if not tray_kit.acquire_single_instance(APP_ID, log=log):
        # 重复启动不再弹模态框（用户把它当"报错"）：写 show.request 请常驻实例弹气泡，
        # 本进程静默退出 0；写不进去也只落日志（少一次气泡，不拦退出）。
        log("another instance is already running; asking it to notify")
        request_show_notification()
        return 0
    # 拿到单实例锁 ⇒ 磁盘上残留的 show.request 不可能属于活实例（上一轮在 1 秒拍消费前
    # 就退出了）：先清掉，免得本次启动弹一个误导性的"已在运行"气泡。
    clear_stale_show_request()
    # exe-delete-guard（paths 1.1.4）：让**内核**替我们拒绝"删除/改名正在运行的实例目录"，而不是靠纪律。
    # **必须在托盘/窗口创建之前**（README 采纳步骤第 4 条："顺序不能再往后挪"）——所以放在
    # 守卫放行之后、`Overlay()`/`Tray()` 之前，而不是紧贴 `Overlay()`：这样更新兜底与自启
    # 自愈这两步也落在保护窗口内。失败放行 / dev 态跳过都在被调函数里，这里不判返回值。
    hold_exe_delete_guard(log=log)
    temp_swept = temp_kit.sweep(log=log)
    if temp_swept:
        log("swept %d stale temp dir(s)" % temp_swept)
    swept = sweep_stale_update_dirs(extra_dirs=[UPDATE_DIR])
    if swept:
        log("swept %d stale update artifact(s)" % swept)
    migrate_autostart(log=log)
    log("startup %s v%s (pid %s)" % (APP_NAME, VERSION, os.getpid()))
    # 启动自证：把**解析后**的数据根 / 配置路径写进产物自带的日志，方便排查残留归属
    log("data root: %s" % USER_DATA_DIR)
    log("config   : %s" % CONFIG_PATH)
    try:
        overlay = Overlay()
    except Exception:
        # Tk 浮窗建不起来（无交互桌面 / Tcl 运行时缺失 / 受限会话）⇒ 可读提示 + 退出码 2。
        detail = traceback.format_exc()
        log("window startup failed:\n" + detail)
        _show_startup_failure(
            _readable_failure_text(i18n.t("window_failed_headline"), detail))
        return 2
    ctrl = Controller(overlay, None)
    tray, tray_detail = _start_tray(ctrl)
    if tray is None:
        # 托盘建不起来 ≠ 让用户看一段英文 traceback：可读说明 + best-effort 崩溃日志 + rc 2。
        log("tray startup failed:\n" + tray_detail)
        _show_startup_failure(
            _readable_failure_text(i18n.t("tray_failed_headline"), tray_detail))
        try:
            overlay.root.destroy()
        except Exception:
            pass
        return 2
    _TRAY_ICON = tray
    ctrl.tray = tray
    ctrl.notify = tray.notify
    ctrl.on_state_change = tray.set_recording

    tray.set_title(i18n.t("tray_loading") % APP_NAME)
    tray.notify(i18n.t("notify_loading"))

    # 上次自动更新失败？托盘已退出、失败只能下次启动说（读一次即删）。
    # update_dir 必须显式传：模板件没有默认值。
    failed_note = pop_failed_update_note(UPDATE_DIR, log=log)
    if failed_note:
        tray.notify(failed_note, APP_NAME)

    # --quit 请求文件监视（tray_kit 三循环之③）：走与托盘退出同一条清理路径。
    # 纪律：请求文件落在数据区，必须随 <APP>_DATA_DIR 重定向。
    watch_stop = threading.Event()
    threading.Thread(
        target=tray_kit.quit_watch_loop,
        args=(watch_stop, tray_kit.make_quit_request_path(USER_DATA_DIR),
              lambda: ctrl.ui_q.put(("exit",))),
        kwargs={"log": log},
        daemon=True,
    ).start()
    # 重复启动移交（本工具自持）：第二实例只写 show.request，这里 1 秒拍消费 → 托盘气泡。
    # 与 quit 循环**并行**：--quit 的优先级不被 show 请求影响（两个文件、两条处理路径）。
    threading.Thread(
        target=show_watch_loop, args=(watch_stop,), name="show-watch", daemon=True,
    ).start()

    try:
        engine = AsrEngine()
    except Exception as e:
        dprint("model load failed:", e)
        log("model load failed: %s" % e)
        ctrl._model_load_failed = True
        tray.set_title(i18n.t("tray_load_failed") % APP_NAME)
        tray.notify(i18n.t("notify_load_failed"))
    else:
        ctrl.engine = engine
        ctrl._model_load_failed = False
        vad_rt = pipeline.init_vad_runtime(log=log)
        vad_fallback = vad_rt.consume_fallback_reason()
        ctrl.start_hook()
        tray.set_title(i18n.t("tray_ready") % (APP_NAME, engine.model_type))
        ready_msg = ctrl._ready_notify_text(engine.model_type)
        if vad_fallback:
            ready_msg += "\n" + i18n.t("notify_vad_fallback_rms")
        if (
            pipeline.load_hotwords()
            and not pipeline.model_supports_native_hotwords(engine.model_type)
            and not bool(getattr(pipeline, "SEMANTIC_POLISH", False))
        ):
            ready_msg += "\n" + i18n.t("notify_hotwords_no_native") % engine.model_type
        tray.notify(ready_msg)
        hw_entries = pipeline.load_hotword_entries()
        log("model ready: %s (vad=%s, hotwords=%d, asr_native=%s, llm_active=%s)" % (
            engine.model_type,
            vad_rt.active_engine,
            len(hw_entries),
            pipeline.model_supports_native_hotwords(engine.model_type),
            bool(getattr(pipeline, "SEMANTIC_POLISH", False)),
        ))
        ctrl.init_semantic_if_enabled()

    # 启动后后台节流检查更新（**有配置 update_repo 才生效**），有新版弹通知并点亮菜单。
    # 未配置时静默跳过：与旧 fork 的 no_repo 早退同义（模板 repo= 缺省会回退出厂仓库，
    # 故"未配置"必须在调用侧拦下，见 update_repo()）。
    def _startup_update_check():
        time.sleep(8)
        repo = update_repo()
        if not repo:
            return
        result = check_update(VERSION, force=False, repo=repo)
        if result.get("newer"):
            ctrl.ui_q.put(("update_found", result["latest"]))
    threading.Thread(target=_startup_update_check, daemon=True).start()

    overlay.root.after(40, ctrl.poll)
    try:
        overlay.root.mainloop()
    finally:
        log("exit")
        watch_stop.set()
        # 状态单一来源：脚本路径由模块的 pending_cmd() 现取（不再在 Controller 里存副本）。
        if pending_cmd() and ctrl.quit_apply_update:
            # 无控制台、脱离父进程地拉起替换脚本（旧 os.system('start /min') 会闪黑框）。
            # 不传 cmd：让 launch_pending_cmd 自己读模块状态（单一写入点）。
            if not launch_pending_cmd(log=log):
                # 拉不起来不能无声退出：暂存仍在，下次启动 sweep 会在一小时后回收它；
                # 但用户此刻应当知道"这次更新没装上"。
                log("pending update NOT launched")
                try:
                    tray.notify(i18n.t("update_launch_failed"), APP_NAME)
                except Exception:
                    pass
        bench_cache.stop_wav_playback()
        ctrl.close_prompt_editor(force=True)
        ctrl.close_model_migrator()
        ctrl.close_bench_center()
        ctrl.close_gain_calibration()
        ctrl.close_custom_voice_recorder()
        ctrl.cancel_benchmark()
        ctrl.shutdown_semantic()
        ctrl.hook.stop()
        ctrl.stop_worker()
        ctrl.finish(cancel=True)
        tray.stop()


def _smoke_log_path():
    """`--smoke` 结果文件：exe 同目录（源码运行时 = src/ 同目录）。"""
    if getattr(sys, "frozen", False):
        base = os.path.dirname(os.path.abspath(sys.executable))
    else:
        base = os.path.dirname(os.path.abspath(__file__))
    return os.path.join(base, "smoke.log")


def _write_smoke_log(text):
    """best-effort 写冒烟结果：只读安装目录/受限沙箱里写不出也**不能再抛**。

    旧实现把 `open(...)` 放在 except 处理里裸着写：冒烟失败时若结果文件也写不了
    （只读目录/被占住），异常会从 smoke() 冒出去，退出码变成解释器错误而不是冒烟结论。
    """
    path = _smoke_log_path()
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        return True
    except Exception as exc:
        try:
            print("smoke log write failed (%s): %s" % (path, exc),
                  file=sys.stderr, flush=True)
        except Exception:
            pass
        return False


def smoke():
    """冒烟测试：加载配置和模型，结果写入 smoke.log（写不出也不抛，退出码照旧）。"""
    try:
        # 冒烟必须覆盖单实例守卫——用 tray_kit 探针（只验名字合法，不占锁、
        # 不弹窗），与运行期守卫共用同一份命名判据（2.2.0 的 mutex_name_ok）。
        if not tray_kit.mutex_name_is_valid(APP_ID, mutex_name=MUTEX_NAME):
            raise RuntimeError(i18n.t("smoke_mutex_invalid", MUTEX_NAME))
        load_config()
        # 现取：`load_config()` 刚把 `pipeline.MODEL_DIR` 更新过，校验值 / 引擎实际加载值 /
        # 打印值必须是**同一个** —— 旧写法三处各读一次快照，可以互不相同
        if not os.path.isdir(pipeline.MODEL_DIR):
            raise RuntimeError(i18n.t("smoke_model_dir_missing", pipeline.MODEL_DIR))
        engine = AsrEngine()
        del engine
        vad_rt = pipeline.init_vad_runtime()
        if pipeline.VAD_ENGINE == "silero" and vad_rt.active_engine != "silero":
            raise RuntimeError(
                "bundled Silero VAD failed to initialize: %s"
                % (vad_rt.fallback_reason or "unknown")
            )
        _write_smoke_log(
            "OK model_dir=%s vad=%s" % (pipeline.MODEL_DIR, vad_rt.active_engine)
        )
        return 0
    except Exception as e:
        _write_smoke_log("FAIL " + str(e))
        return 1


def autotest(wav_path):
    """自动测试：模拟按右 Ctrl -> 喂入 WAV 音频 -> 松手 -> 输出最终文本。"""
    import wave

    import numpy as np

    from pipeline import SAMPLE_RATE

    with wave.open(wav_path, "rb") as w:
        assert w.getnchannels() == 1 and w.getsampwidth() == 2
        data = w.readframes(w.getnframes())
    samples = np.frombuffer(data, dtype=np.int16).astype(np.float32) / 32768.0

    engine = AsrEngine()
    overlay = Overlay()
    ctrl = Controller(overlay, engine)
    result = {}
    done_ev = threading.Event()
    ctrl.on_finish = lambda text: (result.update(text=text), done_ev.set())
    overlay.root.after(40, ctrl.poll)

    block = int(SAMPLE_RATE * 0.1)

    def feed(i):
        if ctrl.active and i < len(samples):
            ctrl.pipe.add_samples(samples[i : i + block])
            overlay.root.after(20, feed, i + block)
        elif i >= len(samples):
            overlay.root.after(600, release)

    def release():
        ctrl.finish(cancel=False)
        overlay.root.after(2000, finish_wait)

    def finish_wait():
        if not done_ev.is_set():
            overlay.root.after(500, finish_wait)
        else:
            overlay.root.quit()

    def start_drive():
        ctrl.start("hold", use_audio=False)
        overlay.root.after(300, feed, 0)

    overlay.root.after(500, start_drive)
    overlay.root.mainloop()
    ctrl.hook.stop()
    print("AUTOTEST_TEXT:", result.get("text", ""))


def request_quit():
    """`--quit`：给运行中的实例留一个退出请求文件（tray_kit quit_watch_loop 消费）。

    程序化退出路径**不经二次确认框**；请求文件在数据区，
    随 <APP>_DATA_DIR 重定向，绝不会误伤用户常驻实例。
    """
    path = tray_kit.make_quit_request_path(USER_DATA_DIR)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("quit", encoding="utf-8")
        return 0
    except Exception as exc:   # 诊断入口：失败给退出码 1，不抛 traceback
        dprint("quit request failed:", exc)
        return 1


if __name__ == "__main__":
    if "--smoke" in sys.argv:
        sys.exit(smoke())
    elif "--quit" in sys.argv:
        sys.exit(request_quit())
    elif len(sys.argv) > 1 and sys.argv[1] == "--autotest":
        autotest(sys.argv[2])
    else:
        sys.exit(main_entry())
