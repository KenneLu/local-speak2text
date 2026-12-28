# -*- coding: utf-8 -*-
"""多引擎模型加载器、标准评测集与后台切换全链路自动化测试（不依赖本地 2GB asr-modules）：
  1. 流式 ONNX metadata_props 解析（含大体积跳过模拟，零依赖）；
  2. 7 类 ASR 模型探测 + 标点模型隔离 + 加载前元数据错配与无元数据拦截（子进程实证防 C++ _Exit(-1)）；
  3. 程序化标准评测集版本差分同步（含方括号中文路径零残留与合成取消）、中英混读评分、差异高亮与失效模型拒推；
  4. 公共热词表契约（模板生成/注释去重/原生支持矩阵/Zipformer BPE 词表精确编码）；
  5. 两级 mtime_ns 模型列表缓存命中与失效；
  6. 托盘「选择模型 ▸」动态级联子菜单（单选圆点、外部目录勾选）+ 签名同步 + 空目录安全降级；
  7. 后台线程无阻塞切换模型（锁内拦起录、切换期切语言保标题、热词非原生提醒、失败留旧）+ 单实例 Esc 帮助窗。
"""
import json
import os
import struct
import subprocess
import sys
import threading
import time
import wave
from pathlib import Path

import numpy as np

from _cleanup import rmtree_cleanup, scratch_dir  # noqa: E402

_TMP = scratch_dir("l-s2t-wave3-")
os.environ["LOCAL_SPEAK2TEXT_DATA_DIR"] = _TMP
os.environ["LOCAL_SPEAK2TEXT_CONFIG"] = str(Path(_TMP) / "config.json")

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from template import i18n  # noqa: E402
import bench_suite as BS  # noqa: E402
import pipeline as P  # noqa: E402
import main as M  # noqa: E402

FAILS = []


def check(name, ok, detail=""):
    print(("  ok  " if ok else "  FAIL") + " " + name + ("  " + detail if detail else ""), flush=True)
    if not ok:
        FAILS.append(name)


def _pb_varint(n):
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _pb_ld(field_num, data):
    return _pb_varint((field_num << 3) | 2) + _pb_varint(len(data)) + data


def _make_fake_onnx(path, meta_dict, pad_bytes=2048):
    """构造合法极简 ONNX ModelProto（含 ir_version + 占大体积的 graph + metadata_props）。"""
    parts = [
        _pb_varint((1 << 3) | 0) + _pb_varint(8),  # ir_version = 8
        _pb_ld(7, b"\x00" * pad_bytes),             # graph (field 7) 大块跳过测试
    ]
    for k, v in meta_dict.items():
        entry = _pb_ld(1, k.encode("utf-8")) + _pb_ld(2, v.encode("utf-8"))
        parts.append(_pb_ld(14, entry))             # metadata_props (field 14)
    Path(path).write_bytes(b"".join(parts))


def _write_dummy_wav(path, sec=0.5):
    n = int(16000 * sec)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(struct.pack("<%dh" % n, *([1000] * n)))


# ---------- 1. 流式 ONNX metadata_props 解析 ----------
pb_file = Path(_TMP) / "big_fake.onnx"
_make_fake_onnx(pb_file, {"model_type": "fire-red-asr-2-ctc", "version": "1"}, pad_bytes=2 * 1024 * 1024)
t0 = time.perf_counter()
meta = P.read_onnx_metadata(str(pb_file))
dt_ms = (time.perf_counter() - t0) * 1000.0
check("1a streaming ONNX metadata reads model_type & skips 2MB graph fast",
      meta.get("model_type") == "fire-red-asr-2-ctc" and meta.get("version") == "1" and dt_ms < 50.0,
      "meta=%r dt=%.2fms" % (meta, dt_ms))


# ---------- 2. 7 类 ASR 模型识别 + 标点排除 + 错配防 _Exit(-1) ----------
mroot = Path(_TMP) / "asr-modules"
mroot.mkdir(parents=True, exist_ok=True)


def _mk_dir(name):
    d = mroot / name
    d.mkdir(parents=True, exist_ok=True)
    return d


# 2.1 SenseVoice
d_sv = _mk_dir("m-sensevoice")
_make_fake_onnx(d_sv / "model.int8.onnx", {"model_type": "sense_voice"})
(d_sv / "tokens.txt").write_text("<blk> 0\n", encoding="utf-8")

# 2.2 FireRedASR2-CTC (同为 model.int8.onnx + tokens.txt，必须靠 metadata 精准区分)
d_ctc = _mk_dir("m-firered-ctc")
_make_fake_onnx(d_ctc / "model.int8.onnx", {"model_type": "fire-red-asr-2-ctc"})
(d_ctc / "tokens.txt").write_text("<blank> 0\n", encoding="utf-8")

# 2.3 Paraformer (同为 model.int8.onnx + tokens.txt)
d_pf = _mk_dir("m-paraformer")
_make_fake_onnx(d_pf / "model.int8.onnx", {"model_type": "paraformer"})
(d_pf / "tokens.txt").write_text("<blank> 0\n", encoding="utf-8")

# 2.4 x-asr-zipformer (Transducer: encoder/decoder/joiner + tokens.txt)
d_zp = _mk_dir("m-zipformer")
_make_fake_onnx(d_zp / "encoder-epoch-99.int8.onnx", {"model_type": "zipformer2"})
_make_fake_onnx(d_zp / "decoder-epoch-99.onnx", {"vocab_size": "5000"})
_make_fake_onnx(d_zp / "joiner-epoch-99.int8.onnx", {"joiner_dim": "512"})
(d_zp / "tokens.txt").write_text(
    "<blk> 0\n▁P 1\ny 2\nth 3\non 4\n▁本 5\n▁地 6\n▁V 7\nS 8\n▁C 9\no 10\nde 11\n",
    encoding="utf-8",
)

# 2.5 FireRedASR2-AED (encoder + decoder + tokens.txt)
d_aed = _mk_dir("m-firered-aed")
_make_fake_onnx(d_aed / "encoder.int8.onnx", {"model_type": "fire_red_asr"})
_make_fake_onnx(d_aed / "decoder.int8.onnx", {})
(d_aed / "tokens.txt").write_text("<blank> 0\n", encoding="utf-8")

# 2.5b Whisper (prefixed turbo-encoder/decoder/tokens + Whisper metadata keys)
d_wh = _mk_dir("m-whisper-turbo")
_make_fake_onnx(
    d_wh / "turbo-encoder.int8.onnx",
    {"model_type": "whisper-turbo", "n_text_ctx": "448", "n_text_state": "1280", "n_mels": "128", "is_multilingual": "1"},
)
_make_fake_onnx(d_wh / "turbo-decoder.int8.onnx", {})
(d_wh / "turbo-tokens.txt").write_text("a 0\n", encoding="utf-8")

# 2.6 Qwen3-ASR (conv_frontend + encoder + decoder + tokenizer/)
d_q3 = _mk_dir("m-qwen3")
_make_fake_onnx(d_q3 / "conv_frontend.onnx", {})
_make_fake_onnx(d_q3 / "encoder.int8.onnx", {})
_make_fake_onnx(d_q3 / "decoder.int8.onnx", {})
(d_q3 / "tokenizer").mkdir()

# 2.7 FunASR-Nano (encoder_adaptor + llm + embedding + Qwen3-0.6B/vocab.json)
d_fn = _mk_dir("m-funasr-nano")
_make_fake_onnx(d_fn / "encoder_adaptor.int8.onnx", {})
_make_fake_onnx(d_fn / "llm.int8.onnx", {})
_make_fake_onnx(d_fn / "embedding.int8.onnx", {})
(d_fn / "Qwen3-0.6B").mkdir()
(d_fn / "Qwen3-0.6B" / "vocab.json").write_text("{}", encoding="utf-8")

# 2.8 CT-Transformer 标点模型（含 tokens.json 也绝不可混入 ASR 模型列表）
d_punct = _mk_dir("sherpa-onnx-punct-ct-transformer-int8")
_make_fake_onnx(
    d_punct / "model.int8.onnx",
    {"model_type": "ct_transformer", "punctuations": "<unk>|_|，|。|？|、"},
)
(d_punct / "tokens.json").write_text("{}", encoding="utf-8")

# 2.8b 伪装标点目录（目录名含 punct 但 ONNX 非标点模型，必须被元数据防线跳过）
d_punct_bad = _mk_dir("aaa-punct-fake-sensevoice")
_make_fake_onnx(d_punct_bad / "model.int8.onnx", {"model_type": "sense_voice"})
(d_punct_bad / "tokens.json").write_text("{}", encoding="utf-8")

# 2.9 残缺目录（缺 tokens.txt）
d_bad = _mk_dir("m-incomplete")
_make_fake_onnx(d_bad / "model.int8.onnx", {"model_type": "sense_voice"})

expected_8 = {
    "m-sensevoice": "sense_voice",
    "m-firered-ctc": "fire_red_asr_ctc",
    "m-paraformer": "paraformer",
    "m-zipformer": "zipformer",
    "m-firered-aed": "fire_red_asr",
    "m-whisper-turbo": "whisper",
    "m-qwen3": "qwen3_asr",
    "m-funasr-nano": "funasr_nano",
}
found = {name: mtype for name, _p, mtype in P.iter_model_dirs(str(mroot))}
check("2a all 8 model types (incl. Whisper) detected & punctuation/incomplete dirs excluded",
      found == expected_8, "found=%r" % (found,))

# 2b 标点伴随自动发现
found_punct = P._find_punctuation_model(str(d_ctc))
check("2b CT-Transformer punctuation sibling discovered for FireRedASR2-CTC",
      found_punct is not None and os.path.normcase(found_punct) == os.path.normcase(str(d_punct / "model.int8.onnx")),
      repr(found_punct))

# 2c 元数据错配与无元数据预检必须在调用 C++ 前拦下（抛 ValueError）
d_nometa = _mk_dir("m-no-meta-onnx")
_make_fake_onnx(d_nometa / "model.int8.onnx", {})
(d_nometa / "tokens.txt").write_text("<blk> 0\n", encoding="utf-8")

mismatch_blocked = []
for wrong_type, target_dir in (
    ("sense_voice", d_ctc),
    ("sense_voice", d_pf),
    ("sense_voice", d_punct),
    ("sense_voice", d_nometa),
    ("fire_red_asr_ctc", d_aed),
    ("fire_red_asr", d_ctc),
    ("fire_red_asr", d_wh),
    ("whisper", d_aed),
    ("zipformer", d_sv),
):
    files = P._resolve_model_files(str(target_dir), wrong_type)
    if files is None:
        onnx_any = next(iter(sorted(target_dir.glob("*.onnx"))), target_dir / "model.int8.onnx")
        files = {"model": str(onnx_any)}
    try:
        P._verify_model_onnx_compatible(str(target_dir), wrong_type, files)
        mismatch_blocked.append((wrong_type, target_dir.name, False))
    except ValueError:
        mismatch_blocked.append((wrong_type, target_dir.name, True))
check("2c pre-load ONNX metadata guard blocks all mismatched & metadata-less loaders",
      all(ok for _, _, ok in mismatch_blocked), repr(mismatch_blocked))

# 2d 独立子进程防 _Exit(-1) 实测：把真实无 model_type 的 silero_vad.onnx 伪装进 sense_voice 目录与标点目录
vad_real = Path(__file__).resolve().parents[1] / "resources" / "vad" / "silero_vad.onnx"
if vad_real.is_file():
    disguise = Path(_TMP) / "disguise-vad"
    disguise.mkdir(parents=True, exist_ok=True)
    (disguise / "model.int8.onnx").write_bytes(vad_real.read_bytes())
    (disguise / "tokens.txt").write_text("<blk> 0\n", encoding="utf-8")
    sub_code = (
        "import os, sys; sys.path.insert(0, %r); import pipeline as P\n"
        "ok1 = ok2 = False\n"
        "try:\n"
        "    P.AsrEngine(model_dir=%r)\n"
        "except ValueError:\n"
        "    ok1 = True\n"
        "try:\n"
        "    P._verify_punctuation_onnx(%r)\n"
        "except ValueError:\n"
        "    ok2 = True\n"
        "assert ok1 and ok2, (ok1, ok2)\n"
        "print('SUBPROC_GUARD_OK')\n"
    ) % (str(Path(__file__).resolve().parents[1] / "src"), str(disguise), str(disguise / "model.int8.onnx"))
    env_sub = os.environ.copy()
    sub_r = subprocess.run([sys.executable, "-c", sub_code], capture_output=True, text=True, env=env_sub, timeout=30)
    check("2d subprocess guard intercepts real metadata-less ONNX in Python (rc=0, no C++ _Exit(-1))",
          sub_r.returncode == 0 and "SUBPROC_GUARD_OK" in sub_r.stdout,
          "rc=%d out=%r err=%r" % (sub_r.returncode, sub_r.stdout.strip(), sub_r.stderr.strip()[:200]))
# 2e Whisper 超过 28s 自动低能量分块，避免 30s C++ 硬截断
long_wh = np.zeros(int(16000 * 35.0), dtype=np.float32)
long_wh[: int(16000 * 24.5)] = 0.05
long_wh[int(16000 * 25.5) :] = 0.05
wh_chunks = P.AsrEngine._split_whisper_chunks(long_wh)
check("2e Whisper >28s audio splits cleanly into <=28s chunks at quiet window",
      len(wh_chunks) == 2 and all(len(c) <= int(16000 * 28.0) for c in wh_chunks)
      and sum(len(c) for c in wh_chunks) == len(long_wh),
      repr([len(c) for c in wh_chunks]))
# 清掉 d_nometa 避免影响后续目录计数
for f in list(d_nometa.iterdir()):
    f.unlink()
d_nometa.rmdir()


# ---------- 3. 程序化评测集版本差分同步 + 准确度/标点/差异/两档推荐 ----------
suite_root = Path(_TMP) / "bench-suite"
manifest_p = Path(_TMP) / "manifest.json"
base_manifest = {
    "suite_version": "1.0.0",
    "sample_rate": 16000,
    "cases": [
        {"id": "01_a", "version": 1, "category": "daily", "label_zh": "日常", "label_en": "Daily",
         "ref_text": "你好，世界。", "speak_text": "你好，世界。", "gender": "female", "rate": 2, "is_long": False},
        {"id": "02_b", "version": 1, "category": "tech", "label_zh": "技术", "label_en": "Tech",
         "ref_text": "我用Python写API。", "speak_text": "我用Python写API。", "gender": "female", "rate": 2, "is_long": True},
    ],
}
manifest_p.write_text(json.dumps(base_manifest, ensure_ascii=False), encoding="utf-8")
synth_calls = []


def _fake_batch_synth(jobs):
    synth_calls.append([Path(j["out_path"]).stem for j in jobs])
    rep = {}
    for j in jobs:
        _write_dummy_wav(j["out_path"], sec=0.4)
        rep[j["out_path"]] = "mock-voice"
    return rep


r1 = BS.ensure_bench_suite(suite_dir=suite_root, manifest_path=manifest_p, synthesizer=_fake_batch_synth)
check("3a first run generates all cases",
      r1["generated"] == ["01_a", "02_b"] and r1["reused"] == [] and len(synth_calls) == 1,
      repr(r1["generated"]))

r2 = BS.ensure_bench_suite(suite_dir=suite_root, manifest_path=manifest_p, synthesizer=_fake_batch_synth)
check("3b second run skips all unchanged cases with zero synth calls",
      r2["generated"] == [] and r2["reused"] == ["01_a", "02_b"] and len(synth_calls) == 1,
      repr((r2["generated"], r2["reused"], len(synth_calls))))

# 升级单个用例 version，仅该条差分重生成
base_manifest["suite_version"] = "1.1.0"
base_manifest["cases"][1]["version"] = 2
manifest_p.write_text(json.dumps(base_manifest, ensure_ascii=False), encoding="utf-8")
r3 = BS.ensure_bench_suite(suite_dir=suite_root, manifest_path=manifest_p, synthesizer=_fake_batch_synth)
check("3c bumping 1 case version regenerates ONLY that 1 case",
      r3["generated"] == ["02_b"] and r3["reused"] == ["01_a"] and len(synth_calls) == 2,
      repr((r3["generated"], r3["reused"])))

# 移除 1 个用例，自动清理旧 wav
base_manifest["suite_version"] = "1.2.0"
base_manifest["cases"] = [base_manifest["cases"][0]]
manifest_p.write_text(json.dumps(base_manifest, ensure_ascii=False), encoding="utf-8")
r4 = BS.ensure_bench_suite(suite_dir=suite_root, manifest_path=manifest_p, synthesizer=_fake_batch_synth)
check("3d removing case prunes stale wav cleanly",
      r4["pruned"] == ["02_b"] and not (suite_root / "02_b.wav").exists() and (suite_root / "01_a.wav").is_file(),
      repr(r4["pruned"]))

# 校验随仓 shipped manifest.json 合法且包含 v2.0.0 8 条实战压力用例（2 清晰 + 6 实战）
shipped_manifest = BS.load_manifest()
shipped_cases = shipped_manifest.get("cases", [])
check("3e shipped resources/bench/manifest.json valid v2.0.0 with 8 cases (6 field + 2 clean)",
      len(shipped_cases) == 8
      and shipped_manifest.get("suite_version") == "2.0.0"
      and sum(1 for c in shipped_cases if c.get("is_field")) == 6,
      repr((shipped_manifest.get("suite_version"), len(shipped_cases))))

# 评分：标点不扣字词匹配分、中阿数字对称等价消除无 ITN 偏心
sc_nopunct = BS.score_transcript("我在VS Code里写Python，真顺手！", "我在 vs code 里写 python 真顺手")
check("3f score_transcript gives 100% token match ignoring punctuation, 0% punct when missing",
      sc_nopunct["accuracy_pct"] == 100.0 and sc_nopunct["punct_pct"] == 0.0,
      repr(sc_nopunct))
sc_num = BS.score_transcript("2026年12月26日下午3点半，增长12.5%，预算3800元。", "二零二六年十二月二十六日下午三点半增长百分之十二点五预算三千八百元")
check("3f2 symmetric Chinese<->Arabic numeral canonicalizer eliminates -9% non-ITN bias",
      sc_num["accuracy_pct"] == 100.0, repr(sc_num))
sc_err = BS.score_transcript("提交到GitHub测试API接口。", "提交到吉哈测试API接口。")
check("3g score_transcript penalizes wrong words and keeps punct 100%",
      50.0 < sc_err["accuracy_pct"] < 100.0 and sc_err["punct_pct"] == 100.0,
      repr(sc_err))
ref_spans, hyp_spans = BS.diff_transcript_spans("今天开会", "明天开会")
check("3h diff_transcript_spans flags differing segment",
      any(tag == "diff" and "今" in txt for tag, txt in ref_spans)
      and any(tag == "diff" and "明" in txt for tag, txt in hyp_spans)
      and any(tag == "equal" and "天开会" in txt for tag, txt in hyp_spans),
      repr((ref_spans, hyp_spans)))
recos = BS.pick_recommendations([
    {"name": "fast-m", "ok": True, "rtf_long": 0.04, "accuracy_pct": 88.0, "field_accuracy_pct": 85.0, "punct_pct": 90.0},
    {"name": "acc-nopunct-m", "ok": True, "rtf_long": 0.52, "accuracy_pct": 95.0, "field_accuracy_pct": 96.0, "punct_pct": 0.0},
    {"name": "too-slow-m", "ok": True, "rtf_long": 1.65, "accuracy_pct": 99.5, "field_accuracy_pct": 99.5, "punct_pct": 90.0},
])
check("3i accuracy-first pick_recommendations ranks pure word field accuracy first (no punct penalty, RTF<1.5)",
      recos["reco"] == "acc-nopunct-m"
      and recos["reco_accurate"] == "acc-nopunct-m"
      and recos["reco_fast"] == "fast-m",
      repr(recos))

# 3m 本地个人真声槽位保存/宽容重采样/读取/一键清空
cdir_test = Path(_TMP) / "custom-voice-test"
saved_wp, saved_dur = BS.save_custom_bench_sample(np.full(16000, 0.05, dtype=np.float32), "测试本人真声样本。", custom_dir=cdir_test)
loaded_custom = BS.load_custom_bench_cases(custom_dir=cdir_test)
cleared_n = BS.clear_custom_bench_samples(custom_dir=cdir_test)
check("3m custom personal voice slot saves, loads with is_custom=True, and clears cleanly",
      Path(saved_wp).is_file() is False  # already cleared
      and saved_dur == 1.0
      and len(loaded_custom) == 1
      and loaded_custom[0]["is_custom"] is True
      and loaded_custom[0]["is_field"] is True
      and cleared_n == 1
      and BS.count_custom_bench_samples(custom_dir=cdir_test) == 0,
      repr((saved_dur, len(loaded_custom), cleared_n)))

# 3j 仅输出孤立句号、准确度 0.0% 的故障模型（如异常量化模型）绝不可判可用或被推荐
recos_broken = BS.pick_recommendations([
    {"name": "broken-punct-only", "ok": True, "rtf_long": 0.068, "accuracy_pct": 0.0, "punct_pct": 4.8},
    {"name": "none-acc-bad", "ok": False, "rtf_long": 0.05, "accuracy_pct": None, "punct_pct": None},
])
check("3j pick_recommendations never recommends 0% broken model even as sole candidate",
      recos_broken["reco"] == "" and recos_broken["reco_fast"] == "" and recos_broken["reco_accurate"] == "",
      repr(recos_broken))

# 3j-2 run_benchmark 对仅输出孤立句号的引擎必须判 ok=False & bench_speed_fail
broken_root = Path(_TMP) / "broken-model-root"
broken_dir = broken_root / "broken-nano"
broken_dir.mkdir(parents=True, exist_ok=True)
_make_fake_onnx(broken_dir / "model.int8.onnx", {"model_type": "sense_voice"})
(broken_dir / "tokens.txt").write_text("<blk> 0\n", encoding="utf-8")


class _BrokenPunctOnlyEng:
    def __init__(self, model_dir=None, **kw):
        self.model_dir = model_dir
        self.model_type = "funasr_nano"

    def recognize(self, samples):
        return "。"


_orig_p_eng = P.AsrEngine
P.AsrEngine = _BrokenPunctOnlyEng
try:
    b_res = P.run_benchmark(
        str(broken_root),
        use_suite=True,
        suite_dir=suite_root,
        manifest_path=manifest_p,
    )
    row0 = b_res["results"][0] if b_res.get("results") else {}
    check("3j2 run_benchmark marks punct-only 0% output as ok=False & unrecommended",
          row0.get("ok") is False
          and row0.get("speed_tier") == "bench_speed_fail"
          and b_res.get("reco") == "",
          repr((row0.get("ok"), row0.get("speed_tier"), row0.get("accuracy_pct"), b_res.get("reco"))))
finally:
    P.AsrEngine = _orig_p_eng

# 3k 含方括号/中文/空格路径的真实离线合成无报错无 .synth.tmp 残留，且 cancel_event 可中止合成
if sys.platform == "win32":
    bracket_dir = Path(_TMP) / "bracket [test] 中文 路径"
    bracket_manifest = Path(_TMP) / "bracket_manifest.json"
    bracket_manifest.write_text(
        json.dumps({
            "suite_version": "1.0.0",
            "sample_rate": 16000,
            "cases": [{
                "id": "01_br", "version": 1, "category": "daily",
                "label_zh": "日常", "label_en": "Daily",
                "gender": "female", "rate": 2, "is_long": False,
                "speak_text": "测试方括号路径。", "ref_text": "测试方括号路径。",
            }],
        }, ensure_ascii=False),
        encoding="utf-8",
    )
    br_res = BS.ensure_bench_suite(suite_dir=bracket_dir, manifest_path=bracket_manifest)
    leftovers = list(bracket_dir.glob("*.tmp"))
    check("3k real System.Speech works on bracket+CJK+space path with zero .tmp leaks",
          br_res.get("generated") == ["01_br"]
          and (bracket_dir / "01_br.wav").is_file()
          and not leftovers,
          repr((br_res.get("generated"), leftovers)))
    pre_cancel = threading.Event()
    pre_cancel.set()
    c_res = BS.ensure_bench_suite(suite_dir=Path(_TMP) / "cancel-suite", manifest_path=bracket_manifest, cancel_event=pre_cancel)
    check("3l cancel_event aborts ensure_bench_suite cleanly", c_res.get("cancelled") is True)


# ---------- 4. 热词表公共契约 & Zipformer BPE 词表精确编码 ----------
hw_file = P.ensure_hotwords_template(lang="zh")
check("4a ensure_hotwords_template creates hotwords.txt under isolated data dir",
      hw_file.is_file() and str(hw_file).startswith(str(Path(_TMP))))
check("4b template starts with zero active hotwords (comments only)", P.load_hotwords() == [])
hw_file.write_text("# comment\nPython\n本地\nPython\nVS Code\n\n", encoding="utf-8")
check("4c load_hotwords strips comments/blanks and deduplicates preserving order",
      P.load_hotwords() == ["Python", "本地", "VS Code"], repr(P.load_hotwords()))
check("4d honest native hotword support matrix",
      P.model_supports_native_hotwords("qwen3_asr")
      and P.model_supports_native_hotwords("funasr_nano")
      and P.model_supports_native_hotwords("zipformer")
      and not P.model_supports_native_hotwords("sense_voice")
      and not P.model_supports_native_hotwords("fire_red_asr_ctc"))
zf_hw_path, _ = P._prepare_zipformer_hotwords_file(str(d_zp), ["Python", "本地", "VS Code", "未知词"])
zf_hw_lines = Path(zf_hw_path).read_text(encoding="utf-8").splitlines() if zf_hw_path else []
check("4e Zipformer hotword encoder maps only valid tokens from tokens.txt (skips OOV)",
      zf_hw_lines == ["▁P y th on", "▁本 ▁地", "▁V S ▁C o de"],
      repr(zf_hw_lines))


# ---------- 5. 两级 mtime_ns 缓存命中与失效 ----------
P.invalidate_models_cache()
scan_count = {"n": 0}
orig_iter = P.iter_model_dirs


def _counted_iter(md):
    scan_count["n"] += 1
    return orig_iter(md)


P.iter_model_dirs = _counted_iter
try:
    l1 = P.list_models_cached(str(mroot))
    l2 = P.list_models_cached(str(mroot))
    check("5a list_models_cached hits cache on unchanged dir (1 scan for 2 calls)",
          len(l1) == 8 and l1 == l2 and scan_count["n"] == 1,
          "len=%d scans=%d" % (len(l1), scan_count["n"]))
    # 新增一个有效模型子目录应自动使缓存失效
    d_new = _mk_dir("m-sensevoice-2")
    _make_fake_onnx(d_new / "model.int8.onnx", {"model_type": "sense_voice"})
    (d_new / "tokens.txt").write_text("<blk> 0\n", encoding="utf-8")
    l3 = P.list_models_cached(str(mroot))
    check("5b list_models_cached invalidates automatically on new model dir",
          len(l3) == 9 and scan_count["n"] == 2,
          "len=%d scans=%d" % (len(l3), scan_count["n"]))
finally:
    P.iter_model_dirs = orig_iter


# ---------- 6. 托盘「选择模型 ▸」动态级联子菜单 + 签名 ----------
i18n.init("zh")
tray_stub = object.__new__(M.Tray)
tray_stub.status_text = "ready"


class _StubCtrl:
    def __init__(self, md):
        self._md = md
        self.ui_q = M.queue.Queue()

    def _active_models_dir(self):
        return self._md


orig_p_mdir = P.MODEL_DIR
P.MODEL_DIR = str(d_sv)
try:
    tray_stub.controller = _StubCtrl(str(mroot))
    sub_populated = M.Tray._build_model_submenu(tray_stub)
    sub_items = list(sub_populated.items)
    # 9 models + sep + asr_lang_submenu + sep + refresh + choose_other + open_dir + sep + benchmark + custom_voice + combo = 19 items
    check("6a populated submenu contains friendly labels + radio check + asr_lang + actions + benchmark + custom voice + combo",
          len(sub_items) == 19
          and any("m-zipformer [Zipformer]" in str(it.text) and getattr(it, "radio", False) for it in sub_items)
          and any("m-whisper-turbo [Whisper]" in str(it.text) and getattr(it, "radio", False) for it in sub_items)
          and any(i18n.t("menu_open_asr_dir") == str(it.text) for it in sub_items)
          and any(i18n.t("menu_benchmark") == str(it.text) for it in sub_items)
          and any(i18n.t("menu_custom_voice_record") == str(it.text) for it in sub_items)
          and any(i18n.t("menu_combo_benchmark") == str(it.text) for it in sub_items),
          "count=%d" % len(sub_items))
finally:
    P.MODEL_DIR = orig_p_mdir

empty_dir = Path(_TMP) / "empty-models"
empty_dir.mkdir()
# 隔离外部 MODEL_DIR，确认纯空目录时显示禁用占位项
P.MODEL_DIR = str(empty_dir / "nonexistent")
try:
    tray_stub.controller = _StubCtrl(str(empty_dir))
    sub_empty = M.Tray._build_model_submenu(tray_stub)
    empty_items = list(sub_empty.items)
    # 1 placeholder + sep + asr_lang + sep + refresh + choose_other + open_dir + sep + benchmark + custom_voice + combo = 11 items
    check("6b empty dir submenu never empty (shows disabled placeholder + asr_lang + actions + benchmark + combo)",
          len(empty_items) == 11
          and any(i18n.t("menu_models_empty") in str(it.text) for it in empty_items)
          and any(i18n.t("menu_benchmark") == str(it.text) for it in empty_items)
          and any(i18n.t("menu_combo_benchmark") == str(it.text) for it in empty_items),
          "count=%d" % len(empty_items))
finally:
    P.MODEL_DIR = orig_p_mdir

# 6d 外部模型目录启用时，顶部补齐勾选项避免全部未勾选
P.MODEL_DIR = str(d_zp)
try:
    tray_stub.controller = _StubCtrl(str(empty_dir))
    sub_ext = M.Tray._build_model_submenu(tray_stub)
    ext_items = list(sub_ext.items)
    check("6d external active model dir appears at top of submenu with radio check",
          any("m-zipformer [Zipformer]" in str(it.text) for it in ext_items),
          "items=%r" % [str(it.text) for it in ext_items])
finally:
    P.MODEL_DIR = orig_p_mdir

sig_before = M.Tray._menu_signature(tray_stub)
tray_stub.controller = _StubCtrl(str(mroot))
sig_after = M.Tray._menu_signature(tray_stub)
check("6c _menu_signature changes when discovered model list changes",
      sig_before != sig_after and sig_after[0] == "zh" and sig_after[-1] == "ready")


# ---------- 7. 后台线程无阻塞切换模型 + 失败保留旧引擎 + 单实例 Esc 帮助窗 ----------
overlay = M.Overlay()
ctrl = M.Controller(overlay, None)
notes = []
ctrl.notify = notes.append
overlay.root.after(40, ctrl.poll)


class _FakeEng:
    def __init__(self, model_dir=None, **kw):
        if "fail-dir" in str(model_dir):
            raise RuntimeError("corrupt onnx")
        time.sleep(0.05)
        self.model_dir = model_dir
        self.model_type = "zipformer"


orig_eng_cls = M.AsrEngine
M.AsrEngine = _FakeEng
try:
    # 7a 后台加载成功
    ctrl._switch_model_dir(str(d_zp))
    check("7a _switch_model_dir runs asynchronously without blocking UI thread",
          ctrl._model_switching is True)
    # 切换中再次点击应被忙碌拦截
    ctrl._switch_model_dir(str(d_sv))
    check("7b concurrent switch blocked with busy toast",
          any(i18n.t("notify_model_switching_busy") in n for n in notes), repr(notes))

    deadline = time.time() + 5.0
    while ctrl._model_switching and time.time() < deadline:
        overlay.root.update()
        time.sleep(0.02)
    overlay.root.update()
    check("7c background switch commits new engine & updates config/MODEL_DIR",
          (not ctrl._model_switching)
          and ctrl.engine is not None
          and ctrl.engine.model_type == "zipformer"
          and os.path.normcase(P.MODEL_DIR) == os.path.normcase(str(d_zp)),
          "eng=%r dir=%r" % (ctrl.engine, P.MODEL_DIR))

    # 7d 切换到损坏目录失败时必须保留原引擎与原配置
    prev_eng = ctrl.engine
    prev_dir = P.MODEL_DIR
    fail_dir = _mk_dir("fail-dir")
    notes.clear()
    ctrl._switch_model_dir(str(fail_dir))
    deadline = time.time() + 5.0
    while ctrl._model_switching and time.time() < deadline:
        overlay.root.update()
        time.sleep(0.02)
    overlay.root.update()
    check("7d failed background switch keeps old engine & config intact",
          ctrl.engine is prev_eng
          and P.MODEL_DIR == prev_dir
          and any("corrupt onnx" in n for n in notes),
          "notes=%r" % (notes,))

    # 7e 录音或测速中禁止切换模型
    notes.clear()
    ctrl._bench_running = True
    sw_ret = ctrl._switch_model_dir(str(d_sv))
    ctrl._bench_running = False
    check("7e benchmark active blocks model switch",
          sw_ret is False and any(i18n.t("notify_busy_benchmark") in n for n in notes), repr(notes))

    # 7h 后台切模型期间热键 start() 必须被拦截，绝不可在录音中热换引擎
    notes.clear()
    ctrl._model_switching = True
    ctrl._model_switching_name = "m-sensevoice"
    ctrl.start("hold", use_audio=False)
    check("7h Controller.start blocked while _model_switching=True",
          (not ctrl.active) and any(i18n.t("notify_model_switching_busy") in n for n in notes),
          "active=%s notes=%r" % (ctrl.active, notes))

    # 7i 后台切模型期间切换语言，托盘标题保持「正在切换模型…」新语言而不被覆写为旧模型 ready
    t_lang = object.__new__(M.Tray)
    t_lang.controller = ctrl
    t_lang.status_text = ""
    t_lang._idle_title = ""
    t_lang._menu_sig = None
    t_lang.icon = type("_I", (), {"title": "", "notify": lambda *a: None})()
    i18n.init("zh")
    M.Tray._toggle_language(t_lang, None, None)
    check("7i language toggle during _model_switching keeps switching title in EN",
          "switching model" in t_lang.status_text.lower() and "m-sensevoice" in t_lang.status_text,
          repr(t_lang.status_text))
    i18n.init("zh")
    ctrl._model_switching = False
    ctrl._model_switching_name = ""

    # 7j 当 hotwords.txt 非空且切换到不支持原生热词的模型（sense_voice）时，气泡诚实提示
    class _FakeSVEng:
        def __init__(self, model_dir=None, **kw):
            self.model_dir = model_dir
            self.model_type = "sense_voice"

    M.AsrEngine = _FakeSVEng
    notes.clear()
    ctrl._switch_model_dir(str(d_sv))
    deadline = time.time() + 5.0
    while ctrl._model_switching and time.time() < deadline:
        overlay.root.update()
        time.sleep(0.02)
    overlay.root.update()
    check("7j switching to non-native-hotword model with non-empty hotwords.txt emits honest note",
          any(i18n.t("notify_hotwords_no_native") % "sense_voice" in n for n in notes),
          repr(notes))
finally:
    M.AsrEngine = orig_eng_cls

# 7f 单实例帮助窗 + Esc 关闭
ctrl._show_help_dialog()
overlay.root.update()
h1 = ctrl._help_win
ctrl._show_help_dialog()
overlay.root.update()
h2 = ctrl._help_win
check("7f help dialog is single-instance", h1 is not None and h1 is h2 and h1.winfo_exists())
h1.event_generate("<Escape>")
overlay.root.update()
check("7g Escape closes help dialog cleanly", ctrl._help_win is None and not h1.winfo_exists())

ctrl.exit_requested = True
ctrl.stop_worker()
ctrl.hook.stop()
overlay.root.quit()
overlay.root.destroy()

check("temp dir cleaned up (no %TEMP% leak)", rmtree_cleanup(_TMP), str(_TMP))
print("MODEL LOADERS & WAVE3 TEST " + ("FAILED: " + ",".join(FAILS) if FAILS else "OK"), flush=True)
sys.exit(1 if FAILS else 0)
