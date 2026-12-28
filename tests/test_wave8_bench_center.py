# -*- coding: utf-8 -*-
"""一体化模型评测中心、持久化缓存与托盘徽标、结构化个人真声库与两阶段 O(M+N) ASR×LLM 组合评测综合测试。"""
import http.server
import json
import os
from pathlib import Path
import socketserver
import sys
import threading
import time
import wave

import numpy as np

from _cleanup import rmtree_cleanup, scratch_dir  # noqa: E402

_TMP = scratch_dir("l-s2t-benchcenter-")
os.environ["LOCAL_SPEAK2TEXT_DATA_DIR"] = _TMP
os.environ["LOCAL_SPEAK2TEXT_CONFIG"] = str(Path(_TMP) / "config.json")

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from template import i18n  # noqa: E402
import bench_cache as BC  # noqa: E402
import bench_suite as BS  # noqa: E402
import combo_bench as CB  # noqa: E402
import pipeline as P  # noqa: E402
import semantic as S  # noqa: E402
import main as M  # noqa: E402

FAILS = []


def check(name, ok, detail=""):
    print(("  ok  " if ok else "  FAIL") + " " + name + ("  " + detail if detail else ""), flush=True)
    if not ok:
        FAILS.append(name)


def pump_until(root, pred, timeout=8.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        root.update()
        if pred():
            return True
        time.sleep(0.02)
    root.update()
    return bool(pred())


def _write_test_wav(path, sec=1.2, amp=0.05):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    n = int(16000 * sec)
    t = np.linspace(0, sec, n, endpoint=False, dtype=np.float32)
    sig = amp * np.sin(2.0 * np.pi * 220.0 * t)
    pcm = np.clip(np.round(sig * 32767.0), -32768, 32767).astype(np.int16)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(pcm.tobytes())
    return path


def _make_fake_asr_dir(root, name, mtype="sense_voice"):
    d = Path(root) / name
    d.mkdir(parents=True, exist_ok=True)
    if mtype == "zipformer":
        for fn in ("encoder.int8.onnx", "decoder.int8.onnx", "joiner.int8.onnx", "tokens.txt"):
            (d / fn).write_bytes(b"stub")
    else:
        (d / "model.int8.onnx").write_bytes(b"stub")
        (d / "tokens.txt").write_text("a 0\n", encoding="utf-8")
    return str(d)


def _make_fake_gguf(path, mb_stub=1):
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    # 合法 GGUF 魔数头 + 足够体积跳过空文件过滤
    p.write_bytes(b"GGUF" + b"\x03\x00\x00\x00" + b"\x00" * (mb_stub * 1024))
    return str(p)


i18n.init("zh")

# ---------- 1. bench_cache 持久化、指纹失效、托盘简短徽标 & 结构化真声用例库 ----------
cache_p = Path(_TMP) / "bench-cache.json"
models_root = Path(_TMP) / "asr-modules"
m_sv = _make_fake_asr_dir(models_root, "sensevoice-small-int8", "sense_voice")
m_zf = _make_fake_asr_dir(models_root, "x-asr-zipformer-int8", "zipformer")
llm_root = Path(_TMP) / "llm-modules"
srv_exe = llm_root / "llama-server.exe"
srv_exe.parent.mkdir(parents=True, exist_ok=True)
srv_exe.write_bytes(b"MZstub")
g_2b = _make_fake_gguf(llm_root / "Qwen3.5-2B-Q4_K_M.gguf")

stamp0 = BC.cache_stamp_for_tray(cache_p)
BC.update_asr_builtin_cache(
    [
        {"name": "sensevoice-small-int8", "path": m_sv, "type": "sense_voice", "ok": True,
         "field_accuracy_pct": 88.8, "accuracy_pct": 90.7, "punct_pct": 88.2, "rtf_long": 0.023, "load_s": 1.2, "cases": []},
        {"name": "x-asr-zipformer-int8", "path": m_zf, "type": "zipformer", "ok": True,
         "field_accuracy_pct": 92.9, "accuracy_pct": 94.1, "punct_pct": 88.4, "rtf_long": 0.025, "load_s": 2.1, "cases": []},
    ],
    suite_version="2.0.0", asr_language="zh", num_threads=8, hotwords_sig="hw1", cache_path=cache_p,
)
stamp1 = BC.cache_stamp_for_tray(cache_p)
mlist = [("sensevoice-small-int8", m_sv, "sense_voice"), ("x-asr-zipformer-int8", m_zf, "zipformer")]
valid_zh = BC.get_valid_asr_builtin_map(mlist, "2.0.0", "zh", 8, "hw1", cache_path=cache_p)
valid_en = BC.get_valid_asr_builtin_map(mlist, "2.0.0", "en", 8, "hw1", cache_path=cache_p)
valid_hw2 = BC.get_valid_asr_builtin_map(mlist, "2.0.0", "zh", 8, "hw2", cache_path=cache_p)
check("1a cache stamp changes on save & fingerprint selectively invalidates lang/hotwords by model type",
      stamp0 != stamp1
      and set(valid_zh) == {"sensevoice-small-int8", "x-asr-zipformer-int8"}
      and set(valid_en) == {"x-asr-zipformer-int8"}   # zipformer ignores asr_language; sense_voice invalidates!
      and set(valid_hw2) == {"sensevoice-small-int8"},  # sense_voice ignores hotwords; zipformer invalidates!
      repr((set(valid_zh), set(valid_en), set(valid_hw2))))

# 托盘徽标优先级：真声 > 实战，且严格 <= 10 字符
badge_field_zh = BC.get_tray_asr_badge("x-asr-zipformer-int8", "zipformer", "zh", "zh", cache_path=cache_p)
BC.update_asr_custom_cache(
    [{"name": "x-asr-zipformer-int8", "path": m_zf, "type": "zipformer", "ok": True,
      "custom_accuracy_pct": 91.4, "custom_count": 2, "cases": []}],
    custom_asr_sig="vsig1", asr_language="zh", num_threads=8, vad_sig="v1", hotwords_sig="hw1", cache_path=cache_p,
)
badge_custom_zh = BC.get_tray_asr_badge("x-asr-zipformer-int8", "zipformer", "zh", "zh", cache_path=cache_p)
badge_custom_en = BC.get_tray_asr_badge("x-asr-zipformer-int8", "zipformer", "zh", "en", cache_path=cache_p)
BC.update_llm_builtin_cache(
    [{"name": "Qwen3.5-2B-Q4_K_M", "path": g_2b, "ok": True, "passed": 22, "total": 24,
      "pass_rate_pct": 91.7, "anti_answer_passed": 4, "anti_answer_total": 4, "p95_s": 1.34, "boot_s": 1.5, "model_mb": 1221.5}],
    server_path=str(srv_exe), threads=8, n_gpu_layers=0, prompt_sig="p1", case_count=24, cache_path=cache_p,
)
badge_llm = BC.get_tray_llm_badge("Qwen3.5-2B-Q4_K_M", cache_path=cache_p)
check("1b compact tray badges prioritize custom over field and stay <=10 chars",
      badge_field_zh == "实战93%"
      and badge_custom_zh == "真声91%"
      and badge_custom_en == "My 91%"
      and badge_llm == "22/24"
      and all(len(x) <= 10 for x in (badge_field_zh, badge_custom_zh, badge_custom_en, badge_llm)),
      repr((badge_field_zh, badge_custom_zh, badge_custom_en, badge_llm)))

# 结构化个人真声用例库：旧版扁平 wav+txt 迁移 + 防幽灵复活 + scope 分离
cdir = Path(_TMP) / "custom-voice-lib"
legacy_wav = _write_test_wav(cdir / "sample_legacy.wav", sec=1.2)
(cdir / "sample_legacy.txt").write_text("老版本录音参考句。", encoding="utf-8")
lib1 = BC.load_voice_library(custom_dir=cdir, lang="zh")
migrated = [c for c in lib1 if not c.get("is_template")]
check("1c voice library loads 4 templates + auto-migrates legacy flat wav+txt",
      len([c for c in lib1 if c.get("is_template")]) == 4
      and len(migrated) == 1
      and migrated[0]["recorded"] and migrated[0]["expected_text"] == "老版本录音参考句。",
      repr([(c["id"], c["recorded"]) for c in lib1]))

# 删除迁移项后即使同名外部文件未彻底清完也不会复活（正常已删盘）
BC.delete_voice_case(migrated[0]["id"], custom_dir=cdir, lang="zh")
# 故意重写同文件名模拟幽灵文件检查 deleted_wavs 守卫
_write_test_wav(cdir / "sample_legacy.wav", sec=1.2)
(cdir / "sample_legacy.txt").write_text("老版本录音参考句。", encoding="utf-8")
lib2 = BC.load_voice_library(custom_dir=cdir, lang="zh")
check("1d deleted_wavs prevents ghost resurrection of deleted migrated files",
      len([c for c in lib2 if not c.get("is_template")]) == 0)

# 录制 1 条 both + 1 条 combo_only，验证 scope_filter 严格隔离
samples_2s = np.full(int(16000 * 1.2), 0.04, dtype=np.float32)
wp_both, dur_both = BC.save_voice_recording("tpl_quiet_fry", samples_2s, custom_dir=cdir, lang="zh")
wp_combo, dur_combo = BC.save_voice_recording("tpl_list_format", samples_2s, custom_dir=cdir, lang="zh")
runnable_asr = BC.load_runnable_voice_cases(custom_dir=cdir, scope_filter=("both",), lang="zh")
runnable_all = BC.load_runnable_voice_cases(custom_dir=cdir, scope_filter=None, lang="zh")
check("1e scope_filter excludes combo_only deliberate-mistake/list clips from pure ASR",
      len(runnable_asr) == 1 and runnable_asr[0]["id"] == "tpl_quiet_fry"
      and len(runnable_all) == 2
      and all(not c["is_field"] and c["is_custom"] for c in runnable_all),
      repr(([c["id"] for c in runnable_asr], [c["id"] for c in runnable_all])))

# WAV 回放后调用 stop_wav_playback 立即可删除 WAV（无 Windows 文件句柄锁死）
tmp_play_wav = _write_test_wav(Path(_TMP) / "play_lock_test.wav", sec=1.5)
ok_play, err_play = BC.play_wav_async(tmp_play_wav)
time.sleep(0.05)
BC.stop_wav_playback()
unlink_ok = False
try:
    tmp_play_wav.unlink()
    unlink_ok = not tmp_play_wav.exists()
except OSError:
    unlink_ok = False
check("1f play_wav_async + stop_wav_playback immediately releases OS file handle for unlink",
      unlink_ok, "ok_play=%s err=%r" % (ok_play, err_play))

# ---------- 2. pipeline.transcribe_clip_realistic + run_benchmark 严格分离/缓存跳过/custom_only RTF ----------
vad_stats = {"closed": 0, "segments_mode": "two"}


class _FakeVadSession:
    def __init__(self):
        self.buf = []

    def accept_samples(self, chunk):
        self.buf.append(chunk)
        return []

    def flush(self):
        if vad_stats["segments_mode"] == "empty":
            return []
        all_s = np.concatenate(self.buf) if self.buf else np.zeros(1600, dtype=np.float32)
        half = len(all_s) // 2
        return [all_s[:half], all_s[half:]]

    def close(self):
        vad_stats["closed"] += 1


class _FakeEng:
    def __init__(self, text_fn=None):
        self.calls = 0
        self._text_fn = text_fn or (lambda arr: "片段%d" % self.calls)

    def recognize(self, arr):
        self.calls += 1
        return self._text_fn(arr)


orig_create_vad = P.create_vad_session
P.create_vad_session = lambda *a, **kw: _FakeVadSession()
try:
    eng_v = _FakeEng()
    out_2seg = P.transcribe_clip_realistic(eng_v, np.ones(16000, dtype=np.float32), use_vad=True)
    vad_stats["segments_mode"] = "empty"
    eng_fb = _FakeEng(lambda arr: "整段兜底")
    out_fb = P.transcribe_clip_realistic(eng_fb, np.ones(16000, dtype=np.float32), use_vad=True)
    check("2a transcribe_clip_realistic segments via VAD, joins parts, closes session & falls back on 0 segments",
          out_2seg == "片段1片段2" and out_fb == "整段兜底" and vad_stats["closed"] == 2,
          repr((out_2seg, out_fb, vad_stats["closed"])))
    # 2e: transcribe_clip_realistic 响应 cancel_event 并对 >28s 0 段长音频分块兜底
    vad_stats["segments_mode"] = "empty"
    chunk_lens = []
    eng_long = _FakeEng(lambda arr: (chunk_lens.append(len(arr)), "长块")[1])
    out_long = P.transcribe_clip_realistic(eng_long, np.ones(16000 * 40, dtype=np.float32), use_vad=True)
    cancel_ev_v = threading.Event()
    cancel_ev_v.set()
    eng_cancel = _FakeEng(lambda arr: "不应识别")
    out_cancel = P.transcribe_clip_realistic(eng_cancel, np.ones(16000 * 2, dtype=np.float32), use_vad=True, cancel_event=cancel_ev_v)
    check("2e transcribe_clip_realistic chunks >28s 0-segment fallback & respects cancel_event",
          len(chunk_lens) >= 2 and all(n <= int(16000 * P.WHISPER_CHUNK_SECONDS) + 1600 for n in chunk_lens)
          and out_long == "长块长块" and out_cancel == "" and eng_cancel.calls == 0,
          repr((chunk_lens, out_long, out_cancel, eng_cancel.calls)))
finally:
    P.create_vad_session = orig_create_vad

# run_benchmark 分模式 + 严格隔离 field_accuracy_pct 与 custom_accuracy_pct + cached_builtin_map 跳过
suite_stub_dir = Path(_TMP) / "suite-stub"
w_f1 = _write_test_wav(suite_stub_dir / "f1.wav", sec=1.2)
w_c1 = _write_test_wav(suite_stub_dir / "c1.wav", sec=1.2)
orig_ensure_suite = BS.ensure_bench_suite
orig_asr_cls = P.AsrEngine
orig_create_vad2 = P.create_vad_session
load_calls = []


class _MockBenchEng:
    def __init__(self, model_dir=None, **kw):
        self.model_dir = model_dir
        self.name = os.path.basename(os.path.normpath(model_dir))
        load_calls.append(self.name)

    def recognize(self, arr):
        time.sleep(0.015)
        # 对内置用例精确命中，对个人真声故意返回完全不同文本，验证绝不污染 field_accuracy_pct 与 accuracy_pct
        if len(arr) > 17000:
            return "今天上午把参数校验补上。"
        return "完全错误的真声转写"


BS.ensure_bench_suite = lambda **kw: {
    "suite_version": "2.0.0",
    "cases": [
        {"id": "f1", "category": "field_quiet", "is_field": True, "is_long": False,
         "label_zh": "轻声底噪", "label_en": "Quiet", "ref_text": "今天上午把参数校验补上。", "wav_path": str(w_f1)},
    ],
}
P.AsrEngine = _MockBenchEng
P.create_vad_session = lambda *a, **kw: _FakeVadSession()
vad_stats["segments_mode"] = "empty"
try:
    custom_clip = [{
        "id": "my1", "title": "我的真声1", "scope": "both", "is_field": True, "is_custom": True,
        "is_long": False, "label_zh": "我的真声1", "label_en": "My 1",
        "ref_text": "然后我现在说得慢一点。", "expected_text": "然后我现在说得慢一点。",
        "wav_path": str(w_c1), "samples": np.full(16000, 0.05, dtype=np.float32), "dur": 1.0,
    }]
    res_all = P.run_benchmark(str(models_root), mode="all", custom_cases=custom_clip)
    r0 = res_all["results"][0]
    check("2b run_benchmark strictly separates built-in accuracy_pct/field_accuracy_pct (100%) from custom_accuracy_pct (<30%) & keeps wav_path",
          r0["field_accuracy_pct"] == 100.0
          and r0["accuracy_pct"] == 100.0
          and r0["custom_accuracy_pct"] is not None and r0["custom_accuracy_pct"] < 30.0
          and all(bool(c.get("wav_path")) for c in r0["cases"]),
          repr((r0["field_accuracy_pct"], r0["accuracy_pct"], r0["custom_accuracy_pct"])))

    # custom_only 模式：rtf_long 必须等于 rtf_short 且非 0
    res_co = P.run_benchmark(str(models_root), mode="custom_only", custom_cases=custom_clip)
    rco = res_co["results"][0]
    check("2c custom_only mode sets positive rtf_long == rtf_short & field_accuracy_pct is None",
          rco["field_accuracy_pct"] is None and rco["rtf_long"] > 0.0 and rco["rtf_long"] == rco["rtf_short"] and rco["custom_count"] == 1,
          repr((rco["field_accuracy_pct"], rco["rtf_short"], rco["rtf_long"])))

    # builtin_only + cached_builtin_map：命中缓存的模型零次调用 AsrEngine
    load_calls.clear()
    res_cached = P.run_benchmark(
        str(models_root),
        mode="builtin_only",
        cached_builtin_map={"sensevoice-small-int8": dict(r0, name="sensevoice-small-int8", ok=True)},
    )
    check("2d builtin_only skips AsrEngine load for cached models and only runs uncached ones",
          load_calls == ["x-asr-zipformer-int8"] and len(res_cached["results"]) == 2,
          repr(load_calls))
finally:
    BS.ensure_bench_suite = orig_ensure_suite
    P.AsrEngine = orig_asr_cls
    P.create_vad_session = orig_create_vad2

# ---------- 3. combo_bench 两阶段 O(M + N) 复杂度、格式分与动态超时 ----------
check("3a score_format_structure scores numbered lists & returns None for single-line sentences",
      CB.score_format_structure("今天两点：\n1. 中午比赛。\n2. 晚上抽签。", "今天两点：\n1. 中午比赛。\n2. 晚上抽签。") == 100.0
      and CB.score_format_structure("今天两点：\n1. 中午比赛。\n2. 晚上抽签。", "今天两点第一中午比赛第二晚上抽签") == 0.0
      and CB.score_format_structure("今天上午开会。", "今天上午开会。") is None)
check("3b dynamic_llm_timeout scales 25..90s for short and 60s long transcripts",
      CB.dynamic_llm_timeout("短句") == 25.0 and CB.dynamic_llm_timeout("字" * 300) == 90.0)


class _MockComboSSE(http.server.BaseHTTPRequestHandler):
    finish_reason = "stop"

    def log_message(self, *a):
        pass

    def do_POST(self):
        n = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(n).decode("utf-8"))
        user_msg = body["messages"][-1]["content"]
        if "主要说两点" in user_msg:
            ans = "今天主要说两点：\n1. 中午前要把比赛比完。\n2. 晚上做好抽签安排。"
        elif "你好测试一下" in user_msg:
            ans = "你好，测试一下。"
        else:
            ans = "然后我现在说得慢一点，总体来看，CPU占用不多，GPU占用在20%左右。"
        chunk = json.dumps({"choices": [{"delta": {"content": ans}, "finish_reason": None}]}).encode("utf-8")
        done = json.dumps({"choices": [{"delta": {}, "finish_reason": self.finish_reason}]}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        self.wfile.write(b"data: " + chunk + b"\n\ndata: " + done + b"\n\ndata: [DONE]\n\n")


srv_combo = socketserver.TCPServer(("127.0.0.1", 0), _MockComboSSE)
srv_combo_port = srv_combo.server_address[1]
threading.Thread(target=srv_combo.serve_forever, daemon=True).start()

orig_create_vad3 = P.create_vad_session
P.create_vad_session = lambda *a, **kw: _FakeVadSession()
vad_stats["segments_mode"] = "empty"
try:
    asr_loads = []
    llm_boots = []

    class _ComboAsr:
        def __init__(self, path):
            self.path = path
            asr_loads.append(os.path.basename(path))

        def recognize(self, arr):
            if len(arr) > 20000:
                return "今天主要说两点第一点就是中午前要把比赛给比完第二点就是晚上做好抽签安排"
            return "然后我现在说得慢一点，总体来看，CPU占用不多，GPU占用在20%左右。"

    def _combo_llm_factory(name, path):
        llm_boots.append(name)
        return ("127.0.0.1", srv_combo_port, "k")

    combo_cases = [
        {"id": "v1", "title": "工位轻声", "scope": "both", "wav_path": wp_both,
         "expected_text": "然后我现在说得慢一点，总体来看，CPU占用不多，GPU占用在20%左右。",
         "samples": np.full(16000, 0.04, dtype=np.float32), "dur": 1.0},
        {"id": "v2", "title": "口述分点", "scope": "combo_only", "wav_path": wp_combo,
         "expected_text": "今天主要说两点：\n1. 中午前要把比赛比完。\n2. 晚上做好抽签安排。",
         "samples": np.full(24000, 0.04, dtype=np.float32), "dur": 1.5},
    ]
    g_4b = _make_fake_gguf(llm_root / "Qwen3.5-4B-Q4_K_M.gguf")
    cres = CB.run_combo_benchmark(
        asr_models=[("sv", m_sv, "sense_voice"), ("zf", m_zf, "zipformer")],
        llm_models=[("llm-2b", g_2b, 1221.5), ("llm-4b", g_4b, 2614.0)],
        cases=combo_cases,
        include_plain_asr=True,
        asr_engine_factory=_ComboAsr,
        llm_endpoint_factory=_combo_llm_factory,
    )
    plain_rows = [r for r in cres["results"] if r["is_plain_asr"]]
    llm_rows = [r for r in cres["results"] if not r["is_plain_asr"]]
    check("3c combo benchmark runs strict O(M + N) stages (2 ASR loads + 2 LLM boots for 6 rows) & scores list format",
          len(asr_loads) == 2 and len(llm_boots) == 2
          and len(cres["results"]) == 6 and len(plain_rows) == 2 and len(llm_rows) == 4
          and all(r["format_pct"] == 100.0 for r in llm_rows)
          and all(r["format_pct"] == 0.0 for r in plain_rows),
          repr((asr_loads, llm_boots, [(r["combo_id"], r["final_acc_pct"], r["format_pct"]) for r in cres["results"]])))

    # 3d: finish_reason="length" 必须触发无损原文回退
    _MockComboSSE.finish_reason = "length"
    try:
        cres_len = CB.run_combo_benchmark(
            asr_models=[("sv", m_sv, "sense_voice")],
            llm_models=[("llm-2b", g_2b, 1221.5)],
            cases=combo_cases[:1],
            include_plain_asr=False,
            asr_engine_factory=_ComboAsr,
            llm_endpoint_factory=_combo_llm_factory,
        )
        c0_st = cres_len["results"][0]["cases"][0]["polish_status"]
        check("3d combo benchmark forwards finish_reason='length' to validate_polished_output and falls back safely",
              c0_st == "fallback", repr(c0_st))
    finally:
        _MockComboSSE.finish_reason = "stop"
finally:
    P.create_vad_session = orig_create_vad3
    srv_combo.shutdown()
    srv_combo.server_close()

# ---------- 4. 无头 Tk 评测中心 UI、浏览不锁热键、不关窗切换、apply_combo 异步串行、生产路径回归 & 托盘徽标 ----------
orig_base = P.BASE_DIR
orig_mdir_4 = P.MODEL_DIR
P.BASE_DIR = str(_TMP)
P.MODEL_DIR = m_sv
overlay = M.Overlay()
ctrl = M.Controller(overlay, None)
notes = []
ctrl.notify = notes.append
overlay.root.after(40, ctrl.poll)


class _FakeRecStream:
    def __init__(self, cb):
        self.cb = cb

    def start(self):
        pass

    def stop(self):
        pass

    def close(self):
        pass


try:
    bc = ctrl.open_bench_center(
        initial_tab="voice",
        recorder_factory=lambda: P.CustomVoiceRecorder(stream_opener=lambda cb: _FakeRecStream(cb), max_seconds=60.0),
        custom_dir=cdir,
        cache_path=cache_p,
    )
    overlay.root.update()
    st = bc.win._center_state
    check("4a Benchmark Center opens non-topmost, resizable, 4 tabs, & DOES NOT lock hotkeys while browsing",
          bc.exists()
          and (not bool(bc.win.attributes("-topmost")))
          and bc.win.resizable() == (1, 1)
          and len(st["notebook"].tabs()) == 4
          and (not ctrl._is_recording_custom_voice()),
          repr((bc.win.resizable(), ctrl._is_recording_custom_voice())))

    # Tab 1 主动录音期间加锁，停止后立即释放
    st["voice"]["select_case"]("tpl_filler_self_correct")
    overlay.root.update()
    st["voice"]["toggle_record"]()
    overlay.root.update()
    locked_during_rec = ctrl._is_recording_custom_voice()
    for _ in range(10):
        st["voice"]["get_recorder"]()._on_audio(np.full((1600, 1), 0.04, dtype=np.float32), 1600, None, None)
    st["voice"]["toggle_record"]()
    overlay.root.update()
    check("4b Tab 1 locks hotkeys ONLY while actively recording and releases immediately on stop",
          locked_during_rec and (not ctrl._is_recording_custom_voice())
          and len(BC.load_runnable_voice_cases(custom_dir=cdir, lang="zh")) == 3)

    # 中英文按钮零裁切
    vbtns = [
        st["voice"]["add_btn"], st["voice"]["open_btn"], st["voice"]["clear_btn"],
        st["voice"]["save_btn"], st["voice"]["rec_btn"], st["voice"]["play_btn"], st["voice"]["del_btn"],
    ]
    no_clip_zh = all(b.winfo_width() >= b.winfo_reqwidth() for b in vbtns)
    check("4c Tab 1 split 3+4 buttons fit with zero clipping in ZH", no_clip_zh,
          repr([(b.cget("text"), b.winfo_width(), b.winfo_reqwidth()) for b in vbtns]))

    # Tab 3 (ASR): 8 列、type 列宽 >= 120、含独立本人真声列、切换模型后不关闭评测中心
    bc.select_tab("asr")
    overlay.root.update()
    atree = st["asr"]["tree"]
    cols_asr = atree["columns"]
    type_w = atree.column("type", "width")
    switched_asr = []
    orig_sw = ctrl._switch_model_dir
    ctrl._switch_model_dir = lambda p: (switched_asr.append(p), True)[1]
    try:
        st["asr"]["switch_selected"]()
        overlay.root.update()
        check("4d Tab 3 has 8 columns (incl. custom_acc, type width >=120) & keeps window OPEN after model switch",
              len(cols_asr) == 8 and "custom_acc" in cols_asr and type_w >= 120
              and len(switched_asr) == 1 and bc.exists(),
              repr((cols_asr, type_w, switched_asr, bc.exists())))
    finally:
        ctrl._switch_model_dir = orig_sw

    # Tab 2 (Combo) + Controller.apply_combo 异步串行编排（先切 ASR -> _on_model_switch_done 自动接续切 LLM，绝不自阻）
    bc.select_tab("combo")
    st["combo"]["render_result"](cres)
    overlay.root.update()
    cdet = st["combo"]["detail_text"].get("1.0", "end")
    check("4e Tab 2 renders 3-line breakdown (Expected / Raw ASR / Final) with inline play tag",
          i18n.t("bc_combo_lbl_expected") in cdet
          and i18n.t("bc_combo_lbl_asr_raw") in cdet
          and i18n.t("bc_combo_lbl_final") in cdet
          and i18n.t("bc_inline_play_tag") in cdet)

    # 模拟异步 ASR 切换 -> 完成后自动触发 _select_llm_model(g_2b, auto_enable=True)
    combo_trace = []
    orig_asr_cls2 = M.AsrEngine
    orig_sel_llm = ctrl._select_llm_model

    class _FakeSwitchEng:
        def __init__(self, model_dir=None):
            self.model_dir = model_dir
            self.model_type = "zipformer"

    M.AsrEngine = _FakeSwitchEng
    ctrl._select_llm_model = lambda f, auto_enable=False: (
        combo_trace.append(("llm", os.path.basename(f), auto_enable, ctrl._model_switching)), True
    )[1]
    try:
        P.MODEL_DIR = m_sv
        ok_ac = ctrl.apply_combo(m_zf, g_2b)
        done_ac = pump_until(overlay.root, lambda: len(combo_trace) == 1, timeout=4.0)
        check("4f apply_combo chains async ASR switch -> LLM switch cleanly WITHOUT _model_switching self-blocking",
              ok_ac and done_ac
              and combo_trace == [("llm", "Qwen3.5-2B-Q4_K_M.gguf", True, False)]
              and bc.exists(),
              repr((ok_ac, done_ac, combo_trace, bc.exists())))
        # apply_combo(same_asr, None) 切纯语音（关闭语义整理）
        P.SEMANTIC_POLISH = True
        ok_plain = ctrl.apply_combo(m_zf, None)
        check("4g apply_combo with llm_path=None switches cleanly to plain ASR (semantic_polish=False)",
              ok_plain and (not P.SEMANTIC_POLISH))
    finally:
        M.AsrEngine = orig_asr_cls2
        ctrl._select_llm_model = orig_sel_llm

    # 托盘顶层唯一「模型评测中心…」入口 + 两个子菜单瘦身无重复评测项 + 紧凑徽标显示
    BC.save_bench_cache(BC.load_bench_cache(cache_p))  # 写入默认 USER_DATA_DIR/bench-cache.json
    tray = object.__new__(M.Tray)
    tray.controller = ctrl
    tray.status_text = "ready"
    top_menu = M.Tray._build_menu(tray)
    top_texts = [str(it.text) for it in top_menu.items if not getattr(it, "separator", False)]
    sub_asr = M.Tray._build_model_submenu(tray)
    sub_llm = M.Tray._build_llm_submenu(tray)
    asr_texts = [str(it.text) for it in sub_asr.items if not getattr(it, "separator", False)]
    llm_texts = [str(it.text) for it in sub_llm.items if not getattr(it, "separator", False)]
    check("4h tray uses single top-level Benchmark Center entry, clean submenus with zero duplicate benchmark items, and compact score badges",
          i18n.t("menu_bench_center") in top_texts
          and i18n.t("menu_bench_center") not in asr_texts
          and i18n.t("menu_bench_center") not in llm_texts
          and any("真声91%" in x for x in asr_texts)
          and any("实战89%" in x for x in asr_texts)
          and any("22/24" in x for x in llm_texts),
          repr((asr_texts, llm_texts)))

    # 4j: 生产路径 Controller._start_combo_benchmark 通过真实 find_llm_assets()["server"] 正常启动（不误报缺少 llama-server.exe）
    combo_srv_seen = []
    orig_run_combo = CB.run_combo_benchmark
    orig_show_modal = ctrl._show_modal_box
    modal_errors = []
    ctrl._show_modal_box = lambda *a, **kw: modal_errors.append(a)
    CB.run_combo_benchmark = lambda **kw: (combo_srv_seen.append(kw.get("server_path", "")), {"cancelled": False, "error": "", "results": []})[1]
    try:
        ctrl._start_combo_benchmark(
            asr_models=[("sensevoice-small-int8", m_sv, "sense_voice")],
            llm_models=[("Qwen3.5-2B-Q4_K_M", g_2b, 1221.5)],
            cases=combo_cases[:1],
            include_plain_asr=False,
            cache_path=cache_p,
        )
        pump_until(overlay.root, lambda: not ctrl._bench_running, timeout=4.0)
        check("4j Controller._start_combo_benchmark resolves find_llm_assets()['server'] without false missing-server error",
              modal_errors == [] and len(combo_srv_seen) == 1 and combo_srv_seen[0].lower().endswith("llama-server.exe"),
              repr((modal_errors, combo_srv_seen)))
    finally:
        CB.run_combo_benchmark = orig_run_combo
        ctrl._show_modal_box = orig_show_modal

    # 4k: 生产路径 Controller._start_asr_benchmark 读真实 manifest['suite_version'] 命中缓存 + 历史无 wav_path 条目走 default_suite_dir 不崩
    real_hw_sig = BC.hotwords_fingerprint(P.load_hotwords())
    BC.update_asr_builtin_cache(
        [
            {"name": "sensevoice-small-int8", "path": m_sv, "type": "sense_voice", "ok": True,
             "field_accuracy_pct": 88.8, "accuracy_pct": 90.7, "punct_pct": 88.2, "rtf_long": 0.023, "load_s": 1.2, "cases": []},
            {"name": "x-asr-zipformer-int8", "path": m_zf, "type": "zipformer", "ok": True,
             "field_accuracy_pct": 92.9, "accuracy_pct": 94.1, "punct_pct": 88.4, "rtf_long": 0.025, "load_s": 2.1, "cases": []},
        ],
        suite_version="2.0.0", asr_language="zh", num_threads=8, hotwords_sig=real_hw_sig, cache_path=cache_p,
    )
    cached_seen = []
    orig_rb_4k = M.run_benchmark
    M.run_benchmark = lambda *a, **kw: (cached_seen.append(set((kw.get("cached_builtin_map") or {}).keys())), {"cancelled": True, "results": []})[1]
    try:
        ctrl._start_asr_benchmark(mode="builtin_only", force_retest=False, custom_dir=cdir, cache_path=cache_p)
        pump_until(overlay.root, lambda: not ctrl._bench_running, timeout=4.0)
        # 无 wav_path 的历史内置明细渲染不得抛 AttributeError
        bc._a_render_detail({
            "name": "sensevoice-small-int8", "path": m_sv, "type": "sense_voice", "ok": True,
            "rtf_long": 0.03, "cases": [{"id": "01_daily_cn", "is_custom": False, "is_field": False,
            "label_zh": "清晰基线", "label_en": "Clean", "rtf": 0.03, "ref": "你好", "hyp": "你好", "accuracy_pct": 100.0, "punct_pct": 100.0}],
        })
        check("4k Controller._start_asr_benchmark reads manifest['suite_version'] & hits cache; detail fallback uses default_suite_dir cleanly",
              len(cached_seen) == 1 and cached_seen[0] == {"sensevoice-small-int8", "x-asr-zipformer-int8"},
              repr(cached_seen))
    finally:
        M.run_benchmark = orig_rb_4k

    # 4l: 测速期间禁用 Tab 1 写操作、后台隐藏不取消、销毁关窗立即置位 cancel_event 且永不跌落旧弹窗
    ev_bg_test = threading.Event()
    started_4l = threading.Event()
    orig_rb_4l = M.run_benchmark

    def _block_rb(*a, **kw):
        started_4l.set()
        ce = kw.get("cancel_event")
        while ce is not None and not ce.is_set() and not ev_bg_test.is_set():
            time.sleep(0.02)
        return {"cancelled": bool(ce and ce.is_set()), "results": []}

    M.run_benchmark = _block_rb
    try:
        ctrl._start_asr_benchmark(mode="builtin_only", force_retest=True, custom_dir=cdir, cache_path=cache_p)
        started_4l.wait(3.0)
        overlay.root.update()
        tab1_disabled = str(st["voice"]["add_btn"].cget("state")) == "disabled"
        bc._on_run_in_bg()
        overlay.root.update()
        bg_not_cancelled = ctrl._bench_bg and (not ctrl._bench_cancel_ev.is_set()) and bc.exists()
        ce_ref = ctrl._bench_cancel_ev
        bc.close()
        overlay.root.update()
        close_cancelled = ce_ref.is_set()
        pump_until(overlay.root, lambda: not ctrl._bench_running, timeout=4.0)
        check("4l running disables Tab 1 writes, background keeps running, closing center cancels worker & never pops legacy window",
              tab1_disabled and bg_not_cancelled and close_cancelled and ctrl._bench_result_win is None,
              repr((tab1_disabled, bg_not_cancelled, close_cancelled, ctrl._bench_result_win)))
    finally:
        ev_bg_test.set()
        M.run_benchmark = orig_rb_4l

    # 4m: 再次点击顶层入口（initial_tab=None）自动记住上次停留页签
    bc_mem = ctrl.open_bench_center(initial_tab="llm", custom_dir=cdir, cache_path=cache_p)
    overlay.root.update()
    bc_mem.close()
    overlay.root.update()
    bc_reopen = ctrl.open_bench_center(initial_tab=None, custom_dir=cdir, cache_path=cache_p)
    overlay.root.update()
    remembered_tab = bc_reopen.current_tab_key()
    bc_reopen.close()
    overlay.root.update()
    check("4m reopening Benchmark Center with initial_tab=None remembers last visited tab",
          remembered_tab == "llm", repr(remembered_tab))

    # 4n: Wave 9 统一真声解码单通道（Combo <-> ASR 单测双向 0ms 复用、仅 scope='both' 回写 asr_custom+托盘、取消不落脏缓存、删录音即淘汰）
    uni_cache = Path(_TMP) / "unified-channel-cache.json"
    uni_cdir = Path(_TMP) / "unified-voice-lib"
    BC.save_voice_recording("tpl_quiet_fry", samples_2s, custom_dir=uni_cdir, lang="zh")
    BC.save_voice_recording("tpl_list_format", samples_2s, custom_dir=uni_cdir, lang="zh")
    uni_all_cases = BC.load_runnable_voice_cases(custom_dir=uni_cdir, scope_filter=None, lang="zh")
    uni_both_cases = BC.load_runnable_voice_cases(custom_dir=uni_cdir, scope_filter=("both",), lang="zh")
    uni_loads = []

    class _UniAsr:
        def __init__(self, path):
            self.path = path
            uni_loads.append(os.path.basename(path))

        def recognize(self, arr):
            return "然后我现在说得慢一点，总体来看，CPU占用不多，GPU占用在20%左右，偶尔有几个错别字需要分点核对。"

    orig_vad_4n = P.create_vad_session
    orig_asr_4n = P.AsrEngine
    P.create_vad_session = lambda *a, **kw: _FakeVadSession()
    vad_stats["segments_mode"] = "empty"
    try:
        # 1) 取消中途严禁落脏缓存
        ev_c_4n = threading.Event()
        ev_c_4n.set()
        canc_flag, _ = P.decode_voice_clips_cached(
            [("sensevoice-small-int8", m_sv, "sense_voice")],
            uni_all_cases,
            cache_path=uni_cache,
            use_cache=True,
            cancel_event=ev_c_4n,
            asr_engine_factory=_UniAsr,
        )
        cache_after_cancel = BC.load_bench_cache(uni_cache)
        # 2) 首次跑组合评测 -> 解码 1 次，写入 asr_voice_decodes 并自动把 scope='both' 投影进 asr_custom + 托盘真声徽标
        r_c1 = CB.run_combo_benchmark(
            asr_models=[("sensevoice-small-int8", m_sv, "sense_voice")],
            llm_models=[],
            cases=uni_all_cases,
            include_plain_asr=True,
            asr_engine_factory=_UniAsr,
            cache_path=uni_cache,
            use_voice_cache=True,
            force_redecode_asr=False,
        )
        loads_after_c1 = len(uni_loads)
        badge_synced = BC.get_tray_asr_badge("sensevoice-small-int8", "sense_voice", "zh", "zh", cache_path=uni_cache)
        c_custom_sec = BC.load_bench_cache(uni_cache).get("asr_custom", {}).get("sensevoice-small-int8", {})
        c_custom_ids = [x["id"] for x in ((c_custom_sec.get("row") or {}).get("cases") or [])]
        # 3) 二次跑组合（force_redecode_asr=False）-> 0 次 ASR 加载，全量 0ms 复用！
        r_c2 = CB.run_combo_benchmark(
            asr_models=[("sensevoice-small-int8", m_sv, "sense_voice")],
            llm_models=[],
            cases=uni_all_cases,
            include_plain_asr=True,
            asr_engine_factory=_UniAsr,
            cache_path=uni_cache,
            use_voice_cache=True,
            force_redecode_asr=False,
        )
        loads_after_c2 = len(uni_loads)
        # 4) 切去 Tab 3 跑 custom_only（use_voice_cache=True）-> 同样 0 次加载直接复用同一通道！
        P.AsrEngine = lambda model_dir=None, **kw: _UniAsr(model_dir)
        r_asr_reuse = P.run_benchmark(
            str(models_root),
            mode="custom_only",
            custom_cases=uni_both_cases,
            cache_path=uni_cache,
            use_voice_cache=True,
            force_voice_retest=False,
        )
        # 只应为未解码的 x-asr-zipformer-int8 加载 1 次，sensevoice-small-int8 0 次加载
        loads_after_tab3 = list(uni_loads)
        # 5) 强制重解语音 -> 再次调用 ASR
        r_c3 = CB.run_combo_benchmark(
            asr_models=[("sensevoice-small-int8", m_sv, "sense_voice")],
            llm_models=[],
            cases=uni_all_cases,
            include_plain_asr=True,
            asr_engine_factory=_UniAsr,
            cache_path=uni_cache,
            use_voice_cache=True,
            force_redecode_asr=True,
        )
        # 6) 删除录音立即淘汰 asr_voice_decodes 对应 clip
        BC.delete_voice_recording("tpl_quiet_fry", custom_dir=uni_cdir, lang="zh", cache_path=uni_cache)
        clips_after_del = (
            BC.load_bench_cache(uni_cache)
            .get("asr_voice_decodes", {})
            .get("sensevoice-small-int8", {})
            .get("clips", {})
        )
        check("4n unified voice decode channel syncs Combo <-> ASR <-> Tray (both-only projection, 0ms reuse, force re-decode, cancel-safe, delete eviction)",
              canc_flag is True
              and cache_after_cancel.get("asr_voice_decodes") == {}
              and loads_after_c1 == 1
              and r_c1.get("synced_asr_custom") == 1
              and badge_synced == "真声100%"
              and c_custom_ids == ["tpl_quiet_fry"]   # combo_only tpl_list_format MUST NOT pollute asr_custom!
              and loads_after_c2 == 1 and r_c2.get("reused_asr_clips") == 2 and r_c2.get("decoded_asr_clips") == 0
              and loads_after_tab3 == ["sensevoice-small-int8", "x-asr-zipformer-int8"]
              and len(uni_loads) == 3 and r_c3.get("decoded_asr_clips") == 2
              and "tpl_quiet_fry" not in clips_after_del
              and "tpl_list_format" in clips_after_del,
              repr((loads_after_c1, loads_after_c2, loads_after_tab3, badge_synced, c_custom_ids, r_c2.get("reused_asr_clips"), set(clips_after_del))))
    finally:
        P.create_vad_session = orig_vad_4n
        P.AsrEngine = orig_asr_4n

    # 4o: Tab 2 展示 3 态防聊天健康标签与「强制重解语音」复选框（中英文 920px 零裁切）
    BC.update_llm_builtin_cache(
        [
            {"name": "Qwen3.5-2B-Q4_K_M", "path": g_2b, "ok": True, "passed": 23, "total": 24,
             "pass_rate_pct": 95.8, "anti_answer_passed": 4, "anti_answer_total": 4, "p95_s": 1.6, "boot_s": 1.6, "model_mb": 1221.5},
            {"name": "Qwen3.5-4B-Q4_K_M", "path": g_4b, "ok": True, "passed": 20, "total": 24,
             "pass_rate_pct": 83.3, "anti_answer_passed": 2, "anti_answer_total": 4, "p95_s": 3.5, "boot_s": 2.6, "model_mb": 2614.0},
        ],
        server_path=str(srv_exe), threads=8, n_gpu_layers=0, prompt_sig="p2", case_count=24, cache_path=cache_p,
    )
    for lang_chk in ("zh", "en"):
        i18n.init(lang_chk)
        bc_c2 = ctrl.open_bench_center(initial_tab="combo", custom_dir=cdir, cache_path=cache_p)
        bc_c2.win.geometry("920x600")
        overlay.root.update()
        st_c2 = bc_c2.win._center_state
        st_c2["combo"]["render_result"]({
            "best_combo_id": "sv||Qwen3.5-2B-Q4_K_M",
            "results": [
                {"combo_id": "sv||Qwen3.5-2B-Q4_K_M", "asr_name": "sv", "asr_path": m_sv, "asr_type": "sense_voice",
                 "llm_name": "Qwen3.5-2B-Q4_K_M", "llm_path": g_2b, "is_plain_asr": False, "ok": True,
                 "final_acc_pct": 95.0, "format_pct": 100.0, "asr_wait_10s": 0.3, "avg_llm_s": 1.2, "total_wait_10s": 1.5, "cases": []},
                {"combo_id": "sv||Qwen3.5-4B-Q4_K_M", "asr_name": "sv", "asr_path": m_sv, "asr_type": "sense_voice",
                 "llm_name": "Qwen3.5-4B-Q4_K_M", "llm_path": g_4b, "is_plain_asr": False, "ok": True,
                 "final_acc_pct": 92.0, "format_pct": 100.0, "asr_wait_10s": 0.3, "avg_llm_s": 2.5, "total_wait_10s": 2.8, "cases": []},
            ],
        })
        overlay.root.update()
        det_ok = st_c2["combo"]["detail_text"].get("1.0", "end")
        cb_force = st_c2["combo"]["force_redecode_cb"]
        cb_plain = st_c2["combo"]["include_plain_cb"]
        no_clip_c2 = (
            cb_force.winfo_width() >= cb_force.winfo_reqwidth()
            and cb_plain.winfo_width() >= cb_plain.winfo_reqwidth()
        )
        check("4o [%s] Tab 2 renders Anti-Answer health badge and 920px symmetric header checkboxes with zero clipping" % lang_chk,
              (i18n.t("bc_combo_aa_ok") % (4, 4)) in det_ok and no_clip_c2,
              repr((det_ok.splitlines()[0] if det_ok.splitlines() else "", cb_force.winfo_width(), cb_force.winfo_reqwidth())))
        bc_c2.close()
        overlay.root.update()
    i18n.init("zh")

    # 4p: Tab 1 禁用最后一条 scope='both' 真声立即清空 asr_custom + 托盘幽灵真声徽标并刷新托盘，重新勾选 0ms 瞬时恢复
    ghost_cache = Path(_TMP) / "ghost-badge-cache.json"
    ghost_cdir = Path(_TMP) / "ghost-voice-lib"
    BC.save_voice_recording("tpl_quiet_fry", samples_2s, custom_dir=ghost_cdir, lang="zh")
    ghost_both = BC.load_runnable_voice_cases(custom_dir=ghost_cdir, scope_filter=("both",), lang="zh")
    BC.update_asr_voice_decodes(
        {
            "sensevoice-small-int8": {
                "path": m_sv, "type": "sense_voice", "load_s": 1.0,
                "clips": {
                    "tpl_quiet_fry": {
                        "wav_fp": BC.file_fingerprint(ghost_both[0]["wav_path"]),
                        "dur": ghost_both[0]["dur"],
                        "raw_asr": ghost_both[0]["expected_text"],
                        "asr_s": 0.1, "rtf": 0.08,
                    }
                },
            }
        },
        asr_language="zh", num_threads=8,
        vad_sig=BC.vad_settings_fingerprint(P.current_vad_settings()),
        hotwords_sig=BC.hotwords_fingerprint(P.load_hotwords()),
        cache_path=ghost_cache,
        extra_fp_fn=P._punct_extra_fp,
    )
    BC.project_asr_custom_from_voice_decodes(
        [("sensevoice-small-int8", m_sv, "sense_voice")],
        ghost_both,
        asr_language="zh", num_threads=8,
        vad_sig=BC.vad_settings_fingerprint(P.current_vad_settings()),
        hotwords_sig=BC.hotwords_fingerprint(P.load_hotwords()),
        cache_path=ghost_cache,
        extra_fp_fn=P._punct_extra_fp,
    )
    tray_refreshes = []
    orig_tray_4p = ctrl.tray
    ctrl.tray = type("_T", (), {"refresh": lambda self: tray_refreshes.append(1)})()
    try:
        bc_g = ctrl.open_bench_center(initial_tab="voice", custom_dir=ghost_cdir, cache_path=ghost_cache)
        overlay.root.update()
        st_g = bc_g.win._center_state
        badge_before = BC.get_tray_asr_badge("sensevoice-small-int8", "sense_voice", "zh", "zh", cache_path=ghost_cache)
        st_g["voice"]["select_case"]("tpl_quiet_fry")
        st_g["voice"]["enabled_var"].set(False)
        st_g["voice"]["save_current"]()
        overlay.root.update()
        badge_disabled = BC.get_tray_asr_badge("sensevoice-small-int8", "sense_voice", "zh", "zh", cache_path=ghost_cache)
        # 重新勾选 -> 利用保留的 asr_voice_decodes 0ms 瞬时恢复真声徽标
        st_g["voice"]["enabled_var"].set(True)
        st_g["voice"]["save_current"]()
        overlay.root.update()
        badge_restored = BC.get_tray_asr_badge("sensevoice-small-int8", "sense_voice", "zh", "zh", cache_path=ghost_cache)
        bc_g.close()
        overlay.root.update()
        check("4p disabling last scope='both' clip clears ghost tray badge & re-enabling restores it in 0ms from asr_voice_decodes",
              badge_before == "真声100%" and badge_disabled == "" and badge_restored == "真声100%" and len(tray_refreshes) >= 2,
              repr((badge_before, badge_disabled, badge_restored, len(tray_refreshes))))
    finally:
        ctrl.tray = orig_tray_4p

    # 英文界面开窗无异常且 Tab 1 按钮无裁切
    i18n.init("en")
    bc_en = ctrl.open_bench_center(initial_tab="voice", custom_dir=cdir, cache_path=cache_p)
    overlay.root.update()
    st_en = bc_en.win._center_state
    vbtns_en = [
        st_en["voice"]["add_btn"], st_en["voice"]["open_btn"], st_en["voice"]["clear_btn"],
        st_en["voice"]["save_btn"], st_en["voice"]["rec_btn"], st_en["voice"]["play_btn"], st_en["voice"]["del_btn"],
    ]
    no_clip_en = all(b.winfo_width() >= b.winfo_reqwidth() for b in vbtns_en)
    check("4i English Benchmark Center renders cleanly with zero Tab 1 button clipping", no_clip_en,
          repr([(b.cget("text"), b.winfo_width(), b.winfo_reqwidth()) for b in vbtns_en]))
    bc_en.close()
    overlay.root.update()
    i18n.init("zh")
finally:
    P.BASE_DIR = orig_base
    P.MODEL_DIR = orig_mdir_4
    ctrl.exit_requested = True
    ctrl.close_bench_center()
    ctrl.stop_worker()
    ctrl.hook.stop()
    overlay.root.quit()
    overlay.root.destroy()

check("5 temp dir cleaned up (no %TEMP% leak)", rmtree_cleanup(_TMP), str(_TMP))
print("BENCH CENTER TEST " + ("FAILED: " + ",".join(FAILS) if FAILS else "OK"), flush=True)
sys.exit(1 if FAILS else 0)
