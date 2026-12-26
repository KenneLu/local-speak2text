# -*- coding: utf-8 -*-
"""自定义双热键纯逻辑、KeyboardHook 与五态防抖状态机全量隔离单测（复刻真实 Win32 WH_KEYBOARD_LL 时序）。"""
import ctypes
import os
import sys
import threading
import time
from pathlib import Path

from _cleanup import rmtree_cleanup, scratch_dir  # noqa: E402

_TMP = scratch_dir("l-s2t-hotkeys-")
os.environ["LOCAL_SPEAK2TEXT_DATA_DIR"] = _TMP
os.environ["LOCAL_SPEAK2TEXT_CONFIG"] = str(Path(_TMP) / "config.json")

_SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(_SRC))

import hotkeys as HK  # noqa: E402
import keyboard_hook as KH  # noqa: E402
import main as M  # noqa: E402
from template import i18n  # noqa: E402

i18n.init("zh")
FAILS = []


def check(name, ok, detail=""):
    print(("  ok  " if ok else "  FAIL") + " " + name + ("  " + str(detail) if detail else ""),
          flush=True)
    if not ok:
        FAILS.append(name)


def expect_err(fn, expected_code):
    try:
        fn()
    except HK.HotkeyError as exc:
        return exc.code == expected_code, exc.code
    return False, "no_error"


class _Win32HookSim:
    """精确复刻本机 Windows WH_KEYBOARD_LL 与 GetAsyncKeyState 真实内核时序。

    1. WM_KEYDOWN 回调在系统更新 GetAsyncKeyState 之前执行；仅当未吞键时系统才置位；
       被吞键在整个物理按住期间 GetAsyncKeyState 恒为 0。
    2. WM_KEYUP 回调在系统清零 GetAsyncKeyState 之前执行（回调内被抬起键仍返回 0x8000）；
       回调返回后系统才清零。
    """

    def __init__(self):
        self.async_down = set()

    def clear(self):
        self.async_down.clear()

    def get_async_key_state(self, vk):
        return 0x8000 if vk in self.async_down else 0

    def press(self, ctrl, vk):
        swallow = ctrl._on_down(vk, False)
        if not swallow:
            self.async_down.add(vk)
        return swallow

    def release(self, ctrl, vk):
        swallow = ctrl._on_up(vk, False)
        self.async_down.discard(vk)
        return swallow


# ---------- 1. 解析、规范化与精确匹配 ----------
h_def = HK.parse_hotkey("rctrl", role="hold")
t_def = HK.parse_hotkey("SPACE + LCTRL", role="toggle")
check("default rctrl parses as single non-swallowing modifier",
      h_def.is_single_mod and h_def.trigger_vk == HK.VK_RCONTROL
      and h_def.mods == frozenset() and not h_def.should_swallow() and h_def.canonical == "rctrl")
check("combo normalizes order and case",
      t_def.canonical == "lctrl+space" and t_def.mods == frozenset({HK.VK_LCONTROL})
      and t_def.trigger_vk == HK.VK_SPACE and t_def.should_swallow())
check("multi-mod canonical order is fixed",
      HK.parse_hotkey("rshift+lalt+lctrl+a", role="toggle").canonical == "lctrl+lalt+rshift+a")

check("rctrl matches alone (with or without self in active_mods)",
      h_def.matches_down(HK.VK_RCONTROL, frozenset())
      and h_def.matches_down(HK.VK_RCONTROL, frozenset({HK.VK_RCONTROL})))
check("rctrl rejects extra modifier lctrl",
      not h_def.matches_down(HK.VK_RCONTROL, frozenset({HK.VK_LCONTROL})))
check("lctrl+space matches exact lctrl only",
      t_def.matches_down(HK.VK_SPACE, frozenset({HK.VK_LCONTROL}))
      and not t_def.matches_down(HK.VK_SPACE, frozenset({HK.VK_LCONTROL, HK.VK_LSHIFT}))
      and not t_def.matches_down(HK.VK_SPACE, frozenset({HK.VK_RCONTROL}))
      and not t_def.matches_down(HK.VK_SPACE, frozenset()))

for fn_key in ("f2", "f12", "capslock", "pause", "scrolllock", "insert", "menu"):
    spec = HK.parse_hotkey(fn_key, role="toggle")
    check(f"single function/special key allowed: {fn_key}",
          spec.canonical == fn_key and not spec.is_single_mod and spec.should_swallow())

# ---------- 2. 合法性黑名单与冲突校验 ----------
for label, fn, code in (
    ("forbid Esc hold", lambda: HK.parse_hotkey("esc", role="hold"), "esc"),
    ("forbid Esc combo", lambda: HK.parse_hotkey("lctrl+esc", role="toggle"), "esc"),
    ("forbid bare lwin", lambda: HK.parse_hotkey("lwin", role="hold"), "bare_win"),
    ("forbid bare rwin", lambda: HK.parse_hotkey("rwin", role="hold"), "bare_win"),
    ("forbid Alt+F4", lambda: HK.parse_hotkey("lalt+f4", role="toggle"), "reserved"),
    ("forbid Win+L", lambda: HK.parse_hotkey("lwin+l", role="toggle"), "reserved"),
    ("forbid Alt+Tab", lambda: HK.parse_hotkey("ralt+tab", role="hold"), "reserved"),
    ("forbid Ctrl+Alt+Delete", lambda: HK.parse_hotkey("lctrl+lalt+delete", role="toggle"), "reserved"),
    ("forbid bare letter", lambda: HK.parse_hotkey("a", role="hold"), "bare_key"),
    ("forbid bare space", lambda: HK.parse_hotkey("space", role="hold"), "bare_key"),
    ("forbid bare digit", lambda: HK.parse_hotkey("5", role="toggle"), "bare_key"),
    ("forbid bare enter", lambda: HK.parse_hotkey("enter", role="hold"), "bare_key"),
    ("forbid bare arrow", lambda: HK.parse_hotkey("up", role="hold"), "bare_key"),
    ("forbid single modifier on toggle", lambda: HK.parse_hotkey("lctrl", role="toggle"), "toggle_single_mod"),
    ("forbid same hold/toggle", lambda: HK.validate_hotkey_pair(
        HK.parse_hotkey("f2", "hold"), HK.parse_hotkey("f2", "toggle")), "conflict_same"),
    ("forbid same-side mod overlap", lambda: HK.validate_hotkey_pair(
        HK.parse_hotkey("rctrl", "hold"), HK.parse_hotkey("rctrl+space", "toggle")), "conflict_mod"),
):
    ok, got = expect_err(fn, code)
    check(label, ok, f"got={got}")

try:
    HK.validate_hotkey_pair(HK.parse_hotkey("rctrl", "hold"), HK.parse_hotkey("lctrl+space", "toggle"))
    HK.validate_hotkey_pair(HK.parse_hotkey("lalt", "hold"), HK.parse_hotkey("ralt+space", "toggle"))
    _split_ok = True
except HK.HotkeyError:
    _split_ok = False
check("opposite-side single mod + combo allowed", _split_ok)

# ---------- 3. 配置读取、老配置兼容、极端浮点兜底与双语显示 ----------
warns = []
s_legacy = HK.load_hotkey_settings({}, log=warns.append)
check("legacy config silently uses defaults",
      s_legacy["hold_spec"].canonical == "rctrl"
      and s_legacy["toggle_spec"].canonical == "lctrl+space"
      and s_legacy["hold_tap_ms"] == 150
      and s_legacy["hold_release_debounce_ms"] == 200
      and not warns, repr(warns))

warns.clear()
s_bad = HK.load_hotkey_settings({
    "hotkey_hold": "esc",
    "hotkey_toggle": "lctrl",
    "hold_tap_ms": 9999,
    "hold_release_debounce_ms": -50,
}, log=warns.append)
check("invalid config logs warnings and safely falls back / clamps",
      s_bad["hold_spec"].canonical == "rctrl"
      and s_bad["toggle_spec"].canonical == "lctrl+space"
      and s_bad["hold_tap_ms"] == 500
      and s_bad["hold_release_debounce_ms"] == 0
      and len(warns) >= 4, repr(warns))

warns.clear()
s_inf = HK.load_hotkey_settings(
    {"hold_tap_ms": float("inf"), "hold_release_debounce_ms": float("nan")},
    log=warns.append,
)
check("non-finite float debounce values safely fall back to defaults",
      s_inf["hold_tap_ms"] == 150 and s_inf["hold_release_debounce_ms"] == 200 and len(warns) == 2,
      repr(warns))

warns.clear()
s_conflict = HK.load_hotkey_settings(
    {"hotkey_hold": "rctrl", "hotkey_toggle": "rctrl+space", "hold_tap_ms": True},
    log=warns.append,
)
check("conflicting config pair resets both to defaults and bool ms rejected",
      s_conflict["hold_spec"].canonical == "rctrl"
      and s_conflict["toggle_spec"].canonical == "lctrl+space"
      and s_conflict["hold_tap_ms"] == 150
      and len(warns) >= 2, repr(warns))

check("bilingual format_hotkey matches zh and en",
      HK.format_hotkey(h_def, "zh") == "右 Ctrl"
      and HK.format_hotkey(h_def, "en") == "Right-Ctrl"
      and HK.format_hotkey(t_def, "zh") == "左 Ctrl+空格"
      and HK.format_hotkey(t_def, "en") == "Left-Ctrl+Space"
      and HK.format_hotkey(None, "zh") == "无（已禁用）"
      and HK.format_hotkey(None, "en") == "None (Disabled)")

# 3b. 显式无快捷键（空串 / None）解析、无冲突短路与老配置区分
check("parse_hotkey allow_empty=True accepts empty/whitespace/None as disabled",
      HK.parse_hotkey("", role="hold", allow_empty=True) is None
      and HK.parse_hotkey("   ", role="toggle", allow_empty=True) is None
      and HK.parse_hotkey(None, role="hold", allow_empty=True) is None)
ok_empty_strict, code_empty_strict = expect_err(lambda: HK.parse_hotkey("", role="hold"), "unsupported")
check("parse_hotkey default allow_empty=False still rejects empty string",
      ok_empty_strict, f"got={code_empty_strict}")

try:
    HK.validate_hotkey_pair(None, t_def)
    HK.validate_hotkey_pair(h_def, None)
    HK.validate_hotkey_pair(None, None)
    _pair_none_ok = True
except HK.HotkeyError:
    _pair_none_ok = False
check("validate_hotkey_pair short-circuits cleanly when either slot is None", _pair_none_ok)

warns.clear()
s_disabled_one = HK.load_hotkey_settings(
    {"hotkey_hold": "", "hotkey_toggle": "lctrl+space"}, log=warns.append
)
s_disabled_both = HK.load_hotkey_settings(
    {"hotkey_hold": "", "hotkey_toggle": ""}, log=warns.append
)
check("explicit empty string disables slot without warning (distinct from missing legacy key)",
      s_disabled_one["hold_spec"] is None
      and s_disabled_one["toggle_spec"].canonical == "lctrl+space"
      and s_disabled_both["hold_spec"] is None
      and s_disabled_both["toggle_spec"] is None
      and not warns,
      repr((s_disabled_one, s_disabled_both, warns)))


# ---------- 4. KeyboardHook：忽略 injected、对称吞抬起、自愈 _swallowed_vks 与真钩子启停 ----------
_next_calls = []
_orig_call_next = KH.user32.CallNextHookEx
try:
    KH.user32.CallNextHookEx = lambda h, code, wp, lp: _next_calls.append((code, wp)) or 99
    _seen = []
    _swallow_space = [True]
    _kh = KH.KeyboardHook(
        on_down=lambda vk, inj: (_seen.append(("down", vk, inj)), vk == HK.VK_SPACE and _swallow_space[0])[1],
        on_up=lambda vk, inj: (_seen.append(("up", vk, inj)), False)[1],
    )
    _kbd_inj = KH.KBDLLHOOKSTRUCT(vkCode=HK.VK_SPACE, scanCode=0, flags=KH.LLKHF_INJECTED, time=0, dwExtraInfo=0)
    _ret_inj = _kh._callback(0, KH.WM_KEYDOWN, ctypes.addressof(_kbd_inj))
    check("KeyboardHook ignores LLKHF_INJECTED events",
          _ret_inj == 99 and _seen == [], f"ret={_ret_inj} seen={_seen}")

    _kbd_sp = KH.KBDLLHOOKSTRUCT(vkCode=HK.VK_SPACE, scanCode=0, flags=0, time=0, dwExtraInfo=0)
    _ret_dn = _kh._callback(0, KH.WM_KEYDOWN, ctypes.addressof(_kbd_sp))
    _ret_up = _kh._callback(0, KH.WM_KEYUP, ctypes.addressof(_kbd_sp))
    check("KeyboardHook swallows consumed KEYDOWN and symmetrically swallows matching KEYUP",
          _ret_dn == 1 and _ret_up == 1 and ("up", HK.VK_SPACE, False) in _seen,
          f"dn={_ret_dn} up={_ret_up} seen={_seen}")

    # 模拟曾丢失一次 KEYUP 后，下一次未吞的 KEYDOWN 必须自愈清理 _swallowed_vks
    _kh._callback(0, KH.WM_KEYDOWN, ctypes.addressof(_kbd_sp))  # 记入 _swallowed_vks，故意不发 KEYUP
    _swallow_space[0] = False
    _ret_dn2 = _kh._callback(0, KH.WM_KEYDOWN, ctypes.addressof(_kbd_sp))
    _ret_up2 = _kh._callback(0, KH.WM_KEYUP, ctypes.addressof(_kbd_sp))
    check("KeyboardHook self-heals stale _swallowed_vks on subsequent unswallowed KEYDOWN",
          _ret_dn2 == 99 and _ret_up2 == 99, f"dn2={_ret_dn2} up2={_ret_up2}")

    _kbd_rc = KH.KBDLLHOOKSTRUCT(vkCode=HK.VK_RCONTROL, scanCode=0, flags=0, time=0, dwExtraInfo=0)
    _ret_rc_dn = _kh._callback(0, KH.WM_KEYDOWN, ctypes.addressof(_kbd_rc))
    _ret_rc_up = _kh._callback(0, KH.WM_KEYUP, ctypes.addressof(_kbd_rc))
    check("KeyboardHook passes through unswallowed KEYDOWN and KEYUP",
          _ret_rc_dn == 99 and _ret_rc_up == 99, f"dn={_ret_rc_dn} up={_ret_rc_up}")
finally:
    KH.user32.CallNextHookEx = _orig_call_next

# 真 Windows KeyboardHook 线程启停生命周期实测（不挂死、不泄漏线程）
_live_hook = KH.KeyboardHook()
_t_hk0 = time.monotonic()
_live_ok = _live_hook.start()
_live_hook.stop()
_dt_hk = time.monotonic() - _t_hk0
check("real KeyboardHook starts and stops promptly without hanging",
      _live_ok is True and _dt_hk < 2.0 and _live_hook._thread is None,
      f"ok={_live_ok} dt={_dt_hk:.3f}s")


# ---------- 5. Controller 五态防抖状态机（真实 Win32 WH_KEYBOARD_LL 内核时序） ----------
class _StubRoot:
    def after(self, *_a):
        pass

    def quit(self):
        pass


class _StubOverlay:
    def __init__(self):
        self.root = _StubRoot()

    def is_visible(self):
        return False

    def show(self, *_a):
        pass

    def hide(self):
        pass

    def set_status(self, *_a):
        pass

    def set_text(self, *_a):
        pass


def _make_ctrl(tap_ms=80, grace_ms=100, hold="rctrl", toggle="lctrl+space"):
    ctrl = M.Controller(_StubOverlay(), object())
    ctrl.apply_hotkey_settings(
        HK.parse_hotkey(hold, "hold", allow_empty=True),
        HK.parse_hotkey(toggle, "toggle", allow_empty=True),
        tap_ms,
        grace_ms,
    )
    events = []
    ev_signal = threading.Event()

    def fake_start(mode, use_audio=True):
        with ctrl._state_lock:
            ctrl._session_id += 1
            ctrl.active = True
            ctrl.hold = (mode == "hold")
            ctrl.finishing = False
            ctrl.pipe = object()
            if mode == "hold" and ctrl._hold_state == M._HOLD_IDLE:
                ctrl._hold_state = M._HOLD_RECORDING
        events.append(("start", mode))
        ev_signal.set()

    def fake_finish(cancel=False):
        with ctrl._state_lock:
            if not ctrl.active:
                return
            if cancel:
                ctrl.active = False
                ctrl.hold = False
                ctrl.finishing = False
                ctrl.pipe = None
                ctrl._hold_state = M._HOLD_IDLE
            else:
                if ctrl.finishing:
                    return
                ctrl.finishing = True
                if ctrl.hold:
                    ctrl._hold_state = M._HOLD_FINISHING
        events.append(("finish", cancel))
        ev_signal.set()

    ctrl.start = fake_start
    ctrl.finish = fake_finish
    return ctrl, events, ev_signal


_orig_async = M.user32.GetAsyncKeyState
_sim = _Win32HookSim()
M.user32.GetAsyncKeyState = _sim.get_async_key_state

try:
    # 5a. 轻碰防误触（按下后 20ms 抬起 < 80ms）+ 连续 20 次高频轻碰压测零误启
    c1, ev1, _ = _make_ctrl(tap_ms=80, grace_ms=100)
    _sim.clear()
    _sim.press(c1, HK.VK_RCONTROL)
    check("5a enters ARMING on hold key down", c1._hold_state == M._HOLD_ARMING)
    time.sleep(0.02)
    _sim.release(c1, HK.VK_RCONTROL)
    for _ in range(19):
        _sim.press(c1, HK.VK_RCONTROL)
        time.sleep(0.005)
        _sim.release(c1, HK.VK_RCONTROL)
    time.sleep(0.12)
    check("5a 20 rapid short taps < hold_tap_ms all cancel silently with zero start",
          ev1 == [] and c1._hold_state == M._HOLD_IDLE and c1._hold_timer is None,
          f"ev={ev1} state={c1._hold_state}")
    c1.stop_worker()

    # 5b. 右 Ctrl+C 撤回后，真实 WM_KEYUP 滞后时序下松手必须正确解锁、下次按住能恢复起录
    c2, ev2, sig2 = _make_ctrl(tap_ms=50, grace_ms=100)
    _sim.clear()
    _sim.press(c2, HK.VK_RCONTROL)
    time.sleep(0.015)
    swallow_c = _sim.press(c2, ord("C"))
    _sim.release(c2, ord("C"))
    time.sleep(0.08)
    check("5b Right-Ctrl+C during ARMING withdraws and passes C through",
          swallow_c is False and ev2 == [] and c2._hold_state == M._HOLD_IDLE,
          f"swallow={swallow_c} ev={ev2} state={c2._hold_state}")
    # 真实 WM_KEYUP 时序：回调内部 GetAsyncKeyState(VK_RCONTROL) 仍为 0x8000！
    _sim.release(c2, HK.VK_RCONTROL)
    check("5b releasing rctrl clears _hold_cancelled_until_up despite WM_KEYUP GetAsyncKeyState lag",
          c2._hold_cancelled_until_up is False, f"locked={c2._hold_cancelled_until_up}")
    _sim.press(c2, HK.VK_RCONTROL)
    check("5b subsequent fresh rctrl hold starts normally after Right-Ctrl+C",
          sig2.wait(1.0) and ev2 == [("start", "hold")], f"ev={ev2}")
    _sim.release(c2, HK.VK_RCONTROL)
    c2.stop_worker()

    # 5c. hold_tap_ms=0 退路：按下即刻启动
    c3, ev3, sig3 = _make_ctrl(tap_ms=0, grace_ms=100)
    _sim.clear()
    _sim.press(c3, HK.VK_RCONTROL)
    check("5c hold_tap_ms=0 starts immediately",
          sig3.wait(1.0) and ev3 == [("start", "hold")], f"ev={ev3}")
    c3.stop_worker()

    # 5d. RELEASE_GRACE 松手瞬断续录：宽限内重按不断流，超期才 finish(False)
    c4, ev4, sig4 = _make_ctrl(tap_ms=40, grace_ms=120)
    _sim.clear()
    _sim.press(c4, HK.VK_RCONTROL)
    assert sig4.wait(1.0)
    sig4.clear()
    _sim.release(c4, HK.VK_RCONTROL)
    time.sleep(0.04)
    check("5d release enters RELEASE_GRACE without premature finish",
          c4._hold_state == M._HOLD_RELEASE_GRACE and ev4 == [("start", "hold")],
          f"state={c4._hold_state} ev={ev4}")
    _sim.press(c4, HK.VK_RCONTROL)
    time.sleep(0.15)
    check("5d repress inside grace resumes RECORDING with zero split/finish",
          c4._hold_state == M._HOLD_RECORDING and ev4 == [("start", "hold")],
          f"state={c4._hold_state} ev={ev4}")
    _sim.release(c4, HK.VK_RCONTROL)
    check("5d release past grace dispatches finish(False) once",
          sig4.wait(1.0) and ev4 == [("start", "hold"), ("finish", False)],
          f"ev={ev4} state={c4._hold_state}")
    c4.stop_worker()

    # 5e-1. 按住录音中（键未松手）按 Esc -> 锁存阻断 33ms 重复键，松手（含 WM_KEYUP 滞后）后解锁恢复
    c5a, ev5a, sig5a = _make_ctrl(tap_ms=40, grace_ms=150)
    _sim.clear()
    _sim.press(c5a, HK.VK_RCONTROL)
    assert sig5a.wait(1.0)
    sig5a.clear()
    sw_esc1 = _sim.press(c5a, HK.VK_ESCAPE)
    _sim.release(c5a, HK.VK_ESCAPE)
    check("5e-1 Esc while hold key STILL DOWN cancels immediately and latches",
          sw_esc1 is True and sig5a.wait(0.25) and ev5a[-1] == ("finish", True)
          and c5a._hold_cancelled_until_up is True,
          f"ev={ev5a} locked={c5a._hold_cancelled_until_up}")
    # 模拟按住不松产生 33ms OS 重复 KEYDOWN
    sig5a.clear()
    _sim.press(c5a, HK.VK_RCONTROL)
    time.sleep(0.08)
    check("5e-1 33ms OS key-repeat while still held does NOT restart",
          len(ev5a) == 2, f"ev={ev5a}")
    # 物理抬起（真实 WM_KEYUP 回调内 GetAsyncKeyState 仍为 0x8000）必须解锁
    _sim.release(c5a, HK.VK_RCONTROL)
    check("5e-1 physical key up clears latch despite GetAsyncKeyState lag",
          c5a._hold_cancelled_until_up is False)
    _sim.press(c5a, HK.VK_RCONTROL)
    check("5e-1 next fresh hold press starts normally",
          sig5a.wait(1.0) and len(ev5a) == 3 and ev5a[-1] == ("start", "hold"), f"ev={ev5a}")
    c5a.stop_worker()

    # 5e-2. 松手进入 RELEASE_GRACE 后按 Esc（键已抬起）-> 立即取消且不置锁存，下次按住直接生效
    c5b, ev5b, sig5b = _make_ctrl(tap_ms=40, grace_ms=300)
    _sim.clear()
    _sim.press(c5b, HK.VK_RCONTROL)
    assert sig5b.wait(1.0)
    sig5b.clear()
    _sim.release(c5b, HK.VK_RCONTROL)
    assert c5b._hold_state == M._HOLD_RELEASE_GRACE
    t_esc = time.monotonic()
    sw_esc2 = _sim.press(c5b, HK.VK_ESCAPE)
    _sim.release(c5b, HK.VK_ESCAPE)
    got_cancel = sig5b.wait(0.25)
    dt_esc = time.monotonic() - t_esc
    check("5e-2 Esc during RELEASE_GRACE cancels immediately WITHOUT setting latch",
          sw_esc2 is True and got_cancel and dt_esc < 0.20
          and ev5b[-1] == ("finish", True) and c5b._hold_cancelled_until_up is False,
          f"dt={dt_esc:.3f}s ev={ev5b} locked={c5b._hold_cancelled_until_up}")
    sig5b.clear()
    _sim.press(c5b, HK.VK_RCONTROL)
    check("5e-2 very next fresh hold press after RELEASE_GRACE Esc starts immediately",
          sig5b.wait(1.0) and len(ev5b) == 3 and ev5b[-1] == ("start", "hold"), f"ev={ev5b}")
    c5b.stop_worker()

    # 5f. _monitor_hold_release 统一走 RELEASE_GRACE 且在宽限续录后继续存活（未吞键 rctrl 兜底）
    c6, ev6, sig6 = _make_ctrl(tap_ms=0, grace_ms=120)
    _sim.clear()
    _sim.press(c6, HK.VK_RCONTROL)
    assert sig6.wait(1.0)
    sig6.clear()
    sid6 = c6._session_id
    mon = threading.Thread(target=c6._monitor_hold_release, args=(sid6,), daemon=True)
    mon.start()
    time.sleep(0.08)
    # 模拟丢失 KEYUP：仅清除系统 GetAsyncKeyState 而不调 _on_up
    _sim.async_down.discard(HK.VK_RCONTROL)
    time.sleep(0.05)
    check("5f monitor release enters RELEASE_GRACE instead of direct finish",
          c6._hold_state == M._HOLD_RELEASE_GRACE and ev6 == [("start", "hold")],
          f"state={c6._hold_state} ev={ev6}")
    # 超过 30ms 防抖窗口后在宽限期内恢复按下 -> 续录且监控线程存活
    _sim.async_down.add(HK.VK_RCONTROL)
    time.sleep(0.14)
    check("5f monitor keeps alive across grace resume",
          c6._hold_state == M._HOLD_RECORDING and mon.is_alive() and ev6 == [("start", "hold")],
          f"state={c6._hold_state} alive={mon.is_alive()} ev={ev6}")
    _sim.async_down.discard(HK.VK_RCONTROL)
    check("5f subsequent release past grace finishes and exits monitor",
          sig6.wait(1.0) and ev6 == [("start", "hold"), ("finish", False)], f"ev={ev6}")
    mon.join(timeout=1.0)
    check("5f monitor thread exited cleanly", not mon.is_alive())
    c6.stop_worker()

    # 5g. 持续模式：不劫持 Ctrl+Shift+Space；按住录音中误按持续键不吞空格；长按 >0.35s 抬起锁存防自关
    c7, ev7, sig7 = _make_ctrl(tap_ms=80, grace_ms=100)
    _sim.clear()
    _sim.press(c7, HK.VK_LCONTROL)
    _sim.press(c7, HK.VK_LSHIFT)
    sw_css = _sim.press(c7, HK.VK_SPACE)
    _sim.release(c7, HK.VK_SPACE)
    _sim.release(c7, HK.VK_LSHIFT)
    _sim.release(c7, HK.VK_LCONTROL)
    check("5g Ctrl+Shift+Space is NOT hijacked or swallowed",
          sw_css is False and ev7 == [], f"sw={sw_css} ev={ev7}")

    _sim.press(c7, HK.VK_LCONTROL)
    sw_cs1 = _sim.press(c7, HK.VK_SPACE)
    assert sig7.wait(1.0)
    sig7.clear()
    time.sleep(0.4)
    sw_cs_rep = _sim.press(c7, HK.VK_SPACE)
    time.sleep(0.05)
    check("5g holding Left-Ctrl+Space > 0.35s does NOT self-close",
          sw_cs1 is True and sw_cs_rep is True and ev7 == [("start", "cont")],
          f"ev={ev7}")
    _sim.release(c7, HK.VK_SPACE)
    _sim.press(c7, HK.VK_SPACE)
    check("5g second press after Space keyup finishes continuous mode",
          sig7.wait(1.0) and ev7 == [("start", "cont"), ("finish", False)], f"ev={ev7}")
    _sim.release(c7, HK.VK_SPACE)
    _sim.release(c7, HK.VK_LCONTROL)
    c7.stop_worker()

    # 按住模式进行中误按持续键不吞空格
    c7b, ev7b, sig7b = _make_ctrl(tap_ms=0, grace_ms=100)
    _sim.clear()
    _sim.press(c7b, HK.VK_RCONTROL)
    assert sig7b.wait(1.0)
    _sim.async_down.add(HK.VK_LCONTROL)
    sw_unused_toggle = c7b._on_down(HK.VK_SPACE, False)
    check("5g toggle key pressed during active hold session is NOT swallowed",
          sw_unused_toggle is False and ev7b == [("start", "hold")],
          f"sw={sw_unused_toggle} ev={ev7b}")
    c7b.stop_worker()

    # 5h. FINISHING 期间快速双击按住不丢第二次按住
    c8, ev8, sig8 = _make_ctrl(tap_ms=0, grace_ms=0)
    _sim.clear()
    _sim.press(c8, HK.VK_RCONTROL)
    assert sig8.wait(1.0)
    sig8.clear()
    _sim.release(c8, HK.VK_RCONTROL)
    assert sig8.wait(1.0)
    sig8.clear()
    _sim.press(c8, HK.VK_RCONTROL)
    c8._reset_session_ui(expected_sid=c8._session_id)
    check("5h fast double-tap during FINISHING queues and starts next hold session",
          sig8.wait(1.0) and ev8 == [("start", "hold"), ("finish", False), ("start", "hold")],
          f"ev={ev8}")
    c8.stop_worker()

    # 5i-1. 吞键单功能按住热键（f2）：被吞键 GetAsyncKeyState 恒为 0，挂 _monitor_hold_release 持续 350ms 绝不强断
    c9a, ev9a, sig9a = _make_ctrl(tap_ms=0, grace_ms=80, hold="f2", toggle="f8")
    _sim.clear()
    sw_f2 = _sim.press(c9a, HK.SINGLE_FUNCTION_NAME_TO_VK["f2"])
    assert sig9a.wait(1.0)
    sig9a.clear()
    mon_f2 = threading.Thread(target=c9a._monitor_hold_release, args=(c9a._session_id,), daemon=True)
    mon_f2.start()
    time.sleep(0.28)
    check("5i-1 swallowed F2 hold stays RECORDING with monitor despite GetAsyncKeyState(F2)==0",
          sw_f2 is True
          and HK.SINGLE_FUNCTION_NAME_TO_VK["f2"] not in _sim.async_down
          and c9a._hold_state == M._HOLD_RECORDING
          and ev9a == [("start", "hold")],
          f"sw={sw_f2} state={c9a._hold_state} ev={ev9a}")
    _sim.release(c9a, HK.SINGLE_FUNCTION_NAME_TO_VK["f2"])
    check("5i-1 releasing F2 finishes cleanly past grace",
          sig9a.wait(1.0) and ev9a == [("start", "hold"), ("finish", False)], f"ev={ev9a}")
    mon_f2.join(timeout=1.0)
    c9a.stop_worker()

    # 5i-2. 组合吞键按住热键（lalt+space）：GetAsyncKeyState(space)==0 不断流；宽限按回 lalt 续录且绝不吞修饰键
    c9b, ev9b, sig9b = _make_ctrl(tap_ms=20, grace_ms=120, hold="lalt+space", toggle="f8")
    _sim.clear()
    sw_alt_down = _sim.press(c9b, HK.VK_LMENU)
    sw_combo = _sim.press(c9b, HK.VK_SPACE)
    assert sig9b.wait(1.0)
    sig9b.clear()
    mon_combo = threading.Thread(target=c9b._monitor_hold_release, args=(c9b._session_id,), daemon=True)
    mon_combo.start()
    time.sleep(0.25)
    check("5i-2 swallowed lalt+space stays RECORDING with monitor despite GetAsyncKeyState(space)==0",
          sw_alt_down is False and sw_combo is True
          and HK.VK_SPACE not in _sim.async_down
          and c9b._hold_state == M._HOLD_RECORDING
          and ev9b == [("start", "hold")],
          f"state={c9b._hold_state} ev={ev9b}")
    # 松开 lalt（space 仍按住）进入 RELEASE_GRACE
    _sim.release(c9b, HK.VK_LMENU)
    time.sleep(0.03)
    check("5i-2 releasing lalt enters RELEASE_GRACE", c9b._hold_state == M._HOLD_RELEASE_GRACE)
    # 宽限期内按回 lalt -> 必须续录且绝不吞修饰键 VK_LMENU！
    sw_repress_alt = _sim.press(c9b, HK.VK_LMENU)
    time.sleep(0.15)
    check("5i-2 re-pressing lalt inside grace resumes RECORDING WITHOUT swallowing modifier",
          sw_repress_alt is False
          and HK.VK_LMENU in _sim.async_down
          and c9b._hold_state == M._HOLD_RECORDING
          and ev9b == [("start", "hold")],
          f"sw_alt={sw_repress_alt} state={c9b._hold_state} ev={ev9b}")
    _sim.release(c9b, HK.VK_SPACE)
    _sim.release(c9b, HK.VK_LMENU)
    check("5i-2 releasing combo finishes cleanly past grace",
          sig9b.wait(1.0) and ev9b == [("start", "hold"), ("finish", False)], f"ev={ev9b}")
    mon_combo.join(timeout=1.0)
    c9b.stop_worker()

    # 5j. hook.start() 失败记录 last_error 并弹托盘告警
    c10, _, _ = _make_ctrl()
    notes10 = []
    c10.notify = notes10.append
    c10.hook = type("FailHook", (), {"start": lambda self: False, "last_error": 5, "stop": lambda self: None})()
    ok10 = c10.start_hook()
    check("5j start_hook failure records error and notifies user",
          ok10 is False and c10.hook_started is False
          and len(notes10) == 1 and "5" in notes10[0], f"notes={notes10}")
    c10.stop_worker()

    # 5k. 无快捷键模式：仅禁用 hold / 仅禁用 toggle / 全部禁用均无崩无吞且 Esc 照常可用
    c11a, ev11a, sig11a = _make_ctrl(tap_ms=0, grace_ms=0, hold="", toggle="lctrl+space")
    _sim.clear()
    sw_rctrl_off = _sim.press(c11a, HK.VK_RCONTROL)
    _sim.release(c11a, HK.VK_RCONTROL)
    check("5k hold=None ignores Right-Ctrl without swallowing or starting",
          sw_rctrl_off is False and ev11a == [] and c11a._is_hold_spec_pressed() is False)
    _sim.press(c11a, HK.VK_LCONTROL)
    sw_tog_on = _sim.press(c11a, HK.VK_SPACE)
    assert sig11a.wait(1.0)
    sig11a.clear()
    _sim.release(c11a, HK.VK_SPACE)
    _sim.release(c11a, HK.VK_LCONTROL)
    sw_esc_nohold = _sim.press(c11a, HK.VK_ESCAPE)
    _sim.release(c11a, HK.VK_ESCAPE)
    check("5k toggle works when hold=None and Esc cancels cleanly",
          sw_tog_on is True and sw_esc_nohold is True
          and sig11a.wait(1.0) and ev11a == [("start", "cont"), ("finish", True)],
          f"ev={ev11a}")
    c11a.stop_worker()

    c11b, ev11b, sig11b = _make_ctrl(tap_ms=0, grace_ms=0, hold="rctrl", toggle="")
    _sim.clear()
    _sim.press(c11b, HK.VK_LCONTROL)
    sw_tog_off = _sim.press(c11b, HK.VK_SPACE)
    _sim.release(c11b, HK.VK_SPACE)
    _sim.release(c11b, HK.VK_LCONTROL)
    _sim.press(c11b, HK.VK_RCONTROL)
    check("5k toggle=None passes Left-Ctrl+Space through while hold still works",
          sw_tog_off is False and sig11b.wait(1.0) and ev11b == [("start", "hold")],
          f"sw={sw_tog_off} ev={ev11b}")
    _sim.release(c11b, HK.VK_RCONTROL)
    c11b.stop_worker()

    c11c, ev11c, _ = _make_ctrl(tap_ms=0, grace_ms=0, hold="", toggle="")
    _sim.clear()
    sw_none_1 = _sim.press(c11c, HK.VK_RCONTROL)
    _sim.release(c11c, HK.VK_RCONTROL)
    _sim.press(c11c, HK.VK_LCONTROL)
    sw_none_2 = _sim.press(c11c, HK.VK_SPACE)
    _sim.release(c11c, HK.VK_SPACE)
    _sim.release(c11c, HK.VK_LCONTROL)
    sw_none_3 = _sim.press(c11c, HK.VK_ESCAPE)
    _sim.release(c11c, HK.VK_ESCAPE)
    check("5k both None passes all keys through without starting or crashing",
          not sw_none_1 and not sw_none_2 and not sw_none_3
          and ev11c == [] and c11c._is_hold_spec_pressed() is False)
    c11c.stop_worker()
finally:
    M.user32.GetAsyncKeyState = _orig_async

check("temp dir cleaned up (no %TEMP% leak)", rmtree_cleanup(_TMP), str(_TMP))
print("HOTKEYS TEST " + ("FAILED: " + ",".join(FAILS) if FAILS else "OK"), flush=True)
sys.exit(1 if FAILS else 0)
