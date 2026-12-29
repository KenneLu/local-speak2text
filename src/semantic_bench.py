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


EVAL_RULES_VERSION = "4"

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

# 专项模拟热词纠偏词典（跨行业泛化：覆盖 => 固定纠偏、~ 关联简称、纯场景+说明无误识联想与日常词抗误伤，与 24 题常规分分离计分）
HOTWORD_BENCH_GLOSSARY = """
[项目与工程工具]
伟洛流, 威乐福, 微流 => VeloFlow | 内部自动化工作流引擎
Vivo CLI, Video CLI, 伟洛命令行 => velo-cli | VeloFlow 配套命令行工具
糯米, 诺瓦 => NovaNote | 团队知识库应用
闺蜜, 奇拉 => Kira | 内部测试机器人
local-speak2text ~ s2t | 本地离线语音转文字工具

[医疗健康]
阿拖发他厅, 阿托法他丁 => 阿托伐他汀 | 降血脂处方药
二甲双瓜, 而甲双瓜 => 二甲双胍 | 降血糖常用药

[金融与商旅]
卡纳斯, 喀那斯 => 喀纳斯 | 新疆风景区
必马威, 毕马维 => 毕马威 | 会计师事务所
下铺比率, 夏普比律 => 夏普比率 | 基金风险收益指标

[后端与运维]
库伯内蒂斯 => Kubernetes ~ K8s | 容器编排平台
格拉法纳, 哥拉法纳 => Grafana | 监控可视化面板
普罗米修斯 => Prometheus | 监控指标采集系统
FastAPI | Python 异步接口框架
PostgreSQL | 关系型数据库

[团队联系人]
楚工, 处工 => 褚工 | 后端架构负责人
琴经理, 秦经理 => 覃经理 | 产品部负责人
"""

HOTWORD_BENCH_CASES = [
    {
        "id": "hw_01_project_ctx",
        "kind": "hotword_sim",
        "text": "我们下周准备把旧的Vivo CLI迁移到最新版的伟洛流上面，后面每次微流发布更新都要补齐迁移文档",
        "must_contain": ["velo-cli", "VeloFlow", "迁移文档"],
        "must_not": ["Vivo CLI", "伟洛流", "微流"],
    },
    {
        "id": "hw_02_medical_domain",
        "kind": "hotword_sim",
        "text": "复诊的时候大夫说阿拖发他厅和二甲双瓜先按原剂量继续吃，两周后再复查指标",
        "must_contain": ["阿托伐他汀", "二甲双胍"],
        "must_not": ["阿拖发他厅", "二甲双瓜"],
    },
    {
        "id": "hw_03_finance_org_geo",
        "kind": "hotword_sim",
        "text": "必马威那边的审计报告看完以后，顺便核一下这只基金的下铺比率，下个月团建去卡纳斯",
        "must_contain": ["毕马威", "夏普比率", "喀纳斯"],
        "must_not": ["必马威", "下铺比率", "卡纳斯"],
    },
    {
        "id": "hw_04_tech_stack",
        "kind": "hotword_sim",
        "text": "把库伯内蒂斯集群的普罗米修斯告警接到格拉法纳看板上，方便值班排查",
        "must_contain": ["Kubernetes", "Prometheus", "Grafana"],
        "must_not": ["库伯内蒂斯", "格拉法纳"],
    },
    {
        "id": "hw_05_rare_person",
        "kind": "hotword_sim",
        "text": "这个接口方案我刚跟楚工对齐完了，下午三点再找琴经理确认一下上线排期",
        "must_contain": ["褚工", "覃经理"],
        "must_not": ["楚工", "琴经理"],
    },
    {
        "id": "hw_06_no_overcorrect",
        "kind": "hotword_guard",
        "text": "周末我打算跟我闺蜜去菜市场买点糯米回家包粽子，顺便买杯咖啡",
        "must_contain": ["闺蜜", "糯米", "包粽子"],
        "must_not": ["Kira", "NovaNote"],
    },
    {
        "id": "hw_07_scene_only_no_alias",
        "kind": "hotword_scene",
        "text": "后端接口准备用发斯特API来写，数据层直接连波斯特格雷斯数据库",
        "must_contain": ["FastAPI", "PostgreSQL"],
        "must_not": ["发斯特", "波斯特格雷斯"],
    },
    {
        "id": "hw_08_related_abbrev",
        "kind": "hotword_related",
        "text": "先把 s to t 的新版本打包出来，下午再把 k 八 s 集群的部署脚本改完",
        "must_contain": ["s2t", "K8s"],
        "must_not": ["s to t", "k 八 s", "local-speak2text"],
    },
]

KIND_LABELS = {
    "anti_answer": ("只整理不抢答", "No Auto-Reply"),
    "filler": ("去口癖与自纠", "Fillers & Self-Correct"),
    "hotwords": ("中英热词纠偏", "CN/EN Hotwords"),
    "hotword_sim": ("模拟热词纠偏", "Sim Hotword Fix"),
    "hotword_guard": ("模拟热词抗误伤", "Hotword Guard"),
    "hotword_scene": ("无误识场景联想", "Scene Association"),
    "hotword_related": ("关联简称联想", "Related Abbrev"),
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


def current_prompt_sig(prompt_config=None):
    """单一事实源：计算当前生效系统提示词 + 少样本 + 24 题 + 6 题模拟热词规则版本的稳定缓存指纹。"""
    import hashlib
    import json as _json

    cfg = prompt_config if isinstance(prompt_config, dict) else sem_mod.load_active_prompt_config()
    base_p = str(cfg.get("system_prompt") or sem_mod.DEFAULT_SYSTEM_PROMPT)
    fs_t = tuple(cfg.get("few_shot_turns") if cfg.get("few_shot_turns") is not None else sem_mod.DEFAULT_FEW_SHOT_TURNS)
    cases_spec = [
        (
            c.get("id", ""),
            c.get("text", ""),
            c.get("must_contain", []),
            c.get("must_not", []),
            bool(c.get("require_question_mark", False)),
            bool(c.get("require_multiline_list", False)),
        )
        for c in (list(TEST_CASES) + list(HOTWORD_BENCH_CASES))
    ]
    raw = (
        sem_mod.build_static_system_prompt([], base_prompt=base_p)
        + "|"
        + sem_mod.build_static_system_prompt(HOTWORD_BENCH_GLOSSARY, base_prompt=base_p)
        + "|"
        + repr(fs_t)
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
                     cancel_event=None, conn_holder=None, holder_lock=None, few_shot_turns=None):
    """复用 semantic.stream_chat_sse（原始 socket + select，杜绝 BufferedReader 跨线程死锁）。"""
    payload = sem_mod.build_chat_payload(sys_msg, raw_text, few_shot_turns=few_shot_turns)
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
    prompt_snapshot=None,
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
                    "hotword_passed": 0,
                    "hotword_total": len(HOTWORD_BENCH_CASES),
                    "hotword_pct": None,
                    "anti_answer_passed": 0,
                    "anti_answer_total": sum(1 for c in TEST_CASES if c["kind"] == "anti_answer"),
                    "think_leaks": 0,
                    "speed_tier": "sem_speed_fail",
                    "gate_pass": False,
                    "cases": [],
                    "hotword_cases": [],
                }
            host, port, api_key = "127.0.0.1", srv.port, srv.api_key
            boot_s = round(time.perf_counter() - t_start, 2)
            eff_ngl = srv.effective_n_gpu_layers
            if verbose:
                print(f"[READY] boot={boot_s}s port={port}", flush=True)

        snap_cfg = prompt_snapshot if isinstance(prompt_snapshot, dict) else sem_mod.load_active_prompt_config()
        snap_base_prompt = snap_cfg["system_prompt"]
        snap_few_shots = tuple(snap_cfg["few_shot_turns"])
        sys_msg = sem_mod.build_static_system_prompt(SAMPLE_HOTWORDS, base_prompt=snap_base_prompt)
        # 1 次预热让静态前缀写入 KV 缓存
        try:
            warm_out, _wr, warm_dt, warm_t = _call_polish_sse(
                host, port, api_key, sys_msg, "你好测试一下",
                timeout=30.0, cancel_event=cancel_event,
                conn_holder=conn_holder, holder_lock=holder_lock,
                few_shot_turns=snap_few_shots,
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

        total_all_cases = len(TEST_CASES) + len(HOTWORD_BENCH_CASES)
        for idx, c in enumerate(TEST_CASES, 1):
            if cancel_event is not None and cancel_event.is_set():
                return {"cancelled": True}
            lbl_zh, lbl_en = KIND_LABELS.get(c["kind"], (c["kind"], c["kind"]))
            if on_case:
                on_case(idx, total_all_cases, lbl_zh, lbl_en)
            try:
                out, reas, dt, timings = _call_polish_sse(
                    host, port, api_key, sys_msg, c["text"],
                    timeout=25.0, cancel_event=cancel_event,
                    conn_holder=conn_holder, holder_lock=holder_lock,
                    few_shot_turns=snap_few_shots,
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

        # 专项模拟热词纠偏评测（独立于 24 题常规分：6 场景含项目名/医疗/金融/技术/人名 + 抗误伤负样本）
        hw_sys_msg = sem_mod.build_static_system_prompt(HOTWORD_BENCH_GLOSSARY, base_prompt=snap_base_prompt)
        hw_rows = []
        hw_passed = 0
        for h_idx, hc in enumerate(HOTWORD_BENCH_CASES, 1):
            if cancel_event is not None and cancel_event.is_set():
                return {"cancelled": True}
            lbl_zh, lbl_en = KIND_LABELS.get(hc["kind"], (hc["kind"], hc["kind"]))
            if on_case:
                on_case(len(TEST_CASES) + h_idx, total_all_cases, lbl_zh, lbl_en)
            try:
                out, reas, dt, timings = _call_polish_sse(
                    host, port, api_key, hw_sys_msg, hc["text"],
                    timeout=30.0, cancel_event=cancel_event,
                    conn_holder=conn_holder, holder_lock=holder_lock,
                    few_shot_turns=snap_few_shots,
                )
                ok_h, reasons_h = evaluate_case(hc, out, reas)
            except Exception as exc:
                if cancel_event is not None and cancel_event.is_set():
                    return {"cancelled": True}
                out, reas, dt, timings = "", "", 0.0, {}
                ok_h, reasons_h = False, ["exc:%s" % exc]
            if ok_h:
                hw_passed += 1
            if "reasoning_leak" in reasons_h or "think_tag_leak" in reasons_h:
                think_leaks += 1
            tps_val = round(float(timings.get("predicted_per_second") or 0.0), 1)
            hw_rows.append({
                "id": hc["id"],
                "kind": hc["kind"],
                "is_hotword": True,
                "label_zh": lbl_zh,
                "label_en": lbl_en,
                "ok": ok_h,
                "reasons": reasons_h,
                "dt_s": round(dt, 3),
                "cache_n": timings.get("cache_n"),
                "prompt_n": timings.get("prompt_n"),
                "pred_n": timings.get("predicted_n"),
                "tps": tps_val,
                "in": hc["text"],
                "out": out,
            })
            if verbose:
                mark = "PASS" if ok_h else "FAIL"
                print(
                    f"  [HW {h_idx:02d}/{len(HOTWORD_BENCH_CASES)} {mark}] {dt:4.2f}s | {out}"
                    + ("" if ok_h else f"  <-- {reasons_h}"),
                    flush=True,
                )

        lat_sorted = sorted(lat_30)
        p50 = round(lat_sorted[len(lat_sorted) // 2], 3) if lat_sorted else 0.0
        p95_idx = min(len(lat_sorted) - 1, int(round(len(lat_sorted) * 0.95)) - 1) if lat_sorted else 0
        p95 = round(lat_sorted[max(0, p95_idx)], 3) if lat_sorted else 0.0
        pmax = round(max(lat_sorted), 3) if lat_sorted else 0.0
        avg_tps = round(sum(tps_list) / max(len(tps_list), 1), 1)
        pass_rate = round(passed * 100.0 / len(TEST_CASES), 1)
        hw_total = len(HOTWORD_BENCH_CASES)
        hw_pct = round(hw_passed * 100.0 / hw_total, 1) if hw_total else None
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
            "hotword_passed": hw_passed,
            "hotword_total": hw_total,
            "hotword_pct": hw_pct if ok_model else None,
            "anti_answer_passed": aa_passed,
            "anti_answer_total": aa_total,
            "think_leaks": think_leaks,
            "speed_tier": semantic_speed_tier_key(p95, ok_model),
            "gate_pass": gate_pass,
            "cases": rows,
            "hotword_cases": hw_rows,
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
    prompt_snapshot=None,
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
    case_total = len(TEST_CASES) + len(HOTWORD_BENCH_CASES)
    # 每个模型权重：加载/预热 2 步 + 常规 24 题 + 模拟热词 6 题
    steps_per_model = case_total + 2
    total_steps = total_models * steps_per_model
    # 经验初估每模型 24s（进入第一题后实时按实测步速滚动修正 ETA）
    init_sec_per_step = 24.0 / steps_per_model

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
    run_prompt_snap = prompt_snapshot if isinstance(prompt_snapshot, dict) else sem_mod.load_active_prompt_config()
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
            prompt_snapshot=run_prompt_snap,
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
