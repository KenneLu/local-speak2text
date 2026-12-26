# -*- coding: utf-8 -*-
"""全量候选 ASR 模型同机纯 CPU 客观评测脚本（统一使用 6 条版本化标准评测集）。

特性：
  - 每个候选模型在独立子进程中冷启动评测，精确测量独立内存增量（RSS MB）与加载耗时，互不串扰；
  - 统一驱动内置 6 条标准离线评测集（日常/中英技术词/ITN/同音/标点/15.6s长句），同步给出
    短句 RTF、长句 RTF、中英混读参考匹配度、独立标点完整度与原生热词对照；
  - 对 FireRedASR2-CTC 同时实测纯 CTC 与串接 CT-Transformer 标点双 Session 总成本；
  - 对 x-asr-zipformer 同时对比 greedy_search 与 modified_beam_search（含热词）。

用法：
  python tools/bench_asr_candidates.py [--eval-dir <外部下载目录>] [--out-json <结果JSON>]
"""
import argparse
import ctypes
import ctypes.wintypes as wintypes
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import wave

import numpy as np

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
DEFAULT_EVAL_DIR = REPO_ROOT.parent / ".tmp" / "wave3-asr-eval"
DEFAULT_ASR_DIR = REPO_ROOT / "asr-modules"


def _get_rss_mb():
    """读取当前进程 Working Set 内存（MB），64 位安全声明，零第三方依赖。"""
    class _PMC(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD),
            ("PageFaultCount", wintypes.DWORD),
            ("PeakWorkingSetSize", ctypes.c_size_t),
            ("WorkingSetSize", ctypes.c_size_t),
            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
            ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
            ("PagefileUsage", ctypes.c_size_t),
            ("PeakPagefileUsage", ctypes.c_size_t),
        ]

    k32 = ctypes.windll.kernel32
    k32.GetCurrentProcess.restype = wintypes.HANDLE
    psapi = ctypes.windll.psapi
    psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PMC), wintypes.DWORD]
    psapi.GetProcessMemoryInfo.restype = wintypes.BOOL

    pmc = _PMC()
    pmc.cb = ctypes.sizeof(_PMC)
    hproc = k32.GetCurrentProcess()
    if psapi.GetProcessMemoryInfo(hproc, ctypes.byref(pmc), pmc.cb):
        return round(pmc.WorkingSetSize / (1024 * 1024), 1), round(pmc.PeakWorkingSetSize / (1024 * 1024), 1)
    return 0.0, 0.0


def _dir_size_mb(path):
    total = 0
    for p in Path(path).rglob("*"):
        if p.is_file():
            total += p.stat().st_size
    return round(total / (1024 * 1024), 1)


def _find_file(d, *globs):
    root = Path(d)
    for g in globs:
        hits = sorted(root.glob(g))
        if hits:
            return str(hits[0])
    return None


def _find_tokenizer_dir(d):
    root = Path(d)
    for cand in [root / "tokenizer"] + sorted(p for p in root.iterdir() if p.is_dir()):
        if cand.is_dir() and (
            (cand / "vocab.json").is_file() or (cand / "tokenizer_config.json").is_file()
        ):
            return str(cand)
    return None


def _run_single_worker(spec):
    """单模型隔离评测子进程入口：精确测加载、RSS 增量、6 用例速度与准确度。"""
    sys.path.insert(0, str(SRC_DIR))
    import re
    import sherpa_onnx
    import bench_suite as BS
    import pipeline as P

    rss_base, _ = _get_rss_mb()
    mtype = spec["type"]
    mdir = spec["dir"]
    num_threads = int(spec.get("num_threads", 8))
    hotwords = spec.get("hotwords") or []
    decoding = spec.get("decoding_method", "greedy_search")
    punct_dir = spec.get("punct_dir") or ""
    cases = spec["cases"]

    t0 = time.perf_counter()
    punct = None
    try:
        if mtype == "sense_voice":
            rec = sherpa_onnx.OfflineRecognizer.from_sense_voice(
                model=_find_file(mdir, "model.int8.onnx", "model*.onnx"),
                tokens=_find_file(mdir, "tokens.txt"),
                num_threads=num_threads,
                sample_rate=16000,
                decoding_method="greedy_search",
                language="auto",
                use_itn=True,
            )
        elif mtype == "qwen3_asr":
            rec = sherpa_onnx.OfflineRecognizer.from_qwen3_asr(
                conv_frontend=_find_file(mdir, "conv_frontend*.onnx"),
                encoder=_find_file(mdir, "encoder.int8.onnx", "encoder*.onnx"),
                decoder=_find_file(mdir, "decoder.int8.onnx", "decoder*.onnx"),
                tokenizer=_find_tokenizer_dir(mdir),
                num_threads=num_threads,
                sample_rate=16000,
                feature_dim=128,
                decoding_method="greedy_search",
                max_new_tokens=384,
                hotwords=",".join(hotwords),
            )
        elif mtype == "fire_red_asr":
            rec = sherpa_onnx.OfflineRecognizer.from_fire_red_asr(
                encoder=_find_file(mdir, "encoder.int8.onnx", "encoder*.onnx"),
                decoder=_find_file(mdir, "decoder.int8.onnx", "decoder*.onnx"),
                tokens=_find_file(mdir, "tokens.txt"),
                num_threads=num_threads,
                decoding_method="greedy_search",
            )
        elif mtype == "fire_red_asr_ctc":
            rec = sherpa_onnx.OfflineRecognizer.from_fire_red_asr_ctc(
                model=_find_file(mdir, "model.int8.onnx", "model*.onnx"),
                tokens=_find_file(mdir, "tokens.txt"),
                num_threads=num_threads,
                decoding_method="greedy_search",
            )
            if punct_dir:
                p_model = _find_file(punct_dir, "model.int8.onnx", "model*.onnx")
                pcfg = sherpa_onnx.OfflinePunctuationConfig(
                    model=sherpa_onnx.OfflinePunctuationModelConfig(
                        ct_transformer=p_model, num_threads=max(1, min(4, num_threads))
                    )
                )
                punct = sherpa_onnx.OfflinePunctuation(pcfg)
        elif mtype == "zipformer":
            kw = dict(
                encoder=_find_file(mdir, "encoder*.int8.onnx", "encoder*.onnx"),
                decoder=_find_file(mdir, "decoder*.int8.onnx", "decoder*.onnx"),
                joiner=_find_file(mdir, "joiner*.int8.onnx", "joiner*.onnx"),
                tokens=_find_file(mdir, "tokens.txt"),
                num_threads=num_threads,
                sample_rate=16000,
                decoding_method=decoding,
            )
            if decoding == "modified_beam_search" and hotwords:
                hw_path, _bpe_v = P._prepare_zipformer_hotwords_file(mdir, hotwords)
                if hw_path:
                    kw["hotwords_file"] = hw_path
                    kw["hotwords_score"] = 1.5
                    kw["modeling_unit"] = ""
            rec = sherpa_onnx.OfflineRecognizer.from_transducer(**kw)
        elif mtype == "funasr_nano":
            rec = sherpa_onnx.OfflineRecognizer.from_funasr_nano(
                encoder_adaptor=_find_file(mdir, "encoder_adaptor*.int8.onnx", "encoder_adaptor*.onnx"),
                llm=_find_file(mdir, "llm*.int8.onnx", "llm*.onnx"),
                embedding=_find_file(mdir, "embedding*.int8.onnx", "embedding*.onnx"),
                tokenizer=_find_tokenizer_dir(mdir),
                num_threads=num_threads,
                sample_rate=16000,
                decoding_method="greedy_search",
                itn=True,
                hotwords=",".join(hotwords),
            )
        else:
            raise ValueError(f"unsupported benchmark type: {mtype}")
        load_s = time.perf_counter() - t0
    finally:
        pass

    def _decode(samples):
        s = rec.create_stream()
        s.accept_waveform(16000, samples)
        rec.decode_stream(s)
        txt = s.result.text.strip()
        if mtype == "zipformer" and txt:
            txt = re.sub(r"([，。？！：；、])\s+", r"\1", txt)
        if punct is not None and txt:
            txt = punct.add_punctuation(txt).strip()
        return txt

    # 加载全部 6 条 wav 并先用第 1 条预热
    loaded = []
    for c in cases:
        with wave.open(c["wav_path"], "rb") as w:
            arr = np.frombuffer(w.readframes(w.getnframes()), np.int16).astype(np.float32) / 32768.0
        loaded.append((c, arr))
    _decode(loaded[0][1])

    per_case = []
    short_audio = 0.0
    short_decode = 0.0
    long_audio = 0.0
    long_decode = 0.0
    total_ref_toks = 0
    total_dist = 0
    punct_scores = []

    for c, arr in loaded:
        dur = len(arr) / 16000.0
        t1 = time.perf_counter()
        hyp = _decode(arr)
        dt = time.perf_counter() - t1
        sc = BS.score_transcript(c["ref_text"], hyp)
        if c.get("is_long"):
            long_audio += dur
            long_decode += dt
        else:
            short_audio += dur
            short_decode += dt
        total_ref_toks += max(sc["ref_tokens"], sc["hyp_tokens"], 1)
        total_dist += sc["edit_distance"]
        punct_scores.append(sc["punct_pct"])
        per_case.append({
            "id": c["id"],
            "category": c["category"],
            "dur": round(dur, 2),
            "decode_s": round(dt, 3),
            "rtf": round(dt / dur, 3) if dur else 0.0,
            "accuracy_pct": sc["accuracy_pct"],
            "punct_pct": sc["punct_pct"],
            "ref": c["ref_text"],
            "hyp": hyp,
        })

    rss_now, rss_peak = _get_rss_mb()
    overall_acc = round(max(0.0, (1.0 - total_dist / max(total_ref_toks, 1)) * 100.0), 1)
    overall_punct = round(sum(punct_scores) / max(len(punct_scores), 1), 1)
    out = {
        "label": spec["label"],
        "type": mtype,
        "disk_mb": _dir_size_mb(mdir) + (_dir_size_mb(punct_dir) if punct_dir else 0.0),
        "load_s": round(load_s, 2),
        "rss_delta_mb": round(max(0.0, rss_now - rss_base), 1),
        "rss_peak_mb": rss_peak,
        "rtf_short": round(short_decode / short_audio, 3) if short_audio else 0.0,
        "rtf_long": round(long_decode / long_audio, 3) if long_audio else 0.0,
        "accuracy_pct": overall_acc,
        "punct_pct": overall_punct,
        "cases": per_case,
    }
    print("RESULT_JSON:" + json.dumps(out, ensure_ascii=False))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--worker-spec", default="")
    parser.add_argument("--eval-dir", default=str(DEFAULT_EVAL_DIR))
    parser.add_argument("--out-json", default="")
    parser.add_argument("--threads", type=int, default=8)
    args = parser.parse_args()

    if args.worker_spec:
        spec = json.loads(Path(args.worker_spec).read_text(encoding="utf-8"))
        _run_single_worker(spec)
        return 0

    with tempfile.TemporaryDirectory(prefix="l-s2t-cand-") as tmp_root:
        os.environ["LOCAL_SPEAK2TEXT_DATA_DIR"] = str(Path(tmp_root) / "data")
        sys.path.insert(0, str(SRC_DIR))
        import bench_suite as BS

        suite = BS.ensure_bench_suite(suite_dir=Path(tmp_root) / "suite")
        print(f"[SUITE] v{suite['suite_version']} | {len(suite['cases'])} cases | {suite['total_sec']}s", flush=True)

        ev = Path(args.eval_dir)
        punct_dir = ev / "sherpa-onnx-punct-ct-transformer-zh-en-vocab272727-2024-04-12-int8"
        hw_tech = ["VS Code", "Python", "GitHub", "API"]

        specs = []
        # 既有 3 款基线模型
        for label, sub, mtype, hw in (
            ("SenseVoice-Small int8", DEFAULT_ASR_DIR / "sensevoice-small-int8", "sense_voice", []),
            ("Qwen3-ASR-0.6B int8 (base)", DEFAULT_ASR_DIR / "qwen3-asr-0.6B", "qwen3_asr", []),
            ("Qwen3-ASR-0.6B int8 (+hotwords)", DEFAULT_ASR_DIR / "qwen3-asr-0.6B", "qwen3_asr", hw_tech),
            ("FireRedASR2-AED int8", DEFAULT_ASR_DIR / "fireredasr2-aed-int8", "fire_red_asr", []),
        ):
            if sub.is_dir():
                specs.append({"label": label, "dir": str(sub), "type": mtype, "hotwords": hw})

        # 候选 4 项新模型（含标点与热词对称对照）
        ctc_dir = ev / "sherpa-onnx-fire-red-asr2-ctc-zh_en-int8-2026-02-25"
        if ctc_dir.is_dir():
            specs.append({"label": "FireRedASR2-CTC int8 (bare)", "dir": str(ctc_dir), "type": "fire_red_asr_ctc"})
            if punct_dir.is_dir():
                specs.append({
                    "label": "FireRedASR2-CTC + CT-Trans int8",
                    "dir": str(ctc_dir),
                    "type": "fire_red_asr_ctc",
                    "punct_dir": str(punct_dir),
                })

        zip_dir = ev / "sherpa-onnx-x-asr-zipformer-transducer-zh-en-punct-int8-2026-06-03"
        if zip_dir.is_dir():
            specs.append({
                "label": "x-asr-zipformer punct (greedy)",
                "dir": str(zip_dir),
                "type": "zipformer",
                "decoding_method": "greedy_search",
            })
            specs.append({
                "label": "x-asr-zipformer punct (beam+hw)",
                "dir": str(zip_dir),
                "type": "zipformer",
                "decoding_method": "modified_beam_search",
                "hotwords": hw_tech,
            })

        nano_dir = ev / "sherpa-onnx-funasr-nano-int8-2025-12-30"
        if nano_dir.is_dir():
            specs.append({"label": "Fun-ASR-Nano-2512 int8 (base)", "dir": str(nano_dir), "type": "funasr_nano"})
            specs.append({
                "label": "Fun-ASR-Nano-2512 int8 (+hotwords)",
                "dir": str(nano_dir),
                "type": "funasr_nano",
                "hotwords": hw_tech,
            })

        results = []
        for idx, sp in enumerate(specs, 1):
            sp["cases"] = suite["cases"]
            sp["num_threads"] = args.threads
            spec_file = Path(tmp_root) / f"spec_{idx}.json"
            spec_file.write_text(json.dumps(sp, ensure_ascii=False), encoding="utf-8")
            print(f"\n[{idx}/{len(specs)}] Running {sp['label']} ...", flush=True)
            proc = subprocess.run(
                [sys.executable, str(Path(__file__).resolve()), "--worker-spec", str(spec_file)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=300,
            )
            if proc.returncode != 0:
                print(f"  [FAIL] rc={proc.returncode}: {(proc.stderr or proc.stdout).strip()[-400:]}", flush=True)
                results.append({"label": sp["label"], "error": (proc.stderr or proc.stdout).strip()[-400:]})
                continue
            line = next((ln for ln in proc.stdout.splitlines() if ln.startswith("RESULT_JSON:")), "")
            if not line:
                print(f"  [FAIL] no RESULT_JSON in stdout", flush=True)
                results.append({"label": sp["label"], "error": "no RESULT_JSON"})
                continue
            row = json.loads(line[len("RESULT_JSON:"):])
            results.append(row)
            print(
                f"  disk={row['disk_mb']:6.1f}MB | load={row['load_s']:5.2f}s | rss+={row['rss_delta_mb']:6.1f}MB | "
                f"rtf_s={row['rtf_short']:.3f} | rtf_l={row['rtf_long']:.3f} | "
                f"acc={row['accuracy_pct']:5.1f}% | punct={row['punct_pct']:5.1f}%",
                flush=True,
            )

        print("\n=== SUMMARY TABLE ===", flush=True)
        print(f"{'Model':36s} {'Disk':>7s} {'Load':>6s} {'RSS+':>7s} {'RTF_s':>6s} {'RTF_l':>6s} {'Acc%':>6s} {'Punc%':>6s}")
        for r in results:
            if "error" in r:
                print(f"{r['label']:36s} ERROR: {r['error'][:60]}")
            else:
                print(
                    f"{r['label']:36s} {r['disk_mb']:6.1f}M {r['load_s']:5.2f}s {r['rss_delta_mb']:6.1f}M "
                    f"{r['rtf_short']:6.3f} {r['rtf_long']:6.3f} {r['accuracy_pct']:5.1f}% {r['punct_pct']:5.1f}%"
                )

        if args.out_json:
            Path(args.out_json).parent.mkdir(parents=True, exist_ok=True)
            Path(args.out_json).write_text(
                json.dumps({"suite": suite, "results": results}, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            print(f"\n[SAVED] {args.out_json}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
