# -*- coding: utf-8 -*-
"""Windows 低级键盘钩子（WH_KEYBOARD_LL），支持按键吞掉事件。

pynput 1.8 中回调返回 False 会停止整个监听器，无法用于"吞掉按键"，
所以直接用 ctypes 写一个可精确控制的钩子。

钩子必须装在独立线程上并用自己的消息泵（GetMessageW），不能依赖
Tk 主循环——Tk 的 C 代码会释放 GIL，此时回调触发会触发致命错误。
"""
import ctypes
import threading
import time
from ctypes import wintypes

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32

WH_KEYBOARD_LL = 13
WM_KEYDOWN = 0x0100
WM_KEYUP = 0x0101
WM_SYSKEYDOWN = 0x0104
WM_SYSKEYUP = 0x0105
WM_QUIT = 0x0012
PM_NOREMOVE = 0x0000

LLKHF_INJECTED = 0x00000010

LRESULT = ctypes.c_ssize_t

HOOKPROC = ctypes.WINFUNCTYPE(
    LRESULT,
    ctypes.c_int,
    wintypes.WPARAM,
    wintypes.LPARAM,
)
user32.CallNextHookEx.argtypes = [
    wintypes.HHOOK,
    ctypes.c_int,
    wintypes.WPARAM,
    wintypes.LPARAM,
]
user32.CallNextHookEx.restype = LRESULT
user32.SetWindowsHookExW.argtypes = [
    ctypes.c_int,
    HOOKPROC,
    wintypes.HINSTANCE,
    wintypes.DWORD,
]
user32.SetWindowsHookExW.restype = wintypes.HHOOK
user32.UnhookWindowsHookEx.argtypes = [wintypes.HHOOK]
user32.UnhookWindowsHookEx.restype = wintypes.BOOL
user32.GetMessageW.argtypes = [
    ctypes.POINTER(wintypes.MSG),
    wintypes.HWND,
    wintypes.UINT,
    wintypes.UINT,
]
user32.GetMessageW.restype = wintypes.BOOL
user32.PeekMessageW.argtypes = [
    ctypes.POINTER(wintypes.MSG),
    wintypes.HWND,
    wintypes.UINT,
    wintypes.UINT,
    wintypes.UINT,
]
user32.PeekMessageW.restype = wintypes.BOOL
user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
user32.TranslateMessage.restype = wintypes.BOOL
user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
user32.DispatchMessageW.restype = LRESULT
user32.PostThreadMessageW.argtypes = [
    wintypes.DWORD,
    wintypes.UINT,
    wintypes.WPARAM,
    wintypes.LPARAM,
]
user32.PostThreadMessageW.restype = wintypes.BOOL
kernel32.GetCurrentThreadId.argtypes = []
kernel32.GetCurrentThreadId.restype = wintypes.DWORD
kernel32.GetLastError.argtypes = []
kernel32.GetLastError.restype = wintypes.DWORD


class KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("vkCode", wintypes.DWORD),
        ("scanCode", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class KeyboardHook:
    """on_down(vk, injected) / on_up(vk, injected) 返回 True 表示吞掉该事件。"""

    def __init__(self, on_down=None, on_up=None):
        self.on_down = on_down or (lambda vk, injected: False)
        self.on_up = on_up or (lambda vk, injected: False)
        self._proc = None
        self._hook = None
        self._thread = None
        self._tid = None
        self._lock = threading.Lock()
        self._installed = threading.Event()
        self._swallowed_vks = set()
        self.last_error = 0

    def _callback(self, n_code, w_param, l_param):
        if n_code >= 0:
            try:
                kbd = ctypes.cast(l_param, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
                vk = kbd.vkCode
                injected = bool(kbd.flags & LLKHF_INJECTED)
                if injected:
                    swallow = False
                elif w_param in (WM_KEYDOWN, WM_SYSKEYDOWN):
                    swallow = bool(self.on_down(vk, injected))
                    if swallow:
                        self._swallowed_vks.add(vk)
                    else:
                        self._swallowed_vks.discard(vk)
                elif w_param in (WM_KEYUP, WM_SYSKEYUP):
                    swallow = bool(self.on_up(vk, injected))
                    if vk in self._swallowed_vks:
                        self._swallowed_vks.discard(vk)
                        swallow = True
                else:
                    swallow = False
            except Exception:
                swallow = False
            if swallow:
                return 1  # 吞掉：不再传给系统
        return user32.CallNextHookEx(None, n_code, w_param, l_param)

    def _unhook_locked(self):
        if self._hook:
            try:
                user32.UnhookWindowsHookEx(self._hook)
            except Exception:
                pass
            self._hook = None

    def _run(self):
        """独立线程：装钩子、预建消息队列、运行消息泵，并在本线程退出时统一摘钩。"""
        proc = HOOKPROC(self._callback)
        tid = kernel32.GetCurrentThreadId()
        self._swallowed_vks.clear()
        hook = user32.SetWindowsHookExW(WH_KEYBOARD_LL, proc, None, 0)
        err = 0 if hook else int(kernel32.GetLastError())
        msg = wintypes.MSG()
        # 强制先创建线程消息队列，确保 start() 返回后立即 stop() 也能送达 WM_QUIT
        user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, PM_NOREMOVE)
        with self._lock:
            self._proc = proc
            self._tid = tid
            self._hook = hook
            self.last_error = err
        self._installed.set()
        if hook:
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
        with self._lock:
            self._unhook_locked()
            self._swallowed_vks.clear()
            self._tid = None
            self._thread = None

    def start(self):
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return bool(self._hook)
            self._installed.clear()
            self._thread = threading.Thread(target=self._run, name="keyboard-hook", daemon=True)
            self._thread.start()
        return self._installed.wait(timeout=5) and bool(self._hook)

    def stop(self):
        with self._lock:
            tid = self._tid
            thread = self._thread
        if tid:
            try:
                posted = user32.PostThreadMessageW(tid, WM_QUIT, 0, 0)
                if not posted and thread is not None and thread.is_alive():
                    time.sleep(0.02)
                    user32.PostThreadMessageW(tid, WM_QUIT, 0, 0)
            except Exception:
                pass
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)
        with self._lock:
            self._unhook_locked()
            self._tid = None
            if self._thread is thread and (thread is None or not thread.is_alive()):
                self._thread = None
