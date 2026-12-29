# -*- coding: utf-8 -*-
"""结构化热词表解析器、模板生成器与 LLM 场景词典格式化器。

支持完全兼容旧版「每行一个纯词条」及旧版 `=` / `<=` 写法，并提供 4 种直白 TXT 语法：
  1. 纯词条：        VS Code
  2. 场景与说明：    [后端开发] / FastAPI | Python 接口开发框架
  3. 关联简称组：    Kubernetes ~ K8s | 容器编排平台
                    PostgreSQL ~ Postgres, PG | 关系型数据库
  4. 固定纠偏映射：  库伯内蒂斯 => Kubernetes | 容器编排平台（左侧写常见错字，右侧写标准词）

消费分工：
  - 有热词的语音模型（Qwen3-ASR / Fun-ASR-Nano / Zipformer）消费全部标准词与关联简称，绝不喂入错字；
  - 离线语义整理（LLM）消费完整场景分组、关联简称、说明与纠偏规则，并按规范排序确保 KV 缓存字节稳定。
"""
import os
from pathlib import Path
import re

HOTWORD_GUIDE_MARKER = "# === local-speak2text"

_SECTION_RE = re.compile(r"^\[([^\[\]]+)\]$")
_ALIAS_SPLIT_RE = re.compile(r"[,，、/;；]+")

_HOTWORDS_TEMPLATE_ZH = """# === local-speak2text 热词与场景词典 ===
# 文件编码为 UTF-8，# 开头为注释行，保存后自动生效。
#
# 生效方式：
# - 语音识别层：标有「有热词」的模型（Qwen3-ASR、Fun-ASR-Nano、x-asr-zipformer）在识别时直接使用词典里的标准词与简称。
# - 语义整理层：开启离线语义整理后，所有语音模型都会结合下方的场景分组、关联简称、说明和纠偏规则做上下文整理。
#
# 常用写法示例（按需删掉行首 # 即可生效）：
#
# 1. 直接写常用词，最省事：
# VS Code
# PyInstaller
#
# 2. 用 [场景名] 分组，并可用 | 补充简短说明，帮助模型理解语境：
# [后端开发]
# FastAPI | Python 接口开发框架
# Nginx | 反向代理与 Web 服务器
#
# 3. 用 ~ 把同一事物的全称和简称归为一类，模型会互相联想并保留你口述的写法：
# Kubernetes ~ K8s | 容器编排平台
# PostgreSQL ~ Postgres, PG | 关系型数据库
#
# 4. 仅在某个词反复被听错时，用 => 指定固定纠偏，左边写常见错字，右边写标准词：
# 库伯内蒂斯 => Kubernetes
# 发斯特API => FastAPI
# ========================================
"""

_HOTWORDS_TEMPLATE_EN = """# === local-speak2text Hotwords & Context Glossary ===
# UTF-8 plain text; lines starting with # are comments and changes auto-apply after saving.
#
# How hotwords apply:
# - Speech recognition: models marked 'Hotwords' (Qwen3-ASR, Fun-ASR-Nano, x-asr-zipformer) bias standard terms and abbreviations natively.
# - Offline semantic polish: works with every speech model, using scene groups, related abbreviations, notes, and correction rules.
#
# Supported formats (remove the leading # to enable an example):
#
# 1. Plain terms, one per line:
# VS Code
# PyInstaller
#
# 2. Group by [Scene Name] and optionally add a brief | note for context:
# [Backend Engineering]
# FastAPI | Python async web framework
# Nginx | Reverse proxy and web server
#
# 3. Link full names and abbreviations with ~ so the model associates them while keeping whichever form you spoke:
# Kubernetes ~ K8s | Container orchestration platform
# PostgreSQL ~ Postgres, PG | Relational database
#
# 4. Only when a word is repeatedly misheard, map misrecognitions to the standard term with => (wrong on left, right on right):
# kuber netties => Kubernetes
# fast a p i => FastAPI
# ====================================================
"""


def hotwords_template_text(lang="zh"):
    return _HOTWORDS_TEMPLATE_ZH if str(lang or "zh").startswith("zh") else _HOTWORDS_TEMPLATE_EN


def _split_clean_list(raw_part, exclude_lower):
    out = []
    seen = set(exclude_lower)
    for tok in _ALIAS_SPLIT_RE.split(raw_part or ""):
        clean = tok.strip()
        if not clean:
            continue
        low = clean.lower()
        if low not in seen:
            seen.add(low)
            out.append(clean)
    return out


def parse_hotwords_text(text):
    """解析热词文本为保序去重后的结构化词条列表 `[{"term", "related", "aliases", "note", "section"}, ...]`。"""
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

        alias_part = ""
        rel_part = ""
        if "=>" in left:
            # 新标准方向：左侧常见误识 => 右侧标准词（右侧可选继续带 ~ 关联简称）
            alias_part, right_part = left.split("=>", 1)
            if "~" in right_part:
                term_part, rel_part = right_part.split("~", 1)
            else:
                term_part = right_part
        elif "<=" in left:
            # 兼容历史旧写法：标准词 <= 误识
            term_part, alias_part = left.split("<=", 1)
        elif "=" in left:
            # 兼容历史旧写法：标准词 = 误识
            term_part, alias_part = left.split("=", 1)
        elif "~" in left:
            # 同类关联/简称组：全称 ~ 简称1, 简称2
            term_part, rel_part = left.split("~", 1)
        else:
            term_part = left

        term = term_part.strip()
        if not term:
            continue

        related = _split_clean_list(rel_part, {term.lower()})
        rel_low = {term.lower()} | {r.lower() for r in related}
        aliases = _split_clean_list(alias_part, rel_low)

        existing = by_term.get(term)
        if existing is not None:
            ex_rel_seen = {existing["term"].lower()} | {x.lower() for x in existing["related"]}
            for r in related:
                if r.lower() not in ex_rel_seen:
                    ex_rel_seen.add(r.lower())
                    existing["related"].append(r)
            # 合法关联简称绝不留在误识列表里
            existing["aliases"] = [a for a in existing["aliases"] if a.lower() not in ex_rel_seen]
            ex_alias_seen = set(ex_rel_seen) | {x.lower() for x in existing["aliases"]}
            for a in aliases:
                if a.lower() not in ex_alias_seen:
                    ex_alias_seen.add(a.lower())
                    existing["aliases"].append(a)
            if note and not existing["note"]:
                existing["note"] = note
            if section and not existing["section"]:
                existing["section"] = section
            continue

        item = {
            "term": term,
            "related": related,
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

        rel_in = ent.get("related") or ()
        if isinstance(rel_in, str):
            rel_in = _ALIAS_SPLIT_RE.split(rel_in)
        related = []
        seen_r = {term.lower()}
        for r in rel_in:
            rc = str(r).strip()
            if rc and rc.lower() not in seen_r:
                seen_r.add(rc.lower())
                related.append(rc)

        aliases_in = ent.get("aliases") or ()
        if isinstance(aliases_in, str):
            aliases_in = _ALIAS_SPLIT_RE.split(aliases_in)
        aliases = []
        seen_a = set(seen_r)
        for a in aliases_in:
            ac = str(a).strip()
            if ac and ac.lower() not in seen_a:
                seen_a.add(ac.lower())
                aliases.append(ac)

        ex = by_term.get(term)
        if ex is not None:
            ex_rel_seen = {ex["term"].lower()} | {x.lower() for x in ex["related"]}
            for r in related:
                if r.lower() not in ex_rel_seen:
                    ex_rel_seen.add(r.lower())
                    ex["related"].append(r)
            ex["aliases"] = [a for a in ex["aliases"] if a.lower() not in ex_rel_seen]
            ex_alias_seen = set(ex_rel_seen) | {x.lower() for x in ex["aliases"]}
            for a in aliases:
                if a.lower() not in ex_alias_seen:
                    ex_alias_seen.add(a.lower())
                    ex["aliases"].append(a)
            if note and not ex["note"]:
                ex["note"] = note
            if sec and not ex["section"]:
                ex["section"] = sec
            return
        item = {
            "term": term,
            "related": related,
            "aliases": aliases,
            "note": note,
            "section": sec,
        }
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
    """提取纯净去重保序的标准词与关联简称列表，供有热词能力的语音模型消费（绝不含左侧错字）。"""
    out = []
    seen = set()
    for e in normalize_hotword_entries(hotwords):
        for candidate in [e["term"]] + list(e.get("related") or ()):
            low = candidate.lower()
            if low not in seen:
                seen.add(low)
                out.append(candidate)
    return out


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
    return extract_hotword_terms(load_hotword_entries_from_file(path))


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

    - 纯词条列表：输出紧凑单行，引导结合语境与读音主动联想纠偏；
    - 含场景分组 / 关联简称 / 纠偏映射 / 说明：输出清晰分组词典，兼顾无误识词联想、简称保真与固定纠偏。
    """
    entries = normalize_hotword_entries(hotwords)
    if not entries:
        return ""

    has_rich = any(e["section"] or e["related"] or e["aliases"] or e["note"] for e in entries)
    if not has_rich:
        terms = sorted({e["term"] for e in entries})
        return "\n参考热词（语境相符时按读音相近线索主动纠偏为下方规范拼写；无关语境勿强行加入）：" + ", ".join(terms)

    grouped = {}
    for e in entries:
        sec = e["section"] or ""
        grouped.setdefault(sec, []).append(e)

    # 非空分组按字母序排列，未分组词条统一置末归入「通用」
    ordered_secs = sorted(k for k in grouped if k)
    if "" in grouped:
        ordered_secs.append("")

    lines = [
        "\n参考热词与场景词典（仅当整段话题属于对应场景时生效；含「→」严格按右侧标准拼写与大小写替换左侧误识，含「关联简称」按口述保留对应全称或简称，无「→」词条在对应场景下按读音相近主动联想纠偏；日常无关语境如买菜、逛街、亲友闲聊绝不替换）："
    ]
    for sec in ordered_secs:
        sec_title = sec if sec else "通用"
        lines.append("【%s】" % sec_title)
        sec_items = sorted(grouped[sec], key=lambda x: (x["term"].lower(), x["term"]))
        for e in sec_items:
            if e["aliases"]:
                sorted_aliases = sorted(e["aliases"], key=lambda a: (a.lower(), a))
                core = "%s → %s" % (" / ".join(sorted_aliases), e["term"])
            else:
                core = e["term"]
            extras = []
            if e["related"]:
                sorted_rel = sorted(e["related"], key=lambda r: (r.lower(), r))
                extras.append("关联简称：%s" % ", ".join(sorted_rel))
            if e["note"]:
                extras.append(e["note"])
            if extras:
                lines.append("- %s | %s" % (core, " | ".join(extras)))
            else:
                lines.append("- %s" % core)
    return "\n".join(lines)
