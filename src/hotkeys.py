# -*- coding: utf-8 -*-
"""自定义双热键解析、合法性校验、冲突检测与显示格式化（纯逻辑，零 Tk/音频依赖）。

配置规范：
  - 字符串全小写、`+` 分隔、修饰键固定顺序（lctrl/rctrl/lalt/ralt/lshift/rshift/lwin/rwin）+ 主键
  - 明确区分左右修饰键（例如 rctrl 与 lctrl+space 互不冲突）
  - 默认：按住说话 rctrl、持续切换 lctrl+space、轻碰防误触 150ms、松手瞬断宽限 200ms
"""
from dataclasses import dataclass
import math

DEFAULT_HOLD_HOTKEY = "rctrl"
DEFAULT_TOGGLE_HOTKEY = "lctrl+space"
DEFAULT_HOLD_TAP_MS = 150
DEFAULT_HOLD_RELEASE_DEBOUNCE_MS = 200
MIN_DEBOUNCE_MS = 0
MAX_DEBOUNCE_MS = 500

# 显式左右修饰键（WH_KEYBOARD_LL 总是上报具体左右键码）
VK_LSHIFT = 0xA0
VK_RSHIFT = 0xA1
VK_LCONTROL = 0xA2
VK_RCONTROL = 0xA3
VK_LMENU = 0xA4
VK_RMENU = 0xA5
VK_LWIN = 0x5B
VK_RWIN = 0x5C

# 常用功能键与控制键
VK_BACK = 0x08
VK_TAB = 0x09
VK_RETURN = 0x0D
VK_PAUSE = 0x13
VK_CAPITAL = 0x14
VK_ESCAPE = 0x1B
VK_SPACE = 0x20
VK_PRIOR = 0x21     # PageUp
VK_NEXT = 0x22      # PageDown
VK_END = 0x23
VK_HOME = 0x24
VK_LEFT = 0x25
VK_UP = 0x26
VK_RIGHT = 0x27
VK_DOWN = 0x28
VK_INSERT = 0x2D
VK_DELETE = 0x2E
VK_APPS = 0x5D      # Menu / Application key
VK_SCROLL = 0x91

# 固定修饰键排序（规范化输出与比对用）
MOD_ORDER = ("lctrl", "rctrl", "lalt", "ralt", "lshift", "rshift", "lwin", "rwin")
MOD_NAME_TO_VK = {
    "lctrl": VK_LCONTROL,
    "rctrl": VK_RCONTROL,
    "lalt": VK_LMENU,
    "ralt": VK_RMENU,
    "lshift": VK_LSHIFT,
    "rshift": VK_RSHIFT,
    "lwin": VK_LWIN,
    "rwin": VK_RWIN,
}
VK_TO_MOD_NAME = {vk: name for name, vk in MOD_NAME_TO_VK.items()}
MOD_VKS = frozenset(MOD_NAME_TO_VK.values())

# 允许作为按住模式无修饰单键的修饰键（显式排除 lwin/rwin）
ALLOWED_SINGLE_MOD_NAMES = frozenset({"lctrl", "rctrl", "lalt", "ralt", "lshift", "rshift"})
ALLOWED_SINGLE_MOD_VKS = frozenset(MOD_NAME_TO_VK[n] for n in ALLOWED_SINGLE_MOD_NAMES)

# 允许作为无修饰单键的功能键与特殊键白名单
SINGLE_FUNCTION_NAME_TO_VK = {
    **{f"f{i}": 0x6F + i for i in range(1, 25)},
    "capslock": VK_CAPITAL,
    "pause": VK_PAUSE,
    "scrolllock": VK_SCROLL,
    "insert": VK_INSERT,
    "menu": VK_APPS,
}
SINGLE_FUNCTION_VKS = frozenset(SINGLE_FUNCTION_NAME_TO_VK.values())

# 仅允许配合修饰键作为组合主键的常规键（禁止无修饰裸绑）
COMBO_ONLY_TRIGGER_NAME_TO_VK = {
    "space": VK_SPACE,
    **{chr(c): c - 32 for c in range(ord("a"), ord("z") + 1)},
    **{str(d): 0x30 + d for d in range(10)},
    "tab": VK_TAB,
    "enter": VK_RETURN,
    "backspace": VK_BACK,
    "delete": VK_DELETE,
    "home": VK_HOME,
    "end": VK_END,
    "pageup": VK_PRIOR,
    "pagedown": VK_NEXT,
    "up": VK_UP,
    "down": VK_DOWN,
    "left": VK_LEFT,
    "right": VK_RIGHT,
    "backtick": 0xC0,
    "minus": 0xBD,
    "equal": 0xBB,
    "lbracket": 0xDB,
    "rbracket": 0xDD,
    "backslash": 0xDC,
    "semicolon": 0xBA,
    "quote": 0xDE,
    "comma": 0xBC,
    "period": 0xBE,
    "slash": 0xBF,
}

TRIGGER_NAME_TO_VK = {**SINGLE_FUNCTION_NAME_TO_VK, **COMBO_ONLY_TRIGGER_NAME_TO_VK}
VK_TO_TRIGGER_NAME = {vk: name for name, vk in TRIGGER_NAME_TO_VK.items()}

# 修饰键通用家族（用于检测系统保留组合键，如 Alt+F4 / Win+L / Ctrl+Alt+Del）
_MOD_FAMILY = {
    VK_LCONTROL: "ctrl",
    VK_RCONTROL: "ctrl",
    VK_LMENU: "alt",
    VK_RMENU: "alt",
    VK_LSHIFT: "shift",
    VK_RSHIFT: "shift",
    VK_LWIN: "win",
    VK_RWIN: "win",
}

_RESERVED_FAMILY_COMBOS = frozenset({
    (frozenset({"alt"}), 0x73),                # Alt+F4
    (frozenset({"alt"}), VK_TAB),              # Alt+Tab
    (frozenset({"win"}), ord("L")),            # Win+L
    (frozenset({"win"}), VK_TAB),              # Win+Tab
    (frozenset({"ctrl", "alt"}), VK_DELETE),   # Ctrl+Alt+Delete
})

_MOD_LABELS_ZH = {
    "lctrl": "左 Ctrl",
    "rctrl": "右 Ctrl",
    "lalt": "左 Alt",
    "ralt": "右 Alt",
    "lshift": "左 Shift",
    "rshift": "右 Shift",
    "lwin": "左 Win",
    "rwin": "右 Win",
}
_MOD_LABELS_EN = {
    "lctrl": "Left-Ctrl",
    "rctrl": "Right-Ctrl",
    "lalt": "Left-Alt",
    "ralt": "Right-Alt",
    "lshift": "Left-Shift",
    "rshift": "Right-Shift",
    "lwin": "Left-Win",
    "rwin": "Right-Win",
}
_TRIGGER_LABELS_ZH = {
    "space": "空格",
    "capslock": "CapsLock",
    "pause": "Pause",
    "scrolllock": "ScrollLock",
    "insert": "Insert",
    "menu": "Menu",
    "tab": "Tab",
    "enter": "Enter",
    "backspace": "Backspace",
    "delete": "Delete",
    "home": "Home",
    "end": "End",
    "pageup": "PageUp",
    "pagedown": "PageDown",
    "up": "↑",
    "down": "↓",
    "left": "←",
    "right": "→",
    "backtick": "`",
    "minus": "-",
    "equal": "=",
    "lbracket": "[",
    "rbracket": "]",
    "backslash": "\\",
    "semicolon": ";",
    "quote": "'",
    "comma": ",",
    "period": ".",
    "slash": "/",
}
_TRIGGER_LABELS_EN = {
    **_TRIGGER_LABELS_ZH,
    "space": "Space",
    "up": "Up",
    "down": "Down",
    "left": "Left",
    "right": "Right",
}

# 校验错误码 -> i18n 键名映射
ERROR_TO_I18N_KEY = {
    "esc": "hotkeys_err_esc",
    "bare_win": "hotkeys_err_bare_win",
    "reserved": "hotkeys_err_reserved",
    "bare_key": "hotkeys_err_bare_key",
    "toggle_single_mod": "hotkeys_err_toggle_single_mod",
    "unsupported": "hotkeys_err_unsupported",
    "conflict_same": "hotkeys_err_conflict_same",
    "conflict_mod": "hotkeys_err_conflict_mod",
}


class HotkeyError(ValueError):
    """热键解析或校验失败，携带结构化错误码 `code`。"""

    def __init__(self, code, detail=""):
        self.code = code
        self.i18n_key = ERROR_TO_I18N_KEY.get(code, "hotkeys_err_unsupported")
        super().__init__(detail or code)


@dataclass(frozen=True)
class HotkeySpec:
    """规范化的单个热键定义。"""

    mods: frozenset
    trigger_vk: int
    is_single_mod: bool
    canonical: str

    @property
    def all_vks(self):
        return self.mods | {self.trigger_vk}

    def should_swallow(self):
        """单修饰键绝不吞键（防系统修饰态异常）；功能键与组合键消费时吞键。"""
        return not self.is_single_mod

    def matches_down(self, vk, active_mods):
        """判定一次物理按下是否精确命中本热键（排斥多余修饰键）。"""
        mods_now = frozenset(active_mods)
        if self.is_single_mod:
            return vk == self.trigger_vk and not (mods_now - {self.trigger_vk})
        return vk == self.trigger_vk and mods_now == self.mods

    def matches_repress_down(self, vk, active_mods, is_key_down_fn=None):
        """在松手宽限期内，判定一次按下是否使本热键全部组成键重新按齐。"""
        if self.is_single_mod:
            return self.matches_down(vk, active_mods)
        if vk not in self.all_vks:
            return False
        if vk == self.trigger_vk:
            return frozenset(active_mods) == self.mods
        # 组合按住热键：如果主键仍按着、松开某个修饰键后在宽限内重新按下该修饰键
        if is_key_down_fn is None:
            return False
        if not is_key_down_fn(self.trigger_vk):
            return False
        mods_with_vk = frozenset(active_mods) | {vk}
        return mods_with_vk == self.mods

    def is_fully_pressed(self, is_key_down_fn):
        """查询本热键全部组成键当前是否均处于物理按下状态。"""
        return all(bool(is_key_down_fn(vk)) for vk in self.all_vks)


def _canonical_mod_names(mod_vks):
    names = {VK_TO_MOD_NAME[vk] for vk in mod_vks if vk in VK_TO_MOD_NAME}
    return [m for m in MOD_ORDER if m in names]


def _is_reserved_combo(mod_vks, trigger_vk):
    if not mod_vks:
        return False
    families = frozenset(_MOD_FAMILY[vk] for vk in mod_vks if vk in _MOD_FAMILY)
    return (families, trigger_vk) in _RESERVED_FAMILY_COMBOS


def build_hotkey_spec(mod_vks, trigger_vk, role="hold"):
    """由修饰键集合与主键构建并校验 HotkeySpec；非法时抛出 HotkeyError。"""
    if role not in ("hold", "toggle"):
        raise ValueError("unknown role: %r" % (role,))

    if trigger_vk == VK_ESCAPE:
        raise HotkeyError("esc", "Esc is reserved for cancel")

    cleaned_mods = frozenset(vk for vk in mod_vks if vk in MOD_VKS)

    # 情况 1：主键本身是修饰键
    if trigger_vk in MOD_VKS:
        other_mods = cleaned_mods - {trigger_vk}
        if other_mods:
            raise HotkeyError("unsupported", "Modifier-only combo without trigger key")
        if trigger_vk in (VK_LWIN, VK_RWIN):
            raise HotkeyError("bare_win", "Bare Win key is forbidden")
        if role == "toggle":
            raise HotkeyError("toggle_single_mod", "Toggle mode cannot bind a single modifier")
        if trigger_vk not in ALLOWED_SINGLE_MOD_VKS:
            raise HotkeyError("unsupported", "Unsupported single modifier")
        name = VK_TO_MOD_NAME[trigger_vk]
        return HotkeySpec(
            mods=frozenset(),
            trigger_vk=trigger_vk,
            is_single_mod=True,
            canonical=name,
        )

    # 情况 2：非修饰主键
    if trigger_vk not in VK_TO_TRIGGER_NAME:
        raise HotkeyError("unsupported", "Unsupported key vk=0x%x" % trigger_vk)

    if not cleaned_mods:
        if trigger_vk not in SINGLE_FUNCTION_VKS:
            raise HotkeyError("bare_key", "Bare non-function key is forbidden")
        name = VK_TO_TRIGGER_NAME[trigger_vk]
        return HotkeySpec(
            mods=frozenset(),
            trigger_vk=trigger_vk,
            is_single_mod=False,
            canonical=name,
        )

    if _is_reserved_combo(cleaned_mods, trigger_vk):
        raise HotkeyError("reserved", "System-reserved shortcut is forbidden")

    mod_names = _canonical_mod_names(cleaned_mods)
    trig_name = VK_TO_TRIGGER_NAME[trigger_vk]
    canonical = "+".join(mod_names + [trig_name])
    return HotkeySpec(
        mods=cleaned_mods,
        trigger_vk=trigger_vk,
        is_single_mod=False,
        canonical=canonical,
    )


def parse_hotkey(text, role="hold", allow_empty=False):
    """解析配置字符串（如 'rctrl'、'lctrl+space'、'lalt+f2'）并执行角色规则校验。

    allow_empty=True 时，空串或 None 表示显式禁用（返回 None）。
    """
    if allow_empty and (text is None or (isinstance(text, str) and not text.strip())):
        return None
    if not isinstance(text, str):
        raise HotkeyError("unsupported", "Hotkey must be a string")
    raw = text.strip().lower()
    if not raw:
        raise HotkeyError("unsupported", "Empty hotkey")
    parts = [p.strip() for p in raw.split("+")]
    if any(not p for p in parts):
        raise HotkeyError("unsupported", "Malformed hotkey: %r" % text)

    mod_vks = set()
    triggers = []
    for tok in parts:
        if tok in ("esc", "escape"):
            raise HotkeyError("esc", "Esc is reserved for cancel")
        if tok in MOD_NAME_TO_VK:
            vk = MOD_NAME_TO_VK[tok]
            if vk in mod_vks:
                raise HotkeyError("unsupported", "Duplicate modifier: %s" % tok)
            mod_vks.add(vk)
        elif tok in TRIGGER_NAME_TO_VK:
            triggers.append(TRIGGER_NAME_TO_VK[tok])
        else:
            raise HotkeyError("unsupported", "Unknown key token: %s" % tok)

    if len(triggers) == 0:
        if len(mod_vks) == 1:
            only_mod = next(iter(mod_vks))
            return build_hotkey_spec(frozenset(), only_mod, role=role)
        raise HotkeyError("unsupported", "Missing non-modifier trigger key")
    if len(triggers) > 1:
        raise HotkeyError("unsupported", "Multiple non-modifier keys in hotkey")

    return build_hotkey_spec(frozenset(mod_vks), triggers[0], role=role)


def validate_hotkey_pair(hold_spec, toggle_spec):
    """校验按住热键与持续切换热键是否冲突；任一方为 None（已禁用）时无冲突。"""
    if hold_spec is None or toggle_spec is None:
        return
    if hold_spec.canonical == toggle_spec.canonical:
        raise HotkeyError("conflict_same", "Hold and toggle hotkeys cannot be identical")
    if hold_spec.is_single_mod and hold_spec.trigger_vk in toggle_spec.mods:
        raise HotkeyError("conflict_mod", "Hold single modifier overlaps toggle combo modifier")
    if toggle_spec.is_single_mod and toggle_spec.trigger_vk in hold_spec.mods:
        raise HotkeyError("conflict_mod", "Toggle single modifier overlaps hold combo modifier")


def format_hotkey(spec, lang="zh"):
    """将 HotkeySpec（或 None 表示已禁用）格式化为界面可读热键名（中英双语）。"""
    if spec is None:
        return "无（已禁用）" if lang == "zh" else "None (Disabled)"
    mod_labels = _MOD_LABELS_ZH if lang == "zh" else _MOD_LABELS_EN
    trig_labels = _TRIGGER_LABELS_ZH if lang == "zh" else _TRIGGER_LABELS_EN

    if spec.is_single_mod:
        name = VK_TO_MOD_NAME.get(spec.trigger_vk, spec.canonical)
        return mod_labels.get(name, name)

    parts = [mod_labels.get(m, m) for m in _canonical_mod_names(spec.mods)]
    trig_name = VK_TO_TRIGGER_NAME.get(spec.trigger_vk, spec.canonical)
    if trig_name in trig_labels:
        trig_text = trig_labels[trig_name]
    elif trig_name.startswith("f") and trig_name[1:].isdigit():
        trig_text = trig_name.upper()
    elif len(trig_name) == 1:
        trig_text = trig_name.upper()
    else:
        trig_text = trig_name
    parts.append(trig_text)
    return "+".join(parts)


def format_mods_preview(mod_vks, lang="zh"):
    """录键期间仅按住修饰键时的实时预览文案，如 '左 Ctrl + ...'。"""
    mod_labels = _MOD_LABELS_ZH if lang == "zh" else _MOD_LABELS_EN
    names = _canonical_mod_names(mod_vks)
    if not names:
        return ""
    return "+".join(mod_labels.get(m, m) for m in names) + " + ..."


def clamp_debounce_ms(value, default):
    """安全解析并钳位防抖毫秒数至 [0, 500]；返回 (数值, 是否发生告警回退/钳位)。"""
    if isinstance(value, bool):
        return default, True
    try:
        if isinstance(value, (int, float)):
            if isinstance(value, float):
                if not math.isfinite(value):
                    return default, True
                if not value.is_integer():
                    return max(MIN_DEBOUNCE_MS, min(MAX_DEBOUNCE_MS, int(round(value)))), True
            num = int(value)
        elif isinstance(value, str):
            s = value.strip()
            if not s:
                return default, True
            num = int(s)
        else:
            return default, True
    except (ValueError, TypeError, OverflowError):
        return default, True
    clamped = max(MIN_DEBOUNCE_MS, min(MAX_DEBOUNCE_MS, num))
    return clamped, clamped != num


def load_hotkey_settings(cfg, log=None):
    """从配置字典安全读取双热键与防抖阈值；老配置缺省无感回落默认，非法值记告警并安全回退。"""
    data = cfg if isinstance(cfg, dict) else {}
    default_hold = parse_hotkey(DEFAULT_HOLD_HOTKEY, role="hold")
    default_toggle = parse_hotkey(DEFAULT_TOGGLE_HOTKEY, role="toggle")

    if "hotkey_hold" in data:
        try:
            hold_spec = parse_hotkey(data["hotkey_hold"], role="hold", allow_empty=True)
        except HotkeyError as exc:
            if log:
                log("invalid hotkey_hold %r (%s); falling back to %s"
                    % (data["hotkey_hold"], exc.code, DEFAULT_HOLD_HOTKEY))
            hold_spec = default_hold
    else:
        hold_spec = default_hold

    if "hotkey_toggle" in data:
        try:
            toggle_spec = parse_hotkey(data["hotkey_toggle"], role="toggle", allow_empty=True)
        except HotkeyError as exc:
            if log:
                log("invalid hotkey_toggle %r (%s); falling back to %s"
                    % (data["hotkey_toggle"], exc.code, DEFAULT_TOGGLE_HOTKEY))
            toggle_spec = default_toggle
    else:
        toggle_spec = default_toggle

    try:
        validate_hotkey_pair(hold_spec, toggle_spec)
    except HotkeyError as exc:
        if log:
            log("conflicting hotkey pair (%s vs %s: %s); falling back to defaults"
                % (hold_spec.canonical, toggle_spec.canonical, exc.code))
        hold_spec = default_hold
        toggle_spec = default_toggle

    if "hold_tap_ms" in data:
        tap_ms, tap_warn = clamp_debounce_ms(data["hold_tap_ms"], DEFAULT_HOLD_TAP_MS)
        if tap_warn and log:
            log("hold_tap_ms %r adjusted to %d" % (data["hold_tap_ms"], tap_ms))
    else:
        tap_ms = DEFAULT_HOLD_TAP_MS

    if "hold_release_debounce_ms" in data:
        grace_ms, grace_warn = clamp_debounce_ms(
            data["hold_release_debounce_ms"], DEFAULT_HOLD_RELEASE_DEBOUNCE_MS
        )
        if grace_warn and log:
            log("hold_release_debounce_ms %r adjusted to %d"
                % (data["hold_release_debounce_ms"], grace_ms))
    else:
        grace_ms = DEFAULT_HOLD_RELEASE_DEBOUNCE_MS

    return {
        "hold_spec": hold_spec,
        "toggle_spec": toggle_spec,
        "hold_tap_ms": tap_ms,
        "hold_release_debounce_ms": grace_ms,
    }


_TK_KEYSYM_TO_VK = {
    "Control_L": VK_LCONTROL,
    "Control_R": VK_RCONTROL,
    "Alt_L": VK_LMENU,
    "Alt_R": VK_RMENU,
    "Shift_L": VK_LSHIFT,
    "Shift_R": VK_RSHIFT,
    "Win_L": VK_LWIN,
    "Win_R": VK_RWIN,
    "Super_L": VK_LWIN,
    "Super_R": VK_RWIN,
    "Escape": VK_ESCAPE,
    "space": VK_SPACE,
    "Caps_Lock": VK_CAPITAL,
    "Pause": VK_PAUSE,
    "Scroll_Lock": VK_SCROLL,
    "Insert": VK_INSERT,
    "Menu": VK_APPS,
}


def tk_event_to_vk(keysym, keycode):
    """在全局键盘钩子未启动时，将 Tk 按键事件映射为显式左右 Win32 VK 码。"""
    if keysym in _TK_KEYSYM_TO_VK:
        return _TK_KEYSYM_TO_VK[keysym]
    try:
        return int(keycode)
    except (TypeError, ValueError):
        return 0

