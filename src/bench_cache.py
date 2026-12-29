# -*- coding: utf-8 -*-
"""本地评测结果持久化缓存、结构化个人真声用例库与安全 WAV 回放。

设计不变量：
  1. 全部落盘文件均在 USER_DATA_DIR 下（`bench-cache.json`、`custom-bench/cases.json` 与 `*.wav`），
     随 `LOCAL_SPEAK2TEXT_DATA_DIR` 自动隔离，绝不污染代码仓与常驻实例数据；
  2. 进程内 RLock + 单次 `os.stat` 内存缓存：托盘 1.5s `_menu_signature()` 零扫盘读取简短实测徽标；
  3. 缓存指纹覆盖模型文件 `(size, mtime_ns)`、识别语言、热词表、线程数、VAD/GPU 配置、提示词与评测集版本；
  4. 音频回放走 Windows 标准库 `winsound`（`SND_FILENAME | SND_ASYNC | SND_NODEFAULT`），
     删除/重录/录音/切页/测速/关窗前统一调用 `stop_wav_playback()` 同步释放句柄，绝不报 PermissionError。
"""
import hashlib
import json
import os
from pathlib import Path
import sys
import threading
import time
import wave

import numpy as np

from template.paths import USER_DATA_DIR
import bench_suite as bench_mod

CACHE_SCHEMA_VERSION = 1
CASES_SCHEMA_VERSION = 1
SAMPLE_RATE = 16000
MAX_CUSTOM_VOICE_SECONDS = 60.0

_CACHE_LOCK = threading.RLock()
_MEM_CACHE = {}  # norm_path -> ((mtime_ns, size), data_dict)

_PLAY_LOCK = threading.Lock()
_PLAYING_INFO = {"path": "", "started_at": 0.0, "duration": 0.0}

# 6 套内置只读引导模板（3 照稿实读 + 3 仅测组合；不可原地改写文案，可一键复制为自定义用例）
BUILTIN_VOICE_TEMPLATES = [
    {
        "id": "tpl_quiet_fry",
        "is_template": True,
        "scope": "both",
        "title_zh": "工位轻声/气泡音（日常+数字）",
        "title_en": "Quiet Desk / Vocal Fry (Numbers)",
        "read_prompt_zh": "我现在压低声音说慢一点，整体来看进度基本稳定，目前完成度在80%左右，剩下两处细节下午再核对一下。",
        "read_prompt_en": "Speaking quietly and slowly at my desk, overall progress looks steady at around 80 percent, with two details left to check this afternoon.",
        "expected_zh": "我现在压低声音说慢一点，整体来看进度基本稳定，目前完成度在80%左右，剩下两处细节下午再核对一下。",
        "expected_en": "Speaking quietly and slowly at my desk, overall progress looks steady at around 80 percent, with two details left to check this afternoon.",
    },
    {
        "id": "tpl_cn_en_tech",
        "is_template": True,
        "scope": "both",
        "title_zh": "中英混读与技术词（开发高频）",
        "title_en": "CN/EN Mixed Tech Terms",
        "read_prompt_zh": "我刚在VS Code里修完一个Python接口的Bug，提交PR前先用Docker把本地测试跑一遍。",
        "read_prompt_en": "I just fixed a Python API bug in VS Code and will run local tests in Docker before opening the PR.",
        "expected_zh": "我刚在VS Code里修完一个Python接口的Bug，提交PR前先用Docker把本地测试跑一遍。",
        "expected_en": "I just fixed a Python API bug in VS Code and will run local tests in Docker before opening the PR.",
    },
    {
        "id": "tpl_long_speech",
        "is_template": True,
        "scope": "both",
        "title_zh": "长段连续口述（20~60秒停顿与耗时）",
        "title_en": "Long Continuous Speech (20-60s)",
        "read_prompt_zh": "我先复盘一下本周的项目进展。首先，核心接口的联调已经基本完成，异常重试和日志监控都已补齐，整体运行比较平稳。其次，周三评审后我们简化了前端交互流程，减少了多余弹窗和页面跳转，使用起来顺手了很多。最后，下周重点做全链路压测和文档收尾，确保正式发布前没有遗留风险。",
        "read_prompt_en": "Let me recap this week's project progress. First, core API integration is mostly done, with retries and logging in place and metrics staying steady. Second, after Wednesday's review we streamlined the UI flow to remove extra dialogs and clicks, making daily work smoother. Finally, next week we will focus on load testing and final docs before release.",
        "expected_zh": "我先复盘一下本周的项目进展。首先，核心接口的联调已经基本完成，异常重试和日志监控都已补齐，整体运行比较平稳。其次，周三评审后我们简化了前端交互流程，减少了多余弹窗和页面跳转，使用起来顺手了很多。最后，下周重点做全链路压测和文档收尾，确保正式发布前没有遗留风险。",
        "expected_en": "Let me recap this week's project progress. First, core API integration is mostly done, with retries and logging in place and metrics staying steady. Second, after Wednesday's review we streamlined the UI flow to remove extra dialogs and clicks, making daily work smoother. Finally, next week we will focus on load testing and final docs before release.",
    },
    {
        "id": "tpl_list_format",
        "is_template": True,
        "scope": "combo_only",
        "title_zh": "口述编号分点（考语义换行排版）",
        "title_en": "Spoken Numbered List (Format)",
        "read_prompt_zh": "今天主要同步两点，第一点就是上午把需求文档定稿发群里，第二点就是下午四点前把测试环境部署好。",
        "read_prompt_en": "Two main updates today: first, finalize the spec doc and share it this morning; second, deploy the staging environment before 4 PM.",
        "expected_zh": "今天主要同步两点：\n1. 上午把需求文档定稿发群里。\n2. 下午四点前把测试环境部署好。",
        "expected_en": "Two main updates today:\n1. Finalize the spec doc and share it this morning.\n2. Deploy the staging environment before 4 PM.",
    },
    {
        "id": "tpl_filler_self_correct",
        "is_template": True,
        "scope": "combo_only",
        "title_zh": "口癖、自纠改口与语境联想（考纠偏）",
        "title_en": "Fillers, Self-Correction & Context",
        "read_prompt_zh": "呃，那个，我们明天上午十点，不对，改为下午三点半开会，顺便把那个 Python 快速排序的代码顺一遍。",
        "read_prompt_en": "Um, we will meet tomorrow at 10 AM, no wait, 3:30 PM, and review the Python quicksort code.",
        "expected_zh": "我们明天下午三点半开会，顺便把Python快速排序的代码顺一遍。",
        "expected_en": "We will meet tomorrow at 3:30 PM and review the Python quicksort code.",
    },
    {
        "id": "tpl_question_tone",
        "is_template": True,
        "scope": "combo_only",
        "title_zh": "疑问句与不抢答（考问号与克制）",
        "title_en": "Question Tone & No Auto-Reply",
        "read_prompt_zh": "呃，请问一下，我们这个新版本是不是明天上午就能灰度发布啊，回滚方案都准备好了吗？",
        "read_prompt_en": "Um, could you check if this new release is ready for canary rollout tomorrow morning, and is the rollback plan in place?",
        "expected_zh": "请问一下，我们这个新版本是不是明天上午就能灰度发布，回滚方案都准备好了吗？",
        "expected_en": "Could you check if this new release is ready for canary rollout tomorrow morning, and is the rollback plan in place?",
    },
]

_TEMPLATE_BY_ID = {t["id"]: t for t in BUILTIN_VOICE_TEMPLATES}


# ---------- 路径与原子 JSON I/O ----------

def default_cache_path():
    return Path(USER_DATA_DIR) / "bench-cache.json"


def default_voice_cases_path(custom_dir=None):
    cdir = Path(custom_dir) if custom_dir is not None else bench_mod.default_custom_bench_dir()
    return cdir / "cases.json"


def _atomic_write_json(path, data):
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = Path(str(p) + ".tmp")
    payload = json.dumps(data, ensure_ascii=False, indent=2)
    try:
        tmp.write_text(payload, encoding="utf-8")
        last_err = None
        for attempt in range(3):
            try:
                os.replace(tmp, p)
                last_err = None
                break
            except PermissionError as exc:
                last_err = exc
                if attempt < 2:
                    time.sleep(0.02)
        if last_err is not None:
            raise last_err
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


_CACHE_SECTIONS = ("asr_builtin", "asr_custom", "asr_hotword", "asr_voice_decodes", "llm_builtin", "combo")


def _empty_cache():
    return {
        "version": CACHE_SCHEMA_VERSION,
        "asr_builtin": {},
        "asr_custom": {},
        "asr_hotword": {},
        "asr_voice_decodes": {},
        "llm_builtin": {},
        "combo": {},
    }


def _norm_key(path):
    return os.path.normcase(os.path.abspath(str(path)))


# ---------- 轻量缓存指纹 ----------

def _sha12(text):
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()[:12]


def model_dir_fingerprint(model_dir):
    """基于模型目录内权重/词表文件的 (name, size, mtime_ns) 轻量计算指纹（零大文件读盘）。"""
    if not model_dir or not os.path.isdir(model_dir):
        return ""
    items = []
    try:
        for entry in sorted(os.scandir(model_dir), key=lambda e: e.name.lower()):
            low = entry.name.lower()
            if entry.is_file() and (
                low.endswith(".onnx") or low.endswith(".txt") or low.endswith(".json") or low.endswith(".model")
            ):
                try:
                    st = entry.stat()
                    items.append(f"{low}:{st.st_size}:{st.st_mtime_ns}")
                except OSError:
                    continue
            elif entry.is_dir():
                sub = Path(entry.path)
                if (
                    low == "tokenizer"
                    or (sub / "vocab.json").is_file()
                    or (sub / "tokenizer_config.json").is_file()
                ):
                    try:
                        st = entry.stat()
                        items.append(f"dir:{low}:{st.st_mtime_ns}")
                    except OSError:
                        continue
    except OSError:
        return ""
    return _sha12("|".join(items))


def file_fingerprint(path):
    if not path:
        return ""
    try:
        st = os.stat(path)
        return f"{st.st_size}:{st.st_mtime_ns}"
    except OSError:
        return ""


def hotwords_fingerprint(hotwords):
    cleaned = []
    for w in (hotwords or ()):
        if isinstance(w, dict):
            term = str(w.get("term") or "").strip()
            if term:
                cleaned.append(term)
        else:
            s = str(w).strip()
            if s:
                cleaned.append(s)
    return _sha12("\n".join(sorted(set(cleaned))))


def vad_settings_fingerprint(vad_settings):
    if vad_settings is None:
        return "default"
    parts = (
        str(getattr(vad_settings, "engine", "")),
        f"{float(getattr(vad_settings, 'threshold', 0.35)):.3f}",
        f"{float(getattr(vad_settings, 'min_silence_seconds', 0.7)):.3f}",
        f"{float(getattr(vad_settings, 'min_speech_seconds', 0.18)):.3f}",
        f"{float(getattr(vad_settings, 'onset_padding_seconds', 0.3)):.3f}",
        f"{float(getattr(vad_settings, 'max_segment_seconds', 30.0)):.1f}",
    )
    return _sha12("|".join(parts))


def prompt_fingerprint(sys_prompt_text):
    return _sha12(sys_prompt_text or "")


def voice_cases_signature(cases, scope_filter=None):
    """对参与评测的已录真声用例计算轻量签名（含 wav 文件 size/mtime 与期望终稿）。"""
    items = []
    for c in (cases or ()):
        if not c.get("enabled", True):
            continue
        wp = c.get("wav_path") or ""
        if not wp or not os.path.isfile(wp):
            continue
        sc = c.get("scope", "both")
        if scope_filter is not None and sc not in scope_filter:
            continue
        items.append(
            f"{c.get('id','')}|{sc}|{file_fingerprint(wp)}|{(c.get('expected_text') or '').strip()}"
        )
    return _sha12("\n".join(items)) if items else ""


# ---------- 评测结果缓存读写与托盘零扫盘查询 ----------

def load_bench_cache(cache_path=None):
    p = Path(cache_path) if cache_path is not None else default_cache_path()
    k = _norm_key(p)
    with _CACHE_LOCK:
        if not p.is_file():
            empty = _empty_cache()
            _MEM_CACHE[k] = ((0, 0), empty)
            return json.loads(json.dumps(empty))
        try:
            st = p.stat()
            stamp = (st.st_mtime_ns, st.st_size)
        except OSError:
            return _empty_cache()
        cached = _MEM_CACHE.get(k)
        if cached is not None and cached[0] == stamp:
            return json.loads(json.dumps(cached[1]))
        try:
            raw = json.loads(p.read_text(encoding="utf-8-sig"))
            if not isinstance(raw, dict):
                raw = _empty_cache()
        except Exception:
            raw = _empty_cache()
        out = _empty_cache()
        for sec in _CACHE_SECTIONS:
            if isinstance(raw.get(sec), dict):
                out[sec] = raw[sec]
        _MEM_CACHE[k] = (stamp, out)
        return json.loads(json.dumps(out))


def _get_cache_readonly_ref(cache_path=None):
    """托盘高频读取用：单次 os.stat 命中内存缓存直接返回只读引用，零深拷贝零磁盘读。"""
    p = Path(cache_path) if cache_path is not None else default_cache_path()
    k = _norm_key(p)
    with _CACHE_LOCK:
        try:
            st = p.stat()
            stamp = (st.st_mtime_ns, st.st_size)
        except OSError:
            cached = _MEM_CACHE.get(k)
            if cached is not None and cached[0] == (0, 0):
                return cached[1]
            empty = _empty_cache()
            _MEM_CACHE[k] = ((0, 0), empty)
            return empty
        cached = _MEM_CACHE.get(k)
        if cached is not None and cached[0] == stamp:
            return cached[1]
        try:
            raw = json.loads(p.read_text(encoding="utf-8-sig"))
            if not isinstance(raw, dict):
                raw = _empty_cache()
        except Exception:
            raw = _empty_cache()
        out = _empty_cache()
        for sec in _CACHE_SECTIONS:
            if isinstance(raw.get(sec), dict):
                out[sec] = raw[sec]
        _MEM_CACHE[k] = (stamp, out)
        return out


def save_bench_cache(data, cache_path=None):
    p = Path(cache_path) if cache_path is not None else default_cache_path()
    k = _norm_key(p)
    out = _empty_cache()
    if isinstance(data, dict):
        for sec in _CACHE_SECTIONS:
            if isinstance(data.get(sec), dict):
                out[sec] = data[sec]
    with _CACHE_LOCK:
        _atomic_write_json(p, out)
        try:
            st = p.stat()
            _MEM_CACHE[k] = ((st.st_mtime_ns, st.st_size), json.loads(json.dumps(out)))
        except OSError:
            _MEM_CACHE.pop(k, None)


def cache_stamp_for_tray(cache_path=None):
    """供 Tray._menu_signature() 使用的单次 os.stat 签名。"""
    p = Path(cache_path) if cache_path is not None else default_cache_path()
    try:
        st = p.stat()
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return (0, 0)


def update_asr_builtin_cache(
    results,
    suite_version,
    asr_language,
    num_threads,
    hotwords_sig="",
    cache_path=None,
):
    now_str = time.strftime("%Y-%m-%d %H:%M")
    with _CACHE_LOCK:
        data = load_bench_cache(cache_path)
        sec = data["asr_builtin"]
        for r in (results or ()):
            name = r.get("name")
            if not name:
                continue
            mtype = r.get("type", "")
            lang_key = asr_language if mtype in ("sense_voice", "whisper") else "*"
            hw_key = hotwords_sig if mtype in ("qwen3_asr", "funasr_nano", "zipformer") else "*"
            sec[name] = {
                "fingerprint": model_dir_fingerprint(r.get("path", "")),
                "suite_version": str(suite_version or ""),
                "asr_language": lang_key,
                "num_threads": int(num_threads or 8),
                "hotwords_sig": hw_key,
                "updated_at": now_str,
                "row": r,
            }
        save_bench_cache(data, cache_path)


def update_asr_custom_cache(
    results,
    custom_asr_sig,
    asr_language,
    num_threads,
    vad_sig="",
    hotwords_sig="",
    cache_path=None,
):
    now_str = time.strftime("%Y-%m-%d %H:%M")
    with _CACHE_LOCK:
        data = load_bench_cache(cache_path)
        sec = data["asr_custom"]
        for r in (results or ()):
            name = r.get("name")
            if not name:
                continue
            mtype = r.get("type", "")
            lang_key = asr_language if mtype in ("sense_voice", "whisper") else "*"
            hw_key = hotwords_sig if mtype in ("qwen3_asr", "funasr_nano", "zipformer") else "*"
            sec[name] = {
                "fingerprint": model_dir_fingerprint(r.get("path", "")),
                "custom_asr_sig": str(custom_asr_sig or ""),
                "asr_language": lang_key,
                "num_threads": int(num_threads or 8),
                "vad_sig": str(vad_sig or ""),
                "hotwords_sig": hw_key,
                "updated_at": now_str,
                "row": r,
            }
        save_bench_cache(data, cache_path)


def update_asr_hotword_cache(
    results,
    suite_version,
    asr_language,
    num_threads,
    cache_path=None,
):
    """持久化 ASR 专项模拟热词评测缓存（与常规实战集、用户个人 hotwords.txt 严格隔离）。"""
    now_str = time.strftime("%Y-%m-%d %H:%M")
    with _CACHE_LOCK:
        data = load_bench_cache(cache_path)
        sec = data["asr_hotword"]
        for r in (results or ()):
            name = r.get("name")
            if not name:
                continue
            mtype = r.get("type", "")
            lang_key = asr_language if mtype in ("sense_voice", "whisper") else "*"
            sec[name] = {
                "fingerprint": model_dir_fingerprint(r.get("path", "")),
                "suite_version": str(suite_version or ""),
                "asr_language": lang_key,
                "num_threads": int(num_threads or 8),
                "updated_at": now_str,
                "row": r,
            }
        save_bench_cache(data, cache_path)


def get_valid_asr_hotword_map(
    models,
    suite_version,
    asr_language,
    num_threads,
    cache_path=None,
):
    """返回命中有效缓存的 ASR 模拟热词成绩 `{model_name: row}`。"""
    data = load_bench_cache(cache_path)
    sec = data.get("asr_hotword") or {}
    out = {}
    for name, mdir, mtype in (models or ()):
        ent = sec.get(name)
        if not isinstance(ent, dict) or not isinstance(ent.get("row"), dict):
            continue
        fp = model_dir_fingerprint(mdir)
        lang_key = asr_language if mtype in ("sense_voice", "whisper") else "*"
        if (
            ent.get("fingerprint") == fp
            and ent.get("suite_version") == str(suite_version or "")
            and ent.get("asr_language") == lang_key
            and int(ent.get("num_threads", 0)) == int(num_threads or 8)
            and ent["row"].get("ok")
        ):
            row = dict(ent["row"])
            row["path"] = mdir
            row["type"] = mtype
            row["updated_at"] = ent.get("updated_at", "")
            out[name] = row
    return out


def update_llm_builtin_cache(
    results,
    server_path,
    threads,
    n_gpu_layers,
    prompt_sig="",
    case_count=24,
    cache_path=None,
):
    now_str = time.strftime("%Y-%m-%d %H:%M")
    srv_fp = file_fingerprint(server_path)
    with _CACHE_LOCK:
        data = load_bench_cache(cache_path)
        sec = data["llm_builtin"]
        for r in (results or ()):
            name = r.get("name")
            if not name:
                continue
            sec[name] = {
                "fingerprint": file_fingerprint(r.get("path", "")),
                "server_fp": srv_fp,
                "threads": int(threads or 8),
                "n_gpu_layers": int(n_gpu_layers or 0),
                "prompt_sig": str(prompt_sig or ""),
                "case_count": int(case_count or 24),
                "updated_at": now_str,
                "row": r,
            }
        save_bench_cache(data, cache_path)


def update_combo_cache(combo_result, cache_path=None):
    if not isinstance(combo_result, dict) or not combo_result.get("results"):
        return
    now_str = time.strftime("%Y-%m-%d %H:%M")
    payload = dict(combo_result)
    payload["updated_at"] = now_str
    with _CACHE_LOCK:
        data = load_bench_cache(cache_path)
        data["combo"] = payload
        save_bench_cache(data, cache_path)


def get_valid_asr_builtin_map(
    models,
    suite_version,
    asr_language,
    num_threads,
    hotwords_sig="",
    cache_path=None,
):
    """返回命中有效缓存的内置 ASR 成绩 `{model_name: row}`。"""
    data = load_bench_cache(cache_path)
    sec = data.get("asr_builtin") or {}
    out = {}
    for name, mdir, mtype in (models or ()):
        ent = sec.get(name)
        if not isinstance(ent, dict) or not isinstance(ent.get("row"), dict):
            continue
        fp = model_dir_fingerprint(mdir)
        lang_key = asr_language if mtype in ("sense_voice", "whisper") else "*"
        hw_key = hotwords_sig if mtype in ("qwen3_asr", "funasr_nano", "zipformer") else "*"
        if (
            ent.get("fingerprint") == fp
            and ent.get("suite_version") == str(suite_version or "")
            and ent.get("asr_language") == lang_key
            and int(ent.get("num_threads", 0)) == int(num_threads or 8)
            and ent.get("hotwords_sig", "*") == hw_key
            and ent["row"].get("ok")
        ):
            row = dict(ent["row"])
            row["path"] = mdir
            row["updated_at"] = ent.get("updated_at", "")
            out[name] = row
    return out


def get_valid_llm_builtin_map(
    llm_models,
    server_path,
    threads,
    n_gpu_layers,
    prompt_sig="",
    case_count=24,
    cache_path=None,
):
    """返回命中有效缓存的内置 LLM 24 题成绩 `{stem: row}`。"""
    data = load_bench_cache(cache_path)
    sec = data.get("llm_builtin") or {}
    srv_fp = file_fingerprint(server_path)
    out = {}
    for stem, full_path, _mb in (llm_models or ()):
        ent = sec.get(stem)
        if not isinstance(ent, dict) or not isinstance(ent.get("row"), dict):
            continue
        if (
            ent.get("fingerprint") == file_fingerprint(full_path)
            and ent.get("server_fp") == srv_fp
            and int(ent.get("threads", 0)) == int(threads or 8)
            and int(ent.get("n_gpu_layers", 0)) == int(n_gpu_layers or 0)
            and ent.get("prompt_sig", "") == str(prompt_sig or "")
            and int(ent.get("case_count", 0)) == int(case_count or 24)
            and ent["row"].get("ok")
        ):
            row = dict(ent["row"])
            row["path"] = full_path
            row["updated_at"] = ent.get("updated_at", "")
            out[stem] = row
    return out


def get_tray_asr_badge(model_name, model_type, asr_language="zh", lang="zh", cache_path=None):
    """为托盘右键菜单提供 ≤10 字符极简评分徽标（优先真声，其次实战；零磁盘读盘）。"""
    data = _get_cache_readonly_ref(cache_path)
    lang_key = asr_language if model_type in ("sense_voice", "whisper") else "*"
    c_ent = (data.get("asr_custom") or {}).get(model_name)
    if isinstance(c_ent, dict) and c_ent.get("asr_language") == lang_key:
        row = c_ent.get("row") or {}
        c_acc = row.get("custom_accuracy_pct")
        if row.get("ok") and c_acc is not None:
            return ("真声%.0f%%" % float(c_acc)) if lang == "zh" else ("My %.0f%%" % float(c_acc))
    b_ent = (data.get("asr_builtin") or {}).get(model_name)
    if isinstance(b_ent, dict) and b_ent.get("asr_language") == lang_key:
        row = b_ent.get("row") or {}
        f_acc = row.get("field_accuracy_pct")
        if f_acc is None:
            f_acc = row.get("accuracy_pct")
        if row.get("ok") and f_acc is not None:
            return ("实战%.0f%%" % float(f_acc)) if lang == "zh" else ("Fld %.0f%%" % float(f_acc))
    return ""


def get_tray_llm_badge(model_stem, expected_prompt_sig="", cache_path=None):
    """为托盘语义菜单提供极简实测徽标（如 `22/24`；传入 expected_prompt_sig 时自动过滤已过期的旧规则缓存）。"""
    data = _get_cache_readonly_ref(cache_path)
    ent = (data.get("llm_builtin") or {}).get(model_stem)
    if not isinstance(ent, dict):
        return ""
    if expected_prompt_sig and ent.get("prompt_sig", "") != str(expected_prompt_sig):
        return ""
    row = ent.get("row") or {}
    if not row.get("ok"):
        return ""
    return "%d/%d" % (int(row.get("passed", 0)), int(row.get("total", 24)))


def get_llm_anti_answer_status(model_stem, expected_prompt_sig="", cache_path=None):
    """返回语义模型单测「只整理不抢答」四态字典：`ok | warn | stale | untested`。

    当传入 `expected_prompt_sig` 且磁盘缓存的 `prompt_sig` 不匹配时返回 `stale`，
    避免提示词升级后在界面误挂旧版 `⚠2/4` 过期成绩。
    """
    data = _get_cache_readonly_ref(cache_path)
    ent = (data.get("llm_builtin") or {}).get(model_stem)
    if not isinstance(ent, dict):
        return {"state": "untested", "passed": 0, "total": 4}
    row = ent.get("row") or {}
    if not row.get("ok"):
        return {"state": "untested", "passed": 0, "total": 4}
    passed = int(row.get("anti_answer_passed", 0))
    total = int(row.get("anti_answer_total", 4))
    if expected_prompt_sig and ent.get("prompt_sig", "") != str(expected_prompt_sig):
        return {"state": "stale", "passed": passed, "total": total}
    return {
        "state": "ok" if passed >= total else "warn",
        "passed": passed,
        "total": total,
    }


# ---------- 统一个人真声解码底层缓存（Tab 2 组合评测与 Tab 3 语音单测单一事实源） ----------

def _voice_model_header(model_dir, model_type, asr_language, num_threads, vad_sig, hotwords_sig, extra_fp=""):
    fp = model_dir_fingerprint(model_dir)
    if extra_fp:
        fp = _sha12(f"{fp}|{extra_fp}")
    lang_key = asr_language if model_type in ("sense_voice", "whisper") else "*"
    hw_key = hotwords_sig if model_type in ("qwen3_asr", "funasr_nano", "zipformer") else "*"
    return {
        "fingerprint": fp,
        "type": str(model_type or ""),
        "asr_language": lang_key,
        "num_threads": int(num_threads or 8),
        "vad_sig": str(vad_sig or ""),
        "hotwords_sig": hw_key,
    }


def get_valid_voice_decode_map(
    asr_models,
    cases,
    asr_language,
    num_threads,
    vad_sig="",
    hotwords_sig="",
    cache_path=None,
    extra_fp_fn=None,
):
    """返回命中全部指纹校验的已解码真声字典 `{model_name: {'load_s': float, 'clips': {case_id: rec}}}`。"""
    data = load_bench_cache(cache_path)
    sec = data.get("asr_voice_decodes") or {}
    case_fp_by_id = {}
    for c in (cases or ()):
        cid = c.get("id")
        wp = c.get("wav_path") or ""
        if cid and wp and os.path.isfile(wp):
            case_fp_by_id[cid] = file_fingerprint(wp)

    out = {}
    for name, mdir, mtype in (asr_models or ()):
        ent = sec.get(name)
        if not isinstance(ent, dict) or not isinstance(ent.get("clips"), dict):
            continue
        efp = extra_fp_fn(mdir, mtype) if extra_fp_fn is not None else ""
        want = _voice_model_header(mdir, mtype, asr_language, num_threads, vad_sig, hotwords_sig, extra_fp=efp)
        if (
            ent.get("fingerprint") != want["fingerprint"]
            or ent.get("asr_language") != want["asr_language"]
            or int(ent.get("num_threads", 0)) != want["num_threads"]
            or ent.get("vad_sig", "") != want["vad_sig"]
            or ent.get("hotwords_sig", "*") != want["hotwords_sig"]
        ):
            continue
        valid_clips = {}
        for cid, wfp in case_fp_by_id.items():
            rec = ent["clips"].get(cid)
            if isinstance(rec, dict) and rec.get("wav_fp") == wfp and isinstance(rec.get("raw_asr"), str):
                valid_clips[cid] = dict(rec)
        if valid_clips:
            out[name] = {
                "load_s": float(ent.get("load_s") or 0.0),
                "clips": valid_clips,
            }
    return out


def update_asr_voice_decodes(
    decode_updates,
    asr_language,
    num_threads,
    vad_sig="",
    hotwords_sig="",
    cache_path=None,
    extra_fp_fn=None,
):
    """增量合并已成功解码的个人真声条目至 `asr_voice_decodes`；模型指纹变更时自动清空该模型旧 clips。"""
    if not isinstance(decode_updates, dict) or not decode_updates:
        return
    now_str = time.strftime("%Y-%m-%d %H:%M")
    with _CACHE_LOCK:
        data = load_bench_cache(cache_path)
        sec = data["asr_voice_decodes"]
        changed = False
        for name, upd in decode_updates.items():
            if not name or not isinstance(upd, dict):
                continue
            clips_in = upd.get("clips") or {}
            if not clips_in:
                continue
            mdir = upd.get("path", "")
            mtype = upd.get("type", "")
            efp = extra_fp_fn(mdir, mtype) if extra_fp_fn is not None else ""
            hdr = _voice_model_header(mdir, mtype, asr_language, num_threads, vad_sig, hotwords_sig, extra_fp=efp)
            prev = sec.get(name) if isinstance(sec.get(name), dict) else None
            same_hdr = bool(
                prev
                and prev.get("fingerprint") == hdr["fingerprint"]
                and prev.get("asr_language") == hdr["asr_language"]
                and int(prev.get("num_threads", 0)) == hdr["num_threads"]
                and prev.get("vad_sig", "") == hdr["vad_sig"]
                and prev.get("hotwords_sig", "*") == hdr["hotwords_sig"]
            )
            merged_clips = dict(prev.get("clips") or {}) if same_hdr else {}
            for cid, rec in clips_in.items():
                if isinstance(rec, dict) and rec.get("wav_fp") and isinstance(rec.get("raw_asr"), str):
                    merged_clips[cid] = {
                        "wav_fp": str(rec["wav_fp"]),
                        "dur": round(float(rec.get("dur") or 0.0), 2),
                        "raw_asr": rec["raw_asr"],
                        "asr_s": round(float(rec.get("asr_s") or 0.0), 3),
                        "rtf": round(float(rec.get("rtf") or 0.0), 3),
                    }
            load_s = float(upd.get("load_s") or (prev.get("load_s") if same_hdr and prev else 0.0) or 0.0)
            sec[name] = {
                **hdr,
                "load_s": round(load_s, 1),
                "updated_at": now_str,
                "clips": merged_clips,
            }
            changed = True
        if changed:
            save_bench_cache(data, cache_path)


def evict_voice_decode_case(case_id, cache_path=None):
    """删录音或删用例时同步清除 `asr_voice_decodes` 中所有模型对该 case_id 的缓存条目。"""
    if not case_id:
        return
    with _CACHE_LOCK:
        data = load_bench_cache(cache_path)
        sec = data.get("asr_voice_decodes") or {}
        changed = False
        for ent in sec.values():
            if isinstance(ent, dict) and isinstance(ent.get("clips"), dict):
                if case_id in ent["clips"]:
                    ent["clips"].pop(case_id, None)
                    changed = True
        if changed:
            save_bench_cache(data, cache_path)


def rename_voice_decode_case_id(old_id, new_id, wav_fp="", cache_path=None):
    """旧内置模板录音无损迁出为自定义用例时，原子搬迁 `asr_voice_decodes` 中匹配的 clip 键，避免重复解码。"""
    if not old_id or not new_id or old_id == new_id:
        return False
    with _CACHE_LOCK:
        data = load_bench_cache(cache_path)
        sec = data.get("asr_voice_decodes") or {}
        changed = False
        for ent in sec.values():
            if not isinstance(ent, dict) or not isinstance(ent.get("clips"), dict):
                continue
            clips = ent["clips"]
            rec = clips.get(old_id)
            if not isinstance(rec, dict):
                continue
            if wav_fp and rec.get("wav_fp") != wav_fp:
                continue
            clips[new_id] = clips.pop(old_id)
            changed = True
        if changed:
            save_bench_cache(data, cache_path)
        return changed


def project_asr_custom_from_voice_decodes(
    asr_models,
    both_cases,
    asr_language,
    num_threads,
    vad_sig="",
    hotwords_sig="",
    cache_path=None,
    extra_fp_fn=None,
):
    """把 `asr_voice_decodes` 中满足全部活跃 `scope='both'` 真声用例的模型投影回写 `asr_custom` 与托盘徽标。

    严守不混分红线：仅汇总 `scope == 'both'`（照稿实读）条目；若当前无 `both` 条目则不动既有缓存。
    质量门禁与 `run_benchmark` 完全同源（`total_chars > 0 and hyp_tokens > 0 and custom_acc >= 20.0`）。
    """
    clean_both = [
        c for c in (both_cases or ())
        if c.get("scope", "both") == "both"
        and c.get("wav_path") and os.path.isfile(c["wav_path"])
        and (c.get("expected_text") or c.get("ref_text") or "").strip()
    ]
    if not clean_both or not asr_models:
        return []

    vmap = get_valid_voice_decode_map(
        asr_models,
        clean_both,
        asr_language=asr_language,
        num_threads=num_threads,
        vad_sig=vad_sig,
        hotwords_sig=hotwords_sig,
        cache_path=cache_path,
        extra_fp_fn=extra_fp_fn,
    )
    projected_rows = []
    for name, mdir, mtype in asr_models:
        ment = vmap.get(name)
        if not ment:
            continue
        clips = ment.get("clips") or {}
        if not all(c["id"] in clips for c in clean_both):
            continue

        tot_dur = 0.0
        tot_asr_s = 0.0
        tot_chars = 0
        tot_hyp_tokens = 0
        tot_edit = 0
        tot_denom = 0
        punct_scores = []
        case_details = []
        for c in clean_both:
            rec = clips[c["id"]]
            hyp = rec.get("raw_asr", "")
            ref = (c.get("expected_text") or c.get("ref_text") or "").strip()
            dur = float(rec.get("dur") or c.get("dur") or 0.0)
            asr_s = float(rec.get("asr_s") or 0.0)
            rtf = round(asr_s / dur, 3) if dur > 0 else float(rec.get("rtf") or 0.0)
            sc = bench_mod.score_transcript(ref, hyp)
            denom = max(sc["ref_tokens"], sc["hyp_tokens"], 1)
            tot_dur += dur
            tot_asr_s += asr_s
            tot_chars += len(hyp)
            tot_hyp_tokens += sc["hyp_tokens"]
            tot_edit += sc["edit_distance"]
            tot_denom += denom
            punct_scores.append(sc["punct_pct"])
            title = c.get("title") or c.get("label_zh") or c["id"]
            case_details.append({
                "id": c["id"],
                "category": "custom_voice",
                "is_field": False,
                "is_custom": True,
                "label_zh": c.get("label_zh") or title,
                "label_en": c.get("label_en") or title,
                "wav_path": c.get("wav_path", ""),
                "dur": round(dur, 2),
                "rtf": rtf,
                "ref": ref,
                "hyp": hyp,
                "accuracy_pct": sc["accuracy_pct"],
                "punct_pct": sc["punct_pct"],
            })

        custom_acc = round(max(0.0, (1.0 - tot_edit / max(tot_denom, 1)) * 100.0), 1)
        punct_pct = round(sum(punct_scores) / max(len(punct_scores), 1), 1) if punct_scores else None
        rtf_val = round(tot_asr_s / tot_dur, 3) if tot_dur > 0 else 0.0
        ok = (tot_chars > 0) and (tot_hyp_tokens > 0) and (custom_acc >= 20.0)
        projected_rows.append({
            "name": name,
            "path": mdir,
            "type": mtype,
            "load_s": round(float(ment.get("load_s") or 0.0), 1),
            "rtf_short": rtf_val,
            "rtf_long": rtf_val,
            "est_wait_10s": round(10.0 * rtf_val, 1),
            "speed_tier": bench_mod.speed_tier_key(rtf_val, ok),
            "accuracy_pct": custom_acc,
            "field_accuracy_pct": None,
            "custom_accuracy_pct": custom_acc,
            "custom_count": len(clean_both),
            "punct_pct": punct_pct,
            "chars": len(case_details[0]["hyp"]) if case_details else 0,
            "ok": ok,
            "from_cache": True,
            "cases": case_details,
        })

    if projected_rows:
        v_sig = voice_cases_signature(clean_both, scope_filter=("both",))
        update_asr_custom_cache(
            projected_rows,
            custom_asr_sig=v_sig,
            asr_language=asr_language,
            num_threads=num_threads,
            vad_sig=vad_sig,
            hotwords_sig=hotwords_sig,
            cache_path=cache_path,
        )
    return projected_rows


# ---------- 安全 WAV 异步回放（Windows winsound + 强制句柄释放） ----------

def stop_wav_playback():
    """同步停止当前 WAV 试听并立即释放 OS 文件句柄（删除/重录/录音/切页/测速/关窗前必调）。"""
    with _PLAY_LOCK:
        _PLAYING_INFO["path"] = ""
        _PLAYING_INFO["started_at"] = 0.0
        _PLAYING_INFO["duration"] = 0.0
    if sys.platform != "win32":
        return
    try:
        import winsound

        winsound.PlaySound(None, winsound.SND_PURGE)
    except Exception:
        pass


def is_wav_playing(path=None):
    with _PLAY_LOCK:
        cur = _PLAYING_INFO["path"]
        if not cur:
            return False
        dur = float(_PLAYING_INFO["duration"] or 0.0)
        elapsed = time.monotonic() - float(_PLAYING_INFO["started_at"] or 0.0)
        if dur > 0 and elapsed > dur + 0.35:
            _PLAYING_INFO["path"] = ""
            return False
        if path is None:
            return True
        return os.path.normcase(os.path.abspath(cur)) == os.path.normcase(os.path.abspath(str(path)))


def play_wav_async(wav_path):
    """异步播放指定 WAV（先停旧音，零 `sounddevice` 冲突；返回 `(ok, err)`）。"""
    p = Path(str(wav_path or ""))
    if not p.is_file():
        return False, "file_missing"
    dur = 0.0
    try:
        with wave.open(str(p), "rb") as w:
            fr = w.getframerate()
            if fr > 0:
                dur = w.getnframes() / float(fr)
    except Exception as exc:
        return False, str(exc)

    stop_wav_playback()
    if sys.platform != "win32":
        return False, "unsupported_platform"
    try:
        import winsound

        flags = winsound.SND_FILENAME | winsound.SND_ASYNC | winsound.SND_NODEFAULT
        winsound.PlaySound(str(p), flags)
        with _PLAY_LOCK:
            _PLAYING_INFO["path"] = str(p)
            _PLAYING_INFO["started_at"] = time.monotonic()
            _PLAYING_INFO["duration"] = dur
        return True, ""
    except Exception as exc:
        return False, str(exc)


# ---------- 结构化个人真声用例库（custom-bench/cases.json，兼容旧版扁平 wav+txt） ----------

def _default_template_entry(tpl, lang="zh"):
    is_en = str(lang or "zh").startswith("en")
    return {
        "id": tpl["id"],
        "is_template": True,
        "title": tpl["title_en"] if is_en else tpl["title_zh"],
        "scope": tpl["scope"],
        "enabled": True,
        "read_prompt": tpl["read_prompt_en"] if is_en else tpl["read_prompt_zh"],
        "expected_text": tpl["expected_en"] if is_en else tpl["expected_zh"],
        "wav_file": "",
        "duration_sec": 0.0,
    }


def _wav_duration(path):
    try:
        with wave.open(str(path), "rb") as w:
            fr = w.getframerate()
            return round(w.getnframes() / float(fr), 2) if fr > 0 else 0.0
    except Exception:
        return 0.0


def _load_raw_cases_doc(custom_dir=None):
    cdir = Path(custom_dir) if custom_dir is not None else bench_mod.default_custom_bench_dir()
    cpath = default_voice_cases_path(cdir)
    if cpath.is_file():
        try:
            doc = json.loads(cpath.read_text(encoding="utf-8-sig"))
            if isinstance(doc, dict) and isinstance(doc.get("cases"), list):
                return doc, True
        except Exception:
            pass
    return {"version": CASES_SCHEMA_VERSION, "cases": [], "deleted_wavs": []}, False


def _norm_case_text(text):
    return (text or "").replace("\r\n", "\n").replace("\r", "\n").strip()


def load_voice_library(custom_dir=None, lang="zh", cache_path=None):
    """读取完整个人真声用例库（6 套只读内置模板 + 用户自定义 + 幂等无损迁移旧录音）。

    不变量：
      1. 内置模板的 `title / scope / read_prompt / expected_text` 恒从 `BUILTIN_VOICE_TEMPLATES` 渲染（不可变）；
      2. 若磁盘旧内置模板带有真实录音 WAV 且其录时/旧期望文本与当前内置模板不一致，
         一次性无损迁出为独立自定义用例（保留原 WAV 与原文案，并同步搬迁 `asr_voice_decodes` 键），
         原内置模板复位为干净未录态；重复调用 100% 幂等绝不产生重复备份。
    """
    cdir = Path(custom_dir) if custom_dir is not None else bench_mod.default_custom_bench_dir()
    is_en = str(lang or "zh").startswith("en")
    with _CACHE_LOCK:
        doc, existed = _load_raw_cases_doc(cdir)
        saved_by_id = {}
        custom_list = []
        known_wavs = set()
        custom_wavs = set()
        deleted_wavs = set(str(x).lower() for x in (doc.get("deleted_wavs") or ()))
        dirty = False
        migrated_decode_renames = []  # [(old_tid, new_cid, wav_fp)]

        for item in doc.get("cases", []):
            if not isinstance(item, dict) or not item.get("id"):
                continue
            cid = str(item["id"])
            wf = os.path.basename(str(item.get("wav_file") or ""))
            if wf:
                known_wavs.add(wf.lower())
            if cid in _TEMPLATE_BY_ID:
                saved_by_id[cid] = dict(item)
            else:
                custom_list.append(dict(item))
                if wf:
                    custom_wavs.add(wf.lower())

        # 迁移或导入目录中外部放入的成对 *.wav + *.txt（跳过已删文件名，防止幽灵复活）
        if cdir.is_dir():
            legacy_idx = 0
            for wp in sorted(cdir.glob("*.wav"), key=lambda p: p.name.lower()):
                wlow = wp.name.lower()
                if wlow in known_wavs or wlow in deleted_wavs:
                    continue
                tp = wp.with_suffix(".txt")
                if not tp.is_file():
                    continue
                try:
                    ref = tp.read_text(encoding="utf-8-sig").strip()
                except OSError:
                    continue
                if not ref:
                    continue
                legacy_idx += 1
                new_id = "custom_migrated_%s" % wp.stem[:28]
                while any(x.get("id") == new_id for x in custom_list):
                    new_id += "_1"
                custom_list.append({
                    "id": new_id,
                    "is_template": False,
                    "title": ("我的真声 #%d" % legacy_idx) if not is_en else ("My Voice #%d" % legacy_idx),
                    "scope": "both",
                    "enabled": True,
                    "read_prompt": ref,
                    "expected_text": ref,
                    "wav_file": wp.name,
                    "duration_sec": _wav_duration(wp),
                })
                known_wavs.add(wlow)
                custom_wavs.add(wlow)
                dirty = True

        # 组装有序结果：6 套只读内置模板在前，自定义条目在后
        ordered = []
        for tpl in BUILTIN_VOICE_TEMPLATES:
            tid = tpl["id"]
            base = _default_template_entry(tpl, lang=lang)
            preset_exps = {
                _norm_case_text(tpl["expected_zh"]),
                _norm_case_text(tpl["expected_en"]),
            }
            if tid in saved_by_id:
                sv = saved_by_id[tid]
                wf = os.path.basename(str(sv.get("wav_file") or ""))
                wp = (cdir / wf) if wf else None
                exists = bool(wp and wp.is_file())
                stored_exp = _norm_case_text(sv.get("recorded_expected_text") or sv.get("expected_text") or "")
                # 检测旧版内置模板已录 WAV 与新版只读模板期望文本不一致 -> 无损迁出为自定义用例
                if exists and stored_exp and (stored_exp not in preset_exps):
                    if wf.lower() not in custom_wavs:
                        bak_id = "custom_backup_%s" % tid
                        seq_b = 1
                        while any(x.get("id") == bak_id for x in custom_list):
                            seq_b += 1
                            bak_id = "custom_backup_%s_%d" % (tid, seq_b)
                        old_title = str(sv.get("title") or base["title"]).strip()
                        bak_prefix = "Saved · " if is_en else "已录真声 · "
                        bak_title = old_title if old_title.startswith(bak_prefix) else (bak_prefix + old_title)
                        old_scope = sv.get("scope") if sv.get("scope") in ("both", "combo_only") else base["scope"]
                        custom_list.append({
                            "id": bak_id,
                            "is_template": False,
                            "title": bak_title,
                            "scope": old_scope,
                            "enabled": bool(sv.get("enabled", True)),
                            "read_prompt": str(sv.get("read_prompt") or stored_exp),
                            "expected_text": stored_exp,
                            "wav_file": wf,
                            "duration_sec": _wav_duration(wp),
                        })
                        custom_wavs.add(wf.lower())
                        migrated_decode_renames.append((tid, bak_id, file_fingerprint(str(wp))))
                    # 内置模板槽复位为干净未录态（不再持有旧 WAV）
                    base["enabled"] = bool(sv.get("enabled", True))
                    base["wav_file"] = ""
                    base["duration_sec"] = 0.0
                    base["wav_path"] = ""
                    base["recorded"] = False
                    base["recorded_expected_text"] = ""
                    ordered.append(base)
                    dirty = True
                    continue

                # 内置模板恒以 BUILTIN_VOICE_TEMPLATES 为准（不可变），仅保留启用态与同文案录音
                merged = dict(base)
                merged["enabled"] = bool(sv.get("enabled", True))
                merged["wav_file"] = wf if exists else ""
                merged["duration_sec"] = _wav_duration(wp) if exists else 0.0
                merged["wav_path"] = str(wp) if exists else ""
                merged["recorded"] = exists
                if exists:
                    merged["recorded_expected_text"] = stored_exp or _norm_case_text(merged["expected_text"])
                else:
                    merged["recorded_expected_text"] = ""
                ordered.append(merged)
            else:
                base["wav_path"] = ""
                base["recorded"] = False
                base["recorded_expected_text"] = ""
                ordered.append(base)

        for ci in custom_list:
            wf = os.path.basename(str(ci.get("wav_file") or ""))
            wp = (cdir / wf) if wf else None
            exists = bool(wp and wp.is_file())
            ordered.append({
                "id": str(ci["id"]),
                "is_template": False,
                "title": str(ci.get("title") or ci["id"]),
                "scope": ci.get("scope") if ci.get("scope") in ("both", "combo_only") else "both",
                "enabled": bool(ci.get("enabled", True)),
                "read_prompt": str(ci.get("read_prompt") or ""),
                "expected_text": str(ci.get("expected_text") or ""),
                "wav_file": wf if exists else "",
                "duration_sec": _wav_duration(wp) if exists else 0.0,
                "wav_path": str(wp) if exists else "",
                "recorded": exists,
            })

        if dirty and (existed or cdir.is_dir()):
            _persist_cases_locked(cdir, ordered, deleted_wavs)
        is_default_cdir = _norm_key(cdir) == _norm_key(bench_mod.default_custom_bench_dir())
        if migrated_decode_renames and (cache_path is not None or is_default_cdir):
            for old_tid, new_cid, wfp in migrated_decode_renames:
                try:
                    rename_voice_decode_case_id(old_tid, new_cid, wav_fp=wfp, cache_path=cache_path)
                except Exception:
                    pass
        return ordered


def _persist_cases_locked(cdir, cases_list, deleted_wavs):
    serial = []
    for c in cases_list:
        is_tpl = bool(c.get("is_template", False)) or (str(c.get("id", "")) in _TEMPLATE_BY_ID)
        wf = os.path.basename(str(c.get("wav_file") or ""))
        if is_tpl:
            entry = {
                "id": str(c["id"]),
                "is_template": True,
                "enabled": bool(c.get("enabled", True)),
                "wav_file": wf,
                "duration_sec": float(c.get("duration_sec") or 0.0),
            }
            if wf:
                rec_exp = _norm_case_text(c.get("recorded_expected_text") or c.get("expected_text") or "")
                if rec_exp:
                    entry["recorded_expected_text"] = rec_exp
            serial.append(entry)
        else:
            serial.append({
                "id": str(c["id"]),
                "is_template": False,
                "title": str(c.get("title") or ""),
                "scope": c.get("scope") if c.get("scope") in ("both", "combo_only") else "both",
                "enabled": bool(c.get("enabled", True)),
                "read_prompt": str(c.get("read_prompt") or ""),
                "expected_text": str(c.get("expected_text") or ""),
                "wav_file": wf,
                "duration_sec": float(c.get("duration_sec") or 0.0),
            })
    doc = {
        "version": CASES_SCHEMA_VERSION,
        "cases": serial,
        "deleted_wavs": sorted(set(str(x).lower() for x in (deleted_wavs or ())))[-200:],
    }
    _atomic_write_json(default_voice_cases_path(cdir), doc)


def save_voice_case(case_dict, custom_dir=None, lang="zh", cache_path=None):
    """新增或更新个人真声用例元数据（内置只读模板仅允许切换 `enabled`，绝不覆盖其标准文本）。"""
    cdir = Path(custom_dir) if custom_dir is not None else bench_mod.default_custom_bench_dir()
    with _CACHE_LOCK:
        cases = load_voice_library(cdir, lang=lang, cache_path=cache_path)
        doc, _ = _load_raw_cases_doc(cdir)
        deleted_wavs = set(str(x).lower() for x in (doc.get("deleted_wavs") or ()))

        cid = str(case_dict.get("id") or "").strip()
        if not cid:
            cid = "custom_%s_%03d" % (time.strftime("%Y%m%d_%H%M%S"), int(time.monotonic() * 1000) % 1000)
            while any(c["id"] == cid for c in cases):
                cid += "_1"

        found = False
        for i, c in enumerate(cases):
            if c["id"] == cid:
                updated = dict(c)
                if cid in _TEMPLATE_BY_ID or c.get("is_template"):
                    # 内置标准模板只读：仅允许开关启用态，严禁篡改标准标题/范围/朗读提示/期望终稿
                    if "enabled" in case_dict:
                        updated["enabled"] = bool(case_dict["enabled"])
                else:
                    for k in ("title", "scope", "enabled", "read_prompt", "expected_text"):
                        if k in case_dict:
                            updated[k] = case_dict[k]
                    if updated["scope"] not in ("both", "combo_only"):
                        updated["scope"] = "both"
                cases[i] = updated
                found = True
                break
        if not found:
            cases.append({
                "id": cid,
                "is_template": False,
                "title": str(case_dict.get("title") or cid),
                "scope": case_dict.get("scope") if case_dict.get("scope") in ("both", "combo_only") else "both",
                "enabled": bool(case_dict.get("enabled", True)),
                "read_prompt": str(case_dict.get("read_prompt") or ""),
                "expected_text": str(case_dict.get("expected_text") or ""),
                "wav_file": "",
                "duration_sec": 0.0,
                "wav_path": "",
                "recorded": False,
            })
        _persist_cases_locked(cdir, cases, deleted_wavs)
        return cid


def clone_voice_case(case_id, custom_dir=None, lang="zh", cache_path=None):
    """基于任意内置只读模板或自定义用例复制出一条全新可编辑的自定义用例（不复用原录音文件）。"""
    cdir = Path(custom_dir) if custom_dir is not None else bench_mod.default_custom_bench_dir()
    is_en = str(lang or "zh").startswith("en")
    with _CACHE_LOCK:
        cases = load_voice_library(cdir, lang=lang, cache_path=cache_path)
        src = next((c for c in cases if c["id"] == case_id), None)
        if src is None:
            raise ValueError(f"unknown voice case id: {case_id}")
        base_title = str(src.get("title") or case_id).strip()
        sfx = " (Custom)" if is_en else "（自定义）"
        new_title = base_title if base_title.endswith(sfx) else (base_title + sfx)
        return save_voice_case(
            {
                "title": new_title,
                "scope": src.get("scope", "both"),
                "enabled": True,
                "read_prompt": src.get("read_prompt", ""),
                "expected_text": src.get("expected_text", ""),
            },
            custom_dir=cdir,
            lang=lang,
            cache_path=cache_path,
        )


def save_voice_recording(case_id, samples, custom_dir=None, lang="zh", cache_path=None):
    """为指定用例原子保存新录音（自动先停播、替换旧文件并更新 cases.json）。"""
    cdir = Path(custom_dir) if custom_dir is not None else bench_mod.default_custom_bench_dir()
    arr = np.asarray(samples, dtype=np.float32).reshape(-1)
    if arr.size < int(SAMPLE_RATE * 0.4):
        raise ValueError("recording too short (<0.4s)")
    if not np.all(np.isfinite(arr)):
        arr = np.nan_to_num(arr, nan=0.0, posinf=0.0, neginf=0.0)

    stop_wav_playback()
    cdir.mkdir(parents=True, exist_ok=True)
    with _CACHE_LOCK:
        cases = load_voice_library(cdir, lang=lang, cache_path=cache_path)
        doc, _ = _load_raw_cases_doc(cdir)
        deleted_wavs = set(str(x).lower() for x in (doc.get("deleted_wavs") or ()))

        target = None
        for c in cases:
            if c["id"] == case_id:
                target = c
                break
        if target is None:
            raise ValueError(f"unknown voice case id: {case_id}")

        stamp = time.strftime("%Y%m%d_%H%M%S")
        safe_id = "".join(ch if ch.isalnum() or ch in ("_", "-") else "_" for ch in case_id)[:24]
        base_stem = "voice_%s_%s_%03d" % (safe_id, stamp, int(time.monotonic() * 1000) % 1000)
        stem = base_stem
        seq = 1
        while (cdir / (stem + ".wav")).exists():
            stem = "%s_%d" % (base_stem, seq)
            seq += 1
        new_wav = cdir / (stem + ".wav")
        tmp_wav = cdir / (stem + ".wav.tmp")
        pcm = np.clip(np.round(arr * 32767.0), -32768, 32767).astype(np.int16)
        try:
            with wave.open(str(tmp_wav), "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(SAMPLE_RATE)
                wf.writeframes(pcm.tobytes())
            os.replace(tmp_wav, new_wav)
        finally:
            if tmp_wav.exists():
                try:
                    tmp_wav.unlink()
                except OSError:
                    pass

        old_wf = os.path.basename(str(target.get("wav_file") or ""))
        if old_wf and old_wf.lower() != new_wav.name.lower():
            old_p = cdir / old_wf
            old_t = old_p.with_suffix(".txt")
            for p_del in (old_p, old_t):
                if p_del.exists():
                    try:
                        p_del.unlink()
                    except OSError:
                        pass
            deleted_wavs.add(old_wf.lower())

        dur = round(len(pcm) / float(SAMPLE_RATE), 2)
        target["wav_file"] = new_wav.name
        target["wav_path"] = str(new_wav)
        target["duration_sec"] = dur
        target["recorded"] = True
        if target.get("is_template") or case_id in _TEMPLATE_BY_ID:
            target["recorded_expected_text"] = _norm_case_text(target.get("expected_text") or "")
        deleted_wavs.discard(new_wav.name.lower())
        _persist_cases_locked(cdir, cases, deleted_wavs)
        return str(new_wav), dur


def delete_voice_recording(case_id, custom_dir=None, lang="zh", cache_path=None):
    """仅删除该用例的录音 WAV（保留用例条目与期望文本，便于重录），并同步淘汰底层解码缓存。"""
    cdir = Path(custom_dir) if custom_dir is not None else bench_mod.default_custom_bench_dir()
    stop_wav_playback()
    with _CACHE_LOCK:
        cases = load_voice_library(cdir, lang=lang, cache_path=cache_path)
        doc, _ = _load_raw_cases_doc(cdir)
        deleted_wavs = set(str(x).lower() for x in (doc.get("deleted_wavs") or ()))
        removed = False
        for c in cases:
            if c["id"] == case_id:
                wf = os.path.basename(str(c.get("wav_file") or ""))
                if wf:
                    wp = cdir / wf
                    tp = wp.with_suffix(".txt")
                    for p_del in (wp, tp):
                        if p_del.exists():
                            try:
                                p_del.unlink()
                            except OSError:
                                pass
                    deleted_wavs.add(wf.lower())
                    removed = True
                c["wav_file"] = ""
                c["wav_path"] = ""
                c["duration_sec"] = 0.0
                c["recorded"] = False
                c["recorded_expected_text"] = ""
                break
        _persist_cases_locked(cdir, cases, deleted_wavs)
        evict_voice_decode_case(case_id, cache_path=cache_path)
        return removed


def delete_voice_case(case_id, custom_dir=None, lang="zh", cache_path=None):
    """删除用例：内置模板仅清空录音并重置，自定义条目连同录音与元数据一起删除，并同步淘汰底层解码缓存。"""
    cdir = Path(custom_dir) if custom_dir is not None else bench_mod.default_custom_bench_dir()
    stop_wav_playback()
    with _CACHE_LOCK:
        cases = load_voice_library(cdir, lang=lang, cache_path=cache_path)
        doc, _ = _load_raw_cases_doc(cdir)
        deleted_wavs = set(str(x).lower() for x in (doc.get("deleted_wavs") or ()))
        new_cases = []
        changed = False
        for c in cases:
            if c["id"] == case_id:
                wf = os.path.basename(str(c.get("wav_file") or ""))
                if wf:
                    wp = cdir / wf
                    tp = wp.with_suffix(".txt")
                    for p_del in (wp, tp):
                        if p_del.exists():
                            try:
                                p_del.unlink()
                            except OSError:
                                pass
                    deleted_wavs.add(wf.lower())
                if c.get("is_template") and case_id in _TEMPLATE_BY_ID:
                    new_cases.append(_default_template_entry(_TEMPLATE_BY_ID[case_id], lang=lang))
                changed = True
            else:
                new_cases.append(c)
        if changed:
            _persist_cases_locked(cdir, new_cases, deleted_wavs)
            evict_voice_decode_case(case_id, cache_path=cache_path)
        return changed


def clear_asr_custom_cache(cache_path=None):
    """仅清空 asr_custom（保留 asr_voice_decodes），用于禁用/删掉最后一条照稿实读真声时清除残留托盘真声徽标。"""
    with _CACHE_LOCK:
        data = load_bench_cache(cache_path)
        if data.get("asr_custom"):
            data["asr_custom"] = {}
            save_bench_cache(data, cache_path)
            return True
        return False


def clear_custom_and_combo_cache(cache_path=None):
    """清空全部真声样本后同步清掉残留的 asr_custom、asr_voice_decodes 与 combo 缓存，避免托盘残留旧真声徽标。"""
    with _CACHE_LOCK:
        data = load_bench_cache(cache_path)
        if data.get("asr_custom") or data.get("asr_voice_decodes") or data.get("combo"):
            data["asr_custom"] = {}
            data["asr_voice_decodes"] = {}
            data["combo"] = {}
            save_bench_cache(data, cache_path)


def _canonical_cache_path(raw_path):
    """展开已存在祖先的 8.3 短名与联接，确保缓存路径与短名/长名源目录匹配一致。"""
    abs_p = os.path.normpath(os.path.abspath(str(raw_path)))
    p = Path(abs_p)
    tail = []
    cur = p
    while not cur.exists():
        if cur.parent == cur:
            break
        tail.append(cur.name)
        cur = cur.parent
    try:
        real_base = os.path.realpath(str(cur)) if cur.exists() else str(cur)
    except OSError:
        real_base = str(cur)
    if tail:
        return os.path.normpath(os.path.join(real_base, *reversed(tail)))
    return os.path.normpath(real_base)


def _rewrite_path_prefix(raw_path, norm_pairs):
    """按严格目录边界（整段相等或 `<old>\\...` 子路径，展开 8.3 短名）改写缓存中的模型路径。"""
    if not raw_path or not isinstance(raw_path, str):
        return raw_path, False
    abs_p = _canonical_cache_path(raw_path)
    norm_p = os.path.normcase(abs_p)
    for old_norm, old_prefix_sep, new_abs in norm_pairs:
        if norm_p == old_norm:
            return new_abs, True
        if norm_p.startswith(old_prefix_sep):
            rel = abs_p[len(old_prefix_sep):]
            return os.path.normpath(os.path.join(new_abs, rel)), True
    return raw_path, False


def rewrite_cached_paths(path_renames, cache_path=None):
    """模型目录迁移完成后，原子改写 `bench-cache.json` 中指向旧目录的模型路径前缀（保留实测成绩与指纹）。"""
    norm_pairs = []
    for old_root, new_root in (path_renames or ()):
        if not old_root or not new_root:
            continue
        old_abs = _canonical_cache_path(old_root)
        new_abs = _canonical_cache_path(new_root)
        old_norm = os.path.normcase(old_abs)
        if old_norm == os.path.normcase(new_abs):
            continue
        norm_pairs.append((old_norm, old_norm.rstrip("\\/") + os.sep, new_abs))
    if not norm_pairs:
        return 0
    with _CACHE_LOCK:
        p = Path(cache_path) if cache_path is not None else default_cache_path()
        if not p.is_file():
            return 0
        data = load_bench_cache(p)
        rewritten = 0
        for sec_name in ("asr_builtin", "asr_custom", "llm_builtin"):
            sec = data.get(sec_name)
            if not isinstance(sec, dict):
                continue
            for ent in sec.values():
                if not isinstance(ent, dict):
                    continue
                row = ent.get("row")
                if isinstance(row, dict) and row.get("path"):
                    new_p, hit = _rewrite_path_prefix(row["path"], norm_pairs)
                    if hit:
                        row["path"] = new_p
                        rewritten += 1
        combo = data.get("combo")
        if isinstance(combo, dict) and isinstance(combo.get("results"), list):
            for row in combo["results"]:
                if not isinstance(row, dict):
                    continue
                for key in ("asr_path", "llm_path"):
                    if row.get(key):
                        new_p, hit = _rewrite_path_prefix(row[key], norm_pairs)
                        if hit:
                            row[key] = new_p
                            rewritten += 1
        if rewritten > 0:
            save_bench_cache(data, p)
        return rewritten


def clear_all_voice_recordings(custom_dir=None, lang="zh", cache_path=None):
    """一键彻底清空本地全部真声录音与自定义用例（内置模板恢复未录状态，并同步清理残留真声/组合缓存）。"""
    cdir = Path(custom_dir) if custom_dir is not None else bench_mod.default_custom_bench_dir()
    stop_wav_playback()
    removed = 0
    with _CACHE_LOCK:
        if cdir.is_dir():
            for p in list(cdir.glob("*.wav")) + list(cdir.glob("*.txt")) + list(cdir.glob("*.tmp")):
                try:
                    p.unlink()
                    if p.suffix.lower() == ".wav":
                        removed += 1
                except OSError:
                    pass
            cpath = default_voice_cases_path(cdir)
            if cpath.exists():
                try:
                    cpath.unlink()
                except OSError:
                    pass
        clear_custom_and_combo_cache(cache_path=cache_path)
        return removed


def load_runnable_voice_cases(custom_dir=None, scope_filter=None, lang="zh", cache_path=None):
    """返回已勾选且已录好有效 WAV 的个人真声用例列表（供 ASR 单测与 ASR×LLM 组合评测消费）。"""
    cases = load_voice_library(custom_dir=custom_dir, lang=lang, cache_path=cache_path)
    out = []
    for c in cases:
        if not c.get("enabled", True) or not c.get("recorded"):
            continue
        sc = c.get("scope", "both")
        if scope_filter is not None and sc not in scope_filter:
            continue
        wp = c.get("wav_path") or ""
        exp = (c.get("expected_text") or "").strip()
        if not wp or not os.path.isfile(wp) or not exp:
            continue
        try:
            arr = bench_mod.load_wav_tolerant(wp, max_sec=90.0)
        except Exception:
            continue
        out.append({
            "id": c["id"],
            "title": c["title"],
            "scope": sc,
            "category": "custom_voice",
            "is_field": False,   # 严格独立于内置 6 条实战工况，绝不互相污染
            "is_custom": True,
            "is_long": False,
            "label_zh": c["title"],
            "label_en": c["title"],
            "read_prompt": c.get("read_prompt") or "",
            "ref_text": exp,
            "expected_text": exp,
            "wav_path": wp,
            "samples": arr,
            "dur": len(arr) / float(SAMPLE_RATE),
        })
    return out
