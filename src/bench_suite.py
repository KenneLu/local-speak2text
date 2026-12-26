# -*- coding: utf-8 -*-
"""版本差分管理的离线程序化评测素材集与中英混读准确度/标点评分器。

设计目标：
  1. 零外网、零新增第三方依赖：利用 Windows 内置 System.Speech 离线语音库程序化生成
     16kHz 单声道 16-bit PCM 标准 WAV（约 6 条、35~45 秒，覆盖日常/中英混读/ITN/同音/标点/长句）；
  2. 版本差分管理：以内置 `resources/bench/manifest.json`（含 `suite_version` 与单条
     `id`/`version`/`category`/`speak_text`/`ref_text`）为权威清单，对比本地 `state.json`：
     - 本地 WAV 已存在且版本号、文本哈希与文件 SHA-256 一致 -> 直接跳过复用；
     - 新增或版本/文本变更 -> 仅差分重新生成该条用例；
     - 清单已移除的过期用例 -> 自动清理本地旧 `.wav`；
  3. 准确度与标点双维度评分：
     - 中英混读字/词编辑距离参考匹配度（中文按单字、英文/数字按词、统一大小写与全半角，不因标点波动扣字准）；
     - 独立标点完整度（区分无标点纯 CTC 与自带标点模型）；
     - 主从差异对比 span 与两档通俗推荐（「日常最跟手」「中文更精准」）。
"""
import difflib
import hashlib
import inspect
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import unicodedata
import wave

import numpy as np

from template.paths import APP_DIR, USER_DATA_DIR

SAMPLE_RATE = 16000
TARGET_RMS = 0.08
LEAD_SILENCE_SEC = 0.25
TRAIL_SILENCE_SEC = 0.35

# Windows 常见中文离线语音优先级（男/女声分别优选）
_FEMALE_ZH_PREF = ("yaoyao", "huihui", "xiaoxiao", "hanhan", "tracy")
_MALE_ZH_PREF = ("kangkang", "yunxi", "danny", "zhiwei")


def resolve_manifest_path():
    """定位内置 `resources/bench/manifest.json`（兼容冻结 _MEIPASS 与源码开发态）。"""
    candidates = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(Path(meipass) / "resources" / "bench" / "manifest.json")
    candidates.append(Path(APP_DIR) / "_internal" / "resources" / "bench" / "manifest.json")
    candidates.append(Path(APP_DIR) / "resources" / "bench" / "manifest.json")
    for cand in candidates:
        if cand.is_file():
            return cand
    return candidates[-1]


def default_suite_dir():
    """默认评测素材缓存目录（落于 USER_DATA_DIR 下，随隔离环境变量自动重定向）。"""
    return Path(USER_DATA_DIR) / "bench-suite"


def load_manifest(manifest_path=None):
    path = Path(manifest_path) if manifest_path is not None else resolve_manifest_path()
    with open(path, "r", encoding="utf-8-sig") as f:
        data = json.load(f)
    if not isinstance(data, dict) or not isinstance(data.get("cases"), list):
        raise ValueError(f"invalid bench manifest: {path}")
    return data


def _sha256_bytes(data):
    return hashlib.sha256(data).hexdigest().lower()


def _sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest().lower()


def _case_spec_hash(case):
    payload = json.dumps(
        {
            "id": case["id"],
            "version": case.get("version", 1),
            "gender": case.get("gender", "female"),
            "rate": case.get("rate", 0),
            "speak_text": case["speak_text"],
            "ref_text": case["ref_text"],
        },
        ensure_ascii=False,
        sort_keys=True,
    ).encode("utf-8")
    return _sha256_bytes(payload)


def _normalize_wav_file(wav_path):
    """对合成 WAV 统一规范化：去首尾过长空白 + 统一 RMS 音量 + 固定前后静音垫片。"""
    with wave.open(str(wav_path), "rb") as w:
        nch = w.getnchannels()
        sw = w.getsampwidth()
        sr = w.getframerate()
        raw = w.readframes(w.getnframes())
    if sr != SAMPLE_RATE or nch != 1 or sw != 2:
        raise ValueError(f"unexpected synth wav format: {sr}Hz {nch}ch {sw * 8}bit")
    samples = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    if samples.size == 0:
        raise ValueError("synthesized wav is empty")

    # 裁掉首尾极静默区，再补齐统一前后静音
    nz = np.flatnonzero(np.abs(samples) > 0.004)
    if nz.size > 0:
        lo = max(0, int(nz[0]) - 800)
        hi = min(samples.size, int(nz[-1]) + 800)
        samples = samples[lo:hi]

    rms = float(np.sqrt(np.mean(samples * samples)))
    if rms > 1e-6:
        gain = min(TARGET_RMS / rms, 8.0)
        samples = samples * gain
        peak = float(np.max(np.abs(samples)))
        if peak > 0.92:
            samples = samples * (0.92 / peak)

    lead = np.zeros(int(SAMPLE_RATE * LEAD_SILENCE_SEC), dtype=np.float32)
    trail = np.zeros(int(SAMPLE_RATE * TRAIL_SILENCE_SEC), dtype=np.float32)
    out = np.concatenate([lead, samples, trail])
    pcm = np.clip(np.round(out * 32767.0), -32768, 32767).astype(np.int16)

    tmp_path = Path(str(wav_path) + ".norm.tmp")
    try:
        with wave.open(str(tmp_path), "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(SAMPLE_RATE)
            wf.writeframes(pcm.tobytes())
        os.replace(tmp_path, wav_path)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
    return round(len(pcm) / SAMPLE_RATE, 2)


def _resolve_powershell_exe():
    sys_root = os.environ.get("SystemRoot") or r"C:\Windows"
    cand = os.path.join(sys_root, "System32", "WindowsPowerShell", "v1.0", "powershell.exe")
    return cand if os.path.isfile(cand) else "powershell.exe"


def _cleanup_synth_temps(jobs):
    for j in jobs or ():
        p = Path(str(j.get("out_path", "")) + ".synth.tmp")
        if p.exists():
            try:
                p.unlink()
            except OSError:
                pass


def _synthesize_batch_sapi(jobs, cancel_event=None):
    """一次启动 Windows PowerShell 批量调用内置 System.Speech 合成所需用例（零弹窗、零外网、支持取消与方括号路径）。

    jobs: list of {"out_path": str, "speak_text": str, "gender": "male"|"female", "rate": int}
    返回 {out_path: voice_name}；若中途被 cancel_event 取消则返回 {"__cancelled__": True}。
    """
    if not jobs:
        return {}
    if sys.platform != "win32":
        raise RuntimeError("System.Speech synthesis is only supported on Windows")
    if cancel_event is not None and cancel_event.is_set():
        return {"__cancelled__": True}

    ps_script = r"""
$ErrorActionPreference = 'Stop'
[Console]::InputEncoding = [System.Text.UTF8Encoding]::new($false)
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
Add-Type -AssemblyName System.Speech
$raw = [Console]::In.ReadToEnd()
$jobs = $raw | ConvertFrom-Json
if ($jobs -isnot [System.Array]) { $jobs = @($jobs) }

$s = New-Object System.Speech.Synthesis.SpeechSynthesizer
try {
    $voices = @($s.GetInstalledVoices() | Where-Object { $_.Enabled } | ForEach-Object { $_.VoiceInfo })
    $zhVoices = @($voices | Where-Object { $_.Culture.Name -like 'zh*' })

    function Pick-Voice([string]$gender) {
        $prefs = if ($gender -eq 'male') { @('kangkang','yunxi','danny','zhiwei') } else { @('yaoyao','huihui','xiaoxiao','hanhan','tracy') }
        foreach ($p in $prefs) {
            $hit = $zhVoices | Where-Object { $_.Name.ToLower().Contains($p) } | Select-Object -First 1
            if ($hit) { return $hit.Name }
        }
        if ($zhVoices.Count -gt 0) {
            $g = if ($gender -eq 'male') { 'Male' } else { 'Female' }
            $hit = $zhVoices | Where-Object { $_.Gender.ToString() -eq $g } | Select-Object -First 1
            if ($hit) { return $hit.Name }
            return $zhVoices[0].Name
        }
        if ($voices.Count -gt 0) { return $voices[0].Name }
        return ''
    }

    $fmt = New-Object System.Speech.AudioFormat.SpeechAudioFormatInfo(
        16000,
        [System.Speech.AudioFormat.AudioBitsPerSample]::Sixteen,
        [System.Speech.AudioFormat.AudioChannel]::Mono
    )
    $report = @{}
    foreach ($j in $jobs) {
        $vname = Pick-Voice $j.gender
        if ($vname) { $s.SelectVoice($vname) }
        $s.Rate = [int]$j.rate
        $dst = [string]$j.out_path
        $tmp = "$dst.synth.tmp"
        try {
            $s.SetOutputToWaveFile($tmp, $fmt)
            $s.Speak([string]$j.speak_text)
            $s.SetOutputToNull()
            if ([System.IO.File]::Exists($dst)) { [System.IO.File]::Delete($dst) }
            [System.IO.File]::Move($tmp, $dst)
            $report[$dst] = $vname
        } finally {
            try { $s.SetOutputToNull() } catch {}
            if ([System.IO.File]::Exists($tmp)) {
                try { [System.IO.File]::Delete($tmp) } catch {}
            }
        }
    }
    $report | ConvertTo-Json -Compress
} finally {
    $s.Dispose()
}
"""
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    payload = json.dumps(jobs, ensure_ascii=False).encode("utf-8")
    proc = subprocess.Popen(
        [_resolve_powershell_exe(), "-NoProfile", "-NonInteractive", "-Command", ps_script],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        creationflags=creationflags,
    )
    try:
        try:
            proc.stdin.write(payload)
            proc.stdin.close()
        except Exception:
            pass
        deadline = time.monotonic() + 120.0
        while proc.poll() is None:
            if cancel_event is not None and cancel_event.is_set():
                try:
                    proc.terminate()
                    proc.wait(timeout=3.0)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                _cleanup_synth_temps(jobs)
                return {"__cancelled__": True}
            if time.monotonic() > deadline:
                try:
                    proc.kill()
                except Exception:
                    pass
                _cleanup_synth_temps(jobs)
                raise RuntimeError("Windows System.Speech synthesis timed out after 120s")
            time.sleep(0.05)
        out_b = proc.stdout.read() if proc.stdout else b""
        err_b = proc.stderr.read() if proc.stderr else b""
        if proc.returncode != 0:
            err_s = (err_b or out_b).decode("utf-8", errors="replace").strip()[:300]
            raise RuntimeError("Windows System.Speech synthesis failed (rc=%d): %s" % (proc.returncode, err_s))
        out = out_b.decode("utf-8", errors="replace").strip()
        if not out:
            return {}
        try:
            return json.loads(out)
        except Exception:
            return {}
    finally:
        _cleanup_synth_temps(jobs)


def ensure_bench_suite(suite_dir=None, manifest_path=None, synthesizer=None, cancel_event=None):
    """按版本差异同步离线评测素材集（最新跳过、变更差分重生成、过期自动清理）。

    参数：
      suite_dir     缓存目录（默认 USER_DATA_DIR / 'bench-suite'）
      manifest_path 清单路径（默认内置 resources/bench/manifest.json）
      synthesizer   可选自定义批量合成函数（供单测注入，签名同 `_synthesize_batch_sapi`）
      cancel_event  可选 threading.Event，置位时中断并返回 cancelled

    返回：
      {
        "suite_version": str,
        "suite_dir": str,
        "reused": [id...],
        "generated": [id...],
        "pruned": [id...],
        "cases": [ {case fields..., "wav_path": str, "duration_sec": float, "sha256": str, "voice": str} ],
        "total_sec": float,
      }
    """
    manifest = load_manifest(manifest_path)
    suite_ver = str(manifest.get("suite_version", "1.0.0"))
    sdir = Path(suite_dir) if suite_dir is not None else default_suite_dir()
    sdir.mkdir(parents=True, exist_ok=True)
    # 入口清扫历史异常中断遗留的临时文件
    for stale_tmp in list(sdir.glob("*.tmp")):
        try:
            stale_tmp.unlink()
        except OSError:
            pass
    state_path = sdir / "state.json"

    old_state = {}
    if state_path.is_file():
        try:
            loaded = json.loads(state_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict) and isinstance(loaded.get("cases"), dict):
                old_state = loaded["cases"]
        except Exception:
            old_state = {}

    manifest_cases = manifest["cases"]
    manifest_ids = {c["id"] for c in manifest_cases}

    # 1. 清理已从清单移除的过期用例
    pruned = []
    for old_id in sorted(set(old_state.keys()) - manifest_ids):
        old_wav = sdir / f"{old_id}.wav"
        if old_wav.exists():
            try:
                old_wav.unlink()
            except OSError:
                pass
        pruned.append(old_id)
    for p in list(sdir.glob("*.wav")):
        if p.stem not in manifest_ids:
            try:
                p.unlink()
            except OSError:
                pass
            if p.stem not in pruned:
                pruned.append(p.stem)

    # 2. 判定哪些用例可跳过复用，哪些需要差分重新生成
    reused = []
    to_generate = []
    case_records = {}

    for c in manifest_cases:
        if cancel_event is not None and cancel_event.is_set():
            return {"cancelled": True}
        cid = c["id"]
        wav_path = sdir / f"{cid}.wav"
        spec_hash = _case_spec_hash(c)
        prev = old_state.get(cid)
        if (
            isinstance(prev, dict)
            and wav_path.is_file()
            and prev.get("version") == c.get("version", 1)
            and prev.get("spec_hash") == spec_hash
            and prev.get("wav_sha256")
            and _sha256_file(wav_path) == prev.get("wav_sha256")
        ):
            reused.append(cid)
            case_records[cid] = {
                **c,
                "wav_path": str(wav_path),
                "duration_sec": float(prev.get("duration_sec", 0.0)),
                "sha256": prev["wav_sha256"],
                "voice": prev.get("voice", ""),
            }
        else:
            to_generate.append((c, wav_path, spec_hash))

    # 3. 仅对缺失或变更用例执行差分合成
    generated = []
    if to_generate:
        if cancel_event is not None and cancel_event.is_set():
            return {"cancelled": True}
        jobs = [
            {
                "id": c["id"],
                "out_path": str(wp),
                "speak_text": c["speak_text"],
                "gender": c.get("gender", "female"),
                "rate": int(c.get("rate", 0)),
            }
            for c, wp, _sh in to_generate
        ]
        synth_fn = synthesizer if synthesizer is not None else _synthesize_batch_sapi
        try:
            sig = inspect.signature(synth_fn)
            accepts_cancel = "cancel_event" in sig.parameters
        except Exception:
            accepts_cancel = False
        voices_used = (synth_fn(jobs, cancel_event=cancel_event) if accepts_cancel else synth_fn(jobs)) or {}
        if voices_used.get("__cancelled__") or (cancel_event is not None and cancel_event.is_set()):
            return {"cancelled": True}
        for c, wp, spec_hash in to_generate:
            if cancel_event is not None and cancel_event.is_set():
                return {"cancelled": True}
            dur = _normalize_wav_file(wp)
            sha = _sha256_file(wp)
            cid = c["id"]
            generated.append(cid)
            case_records[cid] = {
                **c,
                "wav_path": str(wp),
                "duration_sec": dur,
                "sha256": sha,
                "voice": voices_used.get(str(wp), ""),
            }

    # 4. 原子更新 state.json（无变动且 state 已存在时不重写磁盘）
    new_state = {
        "suite_version": suite_ver,
        "cases": {
            c["id"]: {
                "version": c.get("version", 1),
                "category": c.get("category", ""),
                "spec_hash": _case_spec_hash(c),
                "wav_sha256": case_records[c["id"]]["sha256"],
                "duration_sec": case_records[c["id"]]["duration_sec"],
                "voice": case_records[c["id"]]["voice"],
            }
            for c in manifest_cases
        },
    }
    if generated or pruned or not state_path.is_file():
        tmp_state = sdir / "state.json.tmp"
        try:
            tmp_state.write_text(json.dumps(new_state, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp_state, state_path)
        finally:
            if tmp_state.exists():
                try:
                    tmp_state.unlink()
                except OSError:
                    pass

    ordered = [case_records[c["id"]] for c in manifest_cases]
    total_sec = round(sum(c["duration_sec"] for c in ordered), 2)
    return {
        "suite_version": suite_ver,
        "suite_dir": str(sdir),
        "reused": reused,
        "generated": generated,
        "pruned": pruned,
        "cases": ordered,
        "total_sec": total_sec,
    }


# ---------- 中英混读字/词编辑距离参考匹配度与独立标点完整度 ----------

_PUNCT_BUCKETS = {
    ",": ",", "，": ",", "、": ",", ";": ",", "；": ",", ":": ",", "：": ",",
    ".": ".", "。": ".",
    "?": "?", "？": "?",
    "!": "!", "！": "!",
}

_TOKEN_RE = re.compile(r"[a-z0-9]+|[\u4e00-\u9fff\u3400-\u4dbf]")


def tokenize_mixed(text):
    """将中英混读文本规范化为评分词元序列：中文按单字、英文/数字按词、统一小写与 NFKC 全半角。"""
    norm = unicodedata.normalize("NFKC", text or "").lower()
    return _TOKEN_RE.findall(norm)


def extract_punct_buckets(text):
    """提取规范化标点序列（用于独立度量标点完整度，不含空格/引号）。"""
    out = []
    for ch in text or "":
        b = _PUNCT_BUCKETS.get(ch)
        if b is not None:
            out.append(b)
    return out


def levenshtein_distance(seq_a, seq_b):
    """标准动态规划 Levenshtein 编辑距离（O(min(m, n)) 空间）。"""
    if seq_a == seq_b:
        return 0
    la, lb = len(seq_a), len(seq_b)
    if la == 0:
        return lb
    if lb == 0:
        return la
    if lb > la:
        seq_a, seq_b = seq_b, seq_a
        la, lb = lb, la
    prev = list(range(lb + 1))
    for i in range(1, la + 1):
        cur = [i] + [0] * lb
        ai = seq_a[i - 1]
        for j in range(1, lb + 1):
            cost = 0 if ai == seq_b[j - 1] else 1
            cur[j] = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + cost)
        prev = cur
    return prev[lb]


def score_transcript(reference, hypothesis):
    """计算单条用例的中英混读参考匹配度与独立标点完整度（均返回 0.0~100.0）。"""
    ref_toks = tokenize_mixed(reference)
    hyp_toks = tokenize_mixed(hypothesis)
    denom = max(len(ref_toks), len(hyp_toks), 1)
    if not ref_toks and not hyp_toks:
        acc = 100.0
        dist = 0
    elif not hyp_toks:
        acc = 0.0
        dist = len(ref_toks)
    else:
        dist = levenshtein_distance(ref_toks, hyp_toks)
        acc = max(0.0, (1.0 - dist / denom) * 100.0)

    ref_p = extract_punct_buckets(reference)
    hyp_p = extract_punct_buckets(hypothesis)
    if not ref_p:
        punct = 100.0
    elif not hyp_p:
        punct = 0.0
    else:
        punct = difflib.SequenceMatcher(None, ref_p, hyp_p).ratio() * 100.0

    return {
        "accuracy_pct": round(acc, 1),
        "punct_pct": round(punct, 1),
        "edit_distance": dist,
        "ref_tokens": len(ref_toks),
        "hyp_tokens": len(hyp_toks),
        "punct_ref": len(ref_p),
        "punct_hyp": len(hyp_p),
    }


def diff_transcript_spans(reference, hypothesis):
    """生成用于结果窗主从差异对比的高亮片段列表。

    返回 `(ref_spans, hyp_spans)`，每个元素为 `(tag, text)`，`tag ∈ {"equal", "diff"}`。
    """
    a = reference or ""
    b = hypothesis or ""
    sm = difflib.SequenceMatcher(None, a, b)
    ref_spans = []
    hyp_spans = []
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            if i2 > i1:
                ref_spans.append(("equal", a[i1:i2]))
            if j2 > j1:
                hyp_spans.append(("equal", b[j1:j2]))
        elif tag == "replace":
            if i2 > i1:
                ref_spans.append(("diff", a[i1:i2]))
            if j2 > j1:
                hyp_spans.append(("diff", b[j1:j2]))
        elif tag == "delete":
            if i2 > i1:
                ref_spans.append(("diff", a[i1:i2]))
        elif tag == "insert":
            if j2 > j1:
                hyp_spans.append(("diff", b[j1:j2]))
    return ref_spans, hyp_spans


def speed_tier_key(rtf, ok=True):
    """把 RTF 映射为通俗速度档位 i18n 键名。"""
    if not ok:
        return "bench_speed_fail"
    if rtf < 0.10:
        return "bench_speed_instant"
    if rtf < 0.30:
        return "bench_speed_fast"
    if rtf < 0.70:
        return "bench_speed_usable"
    if rtf < 1.00:
        return "bench_speed_slow"
    return "bench_speed_too_slow"


def pick_recommendations(results):
    """基于速度与准确度给出两档通俗推荐：`reco_fast`（日常最跟手）与 `reco_accurate`（识别更精准）。"""
    def _acc(r):
        v = r.get("accuracy_pct")
        return None if v is None else float(v)

    def _pnc(r):
        v = r.get("punct_pct")
        return 0.0 if v is None else float(v)

    usable = []
    for r in results:
        if not r.get("ok") or float(r.get("rtf_long", 99.0)) >= 1.0:
            continue
        acc = _acc(r)
        # 剔除匹配度低于 50% 的残废/乱码模型，绝不兜底推荐失效模型
        if acc is not None and acc < 50.0:
            continue
        usable.append(r)

    if not usable:
        return {"reco_fast": "", "reco_accurate": "", "reco": ""}

    # 日常最跟手：优先准确度达标（>= 65%）且长音频 RTF 最小
    fast_pool = [r for r in usable if (_acc(r) is None or _acc(r) >= 65.0)] or usable
    reco_fast = min(
        fast_pool,
        key=lambda r: (float(r.get("rtf_long", 99.0)), -(_acc(r) or 0.0)),
    )["name"]

    # 识别更精准：综合参考匹配度 (85%) + 标点完整度 (15%) 最高（平局取更快的）
    reco_accurate = max(
        usable,
        key=lambda r: (
            (_acc(r) or 0.0) * 0.85 + _pnc(r) * 0.15,
            -float(r.get("rtf_long", 99.0)),
        ),
    )["name"]

    return {
        "reco_fast": reco_fast,
        "reco_accurate": reco_accurate,
        "reco": reco_fast,
    }


def estimate_model_seconds(model_type, total_audio_sec):
    """按模型架构给出首次测速前的粗估耗时（秒），供进度窗首步 ETA 显示。"""
    # 经验初估（纯 CPU 基准加载 + 解码粗估，首条用例跑完后立即切为实测滚动估算）
    load_est = {
        "sense_voice": 1.8,
        "zipformer": 1.8,
        "paraformer": 2.2,
        "fire_red_asr_ctc": 3.5,
        "fire_red_asr": 4.2,
        "qwen3_asr": 4.5,
        "funasr_nano": 6.0,
    }.get(model_type, 3.5)
    rtf_est = {
        "sense_voice": 0.04,
        "zipformer": 0.08,
        "paraformer": 0.08,
        "fire_red_asr_ctc": 0.12,
        "qwen3_asr": 0.22,
        "funasr_nano": 0.30,
        "fire_red_asr": 0.50,
    }.get(model_type, 0.20)
    return load_est + max(1.0, float(total_audio_sec)) * rtf_est
