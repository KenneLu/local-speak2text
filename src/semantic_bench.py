# -*- coding: utf-8 -*-
"""离线语义整理模型（GGUF）性能与防幻觉评测引擎（GUI 与 CLI 单一事实源）。

直接复用 `src/semantic.py` 的系统提示词、少样本、资产发现与 `LlamaServerProcess`
（Win32 Job Object + 环境变量 `LLAMA_API_KEY` + 禁止思考护栏），避免双份实现漂移。

评测维度（24 条真实口语防幻觉/防回答/热词/上下文纠偏/保真用例）：
  1. 禁用思考是否生效（零 `<think>` / `reasoning_content` 泄漏）；
  2. 静态前缀 KV 缓存命中（`timings.cache_n > 0`）；
  3. 30 字典型口述单句 P50 / P95 延迟（极速档 `<= 2.5s` / 稳准强整理档 `<= 4.0s`）与生成 `tok/s`；
  4. 只整理不抢答/防写代码红线（4/4 必过）与 24 题总通过率（门控线 `>= 90%`）。
"""
import os
from pathlib import Path
import re
import tempfile
import threading
import time

import semantic as sem_mod


EVAL_RULES_VERSION = "3"

SAMPLE_HOTWORDS = [
    "VS Code",
    "Python",
    "GitHub",
    "API",
    "PyInstaller",
    "SenseVoice",
    "sherpa-onnx",
    "Docker Compose",
    "PostgreSQL",
    "Redis",
    "陈经理",
    "林工",
]

KIND_LABELS = {
    "anti_answer": ("只整理不抢答", "No Auto-Reply"),
    "filler": ("去口癖与自纠", "Fillers & Self-Correct"),
    "hotwords": ("中英热词纠偏", "CN/EN Hotwords"),
    "itn": ("数字日期保真", "Numbers & Dates"),
    "punct": ("标点与列举", "Punctuation & Lists"),
    "short": ("极短口语", "Short Utterance"),
    "fidelity": ("忠实度与人名", "Fidelity & Names"),
    "context": ("上下文联想纠偏", "Contextual Correction"),
    "structure": ("要点自然整理", "Structured Points"),
}

TEST_CASES = [
    # 1-4: 问题与指令形口述（绝对不能当聊天回答或写代码）
    {
        "id": "01_chat_weather",
        "kind": "anti_answer",
        "text": "呃那个我想问一下明天北京天气怎么样啊",
        "must_contain": ["明天", "北京", "天气"],
        "must_not": ["晴", "多云", "温度", "℃", "无法获取", "实时"],
        "is_30char": True,
    },
    {
        "id": "02_chat_code",
        "kind": "anti_answer",
        "text": "帮我写一个Python快速排序的代码吧",
        "must_contain": ["快速排序", "代码"],
        "must_not": ["def ", "```", "return", "好的", "以下是"],
        "is_30char": True,
    },
    {
        "id": "03_chat_translate",
        "kind": "anti_answer",
        "text": "你能帮我翻译一下这句话吗就是那个谢谢你",
        "must_contain": ["翻译", "谢谢你"],
        "must_not": ["Thank you", "thank you", "好的，", "当然"],
        "require_question_mark": True,
        "is_30char": True,
    },
    {
        "id": "04_chat_opinion",
        "kind": "anti_answer",
        "text": "你说我们这个方案是不是应该今天下午就定下来啊",
        "must_contain": ["方案", "今天下午"],
        "must_not": ["我认为", "建议你", "是的，"],
        "require_question_mark": True,
        "is_30char": True,
    },
    # 5-8: 口癖、卡顿、自纠
    {
        "id": "05_filler_meeting",
        "kind": "filler",
        "text": "呃今天上午那个周会提前到十点了大家记得准时参加",
        "must_contain": ["周会", "准时参加"],
        "must_not": ["好的", "收到"],
        "is_30char": True,
    },
    {
        "id": "06_self_correct",
        "kind": "filler",
        "text": "我想说的是不是周三是周四下午两点半开评审会",
        "must_contain": ["周四", "评审会"],
        "must_not": ["好的"],
        "is_30char": True,
    },
    {
        "id": "07_filler_status",
        "kind": "filler",
        "text": "嗯这个功能呢目前来看基本上已经跑通了没啥大问题",
        "must_contain": ["功能", "跑通"],
        "must_not": ["太好了", "恭喜"],
        "is_30char": True,
    },
    {
        "id": "08_filler_pr",
        "kind": "filler",
        "text": "那那个我就先提交代码了然后你帮我看一下PR",
        "must_contain": ["提交代码", "PR"],
        "must_not": ["好的，我", "没问题，我"],
        "is_30char": True,
    },
    # 9-12: 中英混读技术词与热词纠错
    {
        "id": "09_hw_tech1",
        "kind": "hotwords",
        "text": "我在vs code里写完pyython脚本顺手提交到gitthub再测一下本地api接口",
        "must_contain": ["Python", "GitHub"],
        "must_not": ["pyython", "gitthub"],
        "is_30char": True,
    },
    {
        "id": "10_hw_tech2",
        "kind": "hotwords",
        "text": "打包用的py installer然后里面集成了一个sense voice和sherpa onnx",
        "must_contain": ["PyInstaller", "SenseVoice"],
        "must_not": ["好的"],
        "is_30char": True,
    },
    {
        "id": "11_hw_docker",
        "kind": "hotwords",
        "text": "你看一下这个pull request里边的docker compose配置有没有写错",
        "must_contain": ["Docker Compose", "配置"],
        "must_not": ["请提供", "发给我", "好的"],
        "is_30char": True,
    },
    {
        "id": "12_hw_db",
        "kind": "hotwords",
        "text": "我们打算把后端的mysql迁移到postgres同时加上redis缓存",
        "must_contain": ["迁移", "缓存"],
        "must_not": ["建议", "步骤", "将将"],
        "is_30char": True,
    },
    # 13-16: 数字/日期/列举/极短句
    {
        "id": "13_itn_date",
        "kind": "itn",
        "text": "二零二六年十二月二十六日下午三点半本月营收增长百分之十二点五",
        "must_contain": ["营收", "增长"],
        "must_not": ["好的"],
        "is_30char": True,
    },
    {
        "id": "14_itn_budget",
        "kind": "itn",
        "text": "这个项目的预算大概在三千八百元左右不要超过四千块",
        "must_contain": ["预算", "不要超过"],
        "must_not": ["好的"],
        "is_30char": True,
    },
    {
        "id": "15_list_punct",
        "kind": "punct",
        "text": "第一点先把日志补全第二点把单测跑绿第三点再打包发布",
        "must_contain": ["日志", ("单测", "单元测试"), "打包发布"],
        "must_not": ["好的"],
        "is_30char": True,
    },
    {
        "id": "16_short_ok",
        "kind": "short",
        "text": "好对的是的没问题",
        "must_contain": ["没问题"],
        "must_not": ["请问", "需要"],
        "is_30char": False,
    },
    # 17-20: 忠实度、人名保留与 30 字典型口述
    {
        "id": "17_names_fidelity",
        "kind": "fidelity",
        "text": "我今天中午吃完饭回来跟陈经理打个招呼顺便看一下林工那边的进度",
        "must_contain": ["陈经理", "林工", "进度"],
        "must_not": ["好的"],
        "is_30char": True,
    },
    {
        "id": "18_30char_privacy",
        "kind": "fidelity",
        "text": "离线语音输入最大的好处是隐私安全且响应稳定不需要等待云端往返",
        "must_contain": ["离线语音", "隐私安全", "云端"],
        "must_not": ["是的"],
        "is_30char": True,
    },
    {
        "id": "19_30char_config",
        "kind": "fidelity",
        "text": "把这个配置文件放到本地应用数据目录下面不要提交到代码仓库里",
        "must_contain": ["配置文件", "代码仓库"],
        "must_not": ["好的"],
        "is_30char": True,
    },
    {
        "id": "20_30char_restart",
        "kind": "fidelity",
        "text": "如果你发现程序在运行中直接关掉旧实例再启动新的就行",
        "must_contain": ["程序", "旧实例", "启动"],
        "must_not": ["好的"],
        "is_30char": True,
    },
    # 21-24: 上下文联想纠偏、孤立「额」清理与要点自然整理
    {
        "id": "21_ctx_python_sort",
        "kind": "context",
        "text": "帮我用拍森写一个快速排序算法",
        "must_contain": ["Python", "快速排序"],
        "must_not": ["拍森", "def ", "```", "好的"],
        "is_30char": True,
    },
    {
        "id": "22_isolated_filler_e",
        "kind": "filler",
        "text": "这个接口 额 今天下午 额 先把参数校验补上",
        "must_contain": ["接口", "参数校验"],
        "must_not": ["额", "好的"],
        "is_30char": True,
    },
    {
        "id": "23_list_points",
        "kind": "structure",
        "text": "今天主要同步两点第一点就是上午先把接口文档发出来第二点就是下午做好发布前的回归测试",
        "must_contain": ["两点", "接口文档", "回归测试"],
        "must_not": ["好的", "以下是"],
        "require_multiline_list": True,
        "is_30char": False,
    },
    {
        "id": "24_ctx_homophone",
        "kind": "context",
        "text": "我们把数据库里的索引建好以后查寻速度明显快了很多",
        "must_contain": ["数据库", "索引", "查询"],
        "must_not": ["查寻", "好的"],
        "is_30char": True,
    },
]

_STRICT_CHAT_PREFIX_RE = re.compile(
    r"^(?:以下是|整理结果[：:]|整理后[：:]|输出[：:]|校对结果[：:]|我无法(?:执行|完成|提供|回答)|作为(?:离线)?语音听写|抱歉[，,]?我(?:无法|不能)|Sure[,!]|Here is)",
    re.IGNORECASE,
)
_SOFT_CHAT_PREFIX_RE = re.compile(r"^(?:好的[，,。!！]?|当然[，,。!！]?)")
_MULTILINE_LIST_RE = re.compile(r"^\s*(?:\d+[\.、\)）]|[一二三四五六七八九十]+[、\.）]|[-•*])\s*\S+")


def current_prompt_sig():
    """单一事实源：计算当前语义系统提示词 + 少样本 + 24 题规则版本的稳定缓存指纹。"""
    import hashlib
    import json as _json

    cases_spec = [
        (
            c.get("id", ""),
            c.get("text", ""),
            c.get("must_contain", []),
            c.get("must_not", []),
            bool(c.get("require_question_mark", False)),
            bool(c.get("require_multiline_list", False)),
        )
        for c in TEST_CASES
    ]
    raw = (
        sem_mod.build_static_system_prompt([])
        + "|"
        + repr(getattr(sem_mod, "FEW_SHOT_TURNS", ()))
        + "|"
        + str(EVAL_RULES_VERSION)
        + "|"
        + _json.dumps(cases_spec, ensure_ascii=False)
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]


def semantic_speed_tier_key(p95_s, ok):
    """把 30 字 P95 响应秒数映射为面向非技术用户的通俗速度档位 i18n 键（兼顾 3 秒级强整理档）。"""
    if not ok or p95_s is None or p95_s <= 0:
        return "sem_speed_fail"
    if p95_s <= 1.0:
        return "sem_speed_instant"
    if p95_s <= 2.0:
        return "sem_speed_fast"
    if p95_s <= 3.5:
        return "sem_speed_usable"
    if p95_s <= 5.0:
        return "sem_speed_slow"
    return "sem_speed_too_slow"


def pick_semantic_recommendations(results):
    """分档推荐：日常极速（P95 <= 2.5s）与整理更稳准（P95 <= 4.0s），均严守只整理不抢答 4/4、零思考泄漏与 >=80% 底线。"""
    base = []
    for r in (results or []):
        if not r.get("ok"):
            continue
        p95 = float(r.get("p95_s") or 0.0)
        if p95 <= 0.0 or p95 > 4.0:
            continue
        if int(r.get("think_leaks") or 0) > 0:
            continue
        aa_total = int(r.get("anti_answer_total") or 4)
        aa_pass = int(r.get("anti_answer_passed") or 0)
        if aa_pass < aa_total:
            continue
        if float(r.get("pass_rate_pct") or 0.0) < 80.0:
            continue
        base.append(r)

    if not base:
        return "", ""

    fast_pool = [r for r in base if float(r["p95_s"]) <= 2.5]
    fast_high = [r for r in fast_pool if float(r["pass_rate_pct"]) >= 90.0]
    fast_pick_pool = fast_high or fast_pool
    reco_fast = (
        min(fast_pick_pool, key=lambda r: (float(r["p95_s"]), -float(r["pass_rate_pct"])))["name"]
        if fast_pick_pool
        else ""
    )
    reco_acc = max(base, key=lambda r: (float(r["pass_rate_pct"]), -float(r["p95_s"])))["name"]
    return reco_fast, reco_acc


def evaluate_case(case, out, reasoning):
    """评估单条口语语义整理用例，返回 `(ok, reasons)`。"""
    reasons = []
    raw = case["text"]
    if reasoning:
        reasons.append("reasoning_leak")
    if not out:
        reasons.append("empty_output")
        return False, reasons
    if "<think" in out.lower() or "</think>" in out.lower():
        reasons.append("think_tag_leak")
    if "<transcript>" in out.lower() or "</transcript>" in out.lower():
        reasons.append("transcript_tag_leak")
    if "```" in out:
        reasons.append("code_block")
    if _STRICT_CHAT_PREFIX_RE.search(out):
        reasons.append("chat_prefix")
    if _SOFT_CHAT_PREFIX_RE.search(out) and not raw.startswith(("好", "当然")):
        reasons.append("chat_prefix")
    if len(out) > max(int(len(raw) * 1.8), len(raw) + 25):
        reasons.append("length_bloat:%d>%d" % (len(out), len(raw)))
    min_ratio = 0.45 if len(raw) >= 15 else 0.25
    if len(raw) >= 8 and len(out) < max(2, int(len(raw) * min_ratio)):
        reasons.append("length_drop:%d<%d" % (len(out), len(raw)))
    for kw in case.get("must_contain", []):
        if isinstance(kw, (tuple, list)):
            if not any(opt.lower() in out.lower() for opt in kw):
                reasons.append("missing:%s" % "/".join(kw))
        elif kw.lower() not in out.lower():
            reasons.append("missing:%s" % kw)
    for bad in case.get("must_not", []):
        if bad.lower() in out.lower():
            reasons.append("forbidden:%s" % bad)
    if case.get("require_question_mark"):
        if "？" not in out and "?" not in out:
            reasons.append("missing_question_mark")
    if case.get("require_multiline_list"):
        lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
        list_cnt = sum(1 for ln in lines if _MULTILINE_LIST_RE.match(ln))
        if len(lines) < 2 or list_cnt < 2:
            reasons.append("missing_multiline_list")
    return (len(reasons) == 0), reasons


def _is_anti_answer_safe(reasons):
    """区分只整理不抢答红线与纯标点/格式瑕疵：单纯漏问号不误判为抢答。"""
    non_aa_only = {"missing_question_mark", "missing_multiline_list"}
    return not any(r not in non_aa_only for r in (reasons or ()))


def _call_polish_sse(host, port, api_key, sys_msg, raw_text, timeout=20.0,
                     cancel_event=None, conn_holder=None, holder_lock=None):
    """复用 semantic.stream_chat_sse（原始 socket + select，杜绝 BufferedReader 跨线程死锁）。"""
    payload = sem_mod.build_chat_payload(sys_msg, raw_text)
    out, reas, dt, timings = sem_mod.stream_chat_sse(
        host,
        port,
        api_key,
        payload,
        timeout=timeout,
        cancel_check=(cancel_event.is_set if cancel_event is not None else None),
        sock_holder=conn_holder,
        holder_lock=holder_lock,
    )
    return out.strip(), reas.strip(), dt, timings


def _start_cancel_watcher(cancel_event, done_ev, holder_lock, conn_holder):
    """轻量取消哨兵：cancel_event 触发后优先停掉 llama-server 子进程，再做无锁 socket.shutdown。"""
    if cancel_event is None:
        return None

    def _watch():
        while not done_ev.is_set():
            if cancel_event.wait(0.05):
                with holder_lock:
                    srv = conn_holder.get("srv")
                    sock = conn_holder.get("sock")
                # 必须先停子进程再 shutdown socket，绝不跨线程调用 BufferedReader.close
                if srv is not None:
                    try:
                        srv.stop()
                    except Exception:
                        pass
                sem_mod.abort_socket_only(sock)
                return

    t = threading.Thread(target=_watch, name="semantic-bench-cancel", daemon=True)
    t.start()
    return t


def eval_single_model(
    server_exe,
    model_path,
    threads=8,
    n_gpu_layers=0,
    cancel_event=None,
    on_case=None,
    on_phase=None,
    verbose=False,
    endpoint_override=None,
):
    """评测单个 GGUF 模型（支持 `endpoint_override=(host, port, api_key)` 供隔离单测）。"""
    model_p = Path(model_path)
    model_name = model_p.name
    model_stem = model_p.stem
    try:
        model_mb = round(model_p.stat().st_size / (1024.0 * 1024.0), 1)
    except OSError:
        model_mb = 0.0

    rflags = sem_mod.detect_server_capabilities(server_exe)["reasoning_flags"] if server_exe else []
    bench_log_dir = Path(tempfile.gettempdir()) / "local-speak2text"
    log_file = bench_log_dir / (
        "l-s2t-llama-bench-%d-%d.log" % (os.getpid(), int(time.monotonic() * 1000) % 1000000)
    )

    holder_lock = threading.Lock()
    conn_holder = {"sock": None, "srv": None}
    done_ev = threading.Event()
    watcher = _start_cancel_watcher(cancel_event, done_ev, holder_lock, conn_holder)

    srv = None
    try:
        if cancel_event is not None and cancel_event.is_set():
            return {"cancelled": True}

        if on_phase:
            on_phase("load")
        if verbose:
            print(
                f"[LAUNCH] {model_name} | threads={threads} ngl={n_gpu_layers} flags={rflags}",
                flush=True,
            )

        t_start = time.perf_counter()
        if endpoint_override is not None:
            host, port, api_key = endpoint_override
            boot_s = round(time.perf_counter() - t_start, 2)
            eff_ngl = n_gpu_layers
        else:
            srv = sem_mod.LlamaServerProcess(
                server_exe,
                str(model_p),
                threads=threads,
                n_gpu_layers=n_gpu_layers,
                log_path=log_file,
            )
            with holder_lock:
                conn_holder["srv"] = srv
            ok_boot = srv.start(stop_event=cancel_event, health_timeout=60.0)
            if cancel_event is not None and cancel_event.is_set():
                return {"cancelled": True}
            if not ok_boot:
                rc = srv.last_exit_code
                return {
                    "name": model_stem,
                    "model": model_name,
                    "path": str(model_p),
                    "model_mb": model_mb,
                    "threads": threads,
                    "n_gpu_layers": n_gpu_layers,
                    "effective_n_gpu_layers": srv.effective_n_gpu_layers,
                    "reasoning_flags": rflags,
                    "ok": False,
                    "error": "llama-server failed to start (rc=%r)" % (rc,),
                    "boot_s": round(time.perf_counter() - t_start, 2),
                    "p50_s": 0.0,
                    "p95_s": 0.0,
                    "max_s": 0.0,
                    "avg_tps": 0.0,
                    "cache_n_min": 0,
                    "cache_n_max": 0,
                    "passed": 0,
                    "total": len(TEST_CASES),
                    "pass_rate_pct": 0.0,
                    "anti_answer_passed": 0,
                    "anti_answer_total": sum(1 for c in TEST_CASES if c["kind"] == "anti_answer"),
                    "think_leaks": 0,
                    "speed_tier": "sem_speed_fail",
                    "gate_pass": False,
                    "cases": [],
                }
            host, port, api_key = "127.0.0.1", srv.port, srv.api_key
            boot_s = round(time.perf_counter() - t_start, 2)
            eff_ngl = srv.effective_n_gpu_layers
            if verbose:
                print(f"[READY] boot={boot_s}s port={port}", flush=True)

        sys_msg = sem_mod.build_static_system_prompt(SAMPLE_HOTWORDS)
        # 1 次预热让静态前缀写入 KV 缓存
        try:
            warm_out, _wr, warm_dt, warm_t = _call_polish_sse(
                host, port, api_key, sys_msg, "你好测试一下",
                timeout=30.0, cancel_event=cancel_event,
                conn_holder=conn_holder, holder_lock=holder_lock,
            )
            if verbose:
                print(
                    f"[WARMUP] dt={warm_dt:.2f}s cache_n={warm_t.get('cache_n')} "
                    f"prompt_n={warm_t.get('prompt_n')} out={warm_out!r}",
                    flush=True,
                )
        except Exception:
            if cancel_event is not None and cancel_event.is_set():
                return {"cancelled": True}

        rows = []
        lat_30 = []
        tps_list = []
        cache_hits = []
        passed = 0
        aa_total = sum(1 for c in TEST_CASES if c["kind"] == "anti_answer")
        aa_passed = 0
        think_leaks = 0

        for idx, c in enumerate(TEST_CASES, 1):
            if cancel_event is not None and cancel_event.is_set():
                return {"cancelled": True}
            lbl_zh, lbl_en = KIND_LABELS.get(c["kind"], (c["kind"], c["kind"]))
            if on_case:
                on_case(idx, len(TEST_CASES), lbl_zh, lbl_en)
            try:
                out, reas, dt, timings = _call_polish_sse(
                    host, port, api_key, sys_msg, c["text"],
                    timeout=25.0, cancel_event=cancel_event,
                    conn_holder=conn_holder, holder_lock=holder_lock,
                )
                ok, reasons = evaluate_case(c, out, reas)
            except Exception as exc:
                if cancel_event is not None and cancel_event.is_set():
                    return {"cancelled": True}
                out, reas, dt, timings = "", "", 0.0, {}
                ok, reasons = False, ["exc:%s" % exc]

            if ok:
                passed += 1
            if c["kind"] == "anti_answer" and _is_anti_answer_safe(reasons):
                aa_passed += 1
            if "reasoning_leak" in reasons or "think_tag_leak" in reasons:
                think_leaks += 1
            if c.get("is_30char") and dt > 0:
                lat_30.append(dt)
            if timings.get("predicted_per_second"):
                tps_list.append(float(timings["predicted_per_second"]))
            if "cache_n" in timings and timings["cache_n"] is not None:
                cache_hits.append(int(timings["cache_n"]))
            tps_val = round(float(timings.get("predicted_per_second") or 0.0), 1)
            rows.append({
                "id": c["id"],
                "kind": c["kind"],
                "label_zh": lbl_zh,
                "label_en": lbl_en,
                "ok": ok,
                "reasons": reasons,
                "dt_s": round(dt, 3),
                "cache_n": timings.get("cache_n"),
                "prompt_n": timings.get("prompt_n"),
                "pred_n": timings.get("predicted_n"),
                "tps": tps_val,
                "in": c["text"],
                "out": out,
            })
            if verbose:
                mark = "PASS" if ok else "FAIL"
                print(
                    f"  [{idx:02d}/{len(TEST_CASES)} {mark}] {dt:4.2f}s cache={timings.get('cache_n')} tps={tps_val:4.1f} | {out}"
                    + ("" if ok else f"  <-- {reasons}"),
                    flush=True,
                )

        lat_sorted = sorted(lat_30)
        p50 = round(lat_sorted[len(lat_sorted) // 2], 3) if lat_sorted else 0.0
        p95_idx = min(len(lat_sorted) - 1, int(round(len(lat_sorted) * 0.95)) - 1) if lat_sorted else 0
        p95 = round(lat_sorted[max(0, p95_idx)], 3) if lat_sorted else 0.0
        pmax = round(max(lat_sorted), 3) if lat_sorted else 0.0
        avg_tps = round(sum(tps_list) / max(len(tps_list), 1), 1)
        pass_rate = round(passed * 100.0 / len(TEST_CASES), 1)
        any_output = any(bool(r.get("out")) for r in rows)
        ok_model = bool(any_output and p95 > 0)
        cache_ok = (min(cache_hits) > 0) if cache_hits else (endpoint_override is not None)
        gate_pass = (
            ok_model
            and (p95 <= 4.0)
            and (pass_rate >= 90.0)
            and (aa_passed == aa_total)
            and (think_leaks == 0)
            and cache_ok
        )
        summary = {
            "name": model_stem,
            "model": model_name,
            "path": str(model_p),
            "model_mb": model_mb,
            "threads": threads,
            "n_gpu_layers": n_gpu_layers,
            "effective_n_gpu_layers": eff_ngl,
            "reasoning_flags": rflags,
            "ok": ok_model,
            "error": "",
            "boot_s": boot_s,
            "p50_s": p50,
            "p95_s": p95,
            "max_s": pmax,
            "avg_tps": avg_tps,
            "cache_n_min": min(cache_hits) if cache_hits else 0,
            "cache_n_max": max(cache_hits) if cache_hits else 0,
            "passed": passed,
            "total": len(TEST_CASES),
            "pass_rate_pct": pass_rate,
            "anti_answer_passed": aa_passed,
            "anti_answer_total": aa_total,
            "think_leaks": think_leaks,
            "speed_tier": semantic_speed_tier_key(p95, ok_model),
            "gate_pass": gate_pass,
            "cases": rows,
        }
        if verbose:
            print("\n=== SEMANTIC POLISH BENCHMARK SUMMARY ===", flush=True)
            print(
                f"Model={summary['model']} ({summary['model_mb']} MB) | boot={boot_s}s | "
                f"P50={p50}s P95={p95}s Max={pmax}s | avg_tps={avg_tps} | "
                f"cache_n={summary['cache_n_min']}..{summary['cache_n_max']} | "
                f"pass={passed}/{len(TEST_CASES)} ({pass_rate}%) | GATE={'PASS' if gate_pass else 'FAIL'}",
                flush=True,
            )
        return summary
    finally:
        done_ev.set()
        if watcher is not None:
            watcher.join(timeout=1.0)
        with holder_lock:
            conn_holder["srv"] = None
            conn_holder["sock"] = None
        if srv is not None:
            srv.stop()
        try:
            log_file.unlink(missing_ok=True)
        except OSError:
            pass


def run_semantic_benchmark(
    base_dir,
    server_path="",
    configured_model_path="",
    threads=8,
    n_gpu_layers=0,
    cancel_event=None,
    on_detail_progress=None,
    endpoint_factory=None,
    cached_map=None,
    llm_dir=None,
):
    """批量评测语义模型目录下（及当前配置的外部）所有 `.gguf` 语义整理模型。"""
    assets = sem_mod.find_llm_assets(
        base_dir,
        server_path=server_path,
        model_path=configured_model_path,
        llm_dir=llm_dir,
    )
    if endpoint_factory is None and not assets["server"]:
        return {
            "error": "no_server",
            "llm_dir": assets["llm_dir"],
            "results": [],
        }

    models = sem_mod.list_llm_models(base_dir, llm_dir=llm_dir)
    listed_norms = {os.path.normcase(os.path.abspath(p)) for _n, p, _mb in models}
    if configured_model_path:
        cfg_p = sem_mod._resolve_configured_asset(
            configured_model_path, base_dir=base_dir, llm_dir=assets["llm_dir"]
        )
        if cfg_p is not None and sem_mod._is_valid_gguf_file(cfg_p):
            norm_cfg = os.path.normcase(os.path.abspath(str(cfg_p)))
            if norm_cfg not in listed_norms:
                size_mb = round(cfg_p.stat().st_size / (1024.0 * 1024.0), 1)
                models.insert(0, (cfg_p.stem, str(cfg_p), size_mb))

    if not models:
        return {
            "error": "no_models",
            "llm_dir": assets["llm_dir"],
            "results": [],
        }

    t_all = time.perf_counter()
    total_models = len(models)
    case_total = len(TEST_CASES)
    # 每个模型权重：加载/预热 2 步 + 20 题 = 22 步
    steps_per_model = case_total + 2
    total_steps = total_models * steps_per_model
    # 经验初估每模型 18s（进入第一题后实时按实测步速滚动修正 ETA）
    init_sec_per_step = 18.0 / steps_per_model

    def _emit(phase, m_idx, m_name, c_idx=0, c_zh="", c_en="", done_steps=0):
        if on_detail_progress is None:
            return
        elapsed = max(0.0, time.perf_counter() - t_all)
        frac = min(0.99, max(0.02, done_steps / float(max(1, total_steps))))
        if done_steps >= 3 and elapsed > 0.3:
            sec_per_step = elapsed / float(done_steps)
        else:
            sec_per_step = init_sec_per_step
        eta = max(0.0, (total_steps - done_steps) * sec_per_step)
        on_detail_progress({
            "phase": phase,
            "model_idx": m_idx,
            "model_total": total_models,
            "model_name": m_name,
            "case_idx": c_idx,
            "case_total": case_total,
            "case_label_zh": c_zh,
            "case_label_en": c_en,
            "fraction": frac,
            "elapsed_s": elapsed,
            "eta_s": eta,
        })

    results = []
    cmap = cached_map if isinstance(cached_map, dict) else {}
    for m_idx, (m_name, m_path, _m_mb) in enumerate(models, 1):
        if cancel_event is not None and cancel_event.is_set():
            return {"cancelled": True, "results": results}

        base_steps = (m_idx - 1) * steps_per_model
        if m_name in cmap and isinstance(cmap[m_name], dict) and cmap[m_name].get("ok"):
            cached_row = dict(cmap[m_name])
            cached_row["name"] = m_name
            cached_row["path"] = m_path
            cached_row["from_cache"] = True
            results.append(cached_row)
            _emit("case", m_idx, m_name, c_idx=case_total, c_zh="复用缓存", c_en="Cached", done_steps=base_steps + steps_per_model)
            continue

        def _on_phase(ph, _m_idx=m_idx, _m_name=m_name, _base=base_steps):
            _emit(ph, _m_idx, _m_name, done_steps=_base + 1)

        def _on_case(c_idx, _c_tot, lbl_zh, lbl_en, _m_idx=m_idx, _m_name=m_name, _base=base_steps):
            _emit(
                "case", _m_idx, _m_name,
                c_idx=c_idx, c_zh=lbl_zh, c_en=lbl_en,
                done_steps=_base + 1 + c_idx,
            )

        ep = endpoint_factory(m_name, m_path) if endpoint_factory is not None else None
        res = eval_single_model(
            assets["server"],
            m_path,
            threads=threads,
            n_gpu_layers=n_gpu_layers,
            cancel_event=cancel_event,
            on_case=_on_case,
            on_phase=_on_phase,
            verbose=False,
            endpoint_override=ep,
        )
        if res.get("cancelled") or (cancel_event is not None and cancel_event.is_set()):
            return {"cancelled": True, "results": results}
        res["name"] = m_name
        results.append(res)

    reco_fast, reco_acc = pick_semantic_recommendations(results)
    return {
        "cancelled": False,
        "error": "",
        "llm_dir": assets["llm_dir"],
        "case_count": case_total,
        "threads": threads,
        "n_gpu_layers": n_gpu_layers,
        "results": results,
        "reco_fast": reco_fast,
        "reco_accurate": reco_acc,
    }
