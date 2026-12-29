# -*- coding: utf-8 -*-
"""离线语义整理引擎与焦点窗口变动保护全隔离单测（纯回环模拟 SSE HTTP，零大模型依赖）：
  1. llm-modules 资产发现（缺失拦阻、嵌套 exe/gguf 定位、跳过 mmproj）；
  2. 静态前缀字节稳定性、防思考请求体与四重输出守卫（防思考/防代码/防套话/防膨胀/防截断，正常「好的」不误杀）；
  3. 真实回环 SSE 服务驱动：三态浮窗（浅灰→蓝灰→纯黑）、有序分句回写、Bearer 鉴权核验；
  4. Esc 毫秒级 socket 打断在途慢请求（< 0.5s 唤醒，零粘贴）；
  5. 松手收尾硬超时无损回退 ASR 原文并照常上屏；
  6. 连续 3 次服务端失败自动降级关闭（同步落盘 config.json、通知用户并刷新托盘签名）；
  7. 托盘「离线语义整理」开关缺失资产拦阻；
  8. 必带前台焦点窗口变动保护（同窗自动粘贴，切窗仅复制剪贴板 + 托盘提醒，零误贴）；
  9. 关闭语义整理时零介入纯 ASR 等价路径 + Win32 Job Object 构造回收。
"""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import sys
import threading
import time
from pathlib import Path

from _cleanup import rmtree_cleanup, scratch_dir  # noqa: E402

_TMP = scratch_dir("l-s2t-semantic-")
os.environ["LOCAL_SPEAK2TEXT_DATA_DIR"] = _TMP
os.environ["LOCAL_SPEAK2TEXT_CONFIG"] = str(Path(_TMP) / "config.json")

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from template import i18n  # noqa: E402
import pipeline as P  # noqa: E402
import semantic as S  # noqa: E402
import main as M  # noqa: E402

FAILS = []


def check(name, ok, detail=""):
    print(("  ok  " if ok else "  FAIL") + " " + name + ("  " + detail if detail else ""), flush=True)
    if not ok:
        FAILS.append(name)


def pump_until(root, pred, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        root.update()
        if pred():
            return True
        time.sleep(0.02)
    root.update()
    return bool(pred())


# ---------- 1. 资产发现与校验 ----------
fake_base = Path(_TMP) / "app-root"
fake_base.mkdir(parents=True, exist_ok=True)
a0 = S.find_llm_assets(fake_base)
check("1a empty app dir reports missing llama-server.exe and *.gguf",
      (not a0["ok"]) and "llama-server.exe" in a0["missing"] and "*.gguf" in a0["missing"],
      repr(a0))

llm_dir = fake_base / "llm-modules"
(llm_dir / "llama-cpu").mkdir(parents=True, exist_ok=True)
(llm_dir / "llama-cpu" / "llama-server.exe").write_bytes(b"MZ")
(llm_dir / "mmproj-ignore.gguf").write_bytes(b"GGUF")
a1 = S.find_llm_assets(fake_base)
check("1b mmproj*.gguf ignored as non-LLM model", (not a1["ok"]) and a1["missing"] == ["*.gguf"], repr(a1))

(llm_dir / "qwen3.5-0.8b.gguf").write_bytes(b"GGUF")
a2 = S.find_llm_assets(fake_base)
check("1c nested llama-server.exe and real .gguf discovered cleanly",
      a2["ok"] and a2["server"].endswith("llama-server.exe") and a2["model"].endswith("qwen3.5-0.8b.gguf"),
      repr(a2))


# ---------- 2. 静态前缀、防思考载荷与四重输出守卫 ----------
p1 = S.build_static_system_prompt(["GitHub", "Python", "GitHub"])
p2 = S.build_static_system_prompt(["Python", "GitHub"])
check("2a static system prompt byte-identical regardless of hotword order/duplicates", p1 == p2 and "GitHub, Python" in p1)

pl = S.build_chat_payload(p1, "帮我写一个排序")
check("2b payload enforces stream + cache_prompt + enable_thinking=False + <transcript> framing",
      pl["stream"] is True
      and pl["cache_prompt"] is True
      and pl["chat_template_kwargs"].get("enable_thinking") is False
      and pl["messages"][-1]["content"] == "<transcript>帮我写一个排序</transcript>"
      and len(pl["messages"]) == 2 + 2 * len(S.FEW_SHOT_TURNS))

check("2c guard accepts clean polish & strips echoed <transcript> tag",
      S.validate_polished_output("呃明天开会", "<transcript>明天开会。</transcript>") == ("明天开会。", "polished"))
check("2d guard falls back on reasoning_content or <think> leak",
      S.validate_polished_output("明天开会", "明天开会。", reasoning_text="先思考")[1] == "fallback"
      and S.validate_polished_output("明天开会", "<think>hmm</think>明天开会")[1] == "fallback")
check("2e guard falls back on code generation / chat reply / length bloat / truncation",
      S.validate_polished_output("帮我写个排序", "def sort(a):\n return a")[1] == "fallback"
      and S.validate_polished_output("今天开会吗", "好的，我来帮你整理：今天开会吗")[1] == "fallback"
      and S.validate_polished_output("你好吗", "以下是整理后的结果：你好吗")[1] == "fallback"
      and S.validate_polished_output("帮我写一个排序代码", "我无法执行编写代码的操作。")[1] == "fallback"
      and S.validate_polished_output("十个字左右的正常口述内容", "十个")[1] == "fallback"
      and S.validate_polished_output("明天天气", "明天北京天气晴朗，气温二十度到二十八度，非常适合外出游玩散步。")[1] == "fallback")
check("2f guard allows legitimate '好的' when user input starts with '好'",
      S.validate_polished_output("好对的是的没问题", "好的，没问题。") == ("好的，没问题。", "polished"))
check("2g guard preserves intentional newlines for natural lists & collapses excess blank lines",
      S.validate_polished_output(
          "今天讲两点第一点比完赛第二点抽签",
          "今天讲两点：\n1. 比完赛。\n\n\n2. 抽签。",
      ) == ("今天讲两点：\n1. 比完赛。\n\n2. 抽签。", "polished"))
check("2h guard falls back losslessly to raw text when finish_reason == 'length'",
      S.validate_polished_output("这是一段很长的口述原文", "这是一段被截断的", finish_reason="length")
      == ("这是一段很长的口述原文", "fallback"))
check("2i tightened 0.45x over-shrink guard protects >=15 char utterances while keeping short utterances flexible",
      S.validate_polished_output("今天下午三点半开项目评审会记得带原型图文档", "今天开会带图。")[1] == "fallback"
      and S.validate_polished_output("呃那个就是明天开会吧", "明天开会。")[1] == "polished")
check("2j effective_polish_timeout keeps <=50 chars exact and scales long utterances up to +55s",
      S.effective_polish_timeout(8.0, 30) == 8.0
      and S.effective_polish_timeout(0.35, 50) == 0.35
      and S.effective_polish_timeout(8.0, 263) > 40.0
      and S.effective_polish_timeout(8.0, 600) == 63.0,
      repr((S.effective_polish_timeout(8.0, 263), S.effective_polish_timeout(8.0, 600))))


# ---------- 3. 回环 SSE 模拟服务端 ----------
_SERVER_STATE = {
    "mode": "ok",       # ok | stall | fail500
    "expected_key": "secret-token-xyz",
    "auth_ok": True,
    "calls": 0,
    "stall_sec": 6.0,
}


class _MockSSEHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        return

    def do_POST(self):
        _SERVER_STATE["calls"] += 1
        auth = self.headers.get("Authorization", "")
        if auth != "Bearer " + _SERVER_STATE["expected_key"]:
            _SERVER_STATE["auth_ok"] = False
            self.send_response(401)
            self.end_headers()
            return
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n).decode("utf-8"))
        user_msg = body["messages"][-1]["content"]
        raw = user_msg.replace("<transcript>", "").replace("</transcript>", "")

        mode = _SERVER_STATE["mode"]
        if mode == "fail500":
            self.send_response(500)
            self.end_headers()
            self.wfile.write(b"internal error")
            return

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        if mode == "stall":
            # 模拟慢模型卡死，验证 Esc socket shutdown 或 finish 硬超时能立即唤醒
            end_t = time.monotonic() + _SERVER_STATE["stall_sec"]
            try:
                self.wfile.write(b'data: {"choices":[{"delta":{"content":"\xe6\xad\xa3"}}]}\n\n')
                self.wfile.flush()
                while time.monotonic() < end_t:
                    time.sleep(0.05)
            except Exception:
                return
            return

        if mode == "slow_ok":
            time.sleep(_SERVER_STATE.get("slow_delay", 0.55))
        polished = raw.replace("呃", "").replace("pyython", "Python")
        if not polished.endswith("。"):
            polished += "。"
        try:
            for ch in (polished[: len(polished) // 2], polished[len(polished) // 2 :]):
                chunk = {"choices": [{"delta": {"content": ch}}]}
                self.wfile.write(("data: " + json.dumps(chunk, ensure_ascii=False) + "\n\n").encode("utf-8"))
                self.wfile.flush()
            tail = {"choices": [{"delta": {}}], "timings": {"cache_n": 302}}
            self.wfile.write(("data: " + json.dumps(tail) + "\n\n").encode("utf-8"))
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()
        except Exception:
            return


httpd = ThreadingHTTPServer(("127.0.0.1", 0), _MockSSEHandler)
mock_port = httpd.server_address[1]
srv_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
srv_thread.start()

i18n.init("zh")
overlay = M.Overlay()
ctrl = M.Controller(overlay, None)
notes = []
ctrl.notify = notes.append
overlay.root.after(40, ctrl.poll)

pasted = []
copied_only = []
orig_type = M.type_text
orig_copy = M.copy_text_only
orig_hwnd = M._get_foreground_hwnd
cur_fake_hwnd = {"val": 1001}
M.type_text = lambda t: (pasted.append(t), True)[1]
M.copy_text_only = lambda t: (copied_only.append(t), True)[1]
M._get_foreground_hwnd = lambda: cur_fake_hwnd["val"]

try:
    # ---------- 3a. 整段全局 SSE 整理：录音期不切碎送 LLM，收尾合并单次送 LLM + 同窗自动粘贴 ----------
    P.SEMANTIC_POLISH = True
    pol = S.SemanticPolisher(
        endpoint=("127.0.0.1", mock_port, _SERVER_STATE["expected_key"]),
        seg_timeout=3.0,
        finish_timeout=2.0,
        on_result=lambda s, seg_id, txt, st: ctrl.ui_q.put(("session", s, ("polish", seg_id, txt, st))),
        on_degrade=lambda reason: ctrl.ui_q.put(("semantic_degraded", reason)),
    )
    ctrl.polisher = pol

    calls_before_rec = _SERVER_STATE["calls"]
    ctrl._session_id = 10
    ctrl.active = True
    ctrl._start_hwnd = 1001
    ctrl.ui_q.put(("session", 10, ("show_ui", "hold")))
    ctrl.ui_q.put(("session", 10, ("commit", 1, "呃我在写pyython脚本")))
    ctrl.ui_q.put(("session", 10, ("commit", 2, "额顺便跑个单测")))
    pump_until(overlay.root, lambda: 2 in ctrl.committed_segs, timeout=2.0)
    time.sleep(0.12)
    overlay.root.update()
    check("3a recording commits stay blue-gray raw without fragmenting into per-0.7s LLM calls",
          ctrl.committed_segs.get(1, {}).get("state") == "raw"
          and ctrl.committed_segs.get(2, {}).get("state") == "raw"
          and _SERVER_STATE["calls"] == calls_before_rec,
          repr((ctrl.committed_segs, _SERVER_STATE["calls"] - calls_before_rec)))
    # 松手收尾时整段合并一次送 LLM 全局整理，并走 type_text 同窗自动粘贴
    ctrl.ui_q.put(("session", 10, ("finish", False)))
    pump_until(overlay.root, lambda: len(pasted) == 1, timeout=3.0)
    check("3b finish submits merged full utterance once to LLM & auto-pastes polished text",
          _SERVER_STATE["calls"] == calls_before_rec + 1
          and _SERVER_STATE["auth_ok"]
          and pasted == ["我在写Python脚本额顺便跑个单测。"]
          and copied_only == [],
          repr((pasted, copied_only, _SERVER_STATE["calls"] - calls_before_rec)))

    # ---------- 4. 焦点窗口变动保护：切窗跳过 Ctrl+V 仅复制剪贴板 + 托盘提醒 ----------
    pasted.clear()
    copied_only.clear()
    notes.clear()
    ctrl._session_id = 11
    ctrl.active = True
    cur_fake_hwnd["val"] = 1001
    ctrl._start_hwnd = 1001
    ctrl.ui_q.put(("session", 11, ("show_ui", "hold")))
    ctrl.ui_q.put(("session", 11, ("commit", 1, "呃切窗测试文本")))
    pump_until(overlay.root, lambda: 1 in ctrl.committed_segs, timeout=2.0)
    # 模拟松手整理期间用户切到了别的窗口（HWND 1001 -> 2002）
    cur_fake_hwnd["val"] = 2002
    ctrl.ui_q.put(("session", 11, ("finish", False)))
    pump_until(overlay.root, lambda: len(copied_only) == 1, timeout=3.0)
    check("4 focus window change skips auto-paste, copies only & notifies user",
          pasted == []
          and copied_only == ["切窗测试文本。"]
          and any(i18n.t("notify_focus_changed_copied") in n for n in notes),
          repr((pasted, copied_only, notes)))

    # ---------- 4b. 前景句柄切至 0（窗口最小化/空桌面）亦触发切窗防误贴 ----------
    pasted.clear()
    copied_only.clear()
    notes.clear()
    ctrl._session_id = 110
    ctrl.active = True
    cur_fake_hwnd["val"] = 1001
    ctrl._start_hwnd = 1001
    ctrl.ui_q.put(("session", 110, ("show_ui", "hold")))
    ctrl.ui_q.put(("session", 110, ("commit", 1, "最小化保护")))
    pump_until(overlay.root, lambda: 1 in ctrl.committed_segs, timeout=2.0)
    cur_fake_hwnd["val"] = 0
    ctrl.ui_q.put(("session", 110, ("finish", False)))
    pump_until(overlay.root, lambda: len(copied_only) == 1, timeout=3.0)
    check("4b foreground hwnd dropping to 0 also skips auto-paste & copies only",
          pasted == [] and copied_only == ["最小化保护。"], repr((pasted, copied_only)))

    # ---------- 4c. 四象限状态文案与 Esc 取消（按住/持续 × 识别中/整理中均提示按 Esc 取消） ----------
    for mode_tag in ("hold", "cont"):
        pasted.clear()
        copied_only.clear()
        cur_fake_hwnd["val"] = 1001
        ctrl._session_id += 1
        q_sid = ctrl._session_id
        ctrl.active = True
        ctrl.hold = (mode_tag == "hold")
        ctrl._start_hwnd = 1001
        ctrl.ui_q.put(("session", q_sid, ("show_ui", mode_tag)))
        ctrl.ui_q.put(("session", q_sid, ("recognizing",)))
        pump_until(overlay.root, lambda: "Esc" in overlay.status.cget("text"), timeout=2.0)
        rec_lbl = overlay.status.cget("text")
        ctrl.finish(cancel=True)
        ctrl.ui_q.put(("session", q_sid, ("finish", True)))
        pump_until(overlay.root, lambda: ctrl._delivered_sid == q_sid, timeout=2.0)
        check("4c-%s recognizing status shows Esc hint and cancels cleanly" % mode_tag,
              "Esc" in rec_lbl and pasted == [] and not ctrl.active, repr(rec_lbl))

    # 持续模式同样支持收尾全句整理并在整理中显示 Esc 取消提示 + 毫秒取消
    _SERVER_STATE["mode"] = "stall"
    _SERVER_STATE["stall_sec"] = 8.0
    pasted.clear()
    copied_only.clear()
    cur_fake_hwnd["val"] = 1001
    ctrl._session_id = 119
    ctrl.active = True
    ctrl.hold = False
    ctrl._start_hwnd = 1001
    ctrl.ui_q.put(("session", 119, ("show_ui", "cont")))
    ctrl.ui_q.put(("session", 119, ("commit", 1, "持续模式第一段")))
    ctrl.ui_q.put(("session", 119, ("commit", 2, "持续模式第二段")))
    ctrl.ui_q.put(("session", 119, ("finish", False)))
    pump_until(overlay.root, lambda: ctrl._polishing_wait is True, timeout=2.0)
    pol_lbl_cont = overlay.status.cget("text")
    t_esc_cont = time.perf_counter()
    ctrl.finish(cancel=True)
    ok_esc_cont = pump_until(overlay.root, lambda: (not ctrl._polishing_wait) and ctrl._delivered_sid == 119, timeout=2.0)
    dt_esc_cont = time.perf_counter() - t_esc_cont
    check("4c-cont polishing status shows Esc hint and cancels in <0.5s with zero paste",
          ok_esc_cont and "Esc" in pol_lbl_cont and dt_esc_cont < 0.5 and pasted == [],
          "lbl=%r dt=%.3fs" % (pol_lbl_cont, dt_esc_cont))

    # ---------- 5. Esc 毫秒级 socket 打断在途慢请求 ----------
    _SERVER_STATE["mode"] = "stall"
    _SERVER_STATE["stall_sec"] = 8.0
    pasted.clear()
    copied_only.clear()
    cur_fake_hwnd["val"] = 1001
    ctrl._session_id = 12
    ctrl.active = True
    ctrl._start_hwnd = 1001
    ctrl.ui_q.put(("session", 12, ("show_ui", "hold")))
    ctrl.ui_q.put(("session", 12, ("commit", 1, "呃这段话正在整理中")))
    ctrl.ui_q.put(("session", 12, ("finish", False)))
    pump_until(overlay.root, lambda: ctrl._polishing_wait is True, timeout=2.0)
    check("5a finish with pending polish enters polishing_wait without blocking Tk",
          ctrl._polishing_wait is True)
    t_esc = time.perf_counter()
    ctrl.finish(cancel=True)
    ok_esc = pump_until(overlay.root, lambda: (not ctrl._polishing_wait) and ctrl._delivered_sid == 12, timeout=2.0)
    dt_esc = time.perf_counter() - t_esc
    check("5b Esc cancels in-flight SSE request in <0.5s with zero paste",
          ok_esc and dt_esc < 0.5 and pasted == [] and copied_only == [],
          "dt=%.3fs pasted=%r" % (dt_esc, pasted))

    # ---------- 5c. 真实会话(active+pipe非空) _polishing_wait 期间 Esc 与已入队 polish_finish(False) 竞态 ----------
    pasted.clear()
    copied_only.clear()
    ctrl._session_id = 121
    ctrl.active = True
    ctrl.pipe = type("_P", (), {"finish": lambda self, cancel=False: None})()
    ctrl._start_hwnd = 1001
    ctrl.committed_segs = {1: {"raw": "机密口述", "text": "机密口述。", "state": "polished"}}
    ctrl._polishing_wait = True
    ctrl._polishing_wait_sid = 121
    # 模拟 polish_finish(False) 恰在 Esc 前 1ms 已入队
    ctrl.ui_q.put(("session", 121, ("polish_finish", False)))
    ctrl.finish(cancel=True)
    pump_until(overlay.root, lambda: ctrl._delivered_sid == 121, timeout=2.0)
    check("5c Esc race against already-queued polish_finish(False) delivers ZERO paste",
          pasted == [] and copied_only == [] and (not ctrl._polishing_wait),
          repr((pasted, copied_only, ctrl._polishing_wait)))

    # ---------- 5d. _polishing_wait 且 polisher=None 时按 Esc 必复位浮窗不卡死 ----------
    ctrl._session_id = 122
    ctrl.active = True
    ctrl.pipe = type("_P", (), {"finish": lambda self, cancel=False: None})()
    ctrl._polishing_wait = True
    ctrl._polishing_wait_sid = 122
    saved_pol = ctrl.polisher
    ctrl.polisher = None
    try:
        ctrl.finish(cancel=True)
        ok_unstick = pump_until(overlay.root, lambda: ctrl._delivered_sid == 122, timeout=2.0)
        check("5d Esc with _polishing_wait=True and polisher=None still resets overlay cleanly",
              ok_unstick and (not ctrl.active) and (not ctrl._polishing_wait))
    finally:
        ctrl.polisher = saved_pol

    # ---------- 5e. 长句动态超时缩放 + 整理期字数展示/切语言 + 热键不可打断保护 ----------
    _SERVER_STATE["mode"] = "slow_ok"
    _SERVER_STATE["slow_delay"] = 0.55
    pol_dyn = S.SemanticPolisher(
        endpoint=("127.0.0.1", mock_port, _SERVER_STATE["expected_key"]),
        seg_timeout=0.35,
        finish_timeout=0.25,
        on_result=lambda s, seg_id, txt, st: ctrl.ui_q.put(("session", s, ("polish", seg_id, txt, st))),
    )
    saved_pol_dyn = ctrl.polisher
    ctrl.polisher = pol_dyn
    pasted.clear()
    copied_only.clear()
    cur_fake_hwnd["val"] = 1001
    long_raw = "呃" + ("长句测试内容" * 20)  # 121 chars -> extra +11.36s > 0.55s slow_ok delay!
    try:
        ctrl._session_id = 126
        ctrl.active = True
        ctrl.finishing = True
        ctrl._start_hwnd = 1001
        ctrl.ui_q.put(("session", 126, ("show_ui", "hold")))
        ctrl.ui_q.put(("session", 126, ("commit", 1, long_raw)))
        ctrl.ui_q.put(("session", 126, ("finish", False)))
        pump_until(overlay.root, lambda: ctrl._polishing_wait is True, timeout=2.0)
        zh_status = overlay.status.cget("text")
        i18n.init("en")
        ctrl._handle(("refresh_status_lang",))
        en_status = overlay.status.cget("text")
        i18n.init("zh")
        # 整理期重复按持续热键或按住热键均不得打断，且持续热键必须吞键不泄漏切输入法
        orig_mods = ctrl._active_modifiers
        ctrl._active_modifiers = lambda: frozenset({M.VK_LCONTROL})
        try:
            swallow_toggle = ctrl._on_down(M.VK_SPACE, False)
            ctrl._on_up(M.VK_SPACE, False)
        finally:
            ctrl._active_modifiers = orig_mods
        ok_dyn = pump_until(overlay.root, lambda: len(pasted) == 1, timeout=4.0)
        check("5e long utterance dynamically scales timeout (>0.55s beats 0.25s short floor), shows char count across ZH/EN & resists hotkey interruption",
              ok_dyn
              and pasted == [long_raw.replace("呃", "") + "。"]
              and (str(len(long_raw)) in zh_status)
              and (str(len(long_raw)) in en_status)
              and swallow_toggle is True
              and ctrl._polishing_char_count == 0,
              repr((ok_dyn, zh_status, en_status, swallow_toggle, len(pasted))))
    finally:
        pol_dyn.shutdown()
        ctrl.polisher = saved_pol_dyn
        _SERVER_STATE["mode"] = "stall"

    # ---------- 6. 收尾硬超时无损回退 ASR 原文并照常上屏 ----------
    pol.finish_timeout = 0.35
    pasted.clear()
    copied_only.clear()
    ctrl._session_id = 13
    ctrl.active = True
    ctrl._start_hwnd = 1001
    ctrl.ui_q.put(("session", 13, ("show_ui", "hold")))
    ctrl.ui_q.put(("session", 13, ("commit", 1, "超时也必须无损保留这句原文")))
    ctrl.ui_q.put(("session", 13, ("finish", False)))
    t_to = time.perf_counter()
    ok_to = pump_until(overlay.root, lambda: len(pasted) == 1, timeout=3.0)
    dt_to = time.perf_counter() - t_to
    check("6 finish hard timeout falls back losslessly to ASR raw text",
          ok_to and pasted == ["超时也必须无损保留这句原文"] and dt_to < 2.0,
          "dt=%.2fs pasted=%r" % (dt_to, pasted))

    # ---------- 6b. 收尾等待期间触发 shutdown（自动降级/手动关开关）必须无损交付 ASR 原文 ----------
    pol_shut = S.SemanticPolisher(
        endpoint=("127.0.0.1", mock_port, _SERVER_STATE["expected_key"]),
        seg_timeout=3.0,
        finish_timeout=3.0,
    )
    cb_shut = []
    pol_shut.submit(14, 1, "关开关也不能丢我这段原文")
    pol_shut.finish_session(14, lambda s, c: cb_shut.append((s, c)))
    time.sleep(0.1)
    pol_shut.shutdown()
    deadline_s = time.time() + 2.0
    while not cb_shut and time.time() < deadline_s:
        time.sleep(0.02)
    check("6b shutdown during finish_session wait returns cancelled=False (zero ASR text loss)",
          cb_shut == [(14, False)], repr(cb_shut))

    # ---------- 6c. finish_timeout < seg_timeout 连续 3 次挂起超时必须触发自动降级 ----------
    deg_to = []
    pol_to_deg = S.SemanticPolisher(
        endpoint=("127.0.0.1", mock_port, _SERVER_STATE["expected_key"]),
        seg_timeout=2.5,
        finish_timeout=0.22,
        on_degrade=lambda r: deg_to.append(r),
    )
    try:
        for k in range(3):
            done_k = threading.Event()
            pol_to_deg.submit(150 + k, 1, "挂起超时测试句子%d" % k)
            pol_to_deg.finish_session(150 + k, lambda s, c, ev=done_k: ev.set())
            done_k.wait(2.0)
        check("6c 3 consecutive finish timeouts (< seg_timeout) trigger auto-degrade",
              len(deg_to) == 1 and pol_to_deg._degraded, repr((deg_to, pol_to_deg._consecutive_failures)))
    finally:
        pol_to_deg.shutdown()

    # ---------- 6d. 建连前并发 cancel_session 零幽灵 POST ----------
    pol_pre = S.SemanticPolisher(
        endpoint=("127.0.0.1", mock_port, _SERVER_STATE["expected_key"]),
        seg_timeout=2.0,
        finish_timeout=1.0,
    )
    try:
        hits_before = _SERVER_STATE["calls"]
        pol_pre.cancel_session(160)
        out_p, reas_p, dt_p, _ = pol_pre._request_sse(
            "127.0.0.1", mock_port, _SERVER_STATE["expected_key"], "sys", "取消前文本", 2.0, sid=160
        )
        check("6d pre-connect cancel_session aborts before sending HTTP POST (0 server hits)",
              _SERVER_STATE["calls"] == hits_before and out_p == "" and dt_p == 0.0,
              repr((_SERVER_STATE["calls"] - hits_before, dt_p)))
    finally:
        pol_pre.shutdown()

    # ---------- 7. 连续 3 次服务端失败自动降级关闭并刷新配置 ----------
    _SERVER_STATE["mode"] = "fail500"
    M.save_config_dict({"semantic_polish": True})
    P.load_config()
    notes.clear()
    ctrl._semantic_gen += 1
    cur_gen = ctrl._semantic_gen
    pol_fail = S.SemanticPolisher(
        endpoint=("127.0.0.1", mock_port, _SERVER_STATE["expected_key"]),
        seg_timeout=2.0,
        finish_timeout=1.0,
        on_result=lambda s, seg_id, txt, st: ctrl.ui_q.put(("session", s, ("polish", seg_id, txt, st))),
        on_degrade=lambda reason, g=cur_gen: ctrl.ui_q.put(("semantic_degraded", g, reason)),
    )
    ctrl.polisher = pol_fail
    for i in range(1, 4):
        pol_fail.submit(20, i, "连续失败测试句子%d" % i)
    ok_deg = pump_until(overlay.root, lambda: not P.SEMANTIC_POLISH, timeout=4.0)
    cfg_after = M.load_config_dict()
    check("7 3 consecutive HTTP failures auto-degrade semantic_polish=False & notify",
          ok_deg
          and cfg_after.get("semantic_polish") is False
          and any("自动关闭" in n for n in notes),
          "cfg=%r notes=%r" % (cfg_after.get("semantic_polish"), notes))

    # ---------- 7b. _semantic_gen 代际守卫：旧预热/降级回调绝不误杀新实例 ----------
    M.save_config_dict({"semantic_polish": True})
    P.load_config()
    ctrl._semantic_gen += 1
    fresh_gen = ctrl._semantic_gen
    stale_gen = fresh_gen - 1
    fake_pol2 = object()
    ctrl.polisher = fake_pol2
    notes.clear()
    ctrl._handle(("semantic_degraded", stale_gen, "old err"))
    ctrl._handle(("semantic_ready", stale_gen))
    check("7b stale semantic_gen events dropped without killing new polisher or firing toast",
          ctrl.polisher is fake_pol2 and P.SEMANTIC_POLISH is True and notes == [],
          repr((ctrl.polisher is fake_pol2, P.SEMANTIC_POLISH, notes)))
    ctrl.polisher = None
    M.save_config_dict({"semantic_polish": False})
    P.load_config()

    # ---------- 7c. hotwords.txt 修改后按 mtime_ns 自动热刷新语义整理词表 ----------
    pol_hw = S.SemanticPolisher(endpoint=("127.0.0.1", mock_port, _SERVER_STATE["expected_key"]))
    ctrl.polisher = pol_hw
    ctrl._hotwords_stamp = None
    hw_p = P.hotwords_path()
    hw_p.parent.mkdir(parents=True, exist_ok=True)
    hw_p.write_text("AlphaTerm\n", encoding="utf-8")
    ctrl._sync_polisher_hotwords()
    has_a = "AlphaTerm" in pol_hw._system_msg
    time.sleep(0.02)
    hw_p.write_text("AlphaTerm\nBetaSpecialTerm\n", encoding="utf-8")
    ctrl._sync_polisher_hotwords()
    has_b = "BetaSpecialTerm" in pol_hw._system_msg
    check("7c hotwords.txt edits auto-reload into polisher via mtime_ns check", has_a and has_b)
    pol_hw.shutdown()
    ctrl.polisher = None

    # ---------- 7d. error 事件清空 committed_segs，迟到 polish 不可污染错误浮窗 ----------
    ctrl._session_id = 25
    ctrl.committed_segs = {1: {"raw": "旧句", "text": "旧句", "state": "raw"}}
    ctrl._handle(("session", 25, ("error", "mic lost")))
    ctrl._handle(("session", 25, ("polish", 1, "迟到整理正文", "polished")))
    check("7d error clears committed_segs so late polish cannot overwrite error overlay",
          ctrl.committed_segs == {} and overlay.text.get("1.0", "end").strip() == "")

    # ---------- 8. 托盘开关在缺失 llm-modules 资产时拦阻勾选 ----------
    notes.clear()
    orig_base = P.BASE_DIR
    P.BASE_DIR = str(Path(_TMP) / "no-llm-base")
    os.makedirs(P.BASE_DIR, exist_ok=True)
    try:
        ctrl._toggle_semantic_polish()
        cfg_chk = M.load_config_dict()
        check("8 tray toggle refuses enable when llm-modules assets missing",
              cfg_chk.get("semantic_polish") is False
              and any("llama-server.exe" in n for n in notes),
              repr((cfg_chk.get("semantic_polish"), notes)))
    finally:
        P.BASE_DIR = orig_base

    # ---------- 9. 关闭语义整理时零介入纯 ASR 等价路径 + Win32 Job Object + 全局 ctypes 卫生 ----------
    P.SEMANTIC_POLISH = False
    pasted.clear()
    calls_before = _SERVER_STATE["calls"]
    ctrl._session_id = 30
    ctrl.active = True
    ctrl._start_hwnd = 1001
    ctrl.ui_q.put(("session", 30, ("show_ui", "hold")))
    ctrl.ui_q.put(("session", 30, ("commit", 1, "纯识别直通")))
    ctrl.ui_q.put(("session", 30, ("finish", False)))
    pump_until(overlay.root, lambda: len(pasted) == 1, timeout=2.0)
    check("9a disabled semantic polish bypasses polisher completely (zero HTTP calls)",
          pasted == ["纯识别直通"] and _SERVER_STATE["calls"] == calls_before)

    job = S._WinJobObject()
    job_ok = (job._handle is not None) if sys.platform == "win32" else True
    job.close()
    check("9b Win32 Job Object created and closed cleanly", job_ok and job._handle is None)

    import ctypes as _ct
    fg_raw = _ct.windll.user32.GetForegroundWindow()
    check("9c global ctypes.windll.user32.GetForegroundWindow not mutated to return None",
          isinstance(fg_raw, int), repr(type(fg_raw)))

    pol.shutdown()
    pol_fail.shutdown()
finally:
    M.type_text = orig_type
    M.copy_text_only = orig_copy
    M._get_foreground_hwnd = orig_hwnd
    httpd.shutdown()
    httpd.server_close()

ctrl.shutdown_semantic()
ctrl.exit_requested = True
ctrl.stop_worker()
ctrl.hook.stop()
overlay.root.quit()
overlay.root.destroy()

check("temp dir cleaned up (no %TEMP% leak)", rmtree_cleanup(_TMP), str(_TMP))
print("SEMANTIC POLISHER TEST " + ("FAILED: " + ",".join(FAILS) if FAILS else "OK"), flush=True)
sys.exit(1 if FAILS else 0)
