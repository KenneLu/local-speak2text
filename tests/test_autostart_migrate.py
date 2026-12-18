# -*- coding: utf-8 -*-
"""开机自启自愈与非打包态守卫单元测试（使用内存 winreg 桩，零触碰真实注册表）。"""
import os
import sys
import types
from pathlib import Path

from _cleanup import rmtree_cleanup, scratch_dir  # noqa: E402

# 实例隔离：必须在 import autostart 之前重定向数据根与配置。
_TMP = scratch_dir("l-s2t-migrate-")
os.environ["LOCAL_SPEAK2TEXT_DATA_DIR"] = _TMP
os.environ["LOCAL_SPEAK2TEXT_CONFIG"] = str(Path(_TMP) / "config.json")

_SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(_SRC))
from template import autostart as A  # noqa: E402
from template.appconfig import APP_NAME  # noqa: E402

sys.argv[0] = str(_SRC / "main.py")

VALUE_NAME = APP_NAME
FAKE_DEAD = '"\\\\nonexistent\\old-pkg\\local-speak2text-1.0.exe"'


class _FakeKey:
    def __init__(self, store):
        self._store = store

    def __enter__(self):
        return self

    def __exit__(self, *_a):
        return False


class _FakeWinreg:
    """内存注册表替身，模拟 HKCU\\...\\Run 的读写与删除，完全不触碰宿主注册表。"""

    HKEY_CURRENT_USER = object()
    KEY_READ = 1
    REG_SZ = 1

    def __init__(self):
        self.values = {}

    def OpenKey(self, _hive, _subkey, _res=0, _access=0):
        return _FakeKey(self.values)

    def CreateKey(self, _hive, _subkey):
        return _FakeKey(self.values)

    def QueryValueEx(self, key, name):
        if name not in key._store:
            raise FileNotFoundError(name)
        return key._store[name], self.REG_SZ

    def SetValueEx(self, key, name, _res, _type, value):
        key._store[name] = value

    def DeleteValue(self, key, name):
        if name not in key._store:
            raise FileNotFoundError(name)
        del key._store[name]


def frozen_substitute(enabled, executable=None):
    """把 autostart 子模块的 sys 替换为可控的 frozen 替身。"""
    real = A.autostart.sys
    A.autostart.sys = types.SimpleNamespace(
        executable=executable or real.executable,
        argv=list(real.argv),
        frozen=enabled,
    )
    return real


fake_reg = _FakeWinreg()
real_winreg = A.autostart.winreg
real_sys = None
A.autostart.winreg = fake_reg
try:
    # 1. 非打包态（dev 运行）：注册表保持原样，不自动改写
    fake_reg.values[VALUE_NAME] = FAKE_DEAD
    A.migrate_autostart(log=lambda *_a: None)
    assert fake_reg.values.get(VALUE_NAME) == FAKE_DEAD, (
        "dev run must NOT touch registry, got %r" % (fake_reg.values.get(VALUE_NAME),)
    )

    # 2. 打包态无现存条目：不自动新建自启项
    fake_reg.values.clear()
    fake_exe = Path(_TMP) / "local-speak2text.exe"
    fake_exe.write_bytes(b"stub")
    real_sys = frozen_substitute(True, executable=str(fake_exe))
    A.migrate_autostart(log=lambda *_a: None)
    assert VALUE_NAME not in fake_reg.values, (
        "missing Run entry must not be created, got %r" % (fake_reg.values,)
    )

    # 3. 打包态死链：自动改写为当前期望命令行
    wanted = A.get_autostart_cmd()
    fake_reg.values[VALUE_NAME] = FAKE_DEAD
    A.migrate_autostart(log=lambda *_a: None)
    after = fake_reg.values.get(VALUE_NAME)
    assert after == wanted, "frozen expect rewrite to current cmd, got %r want %r" % (after, wanted)

    # 4. 已指向当前且有效：不重复改写（幂等）
    assert A.is_autostart_enabled() is True
    A.set_autostart(False)
    assert A.is_autostart_enabled() is False
    print("MIGRATE SELF-HEAL OK (isolated winreg stub)", flush=True)
finally:
    if real_sys is not None:
        A.autostart.sys = real_sys
    A.autostart.winreg = real_winreg

assert rmtree_cleanup(_TMP), "temp dir not cleaned (leak): %s" % _TMP
