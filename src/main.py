# -*- coding: utf-8 -*-
"""local-speak2text 主程序（本地离线语音转文字）：托盘版。

用法:
  python main.py             源码运行（保留控制台输出）
  local-speak2text.exe              打包运行（右下角托盘常驻）
  local-speak2text.exe --smoke      冒烟测试，结果写入 exe 同目录 smoke.log

热键:
  按住右 Ctrl      按住说话，实时出字，松手后文字键入当前窗口
  左 Ctrl+空格     切换持续模式：一直说话一直出字，再次 Ctrl+空格结束并键入
  Esc             持续模式下取消（不键入）
"""
import ctypes
import json
import os
import queue
import sys
import tempfile
import threading
import time
import tkinter as tk
import traceback
from pathlib import Path
from tkinter import filedialog, font as tkfont, messagebox

import pystray

from template import config_kit, i18n, log_kit, temp_kit, tray_kit, update_ui   # noqa: E402
# Wave 2：参数卡拆分——标准键仍从 template.appconfig 取（kit 用工具卡覆盖，单一事实源
# 是 src/app_params.py 文件）；专有键 COLOR_IDLE/COLOR_RECORDING 由工具卡持有，直接取。
from template.appconfig import APP_ID, APP_NAME, ICON_DRAW, VERSION   # noqa: E402
from app_params import COLOR_IDLE, COLOR_RECORDING   # noqa: E402
from template.autostart import is_autostart_enabled, migrate_autostart, set_autostart
from template.paths import (LOG_DIR, RUN_DIR, UPDATE_DIR,
                           USER_DATA_DIR, hold_exe_delete_guard)
from template.update_helper import (check_update, download_and_prepare,
                                   launch_pending_cmd, pending_cmd,
                                   pop_failed_update_note,
                                   sweep_stale_update_dirs, update_ready)
from keyboard_hook import KeyboardHook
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
    run_benchmark,
)

WINDOW_WIDTH = 680
WINDOW_HEIGHT = 104          # 初始浮窗高度（约 3 行），会随内容自动生长
MIN_TEXT_LINES = 3           # 浮窗最小行数
MAX_TEXT_LINES = 12          # 浮窗最大行数；超过后内部滚动，总高不超过屏幕

user32 = ctypes.windll.user32
VK_CONTROL = 0x11
VK_RCONTROL = 0xA3
VK_LCONTROL = 0xA2
VK_SPACE = 0x20
VK_ESCAPE = 0x1B
VK_V = 0x56
KEYEVENTF_KEYUP = 0x0002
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
    单参包装会在模板件内部直接 TypeError（判据·log可变参 判据；dsh/ocx 早有 `def log(*parts)`）。
    拼接后**只传一个字符串**给 log_kit，因此对 1.0.2（单参闭包）与 1.0.3（print 形态）都成立。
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

    def _build_menu(self):
        """house 标准八段式：信息 → 更新 → 默认入口 → 业务 → 打开 → 偏好 → 退出。"""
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
            # ④ 业务区
            pystray.MenuItem(
                i18n.t("menu_gain"),
                self._toggle_gain,
                checked=lambda item: bool(load_config_dict().get("auto_gain", True)),
            ),
            pystray.MenuItem(i18n.t("menu_choose_model"), self._choose_model),
            pystray.MenuItem(i18n.t("menu_benchmark"), self._start_benchmark),
            pystray.MenuItem(i18n.t("menu_copy_model_prompt"), self._copy_model_prompt),
            pystray.Menu.SEPARATOR,
            # ⑤ 打开区
            pystray.MenuItem(i18n.t("menu_open_logs"), self._open_logs),
            pystray.Menu.SEPARATOR,
            # ⑥ 偏好区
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
        """菜单上会"显示出来"的状态；只有它变了才值得重建。"""
        return (
            i18n.current_lang(),
            update_ready() is not None and getattr(sys, "frozen", False),
            bool(load_config_dict().get("auto_gain", True)),
            is_autostart_enabled(),
        )

    def refresh(self):
        """签名驱动重画：菜单开着时自动推迟，由 _menu_refresh_loop 补画。"""
        self._menu_sig.update(self._menu_signature())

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
        set_autostart(enabled)
        self.notify(i18n.t("notify_autostart_on") if enabled else i18n.t("notify_autostart_off"))

    def _toggle_gain(self, icon, item):
        cfg = load_config_dict()
        cfg["auto_gain"] = not bool(cfg.get("auto_gain", True))
        try:
            save_config_dict(cfg)
        except Exception as exc:
            log("save auto_gain failed: %s" % exc)
        set_auto_gain(cfg["auto_gain"])
        self.notify(i18n.t("notify_gain_on") if cfg["auto_gain"] else i18n.t("notify_gain_off"))

    def _toggle_language(self, icon, item):
        new_lang = "en" if i18n.current_lang() == "zh" else "zh"
        i18n.init(new_lang)
        try:
            save_config_dict({"language": new_lang})
        except Exception as exc:
            log("save language failed: %s" % exc)
        if self.controller is not None and self.controller.engine is not None:
            self.set_title(i18n.t("tray_ready") % (APP_NAME, self.controller.engine.model_type))
        self.notify(i18n.t("notify_lang_switched"))
        self.refresh()

    def _check_update(self, icon, item):
        """统一消息模式（模板 update_ui 1.1.0）：先提示，1 秒后真查，再发结果消息。"""
        def check():
            repo = update_repo()
            if not repo:
                return {"newer": False, "latest": "",
                        "error": i18n.t("update_no_repo")}
            return check_update(VERSION, force=True, repo=repo)

        update_ui.run_check_flow(
            check,
            lambda message: self.controller.ui_q.put(("update_message", message)),
            VERSION, lang=i18n.current_lang(),
            on_result=lambda _result: self.controller.ui_q.put(("update_checked",)))
    def _apply_update(self, icon, item):
        if not getattr(sys, "frozen", False):
            return
        latest = update_ready()
        if not latest:
            return
        # 统一更新弹窗在 Tk 线程上跑（Controller.poll 派发）；这里只投事件。
        self.controller.ui_q.put(("update_dialog", latest))

    def _choose_model(self, icon, item):
        self.controller.ui_q.put(("choose_model",))

    def _show_help(self, icon, item):
        self.controller.ui_q.put(("help",))

    def _copy_model_prompt(self, icon, item):
        self.controller.ui_q.put(("copy_model_prompt",))

    def _start_benchmark(self, icon, item):
        self.controller.ui_q.put(("benchmark_start",))

    def _open_logs(self, icon, item):
        open_log_dir()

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

        self._line_h = int(
            tkfont.Font(font=self.text.cget("font")).metrics("linespace")
        )
        self._anchor_bottom = None  # 当前会话浮窗底边的屏幕 Y；None=未显示
        self._anchor_x = None       # 当前会话浮窗左边缘的屏幕 X；None=未显示
        self.text.bind("<Configure>", self._on_text_resize)

    def _no_activate(self):
        try:
            hwnd = user32.GetParent(self.root.winfo_id())
            if not hwnd:
                hwnd = self.root.winfo_id()
            ex = user32.GetWindowLongW(hwnd, -20)
            user32.SetWindowLongW(hwnd, -20, ex | 0x08000000 | 0x00000080)
        except Exception:
            pass

    # ---------- 尺寸与位置 ----------

    def _place(self, width, height):
        """把浮窗放到（当前屏幕内），底边锚定在上次的位置（向上生长）。"""
        sw = self.root.winfo_screenwidth()
        sh = self.root.winfo_screenheight()
        if self._anchor_x is None:
            self._anchor_x = min(max(self.root.winfo_pointerx() - 12, 8), sw - width - 8)
        bottom = self._anchor_bottom
        if bottom is None:
            y = self.root.winfo_pointery() + 26
            bottom = min(y + height, sh - 8)
            self._anchor_bottom = bottom
        y = min(max(bottom - height, 8), sh - height - 8)
        self.root.geometry(f"{width}x{height}+{self._anchor_x}+{y}")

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
        height = lines * self._line_h + WINDOW_HEIGHT - MIN_TEXT_LINES * self._line_h
        self._place(WINDOW_WIDTH, height)

    def _on_text_resize(self, _ev):
        # 窗口实际渲染尺寸可能和估算略有出入，用真实行高修正一次锚点
        if self._anchor_bottom is not None and self.root.winfo_ismapped():
            self._anchor_bottom = min(
                self.root.winfo_rooty() + self.root.winfo_height(),
                self.root.winfo_screenheight() - 8,
            )

    def show(self, mode):
        self._anchor_bottom = None
        self._anchor_x = None
        self.text.config(height=MIN_TEXT_LINES)
        self._place(WINDOW_WIDTH, WINDOW_HEIGHT)
        self.root.deiconify()
        self.root.update()

    def hide(self):
        self.root.withdraw()
        self._anchor_bottom = None
        self._anchor_x = None

    def set_status(self, text):
        self.status.config(text=text)

    def set_text(self, committed, live):
        prev_bottom = self._anchor_bottom
        self.text.config(state="normal")
        self.text.delete("1.0", "end")
        if committed:
            self.text.insert("end", committed)
        if live:
            self.text.insert("end", live, "live")
        self.text.config(state="disabled")
        self._fit()
        # 内容更新后钉住可见部分的末尾：始终看得到最新文字
        self.text.see("end")
        if prev_bottom is not None:
            self._anchor_bottom = prev_bottom

    def quit(self):
        self.root.destroy()


class Controller:
    def __init__(self, overlay, engine):
        self.overlay = overlay
        self.engine = engine
        self.pipe = None
        self.active = False
        self.hold = False
        self.finishing = False
        self.ctrl_l = False
        self.last_toggle = 0.0
        self.monitor_thread = None
        self.committed = ""
        self.live = ""
        self.last_seg = 0
        self.ui_q = queue.Queue()
        self.on_finish = None
        self.notify = None
        self.on_state_change = None
        self.hook_started = False
        self.exit_requested = False
        self.tray = None
        self.quit_apply_update = True   # 退出确认框勾选项的最终值（默认沿用既有行为）
        self._bench_running = False
        self._bench_win = None
        self._state_lock = threading.RLock()
        self._pending_mode = None
        self._session_id = 0
        self._action_q = queue.Queue()
        self._action_stop = threading.Event()
        self._action_thread = None
        self._update_lock = threading.Lock()
        self._update_in_progress = False
        self.hook = KeyboardHook(on_down=self._on_down, on_up=self._on_up)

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
            finally:
                if kind == "start":
                    with self._state_lock:
                        self._pending_mode = None

    def stop_worker(self):
        self._action_stop.set()
        self._action_q.put(None)
        with self._state_lock:
            thread = self._action_thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=1.0)

    # ---------- 键盘钩子 ----------

    def _on_down(self, vk, injected):
        dprint(f"[hook] down vk={vk:#x}")
        if vk == VK_RCONTROL:
            with self._state_lock:
                can_start = not self.active and self._pending_mode is None
                if can_start:
                    self._pending_mode = "hold"
            if can_start:
                self._post_action("start", "hold", True)
            return False
        if vk == VK_SPACE and (user32.GetAsyncKeyState(VK_LCONTROL) & 0x8000):
            now = time.time()
            action = None
            with self._state_lock:
                if now - self.last_toggle > 0.35:
                    self.last_toggle = now
                    if self.active and not self.hold and not self.finishing:
                        action = ("finish", False)
                    elif not self.active and self._pending_mode is None:
                        self._pending_mode = "cont"
                        action = ("start", "cont", True)
            if action is not None:
                self._post_action(*action)
            return True
        if vk == VK_ESCAPE:
            with self._state_lock:
                should_cancel = self.active or self._pending_mode is not None
            if should_cancel:
                self._post_action("finish", True)
                return True
        return False

    def _on_up(self, vk, injected):
        dprint(f"[hook] up vk={vk:#x}")
        if vk == VK_RCONTROL:
            with self._state_lock:
                should_finish = (
                    (self.active and self.hold and not self.finishing)
                    or self._pending_mode == "hold"
                )
            if should_finish:
                self._post_action("finish", False)
            return False
        return False

    # ---------- 会话控制 ----------

    def start(self, mode, use_audio=True):
        dprint(f"[ctrl] start mode={mode}")
        with self._state_lock:
            if self.active or self.engine is None:
                return
            self._session_id += 1
            sid = self._session_id
            pipe = Pipeline(self.engine, self.ui_q, session_id=sid)
        if not pipe.start(mode, use_audio=use_audio):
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
            self.live = ""
            self.last_seg = 0
        self._set_recording(True)
        self.ui_q.put(("session", sid, ("show_ui", mode)))
        if mode == "hold":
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

    def _monitor_hold_release(self, sid):
        deadline = time.time() + 2.0
        while self._is_hold_session_running(sid):
            if user32.GetAsyncKeyState(VK_RCONTROL) & 0x8000:
                break
            if time.time() > deadline:
                return
            time.sleep(0.01)
        while self._is_hold_session_running(sid):
            pressed = user32.GetAsyncKeyState(VK_RCONTROL) & 0x8000
            if not pressed:
                self._post_action("finish", False)
                break
            time.sleep(0.01)

    def finish(self, cancel=False):
        with self._state_lock:
            if not self.active or self.pipe is None:
                return
            pipe = self.pipe
            sid = self._session_id
            if cancel:
                self.active = False
                self.hold = False
                self.finishing = False
                self.pipe = None
            else:
                if self.finishing:
                    return
                self.finishing = True
        if cancel:
            pipe.finish(cancel=True)
        else:
            self.ui_q.put(("session", sid, ("status", i18n.t("status_recognizing"))))
            pipe.finish(cancel=False)

    # ---------- 事件处理 ----------

    def _reset_session_ui(self, expected_sid=None):
        """收尾复位当前会话状态与浮窗；若新会话已切换则跳过，避免误清活跃会话。"""
        with self._state_lock:
            if expected_sid is not None and self._session_id != expected_sid:
                return False
            self.active = False
            self.hold = False
            self.finishing = False
            self.committed = ""
            self.live = ""
            self.last_seg = 0
            self.pipe = None
        try:
            self.overlay.hide()
        except Exception:
            pass
        try:
            self._set_recording(False)
        except Exception:
            pass
        return True

    def poll(self):
        try:
            while True:
                ev = self.ui_q.get_nowait()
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
                    if inner_kind in ("finish", "error"):
                        self._reset_session_ui(expected_sid=ev_sid)
        except queue.Empty:
            pass
        finally:
            if not self.exit_requested:
                try:
                    self.overlay.root.after(40, self.poll)
                except Exception:
                    pass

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
            self.overlay.show(mode)
            if mode == "hold":
                self.overlay.set_status(i18n.t("status_listening_hold"))
            else:
                self.overlay.set_status(i18n.t("status_listening_cont"))
            self.overlay.set_text("", "")
        elif kind == "status":
            self.overlay.set_status(ev[1])
        elif kind == "live":
            _, seg_id, text = ev
            if seg_id >= self.last_seg:
                self.live = text
                self.overlay.set_text(self.committed, self.live)
        elif kind == "commit":
            _, seg_id, text = ev
            if seg_id > self.last_seg:
                self.last_seg = seg_id
                self.committed += text
                self.live = ""
                self.overlay.set_text(self.committed, "")
        elif kind == "error":
            with self._state_lock:
                if ev_sid is not None and self._session_id != ev_sid:
                    return
                err_sid = ev_sid if ev_sid is not None else self._session_id
                self.active = False
                self.hold = False
                self.finishing = False
                self.pipe = None
            self.overlay.set_status(i18n.t("status_error_prefix") + ev[1])
            self.overlay.set_text("", "")

            def _hide_if_same():
                with self._state_lock:
                    same = self._session_id == err_sid and not self.active
                if same:
                    self.overlay.hide()

            self.overlay.root.after(2500, _hide_if_same)
            self._set_recording(False)
        elif kind == "finish":
            cancel = ev[1]
            text = "" if cancel else (self.committed + self.live)
            try:
                if text:
                    type_text(text)
                if self.on_finish is not None:
                    cb = self.on_finish
                    self.on_finish = None
                    cb(text)
            finally:
                self._reset_session_ui(expected_sid=ev_sid)
        elif kind == "choose_model":
            self._choose_model_dir()
        elif kind == "rebuild_tray":
            if self.tray is not None:
                self.tray.refresh()
        elif kind == "update_found":
            # 状态已由 check_update 发布；这里只需重建菜单让"下载并更新"亮起来。
            if self.tray is not None:
                self.tray.refresh()
            self.notify(i18n.t("update_new") % (ev[1], VERSION))
        elif kind == "update_status":
            self.notify(ev[1])
        elif kind == "update_dialog":
            self._run_update_dialog(ev[1])
        elif kind == "update_message":
            self.notify(ev[1])
        elif kind == "update_checked":
            if self.tray is not None:
                self.tray.refresh()
        elif kind == "help":
            self._show_help_dialog()
        elif kind == "copy_model_prompt":
            self._copy_model_prompt()
        elif kind == "benchmark_start":
            self._start_benchmark()
        elif kind == "benchmark_progress":
            self._bench_progress(ev[1], ev[2])
        elif kind == "benchmark_done":
            self._bench_done(ev[1])
        elif kind == "quit_confirm":
            self._confirm_quit()
        elif kind == "exit":
            self.exit_requested = True
            self.overlay.root.quit()

    def _run_update_dialog(self, latest):
        """统一更新弹窗（模板 update_ui）：进度 → 已完成 → 立即更新/稍后更新。"""
        if not getattr(sys, "frozen", False):
            log("update skipped: non-frozen runtime")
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
        top = tk.Toplevel(self.overlay.root)
        top.title(i18n.t("help_title"))
        top.geometry("660x520")
        top.attributes("-topmost", True)
        txt = tk.Text(top, wrap="word", font=("Microsoft YaHei", 10),
                      bd=0, highlightthickness=0, insertwidth=0)
        txt.pack(fill="both", expand=True, padx=10, pady=(10, 4))
        txt.insert("1.0", i18n.t("help_body"))
        txt.config(state="disabled")
        top.update_idletasks()
        sw, sh = top.winfo_screenwidth(), top.winfo_screenheight()
        top.geometry("+%d+%d" % ((sw - 660) // 2, max(40, (sh - 520) // 3)))
        btn = tk.Button(top, text=i18n.t("help_close"), command=top.destroy, width=12)
        btn.pack(pady=(0, 10))

    def _active_models_dir(self):
        """优先派生自当前生效模型目录的父目录，不存在时回退 RUN_DIR / asr-modules。"""
        current = getattr(pipeline, "MODEL_DIR", "")
        if current:
            parent = Path(current).parent
            if parent.is_dir():
                return str(parent)
        return str(Path(RUN_DIR) / "asr-modules")

    def _copy_model_prompt(self):
        body = i18n.t("copy_prompt_body").replace(
            "<MODELS_DIR>", self._active_models_dir())
        try:
            import pyperclip
            pyperclip.copy(body)
            self.notify(i18n.t("copy_prompt_copied"))
        except Exception as e:
            self.notify(i18n.t("copy_prompt_fail") % e)

    def _start_benchmark(self):
        if self._bench_running:
            return
        self._bench_running = True
        win = tk.Toplevel(self.overlay.root)
        win.title(i18n.t("bench_title"))
        win.geometry("420x180")
        win.attributes("-topmost", True)
        lbl = tk.Label(win, text=i18n.t("bench_running"),
                       font=("Microsoft YaHei", 10), justify="left", anchor="w")
        lbl.pack(fill="both", expand=True, padx=14, pady=14)
        win.update_idletasks()
        sw, sh = win.winfo_screenwidth(), win.winfo_screenheight()
        win.geometry("+%d+%d" % ((sw - 420) // 2, max(40, (sh - 180) // 3)))
        self._bench_win = win
        models_dir = self._active_models_dir()

        def progress_cb(kind, name):
            self.ui_q.put(("benchmark_progress", kind, name))

        def worker():
            try:
                result = run_benchmark(models_dir, progress_cb)
            except Exception as e:
                result = {"error": str(e)}
            self.ui_q.put(("benchmark_done", result))
        threading.Thread(target=worker, daemon=True).start()

    def _bench_progress(self, kind, name):
        if self._bench_win is not None and self._bench_win.winfo_exists():
            try:
                kids = self._bench_win.winfo_children()
                if kids:
                    kids[0].config(text=i18n.t("bench_working") % name)
            except Exception:
                pass

    def _bench_done(self, result):
        self._bench_running = False
        win = self._bench_win
        was_open = False
        if win is not None:
            try:
                was_open = bool(win.winfo_exists())
                if was_open:
                    win.destroy()
            except Exception:
                was_open = False
            self._bench_win = None
        if result.get("error"):
            self._bench_show_error(result)
            return
        if not was_open:
            # 用户提前关了进度窗：完成后主动弹出结果窗（需求明确要求）
            pass
        self._show_bench_result(result)

    def _bench_show_error(self, result):
        if result.get("error") == "no_audio":
            messagebox.showinfo(i18n.t("bench_title"), i18n.t("bench_no_audio"))
        else:
            messagebox.showerror(i18n.t("bench_title"),
                                 i18n.t("bench_failed") % result.get("error"))

    def _show_bench_result(self, result):
        top = tk.Toplevel(self.overlay.root)
        top.title(i18n.t("bench_result_title"))
        top.attributes("-topmost", True)
        cols = ("model", "type", "load", "rtf_short", "rtf_long", "verdict")
        heads = (i18n.t("bench_col_model"), i18n.t("bench_col_type"),
                 i18n.t("bench_col_load"), i18n.t("bench_col_rtf_short"),
                 i18n.t("bench_col_rtf_long"), i18n.t("bench_col_verdict"))
        try:
            from tkinter import ttk
            frame = tk.Frame(top)
            frame.pack(fill="both", expand=True, padx=10, pady=(10, 4))
            tree = ttk.Treeview(frame, columns=cols, show="headings", height=len(result["results"]))
            for cid, head in zip(cols, heads):
                tree.heading(cid, text=head)
            widths = (200, 90, 70, 80, 80, 80)
            for cid, w in zip(cols, widths):
                tree.column(cid, width=w, anchor="w")
            for r in result["results"]:
                if not r["ok"]:
                    verdict = i18n.t("bench_verdict_fail")
                elif r["rtf_long"] >= 1.0:
                    verdict = i18n.t("bench_verdict_slow")
                else:
                    verdict = i18n.t("bench_verdict_ok")
                tree.insert("", "end", values=(
                    r["name"], r["type"], r["load_s"],
                    r["rtf_short"], r["rtf_long"], verdict))
            tree.pack(fill="both", expand=True)
        except Exception:
            pass
        info = i18n.t("bench_audio_info") % (result.get("audio_sec", 0), result.get("long_sec", 0))
        if result.get("reco"):
            info += "\n" + i18n.t("bench_reco") % result["reco"]
        else:
            info += "\n" + i18n.t("bench_reco_none")
        lbl = tk.Label(top, text=info, font=("Microsoft YaHei", 10), justify="left", anchor="w")
        lbl.pack(fill="x", padx=10)
        expl = tk.Label(top, text=i18n.t("bench_explain"), font=("Microsoft YaHei", 9),
                        fg="#5F6B76", justify="left", anchor="w")
        expl.pack(fill="x", padx=10, pady=(6, 2))
        btn = tk.Button(top, text=i18n.t("help_close"), command=top.destroy, width=12)
        btn.pack(pady=(2, 10))
        top.update_idletasks()
        sw, sh = top.winfo_screenwidth(), top.winfo_screenheight()
        top.geometry("+%d+%d" % ((sw - 640) // 2, max(30, (sh - 480) // 3)))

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
            # 链路不可用 ⇒ **用户这次根本没被问过**，所以不得沿用他上次在"有确认框"
            # 语境下保存的勾选去执行破坏性动作（这里 = 退出时应用已下载的更新，见
            # main() 的 finally）。按"保住现场"那一侧倒 —— 这正是 dsh/ocx 末级
            # 硬编码 False 的同一形态："没问到"与"用户选了"必须分开。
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

    def _set_recording(self, recording):
        if self.on_state_change:
            self.on_state_change(recording)

    def _choose_model_dir(self):
        # 现取：对话框的初始目录必须是**此刻**的模型目录，不是导入期的快照
        current = pipeline.MODEL_DIR
        initial = current if os.path.isdir(current) else os.path.dirname(os.path.abspath(current))
        chosen = filedialog.askdirectory(title=i18n.t("menu_choose_model_title"), initialdir=initial)
        if not chosen:
            return
        try:
            new_engine = AsrEngine(model_dir=chosen)
        except Exception as e:
            if self.notify:
                self.notify(i18n.t("notify_model_failed") % e)
            return
        cfg = load_config_dict()
        cfg["model_dir"] = os.path.normpath(chosen)
        save_config_dict(cfg)
        load_config()
        self.engine = new_engine
        if not self.hook_started:
            self.hook_started = self.hook.start()
        tray = getattr(self, "tray", None)
        if tray is not None:
            tray.set_title(i18n.t("tray_ready") % (APP_NAME, new_engine.model_type))
        if self.notify:
            # 同上：通知里印的必须是刚生效的那个目录（`load_config()` 已在上面跑过）
            self.notify(i18n.t("notify_model_updated") % (pipeline.MODEL_DIR, new_engine.model_type))


def type_text(text):
    """剪贴板 + Ctrl+V 把文字键入当前窗口；剪贴板瞬时占用时短重试且不外抛。"""
    if not text:
        return False
    import pyperclip

    copied = False
    last_exc = None
    for attempt in range(3):
        try:
            pyperclip.copy(text)
            copied = True
            break
        except Exception as exc:
            last_exc = exc
            if attempt < 2:
                time.sleep(0.05)
    if not copied:
        log("clipboard copy failed after retries: %s" % last_exc)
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
    # 判据·启动自证 启动自证：把**解析后**的数据根 / 配置路径
    # 写进产物自带的日志（不是默认字面量、不是别名）。下一次 %TEMP% 残留归属不明时，
    # 只有这两行能把实例钉到具体的数据根与配置文件。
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
        tray.set_title(i18n.t("tray_load_failed") % APP_NAME)
        tray.notify(i18n.t("notify_load_failed"))
    else:
        ctrl.engine = engine
        ctrl.hook_started = ctrl.hook.start()
        tray.set_title(i18n.t("tray_ready") % (APP_NAME, engine.model_type))
        tray.notify(i18n.t("notify_ready") % engine.model_type)
        log("model ready: %s" % engine.model_type)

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
        _write_smoke_log("OK model_dir=" + pipeline.MODEL_DIR)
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
        ctrl._on_up(VK_RCONTROL, True)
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

    程序化退出路径**不经二次确认框**（退出·程序化不被卡）；请求文件在数据区，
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
