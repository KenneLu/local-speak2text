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


def resolve_hotword_manifest_path():
    """定位内置 `resources/bench/hotword_manifest.json`（兼容冻结 _MEIPASS 与源码开发态）。"""
    candidates = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(Path(meipass) / "resources" / "bench" / "hotword_manifest.json")
    candidates.append(Path(APP_DIR) / "_internal" / "resources" / "bench" / "hotword_manifest.json")
    candidates.append(Path(APP_DIR) / "resources" / "bench" / "hotword_manifest.json")
    for cand in candidates:
        if cand.is_file():
            return cand
    return candidates[-1]


def default_suite_dir():
    """默认评测素材缓存目录（落于 USER_DATA_DIR 下，随隔离环境变量自动重定向）。"""
    return Path(USER_DATA_DIR) / "bench-suite"


def default_hotword_suite_dir():
    """默认模拟热词专项评测素材缓存目录（与常规实战集物理隔离）。"""
    return Path(USER_DATA_DIR) / "bench-suite-hotwords"


def load_hotword_manifest(manifest_path=None):
    path = Path(manifest_path) if manifest_path is not None else resolve_hotword_manifest_path()
    return load_manifest(path)


def ensure_hotword_suite(suite_dir=None, manifest_path=None, synthesizer=None, cancel_event=None):
    """按版本差异同步离线模拟热词专项评测音频集（4 条跨行业 16 词，零外网、自动复用）。"""
    sdir = Path(suite_dir) if suite_dir is not None else default_hotword_suite_dir()
    mpath = Path(manifest_path) if manifest_path is not None else resolve_hotword_manifest_path()
    return ensure_bench_suite(
        suite_dir=sdir,
        manifest_path=mpath,
        synthesizer=synthesizer,
        cancel_event=cancel_event,
    )


def default_custom_bench_dir():
    """本地个人真声自定义评测目录（纯本地、绝不入库，随 USER_DATA_DIR 自动隔离）。"""
    return Path(USER_DATA_DIR) / "custom-bench"


def load_wav_tolerant(path, target_sr=SAMPLE_RATE, max_sec=90.0):
    """宽容读取 WAV（支持 8k~48k、单/多声道 16-bit PCM，自动混单声道并线性重采样至 16kHz float32）。"""
    with wave.open(str(path), "rb") as w:
        nch = w.getnchannels()
        sw = w.getsampwidth()
        sr = w.getframerate()
        nframes = w.getnframes()
        if sw != 2 or nch < 1 or sr < 8000 or sr > 48000 or nframes <= 0:
            raise ValueError(f"unsupported wav ({Path(path).name}): sr={sr} ch={nch} sw={sw} frames={nframes}")
        dur = nframes / float(sr)
        if dur > float(max_sec):
            raise ValueError(f"wav too long ({dur:.1f}s > {max_sec:.0f}s): {Path(path).name}")
        raw = w.readframes(nframes)
    arr = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    if nch > 1:
        arr = arr.reshape(-1, nch).mean(axis=1).astype(np.float32)
    if sr != target_sr:
        new_len = max(1, int(round(len(arr) * float(target_sr) / float(sr))))
        x_old = np.linspace(0.0, 1.0, len(arr), dtype=np.float64)
        x_new = np.linspace(0.0, 1.0, new_len, dtype=np.float64)
        arr = np.interp(x_new, x_old, arr).astype(np.float32)
    if arr.size == 0 or not np.all(np.isfinite(arr)):
        raise ValueError(f"invalid wav samples: {Path(path).name}")
    return arr


def load_custom_bench_cases(custom_dir=None, max_cases=20):
    """扫描本地个人真声评测目录，配对 `*.wav` 与同名 `*.txt`（坏文件/超长/缺文本静默跳过，上限 20 条）。"""
    cdir = Path(custom_dir) if custom_dir is not None else default_custom_bench_dir()
    if not cdir.is_dir():
        return []
    out = []
    idx = 0
    for wp in sorted(cdir.glob("*.wav"), key=lambda p: p.name.lower()):
        if len(out) >= int(max_cases):
            break
        tp = wp.with_suffix(".txt")
        if not tp.is_file():
            continue
        try:
            ref = tp.read_text(encoding="utf-8-sig").strip()
            if not ref:
                continue
            arr = load_wav_tolerant(wp)
        except Exception:
            continue
        idx += 1
        out.append({
            "id": "custom_%02d_%s" % (idx, wp.stem[:24]),
            "category": "custom_voice",
            "is_field": True,
            "is_custom": True,
            "is_long": False,
            "label_zh": "本人真声 #%d" % idx,
            "label_en": "My Voice #%d" % idx,
            "ref_text": ref,
            "wav_path": str(wp),
            "samples": arr,
            "dur": len(arr) / float(SAMPLE_RATE),
        })
    return out


def count_custom_bench_samples(custom_dir=None):
    return len(load_custom_bench_cases(custom_dir=custom_dir))


def save_custom_bench_sample(samples, ref_text, custom_dir=None):
    """原子保存一条个人真声样本（16kHz 单声道 16-bit WAV + UTF-8 参考文本）到纯本地 custom-bench 目录。"""
    ref = (ref_text or "").strip()
    if not ref:
        raise ValueError("reference text is empty")
    arr = np.asarray(samples, dtype=np.float32).reshape(-1)
    if arr.size < int(SAMPLE_RATE * 0.4):
        raise ValueError("recording too short (<0.4s)")
    if not np.all(np.isfinite(arr)):
        arr = np.nan_to_num(arr, nan=0.0, posinf=0.0, neginf=0.0)
    cdir = Path(custom_dir) if custom_dir is not None else default_custom_bench_dir()
    cdir.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d_%H%M%S")
    base_stem = "my_voice_%s_%03d" % (stamp, int(time.monotonic() * 1000) % 1000)
    stem = base_stem
    seq = 1
    while (cdir / (stem + ".wav")).exists() or (cdir / (stem + ".txt")).exists():
        stem = "%s_%d" % (base_stem, seq)
        seq += 1
    wp = cdir / (stem + ".wav")
    tp = cdir / (stem + ".txt")
    tmp_w = cdir / (stem + ".wav.tmp")
    tmp_t = cdir / (stem + ".txt.tmp")
    pcm = np.clip(np.round(arr * 32767.0), -32768, 32767).astype(np.int16)
    try:
        with wave.open(str(tmp_w), "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(SAMPLE_RATE)
            wf.writeframes(pcm.tobytes())
        tmp_t.write_text(ref + "\n", encoding="utf-8")
        os.replace(tmp_w, wp)
        os.replace(tmp_t, tp)
    finally:
        for p in (tmp_w, tmp_t):
            if p.exists():
                try:
                    p.unlink()
                except OSError:
                    pass
    return str(wp), round(len(pcm) / float(SAMPLE_RATE), 2)


def clear_custom_bench_samples(custom_dir=None):
    """一键彻底删除本地 custom-bench 目录内全部真声样本（.wav 与 .txt）。"""
    cdir = Path(custom_dir) if custom_dir is not None else default_custom_bench_dir()
    if not cdir.is_dir():
        return 0
    removed = 0
    for p in list(cdir.glob("*.wav")) + list(cdir.glob("*.txt")) + list(cdir.glob("*.tmp")):
        try:
            p.unlink()
            if p.suffix.lower() == ".wav":
                removed += 1
        except OSError:
            pass
    return removed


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
            "segments": case.get("segments") or None,
            "profile": case.get("profile") or {"kind": "clean"},
            "speak_text": case["speak_text"],
            "ref_text": case["ref_text"],
            "hotwords": case.get("hotwords") or None,
            "targets": case.get("targets") or None,
        },
        ensure_ascii=False,
        sort_keys=True,
    ).encode("utf-8")
    return _sha256_bytes(payload)


def _make_office_noise(n, rng):
    """纯 NumPy FFT 生成带低中频滚降的办公空调/风扇粉噪（零 scipy 依赖，RMS 归一化为 1.0）。"""
    if n <= 0:
        return np.zeros(0, dtype=np.float32)
    w = rng.standard_normal(n).astype(np.float64)
    spec = np.fft.rfft(w)
    freqs = np.fft.rfftfreq(n, d=1.0 / SAMPLE_RATE)
    # 模拟办公室风扇/空调低频轰鸣 + 轻度高频空气底噪
    shape = 1.0 / np.power(freqs + 45.0, 0.72)
    shape[0] = 0.0
    colored = np.fft.irfft(spec * shape, n=n).astype(np.float32)
    rms = float(np.sqrt(np.mean(colored * colored)))
    if rms > 1e-8:
        colored = colored / rms
    return colored


def _apply_lowpass_tilt(samples, cutoff_hz):
    """平滑一阶频谱滚降（非陡峭砖墙截断，自然削弱高频辅音模拟气声/近讲衰减）。"""
    n = len(samples)
    if n <= 1 or not cutoff_hz or cutoff_hz <= 0:
        return samples
    spec = np.fft.rfft(samples.astype(np.float64))
    freqs = np.fft.rfftfreq(n, d=1.0 / SAMPLE_RATE)
    filt = 1.0 / np.sqrt(1.0 + np.square(freqs / float(cutoff_hz)))
    return np.fft.irfft(spec * filt, n=n).astype(np.float32)


def _apply_acoustic_profile(samples, profile):
    """在标准 RMS 归一化之后施加确定性办公声学退化（不再拉回 0.08，真实复刻小声/底噪/气泡音/房间反射）。"""
    if not isinstance(profile, dict):
        return samples
    kind = str(profile.get("kind") or "clean").strip().lower()
    if kind == "clean" or len(samples) == 0:
        return samples

    rng = np.random.default_rng(int(profile.get("seed", 2026)))
    x = np.asarray(samples, dtype=np.float32).copy()
    n = len(x)
    active_mask = np.abs(x) > 0.004
    speech_rms = float(np.sqrt(np.mean(x[active_mask] ** 2))) if np.any(active_mask) else float(np.sqrt(np.mean(x ** 2)))
    speech_rms = max(speech_rms, 1e-5)

    if kind == "quiet_noise":
        lp_hz = float(profile.get("lp_cutoff_hz", 1700.0))
        target_rms = float(profile.get("target_rms", 0.020))
        snr_db = float(profile.get("snr_db", 3.0))
        y = _apply_lowpass_tilt(x, lp_hz) if lp_hz > 0 else x
        y_rms = max(float(np.sqrt(np.mean(y[active_mask] ** 2))) if np.any(active_mask) else speech_rms, 1e-5)
        y = y * (target_rms / y_rms)
        noise_rms = target_rms / (10.0 ** (snr_db / 20.0))
        # 稳态空调粉噪 + 非稳态办公人声频段起伏底噪（更贴近真实工位声学环境）
        office = _make_office_noise(n, rng)
        t = np.arange(n, dtype=np.float64) / float(SAMPLE_RATE)
        env_mod = (0.75 + 0.35 * np.sin(2.0 * np.pi * 1.3 * t + 0.5) + 0.20 * np.sin(2.0 * np.pi * 3.7 * t)).astype(np.float32)
        babble = _apply_lowpass_tilt(rng.standard_normal(n).astype(np.float32), 1800.0)
        b_rms = max(float(np.sqrt(np.mean(babble * babble))), 1e-6)
        babble = (babble / b_rms) * env_mod
        mix_n = 0.65 * office + 0.55 * babble
        mix_rms = max(float(np.sqrt(np.mean(mix_n * mix_n))), 1e-6)
        out = y + (mix_n / mix_rms) * noise_rms
    elif kind == "vocal_fry":
        lp_hz = float(profile.get("lp_cutoff_hz", 1650.0))
        mod_hz = float(profile.get("mod_hz", 44.0))
        mod_depth = max(0.0, min(0.7, float(profile.get("mod_depth", 0.45))))
        breath_mix = max(0.0, min(0.6, float(profile.get("breath_mix", 0.22))))
        breath_snr_db = float(profile.get("breath_snr_db", 6.0))
        target_rms = float(profile.get("target_rms", 0.022))
        # 1) 双级高频滚降（模拟耳麦近讲闷声 + 气声/气泡音辅音高频衰减）
        y = _apply_lowpass_tilt(_apply_lowpass_tilt(x, lp_hz), lp_hz * 1.45)
        # 2) 不规则亚谐波声门脉冲抖动（模拟气泡音发声周期不稳）
        t = np.arange(n, dtype=np.float64) / float(SAMPLE_RATE)
        jitter = 6.0 * np.sin(2.0 * np.pi * 3.1 * t) + 2.8 * np.cos(2.0 * np.pi * 7.3 * t)
        phase = 2.0 * np.pi * (mod_hz * t + np.cumsum(jitter) / float(SAMPLE_RATE))
        env = (1.0 - mod_depth * (0.5 - 0.5 * np.sin(phase))).astype(np.float32)
        y = y * env
        # 3) 与语音包络相关的气声湍流摩擦（复刻轻声气声取代清脆谐波的实战特征）
        if breath_mix > 0.0:
            win = 160
            sq = np.convolve(x * x, np.ones(win, dtype=np.float32) / float(win), mode="same")
            sp_env = np.sqrt(np.maximum(sq, 0.0))
            turb = _apply_lowpass_tilt(rng.standard_normal(n).astype(np.float32), 2600.0)
            t_rms = max(float(np.sqrt(np.mean(turb * turb))), 1e-6)
            y = (1.0 - breath_mix * 0.45) * y + (breath_mix * sp_env * (turb / t_rms) * 1.3)
        # 4) 重新对齐有声段至轻声目标 RMS，再叠办公空调底噪
        ymask = np.abs(y) > 0.002
        y_rms = float(np.sqrt(np.mean(y[ymask] ** 2))) if np.any(ymask) else max(float(np.sqrt(np.mean(y ** 2))), 1e-5)
        y = y * (target_rms / max(y_rms, 1e-5))
        breath_rms = target_rms / (10.0 ** (breath_snr_db / 20.0))
        out = y + _make_office_noise(n, rng) * breath_rms
    elif kind == "fast_room":
        lp_hz = float(profile.get("lp_cutoff_hz", 1750.0))
        decay = max(0.0, min(0.6, float(profile.get("reverb_decay", 0.42))))
        target_rms = float(profile.get("target_rms", 0.035))
        snr_db = float(profile.get("snr_db", 5.5))
        y = _apply_lowpass_tilt(x, lp_hz) if lp_hz > 0 else x.copy()
        # 办公室桌面/墙面多拍早反射（压测快语速连读拖尾）
        rev = y.copy()
        for delay_ms, gain in ((22, 0.34), (47, 0.24), (79, 0.16), (118, 0.10), (165, 0.06)):
            d = int(SAMPLE_RATE * delay_ms / 1000.0)
            if 0 < d < n:
                rev[d:] += y[:-d] * (gain * (decay / 0.34))
        y_rms = max(float(np.sqrt(np.mean(rev[active_mask] ** 2))) if np.any(active_mask) else speech_rms, 1e-5)
        rev = rev * (target_rms / y_rms)
        noise_rms = target_rms / (10.0 ** (snr_db / 20.0))
        out = rev + _make_office_noise(n, rng) * noise_rms
    else:
        return samples

    return np.clip(out, -0.98, 0.98).astype(np.float32, copy=False)


def _normalize_wav_file(wav_path, profile=None):
    """对合成 WAV 统一规范化：去首尾过长空白 + 统一 RMS 音量 + 固定前后静音垫片 + 可选实战声学退化。"""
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
    if profile:
        out = _apply_acoustic_profile(out, profile)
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

    # 3. 仅对缺失或变更用例执行差分合成（支持多段不同语速+精确停顿拼接）
    generated = []
    if to_generate:
        if cancel_event is not None and cancel_event.is_set():
            return {"cancelled": True}
        jobs = []
        seg_bundles = {}
        for c, wp, _sh in to_generate:
            segs = c.get("segments")
            if isinstance(segs, list) and segs:
                part_meta = []
                for s_idx, seg in enumerate(segs):
                    p_wav = Path(str(wp) + f".seg{s_idx}.tmp")
                    jobs.append({
                        "id": f"{c['id']}_seg{s_idx}",
                        "out_path": str(p_wav),
                        "speak_text": seg["text"],
                        "gender": c.get("gender", "female"),
                        "rate": int(seg.get("rate", c.get("rate", 0))),
                    })
                    part_meta.append((p_wav, int(seg.get("pause_ms", 0))))
                seg_bundles[c["id"]] = (wp, part_meta)
            else:
                jobs.append({
                    "id": c["id"],
                    "out_path": str(wp),
                    "speak_text": c["speak_text"],
                    "gender": c.get("gender", "female"),
                    "rate": int(c.get("rate", 0)),
                })
        synth_fn = synthesizer if synthesizer is not None else _synthesize_batch_sapi
        try:
            sig = inspect.signature(synth_fn)
            accepts_cancel = "cancel_event" in sig.parameters
        except Exception:
            accepts_cancel = False
        voices_used = (synth_fn(jobs, cancel_event=cancel_event) if accepts_cancel else synth_fn(jobs)) or {}
        if voices_used.get("__cancelled__") or (cancel_event is not None and cancel_event.is_set()):
            for _wp, pmeta in seg_bundles.values():
                for pw, _pm in pmeta:
                    try:
                        pw.unlink(missing_ok=True)
                    except OSError:
                        pass
            return {"cancelled": True}
        try:
            for c, wp, spec_hash in to_generate:
                if cancel_event is not None and cancel_event.is_set():
                    return {"cancelled": True}
                cid = c["id"]
                voice_name = voices_used.get(str(wp), "")
                if cid in seg_bundles:
                    _dst, pmeta = seg_bundles[cid]
                    pieces = []
                    for pw, pause_ms in pmeta:
                        if not voice_name:
                            voice_name = voices_used.get(str(pw), "")
                        with wave.open(str(pw), "rb") as w_in:
                            raw_p = w_in.readframes(w_in.getnframes())
                        arr_p = np.frombuffer(raw_p, dtype=np.int16).astype(np.float32) / 32768.0
                        nz_p = np.flatnonzero(np.abs(arr_p) > 0.004)
                        if nz_p.size > 0:
                            lo_p = max(0, int(nz_p[0]) - 400)
                            hi_p = min(arr_p.size, int(nz_p[-1]) + 400)
                            arr_p = arr_p[lo_p:hi_p]
                        pieces.append(arr_p)
                        if pause_ms > 0:
                            pieces.append(np.zeros(int(SAMPLE_RATE * pause_ms / 1000.0), dtype=np.float32))
                    joined = np.concatenate(pieces) if pieces else np.zeros(1600, dtype=np.float32)
                    pcm_j = np.clip(np.round(joined * 32767.0), -32768, 32767).astype(np.int16)
                    tmp_j = Path(str(wp) + ".join.tmp")
                    try:
                        with wave.open(str(tmp_j), "wb") as wf:
                            wf.setnchannels(1)
                            wf.setsampwidth(2)
                            wf.setframerate(SAMPLE_RATE)
                            wf.writeframes(pcm_j.tobytes())
                        os.replace(tmp_j, wp)
                    finally:
                        try:
                            tmp_j.unlink(missing_ok=True)
                        except OSError:
                            pass
                dur = _normalize_wav_file(wp, profile=c.get("profile"))
                sha = _sha256_file(wp)
                generated.append(cid)
                case_records[cid] = {
                    **c,
                    "wav_path": str(wp),
                    "duration_sec": dur,
                    "sha256": sha,
                    "voice": voice_name,
                }
        finally:
            for _wp, pmeta in seg_bundles.values():
                for pw, _pm in pmeta:
                    try:
                        pw.unlink(missing_ok=True)
                    except OSError:
                        pass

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
_CN_DIGIT = {"零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
_CN_UNIT = {"十": 10, "百": 100, "千": 1000, "万": 10000}
_CN_NUM_SEQ_RE = re.compile(r"(?:百分之)?[零〇一二两三四五六七八九十百千万]+(?:点[零〇一二三四五六七八九]+)?")


def _cn_int_to_str(s):
    """将中文数字（逐字年份如 二零二六 或位值数如 三千八百 / 十二 / 二十）规整为阿拉伯数字字符串。"""
    if not s:
        return s
    # 含单位字符按位值求值；纯数字串按逐位直转（如 二零二六 -> 2026）
    if not any(ch in _CN_UNIT for ch in s):
        if len(s) >= 2:
            return "".join(str(_CN_DIGIT[c]) for c in s)
        return str(_CN_DIGIT[s])
    total = 0
    section = 0
    num = 0
    for ch in s:
        if ch in _CN_DIGIT:
            num = _CN_DIGIT[ch]
        elif ch == "万":
            section = (section + num) if (section or num) else 1
            total += section * 10000
            section = 0
            num = 0
        else:
            unit = _CN_UNIT[ch]
            if num == 0 and unit == 10 and section == 0 and total == 0:
                num = 1
            section += num * unit
            num = 0
    return str(total + section + num)


def _normalize_numerals_for_wer(text):
    """双向对称规整中文数字与百分数（ref 与 hyp 同步变换，消除无 ITN 模型在数字用例上被误扣 9% 的偏心）。"""
    s = unicodedata.normalize("NFKC", text or "").lower()
    # 把阿拉伯小数点与百分号也规整成一致词元格式
    s = re.sub(r"(\d+)\.(\d+)", r"\1点\2", s)
    s = re.sub(r"(\d+(?:点\d+)?)%", r"百分之\1", s)

    def _repl(m):
        raw = m.group(0)
        is_pct = raw.startswith("百分之")
        body = raw[3:] if is_pct else raw
        # 避免把「万一/一般/十全/百分百」等常见非数值成语误拆，仅处理纯数字/含单位且至少有数字语境
        if body in ("一", "二", "两", "三", "四", "五", "六", "七", "八", "九", "十", "百", "千", "万") and not is_pct:
            # 单字在前后对称转换同样一致：统一转阿拉伯数字（如 3点半 == 三点半、第1点 == 第一点）
            if body in _CN_DIGIT:
                return str(_CN_DIGIT[body])
            if body == "十":
                return "10"
            return raw
        if "点" in body:
            int_p, dec_p = body.split("点", 1)
            int_s = _cn_int_to_str(int_p) if int_p else "0"
            dec_s = "".join(str(_CN_DIGIT[c]) for c in dec_p if c in _CN_DIGIT)
            val = f"{int_s}点{dec_s}" if dec_s else int_s
        else:
            val = _cn_int_to_str(body)
        return ("百分之" + val) if is_pct else val

    return _CN_NUM_SEQ_RE.sub(_repl, s)


def tokenize_mixed(text):
    """将中英混读文本规范化为评分词元序列：中文按单字、英文/数字按词、统一大小写、全半角与中阿数字等价。"""
    norm = _normalize_numerals_for_wer(text)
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


def score_hotword_hits(targets, hypothesis):
    """评估单条识别文本中目标热词的命中率（大小写/全半角/空格与连字符容错，英文词严守字母边界）。"""
    clean_targets = [str(t).strip() for t in (targets or ()) if str(t).strip()]
    if not clean_targets:
        return {"hits": 0, "total": 0, "recall_pct": 0.0, "matched": [], "missed": []}
    hyp_norm = unicodedata.normalize("NFKC", hypothesis or "").lower()
    hyp_compact = re.sub(r"[\s\-_]+", "", hyp_norm)

    matched = []
    missed = []
    for tgt in clean_targets:
        t_norm = unicodedata.normalize("NFKC", tgt).lower().strip()
        t_compact = re.sub(r"[\s\-_]+", "", t_norm)
        is_ascii_word = bool(re.fullmatch(r"[a-z0-9]+", t_compact))
        hit = False
        if is_ascii_word:
            # 允许连字符或空格变体（如 sherpa onnx / sherpa-onnx / Fast API），但避免短词误命中其他英文词子串
            pat_exact = r"(?<![a-z0-9])" + re.escape(t_norm) + r"(?![a-z0-9])"
            if re.search(pat_exact, hyp_norm):
                hit = True
            else:
                # 将多段词（如 FastAPI / sherpa-onnx）拆为允许空格/连字符连接的匹配
                parts = [p for p in re.split(r"[\s\-_]+", t_norm) if p]
                pat_flex = r"(?<![a-z0-9])" + r"[\s\-_]*".join(re.escape(p) for p in parts) + r"(?![a-z0-9])"
                if re.search(pat_flex, hyp_norm):
                    hit = True
                elif len(t_compact) >= 5 and t_compact in hyp_compact:
                    hit = True
        else:
            if t_compact and t_compact in hyp_compact:
                hit = True
        if hit:
            matched.append(tgt)
        else:
            missed.append(tgt)
    total = len(clean_targets)
    hits = len(matched)
    return {
        "hits": hits,
        "total": total,
        "recall_pct": round(hits * 100.0 / total, 1),
        "matched": matched,
        "missed": missed,
    }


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
    """实战识别准确度第一推荐：`reco_accurate`（主推，纯字词实战准确度最高）与 `reco_fast`（次选极速备选）。

    核心公平规则：
      1. 严守「实战识别准确度第一」：优先按困难工况+本人真声 `field_accuracy_pct`（无则用 `accuracy_pct`）排序，
         彻底移除旧公式对无标点模型扣 15% 的偏心；
      2. 放宽慢但精准的高端模型速度上限至 `RTF < 1.5`（不再因 `RTF 0.45` 淘汰 FireRedASR2-AED / Whisper-Turbo）；
      3. `reco_fast` 仅作为辅助极速备选（`RTF < 0.30` 且实战准确度 `>= 65%`）。
    """
    def _acc(r):
        v = r.get("accuracy_pct")
        return None if v is None else float(v)

    def _field_acc(r):
        v = r.get("field_accuracy_pct")
        if v is not None:
            return float(v)
        c = r.get("custom_accuracy_pct")
        if c is not None:
            return float(c)
        return _acc(r)

    usable = []
    for r in results:
        if not r.get("ok") or float(r.get("rtf_long", 99.0)) >= 1.5:
            continue
        acc = _acc(r)
        # 剔除匹配度低于 50% 的残废/乱码模型，绝不兜底推荐失效模型
        if acc is not None and acc < 50.0:
            continue
        usable.append(r)

    if not usable:
        return {"reco_fast": "", "reco_accurate": "", "reco": ""}

    # 主推（实战最准确）：纯字词实战准确度第一（不因缺标点扣分），同分取更快的
    has_any_acc = any(_field_acc(r) is not None for r in usable)
    if has_any_acc:
        reco_accurate = max(
            usable,
            key=lambda r: (
                _field_acc(r) or 0.0,
                _acc(r) or 0.0,
                -float(r.get("rtf_long", 99.0)),
            ),
        )["name"]
    else:
        reco_accurate = min(usable, key=lambda r: float(r.get("rtf_long", 99.0)))["name"]

    # 辅助极速备选：RTF < 0.30（或降级取 < 1.0）且准确度达标（>= 65%）
    fast_strict = [
        r for r in usable
        if float(r.get("rtf_long", 99.0)) < 0.30 and (_field_acc(r) is None or _field_acc(r) >= 65.0)
    ]
    fast_pool = fast_strict or [
        r for r in usable
        if float(r.get("rtf_long", 99.0)) < 1.0 and (_field_acc(r) is None or _field_acc(r) >= 65.0)
    ]
    reco_fast = (
        min(
            fast_pool,
            key=lambda r: (float(r.get("rtf_long", 99.0)), -(_field_acc(r) or 0.0)),
        )["name"]
        if fast_pool
        else ""
    )

    return {
        "reco_fast": reco_fast,
        "reco_accurate": reco_accurate,
        "reco": reco_accurate if has_any_acc else (reco_fast or reco_accurate),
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
        "whisper": 4.0,
        "qwen3_asr": 4.5,
        "funasr_nano": 6.0,
    }.get(model_type, 3.5)
    rtf_est = {
        "sense_voice": 0.04,
        "zipformer": 0.08,
        "paraformer": 0.08,
        "fire_red_asr_ctc": 0.15,
        "qwen3_asr": 0.24,
        "funasr_nano": 0.30,
        "whisper": 0.45,
        "fire_red_asr": 0.50,
    }.get(model_type, 0.25)
    return load_est + max(1.0, float(total_audio_sec)) * rtf_est
