# -*- coding: utf-8 -*-
"""结构化热词词典、模拟热词专项评测（ASR + LLM）、托盘与评测中心热词能力可视化回归测试。"""
import os
from pathlib import Path
import sys
import threading
import time
import wave

import numpy as np

from _cleanup import rmtree_cleanup, scratch_dir  # noqa: E402

_TMP = scratch_dir("l-s2t-hotwords-")
os.environ["LOCAL_SPEAK2TEXT_DATA_DIR"] = _TMP
os.environ["LOCAL_SPEAK2TEXT_CONFIG"] = str(Path(_TMP) / "config.json")

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from template import i18n  # noqa: E402
import bench_cache as BC  # noqa: E402
import bench_suite as BS  # noqa: E402
import hotwords as HW  # noqa: E402
import pipeline as P  # noqa: E402
import semantic as S  # noqa: E402
import semantic_bench as SB  # noqa: E402
import main as M  # noqa: E402

FAILS = []


def check(name, ok, detail=""):
    print(("  ok  " if ok else "  FAIL") + " " + name + ("  " + detail if detail else ""), flush=True)
    if not ok:
        FAILS.append(name)


def _write_wav(path, sec=1.0):
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    pcm = np.zeros(int(16000 * sec), dtype=np.int16)
    with wave.open(str(p), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(pcm.tobytes())
    return p


def _mk_asr_dir(root, name, mtype="sense_voice"):
    d = Path(root) / name
    d.mkdir(parents=True, exist_ok=True)
    if mtype == "zipformer":
        for fn in ("encoder.int8.onnx", "decoder.int8.onnx", "joiner.int8.onnx", "tokens.txt"):
            (d / fn).write_bytes(b"stub")
    elif mtype == "qwen3_asr":
        (d / "conv_frontend.onnx").write_bytes(b"stub")
        (d / "encoder.int8.onnx").write_bytes(b"stub")
        (d / "decoder.int8.onnx").write_bytes(b"stub")
        (d / "tokenizer").mkdir(exist_ok=True)
        (d / "tokenizer" / "vocab.json").write_text("{}", encoding="utf-8")
    elif mtype == "fire_red_asr":
        (d / "encoder.int8.onnx").write_bytes(b"stub")
        (d / "decoder.int8.onnx").write_bytes(b"stub")
        (d / "tokens.txt").write_text("a 0\n", encoding="utf-8")
    else:
        (d / "model.int8.onnx").write_bytes(b"stub")
        (d / "tokens.txt").write_text("a 0\n", encoding="utf-8")
    return str(d)


# ---------- 1. 结构化热词解析（=> 固定纠偏 / ~ 关联简称 / 兼容旧 = 与 <=）、双层消费与无损前置指南 ----------
raw_txt_a = """
# comment
VS Code

[后端开发]
FastAPI | Python 接口开发框架
Kubernetes ~ K8s | 容器编排平台
库伯内蒂斯, 酷伯内蒂斯 => Kubernetes
PostgreSQL ~ Postgres, PG | 关系型数据库
发斯特API => FastAPI
VeloFlow = 伟洛流, 微流 | 自动化工作流引擎
velo-cli <= Vivo CLI / Video CLI | 配套命令行工具
"""
raw_txt_b = """
[后端开发]
酷伯内蒂斯, 库伯内蒂斯 => Kubernetes ~ K8s | 容器编排平台
PostgreSQL ~ PG, Postgres | 关系型数据库
发斯特API => FastAPI | Python 接口开发框架
velo-cli = Video CLI, Vivo CLI | 配套命令行工具
VeloFlow = 微流, 伟洛流 | 自动化工作流引擎
[通用]
VS Code
"""
entries_a = HW.parse_hotwords_text(raw_txt_a)
terms_a = HW.extract_hotword_terms(entries_a)
by_t = {e["term"]: e for e in entries_a}
check("1a structured parser handles =>, ~ related abbrevs, legacy =/<=, merges dupes & excludes left misrecognitions from ASR",
      terms_a == ["VS Code", "FastAPI", "Kubernetes", "K8s", "PostgreSQL", "Postgres", "PG", "VeloFlow", "velo-cli"]
      and "库伯内蒂斯" not in terms_a and "发斯特API" not in terms_a
      and by_t["Kubernetes"]["section"] == "后端开发"
      and by_t["Kubernetes"]["related"] == ["K8s"]
      and by_t["Kubernetes"]["aliases"] == ["库伯内蒂斯", "酷伯内蒂斯"]
      and by_t["Kubernetes"]["note"] == "容器编排平台"
      and by_t["PostgreSQL"]["related"] == ["Postgres", "PG"]
      and by_t["FastAPI"]["aliases"] == ["发斯特API"]
      and by_t["VeloFlow"]["aliases"] == ["伟洛流", "微流"]
      and by_t["velo-cli"]["aliases"] == ["Vivo CLI", "Video CLI"],
      repr((terms_a, by_t.get("Kubernetes"))))

fmt_a = HW.format_hotwords_for_llm(entries_a)
fmt_b = HW.format_hotwords_for_llm(HW.parse_hotwords_text(raw_txt_b))
check("1b LLM structured glossary is byte-deterministic regardless of term/related/alias order (KV cache safe)",
      fmt_a == fmt_b
      and "【后端开发】" in fmt_a
      and "库伯内蒂斯 / 酷伯内蒂斯 → Kubernetes | 关联简称：K8s | 容器编排平台" in fmt_a
      and "PostgreSQL | 关联简称：PG, Postgres | 关系型数据库" in fmt_a
      and "发斯特API → FastAPI | Python 接口开发框架" in fmt_a,
      repr((fmt_a == fmt_b, fmt_a[:260])))

# 确认中英文模板均不含个人私域项目名且展示新标准 => 与 ~ 语法
tpl_zh = HW.hotwords_template_text("zh")
tpl_en = HW.hotwords_template_text("en")
check("1b-2 hotwords templates contain zero personal project names and teach => and ~ cleanly",
      ("reme" not in tpl_zh.lower()) and ("reme" not in tpl_en.lower())
      and ("=>" in tpl_zh) and ("~" in tpl_zh)
      and ("=>" in tpl_en) and ("~" in tpl_en))

# 无示例头的既有旧 hotwords.txt：ensure_guide=True 必须无损前置示例头且保留原词条
legacy_hw = Path(_TMP) / "legacy_hotwords.txt"
legacy_hw.write_text("VS Code\nFastAPI\nKubernetes ~ K8s\n", encoding="utf-8")
HW.ensure_hotwords_file(legacy_hw, lang="zh", ensure_guide=True)
after_1 = legacy_hw.read_text(encoding="utf-8")
HW.ensure_hotwords_file(legacy_hw, lang="zh", ensure_guide=True)
after_2 = legacy_hw.read_text(encoding="utf-8")
check("1c ensure_guide=True prepends commented syntax guide idempotently without losing user terms",
      HW.HOTWORD_GUIDE_MARKER in after_1
      and after_1 == after_2
      and HW.load_hotwords_from_file(legacy_hw) == ["VS Code", "FastAPI", "Kubernetes", "K8s"],
      repr(HW.load_hotwords_from_file(legacy_hw)))


# ---------- 2. 模拟热词清单 & 命中评分器 ----------
hw_manifest = BS.load_hotword_manifest()
hw_cases = hw_manifest.get("cases") or []
check("2a hotword_manifest.json loads cleanly with 4 cross-domain cases and 16 targets",
      len(hw_cases) == 4
      and sum(len(c.get("targets") or []) for c in hw_cases) == 16,
      repr([c["id"] for c in hw_cases]))

sc_hw = BS.score_hotword_hits(
    ["Kubernetes", "sherpa-onnx", "FastAPI", "阿托伐他汀", "API"],
    "用 fastapi 和 sherpa onnx 跑 kubernetes，顺便检查 rapid 里的阿托伐他汀",
)
check("2b score_hotword_hits handles case/space/hyphen tolerance while guarding English word boundaries",
      sc_hw["hits"] == 4
      and "API" in sc_hw["missed"]
      and set(sc_hw["matched"]) == {"Kubernetes", "sherpa-onnx", "FastAPI", "阿托伐他汀"},
      repr(sc_hw))


# ---------- 3. ASR 模拟热词专项评测：不支持标 None（非 0%）+ 支持模型对比基线 vs 增益 ----------
mroot = Path(_TMP) / "asr-models"
d_fr = _mk_asr_dir(mroot, "fireredasr2-aed-int8", "fire_red_asr")
d_sv = _mk_asr_dir(mroot, "sensevoice-small-int8", "sense_voice")
d_qw = _mk_asr_dir(mroot, "qwen3-asr-0.6B", "qwen3_asr")
d_zf = _mk_asr_dir(mroot, "x-asr-zipformer-zh-en-punct-int8", "zipformer")

# 写入个人热词干扰词，核验模拟热词测试绝不混入用户个人 hotwords.txt
P.hotwords_path().write_text("PersonalSecretWord\n", encoding="utf-8")

hw_wav1 = _write_wav(Path(_TMP) / "sim_hw1.wav", sec=1.0)
hw_wav2 = _write_wav(Path(_TMP) / "sim_hw2.wav", sec=1.0)
eng_calls = []
live_engs = [0]
max_live = [0]

orig_ensure_hw = BS.ensure_hotword_suite
orig_asr_cls = P.AsrEngine
orig_iter = P.iter_model_dirs
try:
    BS.ensure_hotword_suite = lambda **_kw: {
        "suite_version": "1.0.0",
        "cases": [
            {"id": "hw1", "category": "tech", "label_zh": "技术", "label_en": "Tech",
             "ref_text": "用Kubernetes和Grafana", "wav_path": str(hw_wav1),
             "hotwords": ["Kubernetes", "Grafana"], "targets": ["Kubernetes", "Grafana"]},
            {"id": "hw2", "category": "med", "label_zh": "医疗", "label_en": "Med",
             "ref_text": "吃阿托伐他汀和二甲双胍", "wav_path": str(hw_wav2),
             "hotwords": ["阿托伐他汀", "二甲双胍"], "targets": ["阿托伐他汀", "二甲双胍"]},
        ],
    }
    P.iter_model_dirs = lambda _d: [
        ("fireredasr2-aed-int8", d_fr, "fire_red_asr"),
        ("sensevoice-small-int8", d_sv, "sense_voice"),
        ("qwen3-asr-0.6B", d_qw, "qwen3_asr"),
        ("x-asr-zipformer-zh-en-punct-int8", d_zf, "zipformer"),
    ]

    class _MockHwEng:
        def __init__(self, model_dir=None, hotwords=None, **_kw):
            self.name = os.path.basename(os.path.normpath(model_dir))
            self.hotwords = list(hotwords) if hotwords is not None else []
            eng_calls.append((self.name, list(self.hotwords)))
            live_engs[0] += 1
            max_live[0] = max(max_live[0], live_engs[0])

        def __del__(self):
            live_engs[0] = max(0, live_engs[0] - 1)

        def recognize(self, _samples):
            if not self.hotwords:
                return "用库伯内蒂斯和Grafana吃阿托法他丁和二甲双胍"
            if "qwen3" in self.name:
                return "用Kubernetes和Grafana吃阿托伐他汀和二甲双胍"
            return "用Kubernetes和Grafana吃阿托法他丁和二甲双胍"

    P.AsrEngine = _MockHwEng
    res_hw = P.run_asr_hotword_benchmark(str(mroot))
    by_name = {r["name"]: r for r in res_hw["results"]}
    check("3a non-native ASR models skip loading & report hotword_supported=False, recall=None (NEVER 0%)",
          not by_name["fireredasr2-aed-int8"]["hotword_supported"]
          and by_name["fireredasr2-aed-int8"]["hotword_recall_pct"] is None
          and not by_name["sensevoice-small-int8"]["hotword_supported"]
          and by_name["sensevoice-small-int8"]["hotword_recall_pct"] is None
          and all(n not in ("fireredasr2-aed-int8", "sensevoice-small-int8") for n, _ in eng_calls),
          repr((by_name["fireredasr2-aed-int8"]["hotword_recall_pct"], eng_calls)))

    check("3b native ASR models run baseline [] then simulated hotwords serially (max_live=1, zero personal hotword leak)",
          by_name["qwen3-asr-0.6B"]["hotword_supported"] is True
          and by_name["qwen3-asr-0.6B"]["hotword_base_recall_pct"] == 50.0
          and by_name["qwen3-asr-0.6B"]["hotword_recall_pct"] == 100.0
          and by_name["qwen3-asr-0.6B"]["hotword_gain_pct"] == 50.0
          and by_name["x-asr-zipformer-zh-en-punct-int8"]["hotword_recall_pct"] == 75.0
          and max_live[0] == 1
          and all("PersonalSecretWord" not in hw for _, hw in eng_calls),
          repr((by_name["qwen3-asr-0.6B"]["hotword_recall_pct"], max_live[0])))

    # 3c: 缓存写入与命中校验
    cpath = Path(_TMP) / "hw-cache.json"
    BC.update_asr_hotword_cache(res_hw["results"], suite_version="1.0.0", asr_language="zh", num_threads=8, cache_path=cpath)
    valid_map = BC.get_valid_asr_hotword_map(P.iter_model_dirs(str(mroot)), "1.0.0", "zh", 8, cache_path=cpath)
    check("3c asr_hotword cache persists and validates cleanly",
          set(valid_map.keys()) == {"fireredasr2-aed-int8", "sensevoice-small-int8", "qwen3-asr-0.6B", "x-asr-zipformer-zh-en-punct-int8"}
          and valid_map["qwen3-asr-0.6B"]["hotword_recall_pct"] == 100.0
          and valid_map["fireredasr2-aed-int8"]["hotword_recall_pct"] is None,
          repr(list(valid_map.keys())))
finally:
    BS.ensure_hotword_suite = orig_ensure_hw
    P.AsrEngine = orig_asr_cls
    P.iter_model_dirs = orig_iter


# ---------- 4. 托盘菜单与评测中心 UI：热词能力标记、不支持 vs 待测 vs 分数、920px 零裁切与 Hover Tooltip ----------
i18n.init("zh")
overlay = M.Overlay()
ctrl = M.Controller(overlay, None)
ctrl._active_models_dir = lambda: str(mroot)
llm_dir = Path(_TMP) / "llm-models"
llm_dir.mkdir(exist_ok=True)
(llm_dir / "Qwen3.5-2B-Q4_K_M.gguf").write_bytes(b"GGUF" + b"\x00" * 1024)
ctrl._llm_models_dir = lambda: str(llm_dir)

orig_iter2 = P.iter_model_dirs
P.iter_model_dirs = lambda _d: [
    ("fireredasr2-aed-int8", d_fr, "fire_red_asr"),
    ("sensevoice-small-int8", d_sv, "sense_voice"),
    ("qwen3-asr-0.6B", d_qw, "qwen3_asr"),
    ("x-asr-zipformer-zh-en-punct-int8", d_zf, "zipformer"),
]
P.invalidate_models_cache()
try:
    # 4a 托盘子菜单展示「有热词 / 无热词」（zh & en）
    tray_s = object.__new__(M.Tray)
    tray_s.controller = ctrl
    tray_s.status_text = "ready"
    sub_zh = [str(it.text) for it in M.Tray._build_model_submenu(tray_s).items if not getattr(it, "separator", False)]
    i18n.init("en")
    sub_en = [str(it.text) for it in M.Tray._build_model_submenu(tray_s).items if not getattr(it, "separator", False)]
    i18n.init("zh")
    check("4a tray ASR submenu clearly marks hotwords vs no-hotwords in both ZH and EN",
          any("qwen3-asr-0.6B [Qwen3-ASR] · 有热词" in x for x in sub_zh)
          and any("fireredasr2-aed-int8 [FireRedASR2-AED] · 无热词" in x for x in sub_zh)
          and any("qwen3-asr-0.6B [Qwen3-ASR] · Hotwords" in x for x in sub_en)
          and any("fireredasr2-aed-int8 [FireRedASR2-AED] · No HW" in x for x in sub_en),
          repr((sub_zh[:4], sub_en[:4])))

    # 4b 评测中心 Tab 2 & Tab 3 & Tab 4 渲染与 920px 零裁切
    BC.update_asr_builtin_cache(
        [
            {"name": "fireredasr2-aed-int8", "path": d_fr, "type": "fire_red_asr", "ok": True,
             "field_accuracy_pct": 70.4, "accuracy_pct": 74.7, "punct_pct": 0.0, "rtf_long": 0.49, "load_s": 3.5, "cases": []},
            {"name": "qwen3-asr-0.6B", "path": d_qw, "type": "qwen3_asr", "ok": True,
             "field_accuracy_pct": 86.3, "accuracy_pct": 88.3, "punct_pct": 85.8, "rtf_long": 0.25, "load_s": 3.6, "cases": []},
            {"name": "x-asr-zipformer-zh-en-punct-int8", "path": d_zf, "type": "zipformer", "ok": True,
             "field_accuracy_pct": 90.1, "accuracy_pct": 91.6, "punct_pct": 88.4, "rtf_long": 0.04, "load_s": 2.3, "cases": []},
        ],
        suite_version="2.1.0", asr_language="zh", num_threads=8, hotwords_sig=BC.hotwords_fingerprint([]), cache_path=cpath,
    )
    BC.update_llm_builtin_cache(
        [{"name": "Qwen3.5-2B-Q4_K_M", "path": str(llm_dir / "Qwen3.5-2B-Q4_K_M.gguf"), "ok": True,
          "passed": 23, "total": 24, "pass_rate_pct": 95.8,
          "hotword_passed": 5, "hotword_total": 6, "hotword_pct": 83.3,
          "anti_answer_passed": 4, "anti_answer_total": 4, "p95_s": 1.6, "boot_s": 1.6, "model_mb": 1221.5,
          "cases": [], "hotword_cases": []}],
        server_path="", threads=8, n_gpu_layers=0, prompt_sig=SB.current_prompt_sig(), case_count=24, cache_path=cpath,
    )

    for lcode in ("zh", "en"):
        i18n.init(lcode)
        bc = ctrl.open_bench_center(initial_tab="combo", cache_path=cpath)
        bc.win.geometry("920x620")
        overlay.root.update()
        st = bc.win._center_state
        asr_cbs = st["combo"]["asr_cbs"]
        no_clip_asr = all(cb.winfo_width() >= cb.winfo_reqwidth() for cb in asr_cbs.values())
        tag_ok = i18n.t("bc_combo_asr_hw_ok")
        tag_none = i18n.t("bc_combo_asr_hw_none")
        cb_labels_ok = (
            tag_ok in asr_cbs["qwen3-asr-0.6B"].cget("text")
            and tag_none in asr_cbs["fireredasr2-aed-int8"].cget("text")
            and hasattr(asr_cbs["fireredasr2-aed-int8"], "_hover_tooltip")
        )
        # 检查 Tab 3 表格的「不支持」vs「100% (+50%)」与 Treeview Hover Tooltip
        bc.select_tab("asr")
        overlay.root.update()
        a_tree = st["asr"]["tree"]
        a_vals = {
            st["asr"]["row_map"][iid]["name"]: a_tree.item(iid, "values")
            for iid in a_tree.get_children()
        }
        fr_iid = next(iid for iid, r in st["asr"]["row_map"].items() if r["name"] == "fireredasr2-aed-int8")
        qw_iid = next(iid for iid, r in st["asr"]["row_map"].items() if r["name"] == "qwen3-asr-0.6B")
        tip_fr = bc._a_tree_tooltip("cell", fr_iid, "#7")
        tip_qw = bc._a_tree_tooltip("cell", qw_iid, "#7")
        # 检查 Tab 4 表格的热词纠偏列
        bc.select_tab("llm")
        overlay.root.update()
        l_tree = st["llm"]["tree"]
        l_vals = [l_tree.item(iid, "values") for iid in l_tree.get_children()]
        check("4b [%s] Bench Center renders ASR hotword badges/N-A/scores, zero-clip at 920px, tooltips & LLM hotword col" % lcode,
              no_clip_asr and cb_labels_ok
              and a_vals["fireredasr2-aed-int8"][6] == i18n.t("bc_hw_not_supported")
              and "0%" not in a_vals["fireredasr2-aed-int8"][6]
              and "100%" in a_vals["qwen3-asr-0.6B"][6]
              and bool(tip_fr) and bool(tip_qw)
              and len(l_vals) == 1 and "5/6" in l_vals[0][6],
              repr((no_clip_asr, a_vals["fireredasr2-aed-int8"][6], a_vals["qwen3-asr-0.6B"][6], l_vals)))
        bc.close()
        overlay.root.update()
finally:
    P.iter_model_dirs = orig_iter2

# ---------- 5. 空闲期原生 ASR 热词自动检测后台重载 ----------
i18n.init("zh")
reload_calls = []
ctrl.engine = type("_NativeEng", (), {
    "model_type": "qwen3_asr",
    "model_dir": d_qw,
    "hotwords": ["OldWord"],
})()
ctrl._asr_hw_stamp = None
ctrl._last_hw_poll_t = 0.0
orig_sw = ctrl._switch_model_dir
ctrl._switch_model_dir = lambda target: reload_calls.append(target)
try:
    P.hotwords_path().write_text("OldWord\nNewHotword\n", encoding="utf-8")
    ctrl._maybe_auto_reload_asr_hotwords()
    check("5a idle poll auto-reloads native-hotword ASR when hotwords.txt terms change",
          reload_calls == [d_qw], repr(reload_calls))
finally:
    ctrl._switch_model_dir = orig_sw

ctrl.exit_requested = True
ctrl.stop_worker()
ctrl.hook.stop()
try:
    overlay.root.destroy()
except Exception:
    pass

check("temp dir cleaned up (no %TEMP% leak)", rmtree_cleanup(_TMP), str(_TMP))
print("HOTWORDS & BENCH TEST " + ("FAILED: " + ",".join(FAILS) if FAILS else "OK"), flush=True)
sys.exit(1 if FAILS else 0)
