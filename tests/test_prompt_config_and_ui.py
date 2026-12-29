# -*- coding: utf-8 -*-
"""可配置离线语义提示词引擎、热刷新、评测快照、托盘联动与双 Tab 审阅编辑窗综合回归测试。"""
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

_TMP = scratch_dir("l-s2t-promptcfg-")
os.environ["LOCAL_SPEAK2TEXT_DATA_DIR"] = _TMP
os.environ["LOCAL_SPEAK2TEXT_CONFIG"] = str(Path(_TMP) / "config.json")

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from template import i18n  # noqa: E402
import bench_cache as BC  # noqa: E402
import combo_bench as CB  # noqa: E402
import pipeline as P  # noqa: E402
import prompt_editor_ui as PE  # noqa: E402
import semantic as S  # noqa: E402
import semantic_bench as SB  # noqa: E402
import main as M  # noqa: E402

FAILS = []


def check(name, ok, detail=""):
    print(("  ok  " if ok else "  FAIL") + " " + name + ("  " + detail if detail else ""), flush=True)
    if not ok:
        FAILS.append(name)


def _write_wav(path, sec=0.6):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    n = int(16000 * sec)
    t = np.linspace(0, sec, n, endpoint=False, dtype=np.float32)
    pcm = np.clip(np.round(0.05 * np.sin(2.0 * np.pi * 220.0 * t) * 32767.0), -32768, 32767).astype(np.int16)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(pcm.tobytes())
    return str(path)


class _MockSSEServer:
    """回环 OpenAI SSE 模拟服务，记录每次请求收到的完整 messages。"""

    def __init__(self, reply_text="这是整理后的正常输出。"):
        self.reply_text = reply_text
        self.requests = []
        self._lock = threading.Lock()
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0") or 0)
                body = self.rfile.read(length).decode("utf-8", errors="replace")
                payload = json.loads(body)
                with outer._lock:
                    outer.requests.append(payload)
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.end_headers()
                chunk = {
                    "choices": [{"delta": {"content": outer.reply_text}, "finish_reason": None}],
                }
                end_chunk = {
                    "choices": [{"delta": {}, "finish_reason": "stop"}],
                    "timings": {"cache_n": 128, "predicted_per_second": 45.0},
                }
                self.wfile.write(("data: " + json.dumps(chunk, ensure_ascii=False) + "\n\n").encode("utf-8"))
                self.wfile.write(("data: " + json.dumps(end_chunk, ensure_ascii=False) + "\n\n").encode("utf-8"))
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()

        class _Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
            daemon_threads = True
            allow_reuse_address = True

        self._srv = _Server(("127.0.0.1", 0), Handler)
        self.port = self._srv.server_address[1]
        self._thread = threading.Thread(target=self._srv.serve_forever, daemon=True)
        self._thread.start()

    def stop(self):
        try:
            self._srv.shutdown()
            self._srv.server_close()
        except Exception:
            pass


def run_tests():
    i18n.init("zh")
    tmp = Path(_TMP)
    prompt_p = S.semantic_prompt_path()

    # =========================================================================
    # 1. 解析器、序列化、Fail-Closed 守卫与零读盘缓存
    # =========================================================================
    print("== 1. Prompt parser, serialization & fail-closed guards ==", flush=True)
    check("1a semantic_prompt_path follows CONFIG_PATH parent dir",
          prompt_p == Path(P.CONFIG_PATH).parent / S.PROMPT_FILENAME,
          str(prompt_p))

    S.invalidate_prompt_config_cache()
    def_cfg = S.load_active_prompt_config()
    check("1b missing file loads built-in immutable default & legacy exports intact",
          def_cfg["source"] == "default"
          and def_cfg["system_prompt"] == S.DEFAULT_SYSTEM_PROMPT
          and def_cfg["few_shot_turns"] == S.DEFAULT_FEW_SHOT_TURNS
          and S.SYSTEM_PROMPT == S.DEFAULT_SYSTEM_PROMPT
          and S.FEW_SHOT_TURNS == S.DEFAULT_FEW_SHOT_TURNS)

    # 1c: 自定义保存与回读：含 [普通括号] 正文、重复 <transcript> 规范化、UTF-8 BOM 与 CRLF
    custom_sys = "你是自定义听写整理器。[注意] 不要误把正文方括号当分段标签，请保留原文语义。"
    custom_fs_raw = (
        "[FEW_SHOT_IN]\r\n"
        "<transcript>呃那个帮我看下接口</transcript>\r\n"
        "[FEW_SHOT_OUT]\r\n"
        "帮我看下接口。\r\n\r\n"
        "[FEW_SHOT_IN]\r\n"
        "今天主要有两点第一点测试第二点发布\r\n"
        "[FEW_SHOT_OUT]\r\n"
        "今天主要有两点：\n1. 测试。\n2. 发布。"
    )
    parsed_fs = S.parse_few_shot_text(custom_fs_raw)
    check("1c-1 parse_few_shot_text strips redundant <transcript> and wraps cleanly once",
          len(parsed_fs) == 2
          and parsed_fs[0][0] == "<transcript>呃那个帮我看下接口</transcript>"
          and "<transcript><transcript>" not in parsed_fs[0][0]
          and parsed_fs[1][0] == "<transcript>今天主要有两点第一点测试第二点发布</transcript>",
          repr(parsed_fs))

    saved_cfg = S.save_custom_prompt(custom_sys, parsed_fs, lang="zh")
    check("1c-2 save_custom_prompt round-trip loads source=custom with exact values",
          prompt_p.is_file()
          and saved_cfg["source"] == "custom"
          and saved_cfg["system_prompt"] == custom_sys
          and saved_cfg["few_shot_turns"] == parsed_fs)

    # 写带 UTF-8-SIG BOM 和 CRLF 的磁盘内容
    prompt_p.write_bytes(("\ufeff" + prompt_p.read_text(encoding="utf-8").replace("\n", "\r\n")).encode("utf-8"))
    S.invalidate_prompt_config_cache()
    bom_cfg = S.load_active_prompt_config()
    check("1c-3 UTF-8-SIG + CRLF external file parses cleanly",
          bom_cfg["source"] == "custom" and bom_cfg["system_prompt"] == custom_sys and len(bom_cfg["few_shot_turns"]) == 2)

    # 1d: 极简纯系统提示词文件（无分段标签）保留内置少样本；0-shot 文件（仅有 [SYSTEM_PROMPT]）产生空少样本
    plain_p = tmp / "plain_prompt.txt"
    plain_p.write_text("# 注释行\n自定义纯系统提示词内容。\n", encoding="utf-8")
    plain_cfg = S.load_active_prompt_config(path=plain_p)
    check("1d-1 minimal plain-text prompt keeps DEFAULT_FEW_SHOT_TURNS",
          plain_cfg["source"] == "custom"
          and plain_cfg["system_prompt"] == "自定义纯系统提示词内容。"
          and plain_cfg["few_shot_turns"] == S.DEFAULT_FEW_SHOT_TURNS)

    zshot_p = tmp / "zshot_prompt.txt"
    zshot_p.write_text("[SYSTEM_PROMPT]\n零样本极简提示词。\n", encoding="utf-8")
    zshot_cfg = S.load_active_prompt_config(path=zshot_p)
    check("1d-2 [SYSTEM_PROMPT]-only file yields 0-shot empty tuple",
          zshot_cfg["source"] == "custom"
          and zshot_cfg["system_prompt"] == "零样本极简提示词。"
          and zshot_cfg["few_shot_turns"] == ())

    # 1e: 严格 Fail-Closed 守卫 + 仅记一次错误码且严禁落盘提示词正文
    secret_marker = "SECRET_PROMPT_CONTENT_NEVER_LOG"
    bad_cases = [
        ("empty_sys", "[SYSTEM_PROMPT]\n   \n"),
        ("sys_too_long", "[SYSTEM_PROMPT]\n" + "字" * (S.MAX_SYSTEM_PROMPT_CHARS + 5) + "\n"),
        ("think_tag", "[SYSTEM_PROMPT]\n包含 <think> " + secret_marker + "\n"),
        ("unpaired_in", "[SYSTEM_PROMPT]\n有效提示\n[FEW_SHOT_IN]\n只有输入\n"),
        ("unpaired_out", "[SYSTEM_PROMPT]\n有效提示\n[FEW_SHOT_OUT]\n只有输出\n"),
        ("too_many_fs", "[SYSTEM_PROMPT]\n有效提示\n" + "\n".join(
            f"[FEW_SHOT_IN]\n输入{i}\n[FEW_SHOT_OUT]\n输出{i}" for i in range(S.MAX_FEW_SHOT_TURNS + 1)
        )),
        ("fs_item_long", "[SYSTEM_PROMPT]\n有效提示\n[FEW_SHOT_IN]\n" + "a" * (S.MAX_FEW_SHOT_ITEM_CHARS + 10) + "\n[FEW_SHOT_OUT]\nok\n"),
        ("missing_sys_tag", "[FEW_SHOT_IN]\n无系统标签\n[FEW_SHOT_OUT]\nok\n"),
        ("oversize_file", "[SYSTEM_PROMPT]\n" + ("x" * (S.MAX_PROMPT_FILE_BYTES + 128))),
    ]
    bad_ok = True
    bad_detail = ""
    for bname, btxt in bad_cases:
        bp = tmp / f"bad_{bname}.txt"
        bp.write_text(btxt, encoding="utf-8")
        S.invalidate_prompt_config_cache()
        logs = []
        c1 = S.load_active_prompt_config(path=bp, log=logs.append)
        c2 = S.load_active_prompt_config(path=bp, log=logs.append)
        if not (
            c1["source"] == "fallback"
            and c1["system_prompt"] == S.DEFAULT_SYSTEM_PROMPT
            and c1["few_shot_turns"] == S.DEFAULT_FEW_SHOT_TURNS
            and bool(c1["error"])
            and len(logs) == 1
            and secret_marker not in " ".join(logs)
            and c2["source"] == "fallback"
        ):
            bad_ok = False
            bad_detail = f"{bname}: c1={c1['source']}/{c1['error']} logs={logs}"
            break
    check("1e all 9 fail-closed corrupt/oversize prompt cases safely fallback & log error code once without leaking prompt text",
          bad_ok, bad_detail)

    # 1e-2: 写盘前拦截正文含保留分段标签与少样本内含 <think>，根绝自毁写盘
    guard_err_tag = ""
    try:
        S.save_custom_prompt("正常提示词\n[FEW_SHOT_IN]\n不应被当正文写入", (), path=tmp / "should_not_write1.txt")
    except ValueError as exc:
        guard_err_tag = str(exc)
    guard_err_think = ""
    try:
        S.save_custom_prompt("正常提示词", (("<transcript>测试</transcript>", "包含<think>思考</think>"),), path=tmp / "should_not_write2.txt")
    except ValueError as exc:
        guard_err_think = str(exc)
    check("1e-2 save_custom_prompt blocks reserved section tags in body & <think> inside few_shot_turns without writing disk",
          guard_err_tag == "reserved_section_tag_in_body"
          and guard_err_think == "forbidden_think_tag"
          and not (tmp / "should_not_write1.txt").exists()
          and not (tmp / "should_not_write2.txt").exists(),
          repr((guard_err_tag, guard_err_think)))

    # 1f: 零读盘缓存命中 + 删除文件立即失效回退默认
    S.save_custom_prompt(custom_sys, parsed_fs, lang="zh")
    _ = S.load_active_prompt_config()  # 预热
    reads = {"n": 0}
    orig_read_text = Path.read_text

    def _counting_read_text(self, *a, **kw):
        if Path(self).name == S.PROMPT_FILENAME:
            reads["n"] += 1
        return orig_read_text(self, *a, **kw)

    Path.read_text = _counting_read_text
    try:
        for _ in range(5):
            _ = S.load_active_prompt_config()
            _ = SB.current_prompt_sig()
    finally:
        Path.read_text = orig_read_text
    check("1f-1 steady-state load_active_prompt_config & current_prompt_sig hit memory cache with ZERO disk reads",
          reads["n"] == 0, f"reads={reads['n']}")

    sig_custom = SB.current_prompt_sig()
    S.reset_custom_prompt()
    sig_default = SB.current_prompt_sig()
    check("1f-2 reset_custom_prompt deletes file, reverts to default, and shifts current_prompt_sig cleanly",
          not prompt_p.exists()
          and S.load_active_prompt_config()["source"] == "default"
          and sig_custom != sig_default)

    # =========================================================================
    # 2. 热刷新 SSE 实测、评测快照防漂移与托盘菜单签名
    # =========================================================================
    print("== 2. Hot-reload SSE, benchmark snapshot & tray signature ==", flush=True)
    mock_srv = _MockSSEServer("整理后的文本。")
    overlay = M.Overlay()
    ctrl = M.Controller(overlay, engine=None)
    try:
        # 2a: 默认 prompt 下发起整理
        S.reset_custom_prompt()
        pol = S.SemanticPolisher(endpoint=("127.0.0.1", mock_srv.port, "k"), hotwords=[])
        ctrl.polisher = pol
        ctrl._hotwords_stamp = ctrl._hotwords_file_stamp()
        ctrl._prompt_stamp = S.prompt_file_stamp()
        done_ev = threading.Event()
        pol.start_warmup()
        pol.submit(1, 0, "测试默认提示词")
        pol.finish_session(1, lambda _s, _c: done_ev.set())
        done_ev.wait(timeout=3.0)
        req1 = mock_srv.requests[-1]["messages"]
        check("2a default prompt sends DEFAULT_SYSTEM_PROMPT + 3 default few-shot pairs",
              req1[0]["content"].startswith(S.DEFAULT_SYSTEM_PROMPT)
              and len(req1) == 1 + len(S.DEFAULT_FEW_SHOT_TURNS) * 2 + 1)

        # 2b: 外部直接改盘 semantic_prompt.txt（模拟 AI 编辑）-> _sync_polisher_hotwords 自动双戳热刷新
        ai_sys = "你是AI外部调优后的极简整理器，只输出干净口述文本。"
        ai_fs = (("<transcript>测试AI样本</transcript>", "测试 AI 样本。"),)
        S.save_custom_prompt(ai_sys, ai_fs, lang="zh")
        ctrl._sync_polisher_hotwords()  # 不传 force=True，测试自动检测 prompt stamp 变化
        done_ev2 = threading.Event()
        pol.submit(2, 0, "测试外部热刷新")
        pol.finish_session(2, lambda _s, _c: done_ev2.set())
        done_ev2.wait(timeout=3.0)
        req2 = mock_srv.requests[-1]["messages"]
        check("2b external semantic_prompt.txt edit auto hot-reloads system_prompt & few_shot_turns atomically",
              req2[0]["content"].startswith(ai_sys)
              and len(req2) == 1 + 2 + 1
              and req2[1]["content"] == "<transcript>测试AI样本</transcript>"
              and req2[2]["content"] == "测试 AI 样本。",
              repr(req2[:3]))
        pol.shutdown()
        ctrl.polisher = None

        # 2c: 评测快照一致性 —— 传入自定义 prompt_snapshot，即便评测前磁盘已被恢复默认，仍严格跑快照提示词
        snap = S.load_active_prompt_config()
        S.reset_custom_prompt()
        llm_dir = tmp / "llm-modules"
        llm_dir.mkdir(parents=True, exist_ok=True)
        fake_srv = llm_dir / "llama-server.exe"
        fake_srv.write_bytes(b"MZ")
        fake_gguf = llm_dir / "Fake-2B-Q4_K_M.gguf"
        fake_gguf.write_bytes(b"GGUF" + b"\x00" * 64)
        before_n = len(mock_srv.requests)
        sb_res = SB.run_semantic_benchmark(
            str(tmp),
            server_path=str(fake_srv),
            llm_dir=str(llm_dir),
            endpoint_factory=lambda _n, _p: ("127.0.0.1", mock_srv.port, "k"),
            prompt_snapshot=snap,
        )
        sb_reqs = mock_srv.requests[before_n:]
        check("2c-1 run_semantic_benchmark honors prompt_snapshot atomically across all cases despite disk reset",
              bool(sb_res.get("results"))
              and len(sb_reqs) >= len(SB.TEST_CASES)
              and all(r["messages"][0]["content"].startswith(ai_sys) for r in sb_reqs)
              and all(r["messages"][1]["content"] == "<transcript>测试AI样本</transcript>" for r in sb_reqs))

        # 2c-2: combo_bench 同样严格遵循 prompt_snapshot 与 snap_few_shots
        wav_p = _write_wav(tmp / "voice1.wav")
        before_c = len(mock_srv.requests)
        cb_res = CB.run_combo_benchmark(
            asr_models=[("fake-asr", str(tmp), "sense_voice")],
            llm_models=[("Fake-2B-Q4_K_M", str(fake_gguf), 100.0)],
            cases=[{
                "id": "c1", "title": "测试1", "wav_path": wav_p,
                "expected_text": "你好世界。",
                "samples": np.full(9600, 0.04, dtype=np.float32),
                "dur": 0.6, "scope": "both",
            }],
            include_plain_asr=False,
            server_path=str(fake_srv),
            hotwords=[],
            asr_engine_factory=lambda _p: type("E", (), {"recognize": lambda self, _a: "你好世界"})(),
            llm_endpoint_factory=lambda _n, _p: ("127.0.0.1", mock_srv.port, "k"),
            prompt_snapshot=snap,
        )
        cb_reqs = mock_srv.requests[before_c:]
        check("2c-2 run_combo_benchmark forwards prompt_snapshot system_prompt & few_shot_turns to warmup and cases",
              not cb_res.get("error")
              and len(cb_reqs) >= 2
              and all(r["messages"][0]["content"].startswith(ai_sys) for r in cb_reqs)
              and all(r["messages"][1]["content"] == "<transcript>测试AI样本</transcript>" for r in cb_reqs))

        # 2d: 托盘子菜单包含「编辑整理提示词…」且 _menu_signature 首尾槽契约不变并在提示词变更时立刻感知
        tray = object.__new__(M.Tray)
        tray.controller = ctrl
        tray.status_text = "ready-status"
        sub_llm = M.Tray._build_llm_submenu(tray)
        llm_texts = [str(it.text) for it in sub_llm.items if not getattr(it, "separator", False)]
        sig0 = M.Tray._menu_signature(tray)
        S.save_custom_prompt(ai_sys, ai_fs, lang="zh")
        sig1 = M.Tray._menu_signature(tray)
        S.reset_custom_prompt()
        sig2 = M.Tray._menu_signature(tray)
        check("2d tray LLM submenu includes Edit polish prompt, _menu_signature preserves [0]=lang/[-1]=status & tracks prompt file changes",
              i18n.t("menu_edit_semantic_prompt") in llm_texts
              and sig0[0] == i18n.current_lang()
              and sig0[-1] == "ready-status"
              and sig0 != sig1
              and sig1 != sig2
              and sig0 == sig2,
              repr((llm_texts[-2:], sig0[0], sig0[-1])))

        # =========================================================================
        # 3. 无头 GUI 全流程测试（中/英文零裁切、只读默认、脏状态守卫、坏文件保护、评测中心联动）
        # =========================================================================
        print("== 3. Headless PromptEditorWindow GUI & Bench Center sync ==", flush=True)
        orig_ask = PE.messagebox.askyesno
        orig_err = PE.messagebox.showerror
        orig_info = PE.messagebox.showinfo
        modal_log = []
        poll_count = {"n": 0}
        orig_sched = ctrl._schedule_poll

        def _track_poll():
            poll_count["n"] += 1
            return orig_sched()

        ctrl._schedule_poll = _track_poll
        ask_answer = {"val": True}
        PE.messagebox.askyesno = lambda t, m, **kw: (modal_log.append(("ask", t, m, kw.get("parent"))), ask_answer["val"])[1]
        PE.messagebox.showerror = lambda t, m, **kw: modal_log.append(("err", t, m, kw.get("parent")))
        PE.messagebox.showinfo = lambda t, m, **kw: modal_log.append(("info", t, m, kw.get("parent")))

        try:
            # 3a + 3b: 中英文 5 按钮零裁切 + 非置顶 + 单实例 + 零听写热键锁
            for lang in ("zh", "en"):
                i18n.init(lang)
                w1 = ctrl.open_prompt_editor(prompt_path=prompt_p)
                w2 = ctrl.open_prompt_editor(prompt_path=prompt_p)
                st = w1.win._prompt_editor_state
                w1.win.update()
                win_w = w1.win.winfo_width()
                win_h = w1.win.winfo_height()
                btn_ok = True
                btn_detail = []
                for bk in ("open_btn", "reload_btn", "reset_btn", "save_btn", "close_btn"):
                    b = st[bk]
                    bx = b.winfo_rootx() - w1.win.winfo_rootx()
                    by = b.winfo_rooty() - w1.win.winfo_rooty()
                    bw = b.winfo_width()
                    bh = b.winfo_height()
                    btn_detail.append((bk, bx, by, bw, bh, win_w, win_h))
                    if bw <= 10 or bh <= 10 or bx < 0 or (bx + bw) > (win_w + 2) or (by + bh) > (win_h + 2):
                        btn_ok = False
                topmost = bool(w1.win.attributes("-topmost"))
                no_lock = (
                    not ctrl._recording_custom_sample
                    and not ctrl._calibrating_gain
                    and not ctrl._migrating_models
                )
                check(f"3a/b [{lang}] single-instance, non-topmost, zero hotkey lock, 5 bottom buttons zero clipping",
                      (w1 is w2) and (not topmost) and no_lock and btn_ok,
                      repr(btn_detail))
                ctrl.close_prompt_editor(force=True)

            i18n.init("zh")
            # 预置评测中心 LLM 缓存以验证保存/还原时 Tab 4 过期提示即时联动
            cache_p = str(tmp / "bench-cache.json")
            orig_llm_dir_fn = ctrl._llm_models_dir
            ctrl._llm_models_dir = lambda: str(llm_dir)
            def_psig = SB.current_prompt_sig()
            BC.update_llm_builtin_cache(
                [{
                    "name": "Fake-2B-Q4_K_M", "path": str(fake_gguf), "model_mb": 100.0,
                    "ok": True, "boot_s": 1.0, "p50_s": 0.9, "p95_s": 1.2, "avg_tps": 35.0,
                    "passed": 24, "total": 24, "pass_rate_pct": 100.0,
                    "anti_answer_passed": 4, "anti_answer_total": 4, "think_leaks": 0,
                    "hotword_passed": 5, "hotword_total": 6, "hotword_pct": 83.3,
                    "speed_tier": "sem_speed_fast", "cases": [],
                }],
                server_path=str(fake_srv), threads=8, n_gpu_layers=0,
                prompt_sig=def_psig, cache_path=cache_p,
            )
            bc = ctrl.open_bench_center(initial_tab="llm", cache_path=cache_p)
            bc.win.update()
            bc_llm = bc.win._center_state["llm"]
            check("3c-0 Bench Center Tab 4 exposes edit_prompt_btn and starts with no stale notice",
                  bc_llm.get("edit_prompt_btn") is not None and bc_llm["stale_var"].get() == "")

            # 点击评测中心 Tab 4 按钮打开提示词编辑器
            bc_llm["edit_prompt_btn"].invoke()
            w = ctrl._prompt_editor_win
            w.win.update()
            st = w.win._prompt_editor_state

            # 3c: Tab 2 只读默认原版不可编辑、包含出厂默认全文、复制出厂默认到剪贴板
            def_txt_state = str(st["default_txt"].cget("state"))
            def_txt_val = st["default_txt"].get("1.0", "end-1c")
            st["copy_default"]()
            clip_val = w.win.clipboard_get()
            check("3c Tab 2 factory default is read-only disabled, shows DEFAULT_SYSTEM_PROMPT, and Copy Default populates clipboard",
                  def_txt_state == "disabled"
                  and S.DEFAULT_SYSTEM_PROMPT in def_txt_val
                  and st["diff_var"].get() == i18n.t("pe_diff_same")
                  and S.DEFAULT_SYSTEM_PROMPT in clip_val
                  and "[SYSTEM_PROMPT]" in clip_val)

            # 3d: 精确值比对 is_dirty（输入变脏，删回原值自动变干净）
            clean0 = st["is_dirty"]()
            st["sys_txt"].insert("end", "X")
            w._refresh_live_indicators()
            dirty1 = st["is_dirty"]()
            diff_while_dirty = st["diff_var"].get()
            st["sys_txt"].delete("end-2c", "end-1c")
            w._refresh_live_indicators()
            clean2 = st["is_dirty"]()
            check("3d exact value-based is_dirty toggles True on edit and False when reverted back to exact original",
                  (not clean0) and dirty1 and (not clean2) and diff_while_dirty == i18n.t("pe_diff_custom"))

            # 3e: 未保存关闭守卫（先续约 poll 再弹确认；选 No 留在窗口）
            st["sys_txt"].insert("end", "\n# 临时草稿")
            w._refresh_live_indicators()
            modal_log.clear()
            polls_before = poll_count["n"]
            ask_answer["val"] = False
            closed_no = st["close"]()
            check("3e unsaved close invokes _schedule_poll + askyesno(parent=win) and stays open when declined",
                  (not closed_no) and w.exists()
                  and poll_count["n"] > polls_before
                  and len(modal_log) == 1 and modal_log[0][0] == "ask" and modal_log[0][3] is w.win)

            # 3f: 校验拦截（空系统提示词与不成对 few-shot 拒绝写盘）
            st["sys_txt"].delete("1.0", "end")
            modal_log.clear()
            ok_empty = st["save_and_apply"]()
            check("3f-1 empty system prompt blocked on save without creating file",
                  (not ok_empty) and (not prompt_p.exists()) and any(m[0] == "err" for m in modal_log))

            st["sys_txt"].insert("1.0", ai_sys)
            st["fs_txt"].delete("1.0", "end")
            st["fs_txt"].insert("1.0", "[FEW_SHOT_IN]\n缺少输出配对")
            modal_log.clear()
            ok_bad_fs = st["save_and_apply"]()
            check("3f-2 unpaired few-shot tag blocked on save without creating file",
                  (not ok_bad_fs) and (not prompt_p.exists()) and any(m[0] == "err" for m in modal_log))

            st["sys_txt"].delete("1.0", "end")
            st["sys_txt"].insert("1.0", "正常前缀\n[FEW_SHOT_IN]\n非法保留标签行")
            st["fs_txt"].delete("1.0", "end")
            modal_log.clear()
            ok_res_tag = st["save_and_apply"]()
            check("3f-3 standalone reserved section tag inside system prompt blocked on save without writing disk",
                  (not ok_res_tag) and (not prompt_p.exists()) and any(m[0] == "err" for m in modal_log))

            # 3g: 外部坏文件重载绝不覆盖当前编辑内容
            prompt_p.write_text("[SYSTEM_PROMPT]\n坏文件\n[FEW_SHOT_IN]\n未配对", encoding="utf-8")
            st["sys_txt"].delete("1.0", "end")
            st["sys_txt"].insert("1.0", "用户辛苦写好的草稿内容")
            st["fs_txt"].delete("1.0", "end")
            modal_log.clear()
            ok_reload_bad = st["reload_from_file"]()
            kept_txt = st["sys_txt"].get("1.0", "end-1c")
            check("3g reloading corrupt external file shows error and NEVER overwrites editor buffer",
                  (not ok_reload_bad) and kept_txt == "用户辛苦写好的草稿内容" and any(m[0] == "err" for m in modal_log))
            prompt_p.unlink(missing_ok=True)

            # 3h: 语义单测 / 组合评测运行中拦截保存/还原/重载
            busy_ok = True
            for bkind in ("semantic", "combo"):
                ctrl._bench_running = True
                ctrl._bench_kind = bkind
                modal_log.clear()
                r1 = st["save_and_apply"]()
                r2 = st["restore_default"]()
                r3 = st["reload_from_file"]()
                if r1 or r2 or r3 or len([m for m in modal_log if m[0] == "info"]) != 3:
                    busy_ok = False
            ctrl._bench_running = False
            ctrl._bench_kind = None
            check("3h semantic/combo benchmark busy guard blocks save, restore, and reload cleanly",
                  busy_ok and (not prompt_p.exists()))

            # 3i: 正常保存 -> 窗口保持打开 + 写盘 + Bench Center Tab 4 即时标过期 -> 一键还原默认 -> 删盘 + Tab 4 过期清除
            st["sys_txt"].delete("1.0", "end")
            st["sys_txt"].insert("1.0", ai_sys)
            st["fs_txt"].delete("1.0", "end")
            st["fs_txt"].insert("1.0", "[FEW_SHOT_IN]\n测试输入\n[FEW_SHOT_OUT]\n测试输出。")
            ok_save = st["save_and_apply"]()
            w.win.update()
            bc.win.update()
            stale_after_save = bc_llm["stale_var"].get()
            check("3i-1 save_and_apply writes custom file, keeps editor open & clean, and immediately flags Bench Center Tab 4 stale",
                  ok_save and w.exists() and (not st["is_dirty"]()) and prompt_p.is_file()
                  and S.load_active_prompt_config()["system_prompt"] == ai_sys
                  and bool(stale_after_save),
                  repr(stale_after_save))

            ask_answer["val"] = True
            ok_restore = st["restore_default"]()
            w.win.update()
            bc.win.update()
            stale_after_restore = bc_llm["stale_var"].get()
            check("3i-2 restore_default deletes custom file, reloads factory default, and clears Bench Center Tab 4 stale banner",
                  ok_restore and w.exists() and (not st["is_dirty"]()) and (not prompt_p.exists())
                  and st["sys_txt"].get("1.0", "end-1c").strip() == S.DEFAULT_SYSTEM_PROMPT
                  and st["diff_var"].get() == i18n.t("pe_diff_same")
                  and stale_after_restore == "",
                  repr(stale_after_restore))

            # 3j: 语言切换保护：干净态无痛重绘，脏态不丢草稿
            i18n.init("en")
            ctrl._refresh_prompt_editor_lang()
            w_en = ctrl._prompt_editor_win
            w_en.win.update()
            title_en = w_en.win.title()
            w_en.win._prompt_editor_state["sys_txt"].insert("end", " DIRTY_KEEP")
            i18n.init("zh")
            ctrl._refresh_prompt_editor_lang()
            kept_same_win = (ctrl._prompt_editor_win is w_en) and ("DIRTY_KEEP" in w_en.win._prompt_editor_state["sys_txt"].get("1.0", "end-1c"))
            check("3j language toggle rebuilds clean editor in new language but preserves unsaved dirty draft",
                  ("Semantic Polish Prompt" in title_en) and kept_same_win,
                  repr((title_en, kept_same_win)))

            ctrl._llm_models_dir = orig_llm_dir_fn
            ctrl.close_prompt_editor(force=True)
            ctrl.close_bench_center()
        finally:
            PE.messagebox.askyesno = orig_ask
            PE.messagebox.showerror = orig_err
            PE.messagebox.showinfo = orig_info
            ctrl._schedule_poll = orig_sched
    finally:
        mock_srv.stop()
        ctrl.close_prompt_editor(force=True)
        ctrl.close_bench_center()
        ctrl.stop_worker()
        try:
            overlay.quit()
        except Exception:
            pass


if __name__ == "__main__":
    try:
        run_tests()
    finally:
        rmtree_cleanup(_TMP)
    if FAILS:
        print("FAILED:", FAILS, flush=True)
        sys.exit(1)
    print("ALL PROMPT CONFIG & UI TESTS PASSED!", flush=True)
