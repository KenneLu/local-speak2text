# -*- coding: utf-8 -*-
"""结构化热词表解析器、模板生成器与 LLM 场景词典格式化器。

支持 100% 向后兼容旧版「每行一个纯词条」写法，同时扩展 3 种零门槛 TXT 语法：
  1. 场景/类别分组：      [我的项目（开发工具与文档工作流）]
  2. 常见误识/读音别名：  reme = 瑞米, 闺蜜, 秘密, 日历, 人力
  3. 简短用途/场景说明：  reme-helper = Redmi Help, REMAIN HELP | 本机辅助工具项目名
                         sherpa-onnx | 离线语音识别推理框架

消费分工：
  - 原生支持热词的 ASR（Qwen3-ASR / Fun-ASR-Nano / Zipformer）仅消费纯净的标准词列表；
  - 离线语义整理（LLM）消费完整分组场景、常见误识/读音线索与说明（按规范排序确保 KV 缓存字节稳定）。
"""
import os
from pathlib import Path
import re

HOTWORD_GUIDE_MARKER = "# === local-speak2text"

_SECTION_RE = re.compile(r"^\[([^\[\]]+)\]$")
_ALIAS_SPLIT_RE = re.compile(r"[,，、/;；]+")

_HOTWORDS_TEMPLATE_ZH = """# === local-speak2text 热词与场景词典（UTF-8，# 开头为注释） ===
# 生效说明：
#   - 语音识别层（原生热词）：Qwen3-ASR、Fun-ASR-Nano、x-asr-zipformer 在解码阶段直接生效（仅读取标准词）；
#   - 其余语音模型（SenseVoice、Paraformer、FireRedASR2-AED/CTC、Whisper）无原生热词能力；
#   - 离线语义整理层（LLM）：全模型通用，自动消费下方的「[场景分组]」「= 常见误识/读音」「| 说明」结合上下文纠偏。
#
# 四种写法示例（按需取消行首 # 或直接追加；纯词条旧写法完全兼容）：
#
# 1) 纯词条（最简单）：
# VS Code
# PyInstaller
#
# 2) 按场景分组（用 [分组名] 框定主题，LLM 会优先往该场景语境纠偏）：
# [我的项目（开发工具与文档工作流）]
# reme = 瑞米, 闺蜜, 秘密, 日历, 人力 | 本地长期记忆工具名（读作瑞米）
# reme-helper = Redmi Help, REMAIN HELP, 瑞米助手 | 本机工具项目名
#
# 3) 只写常见误识/读音（用 = 或 <= 分隔，多个误识用逗号隔开）：
# Kubernetes = 库伯内蒂斯, K8S
#
# 4) 只写用途/领域说明（用 | 分隔）：
# sherpa-onnx | 离线语音识别推理框架
# =====================================================================
"""

_HOTWORDS_TEMPLATE_EN = """# === local-speak2text Hotwords & Context Glossary (UTF-8, # comments) ===
# How hotwords apply:
#   - Speech (ASR native hotwords): Qwen3-ASR, Fun-ASR-Nano, and x-asr-zipformer consume clean standard terms natively;
#   - Other ASR models (SenseVoice, Paraformer, FireRedASR2-AED/CTC, Whisper) have NO native hotword capability;
#   - Offline Semantic Polish (LLM): works for ALL ASR models and consumes [Scene Groups], = aliases/misrecognitions, and | notes.
#
# Four supported formats (uncomment or add your own; plain one-term-per-line stays 100% compatible):
#
# 1) Plain term:
# VS Code
# PyInstaller
#
# 2) Scene / category group header ([Group Name] guides LLM contextual disambiguation):
# [My Projects (Dev Tools & Workflow)]
# reme = remi, ray me, raymi | Local long-term memory tool
# reme-helper = Redmi Help, REMAIN HELP | Companion desktop helper project
#
# 3) Common misrecognitions / phonetic hints (separate with = or <=, comma-separated aliases):
# Kubernetes = kuber netties, K8S
#
# 4) Optional description / domain note (separate with |):
# sherpa-onnx | Offline speech recognition runtime
# ========================================================================
"""


def hotwords_template_text(lang="zh"):
    return _HOTWORDS_TEMPLATE_ZH if str(lang or "zh").startswith("zh") else _HOTWORDS_TEMPLATE_EN


def parse_hotwords_text(text):
    """解析热词文本为保序去重后的结构化词条列表 `[{"term", "aliases", "note", "section"}, ...]`。"""
    if not text:
        return []
    section = ""
    entries = []
    by_term = {}

    for raw in str(text).splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        m_sec = _SECTION_RE.match(line)
        if m_sec:
            section = m_sec.group(1).strip()
            continue

        if "|" in line:
            left, note = line.split("|", 1)
            note = note.strip()
        else:
            left, note = line, ""

        aliases = []
        if "<=" in left:
            term_part, alias_part = left.split("<=", 1)
        elif "=" in left:
            term_part, alias_part = left.split("=", 1)
        else:
            term_part, alias_part = left, ""

        term = term_part.strip()
        if not term:
            continue

        if alias_part:
            seen_a = {term.lower()}
            for a in _ALIAS_SPLIT_RE.split(alias_part):
                a_clean = a.strip()
                if not a_clean:
                    continue
                low = a_clean.lower()
                if low not in seen_a:
                    seen_a.add(low)
                    aliases.append(a_clean)

        existing = by_term.get(term)
        if existing is not None:
            ex_seen = {existing["term"].lower()} | {x.lower() for x in existing["aliases"]}
            for a in aliases:
                if a.lower() not in ex_seen:
                    ex_seen.add(a.lower())
                    existing["aliases"].append(a)
            if note and not existing["note"]:
                existing["note"] = note
            if section and not existing["section"]:
                existing["section"] = section
            continue

        item = {
            "term": term,
            "aliases": aliases,
            "note": note,
            "section": section,
        }
        by_term[term] = item
        entries.append(item)
    return entries


def normalize_hotword_entries(hotwords):
    """将纯字符串列表、原始热词行列表或结构化词条列表统一规范为结构化词条列表。"""
    if not hotwords:
        return []
    if isinstance(hotwords, str):
        return parse_hotwords_text(hotwords)

    raw_lines = []
    merged = []
    by_term = {}

    def _add_entry(ent):
        term = str(ent.get("term") or "").strip()
        if not term:
            return
        sec = str(ent.get("section") or "").strip()
        note = str(ent.get("note") or "").strip()
        aliases_in = ent.get("aliases") or ()
        if isinstance(aliases_in, str):
            aliases_in = _ALIAS_SPLIT_RE.split(aliases_in)
        aliases = []
        seen_a = {term.lower()}
        for a in aliases_in:
            ac = str(a).strip()
            if ac and ac.lower() not in seen_a:
                seen_a.add(ac.lower())
                aliases.append(ac)

        ex = by_term.get(term)
        if ex is not None:
            ex_seen = {ex["term"].lower()} | {x.lower() for x in ex["aliases"]}
            for a in aliases:
                if a.lower() not in ex_seen:
                    ex_seen.add(a.lower())
                    ex["aliases"].append(a)
            if note and not ex["note"]:
                ex["note"] = note
            if sec and not ex["section"]:
                ex["section"] = sec
            return
        item = {"term": term, "aliases": aliases, "note": note, "section": sec}
        by_term[term] = item
        merged.append(item)

    for item in hotwords:
        if isinstance(item, dict):
            if raw_lines:
                for parsed in parse_hotwords_text("\n".join(raw_lines)):
                    _add_entry(parsed)
                raw_lines.clear()
            _add_entry(item)
        elif item is not None:
            s = str(item).strip()
            if s:
                raw_lines.append(s)
    if raw_lines:
        for parsed in parse_hotwords_text("\n".join(raw_lines)):
            _add_entry(parsed)
    return merged


def extract_hotword_terms(hotwords):
    """提取纯净去重保序的标准词列表（供原生热词 ASR 引擎消费，剥离别名、分组与说明）。"""
    return [e["term"] for e in normalize_hotword_entries(hotwords)]


def load_hotword_entries_from_file(path):
    p = Path(path)
    if not p.is_file():
        return []
    try:
        text = p.read_text(encoding="utf-8-sig")
    except OSError:
        return []
    return parse_hotwords_text(text)


def load_hotwords_from_file(path):
    return [e["term"] for e in load_hotword_entries_from_file(path)]


def ensure_hotwords_file(path, lang="zh", ensure_guide=False):
    """确保热词文件存在；`ensure_guide=True` 时对缺失写法示例头的既有旧文件无损前置注释指南。"""
    p = Path(path)
    tpl = hotwords_template_text(lang=lang)
    if not p.is_file():
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(tpl, encoding="utf-8")
        return p
    if ensure_guide:
        try:
            existing = p.read_text(encoding="utf-8-sig")
        except OSError:
            return p
        if HOTWORD_GUIDE_MARKER not in existing:
            body = existing.lstrip("\r\n")
            combined = tpl + ("\n" + body if body else "")
            tmp = p.with_name(p.name + ".tmp")
            try:
                tmp.write_text(combined, encoding="utf-8")
                os.replace(tmp, p)
            except OSError:
                pass
            finally:
                if tmp.exists():
                    try:
                        tmp.unlink()
                    except OSError:
                        pass
    return p


def format_hotwords_for_llm(hotwords):
    """将热词列表/结构化词典格式化为字节级稳定的静态系统提示词后缀（保障 KV 缓存命中）。

    - 纯词条列表：输出紧凑单行（与历史契约兼容，排序去重）；
    - 含 `[场景分组]` / `= 误识` / `| 说明`：输出分组清晰的场景词典，引导 LLM 结合主题与读音纠偏。
    """
    entries = normalize_hotword_entries(hotwords)
    if not entries:
        return ""

    has_rich = any(e["section"] or e["aliases"] or e["note"] for e in entries)
    if not has_rich:
        terms = sorted({e["term"] for e in entries})
        return "\n参考热词（优先结合整段语境与读音相近线索纠偏；与语境无关的词勿强行加入）：" + ", ".join(terms)

    grouped = {}
    for e in entries:
        sec = e["section"] or ""
        grouped.setdefault(sec, []).append(e)

    # 非空分组按字母序排列，未分组词条统一置末归入「通用」
    ordered_secs = sorted(k for k in grouped if k)
    if "" in grouped:
        ordered_secs.append("")

    lines = [
        "\n参考热词与场景词典（仅当整句/整段属于对应场景或技术/项目语境时，严格按箭头右侧标准拼写与大小写替换左侧误识词；日常无关语境如买菜、逛街、亲友闲聊绝不替换）："
    ]
    for sec in ordered_secs:
        sec_title = sec if sec else "通用"
        lines.append("【%s】" % sec_title)
        sec_items = sorted(grouped[sec], key=lambda x: (x["term"].lower(), x["term"]))
        for e in sec_items:
            if e["aliases"]:
                sorted_aliases = sorted(e["aliases"], key=lambda a: (a.lower(), a))
                alias_str = " / ".join(sorted_aliases)
                if e["note"]:
                    lines.append("- %s → %s（%s）" % (alias_str, e["term"], e["note"]))
                else:
                    lines.append("- %s → %s" % (alias_str, e["term"]))
            elif e["note"]:
                lines.append("- %s（%s）" % (e["term"], e["note"]))
            else:
                lines.append("- %s" % e["term"])
    return "\n".join(lines)
