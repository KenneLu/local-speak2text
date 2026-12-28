# -*- coding: utf-8 -*-
"""语言切换后菜单必须重画（用户实测缺陷的回归）。

背景（用户报告）：托盘有中英切换、通知也变成了英文，但再次右键菜单
仍是中文。根因在模板 i18n 包：`from .i18n import *` 把 `LANG` **拷贝**成静态副本，
`i18n.init('en')` 只改子模块真值；`_menu_signature()` 从包读到过期值 'zh' →
签名不变 → `MenuSignature` 判定"无需重建" → 菜单永远停在中文。模板 2.1.1 已把
包门面改为"不复制状态"（PEP 562 `__getattr__` 委派）+ `current_lang()` 访问器。

断言三条：
  ① **从包命名空间**读：`i18n.init('en')` 后 `i18n.LANG == 'en'`（旧包这里是 'zh'，
     这正是本 bug 的判据；只读子模块测不出来）；
  ② `t()` 跟随语言（通知路径，本来就没坏，一起钉住防回归）；
  ③ **`_menu_signature()` 的元组随语言变化**（"菜单会不会重画"的直接判据）：
     zh 的签名 == 切回 zh 的签名，且 != en 的签名。
"""
import json
import os
import re
import sys
import tempfile
from pathlib import Path
from _cleanup import rmtree_cleanup, scratch_dir  # noqa: E402  （同目录助手：隔离临时目录 + 删前放句柄）

# 实例隔离：import main 之前重定向数据根，避免碰到用户真实 AppData。
_TMP = scratch_dir("l-s2t-i18n-")
os.environ["LOCAL_SPEAK2TEXT_DATA_DIR"] = _TMP

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import main as M  # noqa: E402
from template import i18n  # noqa: E402

FAILS = []


def check(name, ok, detail=""):
    print(("  ok  " if ok else "  FAIL") + " " + name + ("  " + detail if detail else ""),
          flush=True)
    if not ok:
        FAILS.append(name)


# ---------- ① 包命名空间读到的是真值（旧包会读到 'zh'） ----------
i18n.init("zh")
check("package reads zh after init(zh)", i18n.LANG == "zh", repr(i18n.LANG))
i18n.init("en")
check("package reads en after init(en)  <-- the reported bug", i18n.LANG == "en",
      repr(i18n.LANG))
check("accessor agrees with package", i18n.current_lang() == "en",
      repr(i18n.current_lang()))

# ---------- ② t() 跟随语言 ----------
check("t() follows the language", i18n.t("menu_quit") == "Quit",
      repr(i18n.t("menu_quit")))

# ---------- ②b 结构不变量：包命名空间不得绑 LANG（PEP 562 委派的前提） ----------
# 这一条比"读到 en"更根本：只要有人把 LANG 写回包里的 import，vars() 立刻多出它，
# 委派即失效、bug 结构性回归——即使当时的读取恰好还对。
impl = i18n.i18n   # 子模块（真值来源；包门面 via `from . import i18n` 暴露）
check("package namespace does not bind LANG (delegation intact)",
      "LANG" not in vars(i18n), repr(sorted(k for k in vars(i18n) if k == "LANG")))
check("package LANG tracks submodule truth", i18n.LANG == impl.LANG,
      "pkg=%r impl=%r" % (i18n.LANG, impl.LANG))
check("package TABLES is the submodule dict (containers not copied)",
      i18n.TABLES is impl.TABLES)

try:
    i18n.NO_SUCH_ATTRIBUTE  # noqa: B018
    _unknown_ok = False
except AttributeError:
    _unknown_ok = True
check("unknown attribute still raises AttributeError", _unknown_ok)

# ---------- ③ 菜单签名随语言变化（决定 MenuSignature 是否重画） ----------
# 用 object.__new__ 绕过 Tray.__init__（不创建 pystray 图标，headless 安全）；
# 切模板后 _menu_signature 的更新格现取 `update_ready()`（模块唯一写入点），
# Tray 上不再有 update_ready 副本。
tray = object.__new__(M.Tray)

i18n.init("zh")
sig_zh = M.Tray._menu_signature(tray)
i18n.init("en")
sig_en = M.Tray._menu_signature(tray)
i18n.init("zh")
sig_zh_again = M.Tray._menu_signature(tray)

check("signature language slot follows the package language",
      sig_zh[0] == "zh" and sig_en[0] == "en",
      "zh[0]=%r en[0]=%r" % (sig_zh[0], sig_en[0]))
check("signature CHANGES on zh -> en (menu rebuilds)",
      sig_zh != sig_en, "%r == %r" % (sig_zh, sig_en))
check("signature changes back on en -> zh",
      sig_en != sig_zh_again and sig_zh == sig_zh_again,
      "zh=%r en=%r zh2=%r" % (sig_zh, sig_en, sig_zh_again))

# ---------- ③b 状态行纳入签名：status_text 变化必须驱动菜单重建 ----------
tray.status_text = "local-speak2text - 加载中"
sig_loading = M.Tray._menu_signature(tray)
tray.status_text = "local-speak2text - 就绪 [sense_voice]"
sig_ready = M.Tray._menu_signature(tray)
check("signature CHANGES when status_text updates (menu status row refreshes)",
      sig_loading != sig_ready and sig_ready[-1] == tray.status_text,
      "loading=%r ready=%r" % (sig_loading, sig_ready))

# ---------- ④ 全量双语词表门禁：全键集齐平 + 占位符齐平 + 英文无中文 ----------
_ROOT = Path(__file__).resolve().parents[1]
_ZH = json.loads((_ROOT / "locales" / "zh.json").read_text(encoding="utf-8"))
_EN = json.loads((_ROOT / "locales" / "en.json").read_text(encoding="utf-8"))
_PH_RE = re.compile(r"%(?:\([^)]+\))?[#0\- +]?\d*(?:\.\d+)?[sdif]|(?<!\{)\{[a-zA-Z0-9_]+\}(?!\})")

_missing_en = sorted(set(_ZH) - set(_EN))
_missing_zh = sorted(set(_EN) - set(_ZH))
check("zh.json and en.json have identical key sets",
      not _missing_en and not _missing_zh,
      "missing_in_en=%r missing_in_zh=%r" % (_missing_en, _missing_zh))

_empty_vals = [
    (lang, k)
    for lang, tbl in (("zh", _ZH), ("en", _EN))
    for k, v in tbl.items()
    if not isinstance(v, str) or not v.strip()
]
check("all locale entries are non-empty strings", not _empty_vals, repr(_empty_vals[:5]))

_ph_mismatch = []
for k in sorted(set(_ZH) & set(_EN)):
    zh_ph = sorted(_PH_RE.findall(_ZH[k]))
    en_ph = sorted(_PH_RE.findall(_EN[k]))
    if zh_ph != en_ph:
        _ph_mismatch.append((k, zh_ph, en_ph))
check("zh.json and en.json have identical placeholder sets for every key",
      not _ph_mismatch, repr(_ph_mismatch[:5]))

_EN_CHINESE_EXEMPT = frozenset({"menu_language"})
_en_has_cn = [
    k for k, v in sorted(_EN.items())
    if k not in _EN_CHINESE_EXEMPT and any("\u4e00" <= ch <= "\u9fff" for ch in v)
]
check("en.json contains no Chinese characters (except menu_language)",
      not _en_has_cn, repr(_en_has_cn))

check("help_body is clean plain text without raw Markdown ** or backticks",
      all(("**" not in tbl["help_body"] and "`" not in tbl["help_body"]) for tbl in (_ZH, _EN)),
      "zh_has_md=%s en_has_md=%s" % (
          ("**" in _ZH["help_body"] or "`" in _ZH["help_body"]),
          ("**" in _EN["help_body"] or "`" in _EN["help_body"]),
      ))

check("temp dir cleaned up (no %TEMP% leak)", rmtree_cleanup(_TMP), str(_TMP))
print("I18N MENU TEST "
      + ("FAILED: " + ",".join(FAILS) if FAILS else "OK"), flush=True)
sys.exit(1 if FAILS else 0)
