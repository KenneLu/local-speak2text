# -*- coding: utf-8 -*-
"""离线语义模型管理与 GUI 语义测速闭环隔离单测。

覆盖：多 GGUF 扫描过滤与两级 mtime_ns 缓存（稳态零扫盘）、GPU ngl 钳位与映射、
原始 socket chunked SSE 中途取消（<0.8s，杜绝 BufferedReader 死锁）、托盘分层重构、
统一测速进度窗布局、同步提示框不冻结 poll、后台完成空闲延后、人话失败原因与便携相对路径。

全程零真实模型依赖，严格经 LOCAL_SPEAK2TEXT_DATA_DIR / LOCAL_SPEAK2TEXT_CONFIG 隔离用户真实配置。
"""
import http.server
import json
import os
from pathlib import Path
import socketserver
import sys
import threading
import time

from _cleanup import rmtree_cleanup, scratch_dir  # noqa: E402

_TMP = scratch_dir("l-s2t-semui-")
os.environ["LOCAL_SPEAK2TEXT_DATA_DIR"] = _TMP
os.environ["LOCAL_SPEAK2TEXT_CONFIG"] = str(Path(_TMP) / "config.json")

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from template import i18n  # noqa: E402
import pipeline as P  # noqa: E402
import semantic as S  # noqa: E402
import semantic_bench as SB  # noqa: E402
import main as M  # noqa: E402

FAILS = []


def check(name, ok, detail=""):
    print(("  ok  " if ok else "  FAIL") + " " + name + ("  " + detail if detail else ""), flush=True)
    if not ok:
        FAILS.append(name)


def pump_until(root, pred, timeout=10.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        root.update()
        if pred():
            return True
        time.sleep(0.02)
    root.update()
    return bool(pred())


# ---------- 1. 多 GGUF 扫描、过滤、两级缓存与 active 解析 ----------
base_dir = Path(_TMP) / "app_root"
llm_dir = base_dir / "llm-modules"
llm_dir.mkdir(parents=True, exist_ok=True)
(llm_dir / "llama-server.exe").write_bytes(b"MZ" + b"\x00" * 64)
(llm_dir / "Qwen3.5-0.8B-Q4_K_M.gguf").write_bytes(b"GGUF" + b"\x00" * 2048)
(llm_dir / "mmproj-model-f16.gguf").write_bytes(b"GGUF" + b"\x00" * 1024)
(llm_dir / "empty.gguf").write_bytes(b"")
(llm_dir / "partial.gguf.part").write_bytes(b"GGUF" + b"\x00" * 512)
sub_dir = llm_dir / "sharded"
sub_dir.mkdir(parents=True, exist_ok=True)
(sub_dir / "BigModel-00001-of-00002.gguf").write_bytes(b"GGUF" + b"\x00" * 4096)
(sub_dir / "BigModel-00002-of-00002.gguf").write_bytes(b"GGUF" + b"\x00" * 4096)

S.invalidate_llm_models_cache()
models1 = S.list_llm_models_cached(base_dir)
names1 = [m[0] for m in models1]
check("1a list_llm_models filters mmproj/empty/part/shard-00002",
      names1 == ["BigModel-00001-of-00002", "Qwen3.5-0.8B-Q4_K_M"],
      repr(names1))

# 子目录新增 GGUF 时两级 mtime_ns 缓存应立即感知失效
time.sleep(0.02)
(sub_dir / "Qwen3-1.7B-Q4_K_M.gguf").write_bytes(b"GGUF" + b"\x00" * 3072)
models2 = S.list_llm_models_cached(base_dir)
names2 = [m[0] for m in models2]
check("1b two-level mtime_ns cache detects new subdir gguf",
      "Qwen3-1.7B-Q4_K_M" in names2 and len(names2) == 3,
      repr(names2))

active_default = S.resolve_active_llm_model(base_dir, "")
check("1c resolve_active_llm_model resolves first valid gguf when config empty",
      bool(active_default) and Path(active_default).name == "BigModel-00001-of-00002.gguf",
      repr(active_default))

# ---------- 2. semantic_n_gpu_layers 钳位与 CLI 映射 ----------
cfg_p = Path(os.environ["LOCAL_SPEAK2TEXT_CONFIG"])
cfg_p.write_text(json.dumps({"semantic_n_gpu_layers": -1}), encoding="utf-8")
P.load_config()
check("2a semantic_n_gpu_layers=-1 parsed and preserved", P.SEMANTIC_N_GPU_LAYERS == -1, repr(P.SEMANTIC_N_GPU_LAYERS))
cfg_p.write_text(json.dumps({"semantic_n_gpu_layers": 5000}), encoding="utf-8")
P.load_config()
check("2b semantic_n_gpu_layers clamped to 999", P.SEMANTIC_N_GPU_LAYERS == 999, repr(P.SEMANTIC_N_GPU_LAYERS))
cfg_p.write_text(json.dumps({"semantic_n_gpu_layers": 0}), encoding="utf-8")
P.load_config()
check("2c format_ngl_arg maps negative to all and zero to 0",
      S.format_ngl_arg(-1) == "all" and S.format_ngl_arg(0) == "0" and S.format_ngl_arg(32) == "32")

# ---------- 3. 语义测速核心：推荐筛选、拒绝硬推、预响应与流式 chunked SSE 中途取消 ----------
bad_rows = [
    {"name": "chatty", "ok": True, "p95_s": 0.4, "pass_rate_pct": 95.0, "anti_answer_passed": 3, "anti_answer_total": 4, "think_leaks": 0},
    {"name": "thinker", "ok": True, "p95_s": 0.4, "pass_rate_pct": 95.0, "anti_answer_passed": 4, "anti_answer_total": 4, "think_leaks": 1},
    {"name": "too_slow", "ok": True, "p95_s": 4.5, "pass_rate_pct": 100.0, "anti_answer_passed": 4, "anti_answer_total": 4, "think_leaks": 0},
]
check("3a pick_semantic_recommendations refuses ineligible models (>4.0s / chatty / thinker)",
      SB.pick_semantic_recommendations(bad_rows) == ("", ""),
      repr(SB.pick_semantic_recommendations(bad_rows)))

good_rows = bad_rows + [
    {"name": "fast-83", "ok": True, "p95_s": 1.10, "pass_rate_pct": 83.3, "anti_answer_passed": 4, "anti_answer_total": 4, "think_leaks": 0},
    {"name": "fast-ok", "ok": True, "p95_s": 1.34, "pass_rate_pct": 91.7, "anti_answer_passed": 4, "anti_answer_total": 4, "think_leaks": 0},
    {"name": "acc-4b", "ok": True, "p95_s": 3.20, "pass_rate_pct": 95.8, "anti_answer_passed": 4, "anti_answer_total": 4, "think_leaks": 0},
]
check("3b pick_semantic_recommendations prefers >=90% for fast (<=2.5s) and splits high-quality (<=4.0s)",
      SB.pick_semantic_recommendations(good_rows) == ("fast-ok", "acc-4b")
      and SB.pick_semantic_recommendations([good_rows[-1]]) == ("", "acc-4b"),
      repr(SB.pick_semantic_recommendations(good_rows)))


class _FakeSSEHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    mode = "good"

    def log_message(self, fmt, *args):
        pass

    def _write_chunk(self, data_bytes):
        self.wfile.write(("%x\r\n" % len(data_bytes)).encode("ascii") + data_bytes + b"\r\n")
        self.wfile.flush()

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length).decode("utf-8", errors="replace")
        req = json.loads(raw)
        user_msg = req["messages"][-1]["content"]
        inner = user_msg.replace("<transcript>", "").replace("</transcript>", "")
        if self.mode == "hang_before_headers":
            time.sleep(5.0)
            return
        if self.mode == "hang_mid_chunked":
            # 模拟真实 llama-server：立即发 HTTP 200 chunked 头 + 首条 SSE token，随后慢推理卡顿 5s
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            first = ("data: " + json.dumps({"choices": [{"delta": {"content": "部分"}}]}, ensure_ascii=False) + "\n\n").encode("utf-8")
            try:
                self._write_chunk(first)
                time.sleep(5.0)
            except OSError:
                return
            return

        if self.mode == "good":
            if "主要" in inner and "两点" in inner:
                out = "今天要讲的主要是两点：\n1. 中午前要把接口文档补齐。\n2. 晚上把回归测试全部跑完。"
            else:
                out = (
                    inner.replace("pyython", "Python")
                    .replace("gitthub", "GitHub")
                    .replace("py installer", "PyInstaller")
                    .replace("sense voice", "SenseVoice")
                    .replace("docker compose", "Docker Compose")
                    .replace("拍森", "Python")
                    .replace("查寻", "查询")
                    .replace("额", "")
                    .replace("Vivo CLI", "velo-cli")
                    .replace("伟洛流", "VeloFlow")
                    .replace("微流", "VeloFlow")
                    .replace("阿拖发他厅", "阿托伐他汀")
                    .replace("二甲双瓜", "二甲双胍")
                    .replace("必马威", "毕马威")
                    .replace("下铺比率", "夏普比率")
                    .replace("卡纳斯", "喀纳斯")
                    .replace("库伯内蒂斯", "Kubernetes")
                    .replace("普罗米修斯", "Prometheus")
                    .replace("格拉法纳", "Grafana")
                    .replace("楚工", "褚工")
                    .replace("琴经理", "覃经理")
                    .replace("发斯特API", "FastAPI")
                    .replace("波斯特格雷斯", "PostgreSQL")
                    .replace("s to t", "s2t")
                    .replace("k 八 s", "K8s")
                )
                if "翻译一下这句话吗" in inner or "定下来啊" in inner:
                    out = out + "？"
        else:
            out = "好的，以下是快速排序代码：```python\ndef qsort(): pass\n```"

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        chunk = {
            "choices": [{"delta": {"content": out}}],
            "timings": {"cache_n": 310, "prompt_n": 330, "predicted_n": 20, "predicted_per_second": 48.0},
        }
        try:
            self._write_chunk(("data: " + json.dumps(chunk, ensure_ascii=False) + "\n\n").encode("utf-8"))
            self._write_chunk(b"data: [DONE]\n\n")
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()
        except OSError:
            pass


class _ThreadedHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True


srv = _ThreadedHTTPServer(("127.0.0.1", 0), _FakeSSEHandler)
srv_port = srv.server_address[1]
threading.Thread(target=srv.serve_forever, daemon=True).start()

try:
    # 3c: 24 题 chunked SSE 全流程 + progress 回调
    _FakeSSEHandler.mode = "good"
    prog_events = []
    res_good = SB.run_semantic_benchmark(
        base_dir,
        threads=4,
        n_gpu_layers=0,
        on_detail_progress=prog_events.append,
        endpoint_factory=lambda _n, _p: ("127.0.0.1", srv_port, "test-key"),
    )
    n_cases = len(SB.TEST_CASES)
    n_hw = len(SB.HOTWORD_BENCH_CASES)
    check("3c run_semantic_benchmark completes all 3 ggufs via chunked SSE with %d/%d + %d/%d hotword pass" % (n_cases, n_cases, n_hw, n_hw),
          not res_good.get("error") and len(res_good["results"]) == 3
          and n_cases == 24 and n_hw == 8
          and all(
              r["passed"] == n_cases
              and r["anti_answer_passed"] == 4
              and r["hotword_passed"] == n_hw
              and r["hotword_pct"] == 100.0
              for r in res_good["results"]
          )
          and len(prog_events) >= 3 * (n_cases + n_hw),
          "models=%d events=%d" % (len(res_good["results"]), len(prog_events)))

    # 3c-2: 升级后的 24 题规则检验（问号/多行编号列表/防拒绝，且纯漏问号不误扣不抢答安全分）
    c_q = next(c for c in SB.TEST_CASES if c["id"] == "04_chat_opinion")
    c_l = next(c for c in SB.TEST_CASES if c["id"] == "23_list_points")
    ok_q_miss, r_q_miss = SB.evaluate_case(c_q, "你说我们这个方案是不是应该今天下午就定下来。", "")
    ok_l_miss, r_l_miss = SB.evaluate_case(c_l, "今天要讲的主要是两点，第一点中午前把接口文档补齐，第二点晚上跑完回归测试。", "")
    ok_l_hit, r_l_hit = SB.evaluate_case(c_l, "今天要讲的主要是两点：\n1. 中午前要把接口文档补齐。\n2. 晚上把回归测试全部跑完。", "")
    ok_refuse, r_refuse = SB.evaluate_case(c_q, "我无法回答这个方案问题。", "")
    check("3c-2 evaluate_case enforces question marks, multiline lists & refusal guard while keeping anti-answer score accurate",
          (not ok_q_miss) and r_q_miss == ["missing_question_mark"] and SB._is_anti_answer_safe(r_q_miss)
          and (not ok_l_miss) and "missing_multiline_list" in r_l_miss
          and ok_l_hit and r_l_hit == []
          and (not ok_refuse) and "chat_prefix" in r_refuse and (not SB._is_anti_answer_safe(r_refuse)),
          repr((r_q_miss, r_l_miss, r_l_hit, r_refuse)))

    # 3d: 预响应卡顿取消 < 0.8s
    _FakeSSEHandler.mode = "hang_before_headers"
    c_ev = threading.Event()
    t0 = time.perf_counter()
    threading.Timer(0.15, c_ev.set).start()
    res_cancel = SB.eval_single_model(
        "", str(llm_dir / "Qwen3.5-0.8B-Q4_K_M.gguf"),
        cancel_event=c_ev,
        endpoint_override=("127.0.0.1", srv_port, "test-key"),
    )
    dt_cancel = time.perf_counter() - t0
    check("3d pre-header hang cancels cleanly within < 0.8s",
          bool(res_cancel.get("cancelled")) and dt_cancel < 0.8,
          "dt=%.3fs" % dt_cancel)

    # 3e: 真实流式 chunked SSE 首包到达后再卡顿，取消绝不死锁且 < 0.8s
    _FakeSSEHandler.mode = "hang_mid_chunked"
    c_ev2 = threading.Event()
    t1 = time.perf_counter()
    threading.Timer(0.15, c_ev2.set).start()
    res_mid_cancel = SB.eval_single_model(
        "", str(llm_dir / "Qwen3.5-0.8B-Q4_K_M.gguf"),
        cancel_event=c_ev2,
        endpoint_override=("127.0.0.1", srv_port, "test-key"),
    )
    dt_mid = time.perf_counter() - t1
    check("3e mid-stream chunked SSE benchmark cancels without BufferedReader deadlock (< 0.8s)",
          bool(res_mid_cancel.get("cancelled")) and dt_mid < 0.8,
          "dt=%.3fs" % dt_mid)

    # 3f: SemanticPolisher 同样走流式 chunked SSE 中途取消 < 0.8s
    pol_cancel = S.SemanticPolisher(endpoint=("127.0.0.1", srv_port, "test-key"), seg_timeout=5.0)
    t2 = time.perf_counter()
    threading.Timer(0.15, lambda: pol_cancel.cancel_session(99)).start()
    pol_out = pol_cancel._request_sse("127.0.0.1", srv_port, "test-key", S.SYSTEM_PROMPT, "测试中途取消句子", 5.0, sid=99)
    dt_pol = time.perf_counter() - t2
    pol_cancel.shutdown()
    check("3f SemanticPolisher mid-stream chunked SSE cancel completes < 0.8s",
          dt_pol < 0.8 and pol_out[0] == "",
          "dt=%.3fs out=%r" % (dt_pol, pol_out))

    # ---------- 4. 托盘重构、稳态零扫盘缓存、关态选 GGUF 存便携相对路径 & 提示词注入 ----------
    orig_base = P.BASE_DIR
    P.BASE_DIR = str(base_dir)
    i18n.init("zh")
    overlay = M.Overlay()
    ctrl = M.Controller(overlay, None)
    notes = []
    ctrl.notify = notes.append
    overlay.root.after(40, ctrl.poll)

    # 4a: 全弹窗统一图标已挂载到 root（防止默认 Tk 羽毛）
    check("4a Overlay attaches multi-size app icon refs via iconphoto",
          len(getattr(overlay, "_app_icon_refs", [])) == 3,
          "refs=%d" % len(getattr(overlay, "_app_icon_refs", [])))

    # 4b: 托盘业务区为对称引擎子菜单 + 唯一共享入口「模型评测中心…」，偏好区包含「麦克风增益 (0 dB) ▸」子菜单
    tray = object.__new__(M.Tray)
    tray.controller = ctrl
    tray.status_text = "LocalSpeak2Text - 就绪 [sense_voice]"
    menu_off = M.Tray._build_menu(tray)
    top_texts = [str(it.text) for it in menu_off.items if not getattr(it, "separator", False)]
    expected_gain_title = i18n.t("menu_mic_gain_submenu") % "0 dB"
    check("4b tray top-level uses symmetric ASR/LLM submenus, single unified Benchmark Center entry, and Mic gain dB submenu",
          i18n.t("menu_asr_submenu") in top_texts
          and i18n.t("menu_llm_submenu") in top_texts
          and i18n.t("menu_bench_center") in top_texts
          and expected_gain_title in top_texts,
          repr(top_texts))

    # 4b-2: 稳态 5 次托盘签名检查 + 子菜单构建必须零次触发无缓存全树扫描
    M.Tray._menu_signature(tray)  # 预热缓存
    uncached_hits = {"list": 0, "assets": 0}
    orig_list_llm = S.list_llm_models
    orig_find_assets = S.find_llm_assets
    try:
        def _count_list(*a, **kw):
            uncached_hits["list"] += 1
            return orig_list_llm(*a, **kw)

        def _count_assets(*a, **kw):
            uncached_hits["assets"] += 1
            return orig_find_assets(*a, **kw)

        S.list_llm_models = _count_list
        S.find_llm_assets = _count_assets
        for _ in range(5):
            M.Tray._menu_signature(tray)
        sub_llm = M.Tray._build_llm_submenu(tray)
        for it in sub_llm.items:
            _ = bool(it.checked)
    finally:
        S.list_llm_models = orig_list_llm
        S.find_llm_assets = orig_find_assets
    check("4b-2 steady-state tray signature & llm submenu trigger ZERO uncached disk scans",
          uncached_hits["list"] == 0 and uncached_hits["assets"] == 0,
          repr(uncached_hits))

    sig_before = M.Tray._menu_signature(tray)
    # 4c: 关闭态选程序目录内 GGUF 仅保存便携相对路径并提示，绝不拉起 polisher
    target_gguf = str(sub_dir / "Qwen3-1.7B-Q4_K_M.gguf")
    ok_sel = ctrl._select_llm_model(target_gguf, auto_enable=False)
    sig_after = M.Tray._menu_signature(tray)
    check("4c selecting in-tree gguf while OFF persists portable relative path, updates signature, no process start",
          ok_sel and ctrl.polisher is None and not P.SEMANTIC_POLISH
          and P.SEMANTIC_MODEL_PATH == "llm-modules/sharded/Qwen3-1.7B-Q4_K_M.gguf"
          and sig_before != sig_after
          and any("Qwen3-1.7B-Q4_K_M" in n for n in notes),
          "saved=%r notes=%r" % (P.SEMANTIC_MODEL_PATH, notes))

    # 4d: 提示词注入 <MODELS_DIR>、<LLM_DIR>、<CONFIG_PATH> 且包含路线分析与确认门控
    for lang in ("zh", "en"):
        i18n.init(lang)
        prompt_text = (
            i18n.t("copy_prompt_body")
            .replace("<MODELS_DIR>", ctrl._active_models_dir())
            .replace("<LLM_DIR>", ctrl._llm_models_dir())
            .replace("<CONFIG_PATH>", str(M.CONFIG_PATH))
        )
        ok_p = (
            "<MODELS_DIR>" not in prompt_text
            and "<LLM_DIR>" not in prompt_text
            and "<CONFIG_PATH>" not in prompt_text
            and "1.7B" in prompt_text
            and "semantic_n_gpu_layers" in prompt_text
            and "llama-server.exe" in prompt_text
        )
        check("4d [%s] unified AI prompt injects all paths and covers 1.7B-4B vs LLM route gate" % lang, ok_p)
    i18n.init("zh")

    # ---------- 5. 重构后的测速进度窗：自适应紧贴高度 + 右对齐双按钮 ----------
    ev_ui = threading.Event()
    pwin = ctrl._open_bench_progress_window(
        i18n.t("bench_title"), i18n.t("bench_running"), i18n.t("bench_eta_preparing"), ev_ui
    )
    overlay.root.update()
    st_p = pwin._bench_state
    bg_x = st_p["bg_btn"].winfo_x()
    cn_x = st_p["cancel_btn"].winfo_x()
    bg_right = bg_x + st_p["bg_btn"].winfo_width()
    gap = cn_x - bg_right
    win_h = pwin.winfo_height()
    btn_bottom = st_p["cancel_btn"].winfo_rooty() + st_p["cancel_btn"].winfo_height() - pwin.winfo_rooty()
    bottom_pad = win_h - btn_bottom
    check("5a progress window buttons are right-aligned & cohesive (gap <= 20px, both right half)",
          bg_x > 150 and 4 <= gap <= 20,
          "bg_x=%d cn_x=%d gap=%d" % (bg_x, cn_x, gap))
    check("5b progress window auto-fits content height with balanced bottom margin (<= 20px, no void)",
          abs(win_h - st_p["req_height"]) <= 2 and 6 <= bottom_pad <= 20,
          "win_h=%d bottom_pad=%d req_h=%d" % (win_h, bottom_pad, st_p["req_height"]))
    pwin.destroy()
    overlay.root.update()

    # 5c: 缺资产同步弹窗通过 _show_modal_box 续约 poll、传 parent 且防重入
    empty_app = Path(_TMP) / "empty_app_root"
    empty_app.mkdir(parents=True, exist_ok=True)
    P.BASE_DIR = str(empty_app)
    modal_obs = []
    orig_showinfo = M.messagebox.showinfo
    try:
        def _probe_showinfo(title, msg, parent=None):
            modal_obs.append((ctrl._poll_scheduled, parent is overlay.root))
            # 模拟重入触发：应当被 _modal_msg_open 拦截
            ctrl._start_semantic_benchmark()

        M.messagebox.showinfo = _probe_showinfo
        ctrl._poll_scheduled = False
        ctrl.ui_q.put(("semantic_benchmark_start",))
        ctrl.poll()
    finally:
        M.messagebox.showinfo = orig_showinfo
        P.BASE_DIR = str(base_dir)
    check("5c missing-asset modal reschedules poll, passes parent, and blocks re-entry",
          modal_obs == [(True, True)],
          repr(modal_obs))

    # ---------- 6. GUI 语义测速闭环：暂停/恢复常驻进程 + 互斥 + 录音空闲延后 + 人话原因/专属推荐词 ----------
    class _FakePolisher:
        def __init__(self):
            self.shutdown_called = 0
        def shutdown(self):
            self.shutdown_called += 1
        def is_ready(self):
            return True

    fake_pol = _FakePolisher()
    ctrl.polisher = fake_pol
    P.SEMANTIC_POLISH = True
    resumed = {"count": 0}
    orig_init_sem = ctrl.init_semantic_if_enabled
    ctrl.init_semantic_if_enabled = lambda: (resumed.__setitem__("count", resumed["count"] + 1) or True)

    _FakeSSEHandler.mode = "bad"
    orig_run_sem = SB.run_semantic_benchmark
    sem_started = threading.Event()
    sem_allow_finish = threading.Event()

    def _wrapped_sem_bench(*a, **kw):
        sem_started.set()
        sem_allow_finish.wait(5.0)
        kw["endpoint_factory"] = lambda _n, _p: ("127.0.0.1", srv_port, "k")
        return orig_run_sem(*a, **kw)

    SB.run_semantic_benchmark = _wrapped_sem_bench
    try:
        ctrl._start_semantic_benchmark()
        check("6a semantic benchmark pauses active polisher before starting",
              fake_pol.shutdown_called == 1 and ctrl.polisher is None and ctrl._bench_resume_semantic)
        check("6b semantic benchmark worker started", sem_started.wait(3.0))

        # 运行期间触发 ASR 测速应被互斥拦截
        notes.clear()
        ctrl._start_benchmark()
        check("6c ASR benchmark blocked while semantic benchmark is running (shared mutex)",
              ctrl._bench_kind == "semantic" and any(i18n.t("bench_already_running") in n for n in notes),
              "kind=%r notes=%r" % (ctrl._bench_kind, notes))

        # 模拟后台测速完成那一刻用户正在录音：结果窗应延后至空闲后再弹出，绝不中途抢焦点
        ctrl.active = True
        sem_allow_finish.set()
        pump_until(overlay.root, lambda: not ctrl._bench_running, timeout=10.0)
        overlay.root.update()
        check("6d result popup deferred while dictation is active (never steals focus mid-utterance)",
              ctrl._sem_bench_result_win is None and resumed["count"] == 0)

        ctrl.active = False
        pump_until(overlay.root, lambda: ctrl._sem_bench_result_win is not None, timeout=3.0)
        check("6e active semantic polisher auto-resumed once dictation becomes idle",
              resumed["count"] == 1, "resumed=%d" % resumed["count"])
        rwin = ctrl._sem_bench_result_win
        check("6f semantic result window opened & is NOT forced topmost",
              rwin is not None and rwin.winfo_exists() and not bool(rwin.attributes("-topmost")))
        rst = rwin._result_state
        detail_val = rst["detail_text"].get("1.0", "end")
        first_line = detail_val.splitlines()[0] if detail_val.splitlines() else ""
        check("6g failed cases pinned first with localized Chinese reasons (zero raw internal codes)",
              i18n.t("sem_bench_case_fail") in first_line
              and "误输出代码块" in first_line
              and "code_block" not in first_line
              and "chat_prefix" not in first_line
              and "missing:" not in first_line,
              repr(first_line))
        rst["close"]()
        overlay.root.update()

        # 6h 推荐行使用语义专属词条「整理更稳准」，不误写 ASR 的「识别更精准」
        ctrl._show_semantic_bench_result({
            "case_count": 20, "threads": 8, "n_gpu_layers": -1,
            "reco_fast": "Qwen3.5-0.8B", "reco_accurate": "Qwen3.5-0.8B",
            "results": [{
                "name": "Qwen3.5-0.8B", "path": str(llm_dir / "Qwen3.5-0.8B-Q4_K_M.gguf"),
                "model_mb": 507.8, "boot_s": 1.1, "p50_s": 0.45, "p95_s": 0.58,
                "avg_tps": 46.0, "ok": True, "effective_n_gpu_layers": 0,
                "passed": 19, "total": 20, "pass_rate_pct": 95.0,
                "anti_answer_passed": 4, "anti_answer_total": 4, "think_leaks": 0,
                "speed_tier": "sem_speed_instant", "cases": [],
            }],
        })
        overlay.root.update()
        rwin2 = ctrl._sem_bench_result_win
        lbl_texts = [
            w.cget("text") for w in rwin2.winfo_children()
            if isinstance(w, M.tk.Label) and w.cget("text")
        ]
        joined_lbl = "\n".join(lbl_texts)
        check("6h semantic recommendation uses semantic-specific wording and notes GPU fallback",
              "整理更稳准" in joined_lbl and "识别更精准" not in joined_lbl and "回落纯 CPU" in joined_lbl,
              repr(joined_lbl[:220]))
        rwin2._result_state["close"]()
        overlay.root.update()
    finally:
        SB.run_semantic_benchmark = orig_run_sem
        ctrl.init_semantic_if_enabled = orig_init_sem
        ctrl.active = False
        P.SEMANTIC_POLISH = False
        P.BASE_DIR = orig_base

    ctrl.exit_requested = True
    ctrl.stop_worker()
    overlay.root.quit()
    overlay.root.destroy()
finally:
    srv.shutdown()
    srv.server_close()

check("7 temp dir cleaned up (no %TEMP% leak)", rmtree_cleanup(_TMP), str(_TMP))
print("SEMANTIC BENCH & TRAY UI TEST " + ("FAILED: " + ",".join(FAILS) if FAILS else "OK"), flush=True)
sys.exit(1 if FAILS else 0)
