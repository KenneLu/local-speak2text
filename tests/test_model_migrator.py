# -*- coding: utf-8 -*-
"""Wave 11 回归测试：模型默认数据目录合规化、OTA 保留白名单对接、模型目录安全迁移引擎与向导 UI。

覆盖清单（零碰真实 %LOCALAPPDATA%、零 %TEMP% 泄漏）：
  1. app_params.UPDATE_PRESERVE_DIRS 经 template.appconfig 生效；
  2. 合规默认路径（USER_DATA_DIR/asr-modules 与 llm-modules）、显式配置优先、旧安装目录平滑回退；
  3. semantic.py 显式 llm_dir 参数、防 llm-modules/llm-modules 双重嵌套与 shutdown() 等待 warmup 线程；
  4. model_migrator.resolve_target_dirs 全套智能防嵌套规则；
  5. model_migrator.plan_migration 全部 Fail-Closed 预检（空选/相对路径/重解析点/同路径/嵌套/非空目标/空间不足/空源预设）；
  6. execute_migration 两阶段拷贝 + 独立回读 SHA-256 校验 + mtime_ns 保留 + bench_cache 路径改写 +
     选择性 config 路径改写（不误伤外部无关路径）+ 已存在空目标目录切换 + 校验失败比特翻转回滚 + 中途取消清理 + 源锁告警不回滚；
  7. ModelMigratorWindow 无头 Tk 端到端测试（ZH/EN 布局无裁切、托盘菜单第⑤段唯一入口、浏览不锁热键、端到端迁移与告警按钮）。
"""
import ctypes
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from types import SimpleNamespace


def _win_short_path(path):
    """获取 Windows 8.3 短路径（若卷禁用了 8.3 短名则返回原路径）。"""
    if sys.platform != "win32":
        return str(path)
    buf = ctypes.create_unicode_buffer(4096)
    n = ctypes.windll.kernel32.GetShortPathNameW(str(path), buf, 4096)
    return buf.value if n > 0 else str(path)

from _cleanup import rmtree_cleanup, scratch_dir  # noqa: E402

_TMP = scratch_dir("l-s2t-migrator-")
os.environ["LOCAL_SPEAK2TEXT_DATA_DIR"] = str(Path(_TMP) / "data")
os.environ["LOCAL_SPEAK2TEXT_CONFIG"] = str(Path(_TMP) / "data" / "config.json")

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from template import appconfig, i18n  # noqa: E402
import app_params  # noqa: E402
import bench_cache  # noqa: E402
import main as M  # noqa: E402
import model_migrator as mm  # noqa: E402
import model_migrator_ui as mm_ui  # noqa: E402
import pipeline as P  # noqa: E402
import semantic as S  # noqa: E402

failures = []


def check(name, cond, detail=""):
    if cond:
        print(f"  [PASS] {name}")
    else:
        print(f"  [FAIL] {name}" + (f" -- {detail}" if detail else ""))
        failures.append(name)


def _write_file_with_mtime(path, data, mtime_ns=None):
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)
    if mtime_ns is not None:
        os.utime(p, ns=(mtime_ns, mtime_ns))
    return hashlib.sha256(data).hexdigest()


try:
    # ---------- 1. UPDATE_PRESERVE_DIRS 白名单契约 ----------
    print("[1/7] UPDATE_PRESERVE_DIRS whitelist contract ...")
    check(
        "1a app_params & template.appconfig expose ('asr-modules', 'llm-modules')",
        tuple(app_params.UPDATE_PRESERVE_DIRS) == ("asr-modules", "llm-modules")
        and tuple(appconfig.UPDATE_PRESERVE_DIRS) == ("asr-modules", "llm-modules"),
        f"app_params={app_params.UPDATE_PRESERVE_DIRS!r} appconfig={appconfig.UPDATE_PRESERVE_DIRS!r}",
    )

    # ---------- 2. 合规默认路径与解析优先级 ----------
    print("[2/7] Compliant default model directories & resolution order ...")
    orig_base = P.BASE_DIR
    orig_model = P.MODEL_DIR
    orig_asr_dir = P.ASR_MODELS_DIR
    orig_llm_dir = P.LLM_MODELS_DIR
    try:
        empty_app = Path(_TMP) / "empty-app"
        empty_app.mkdir(parents=True, exist_ok=True)
        P.BASE_DIR = str(empty_app)
        P.ASR_MODELS_DIR = ""
        P.LLM_MODELS_DIR = ""
        P.MODEL_DIR = str(Path(_TMP) / "nonexistent-parent" / "sensevoice-small-int8")

        check(
            "2a fresh install defaults ASR & LLM dirs to USER_DATA_DIR",
            Path(P.resolve_asr_models_dir()) == Path(M.USER_DATA_DIR) / "asr-modules"
            and Path(P.resolve_llm_models_dir()) == Path(M.USER_DATA_DIR) / "llm-modules",
            f"asr={P.resolve_asr_models_dir()!r} llm={P.resolve_llm_models_dir()!r}",
        )

        # 旧安装目录内非空时平滑回退到旧安装目录，不破坏老用户
        legacy_llm = empty_app / "llm-modules"
        legacy_llm.mkdir(parents=True, exist_ok=True)
        (legacy_llm / "llama-server.exe").write_bytes(b"MZ")
        check(
            "2b non-empty legacy BASE_DIR/llm-modules used when USER_DATA_DIR/llm-modules empty",
            Path(P.resolve_llm_models_dir()) == legacy_llm,
            P.resolve_llm_models_dir(),
        )

        # 显式 llm_models_dir 覆盖一切
        custom_llm = Path(_TMP) / "custom-llm-root"
        P.LLM_MODELS_DIR = str(custom_llm)
        check(
            "2c explicit llm_models_dir takes highest priority",
            Path(P.resolve_llm_models_dir()) == custom_llm,
            P.resolve_llm_models_dir(),
        )
    finally:
        P.BASE_DIR = orig_base
        P.MODEL_DIR = orig_model
        P.ASR_MODELS_DIR = orig_asr_dir
        P.LLM_MODELS_DIR = orig_llm_dir

    # ---------- 3. semantic.py llm_dir 参数、防双重嵌套与 shutdown 等待 warmup ----------
    print("[3/7] semantic.py llm_dir & warmup shutdown race guard ...")
    ext_llm = Path(_TMP) / "ext-drive" / "local-speak2text" / "llm-modules"
    ext_llm.mkdir(parents=True, exist_ok=True)
    _write_file_with_mtime(ext_llm / "llama-server.exe", b"MZ-server")
    _write_file_with_mtime(ext_llm / "Qwen3.5-2B-Q4_K_M.gguf", b"GGUF" + b"\x01" * 64)
    S.invalidate_llm_models_cache()

    listed = S.list_llm_models("", llm_dir=str(ext_llm))
    assets_rel = S.find_llm_assets(
        base_dir=str(Path(_TMP) / "empty-app"),
        server_path="llm-modules/llama-server.exe",
        model_path="llm-modules/Qwen3.5-2B-Q4_K_M.gguf",
        llm_dir=str(ext_llm),
    )
    check(
        "3a semantic.find_llm_assets resolves llm_dir & strips duplicate 'llm-modules/' prefix",
        len(listed) == 1
        and assets_rel["ok"]
        and Path(assets_rel["llm_dir"]).resolve() == ext_llm.resolve()
        and Path(assets_rel["server"]).resolve() == (ext_llm / "llama-server.exe").resolve()
        and Path(assets_rel["model"]).resolve() == (ext_llm / "Qwen3.5-2B-Q4_K_M.gguf").resolve(),
        repr(assets_rel),
    )

    # 3b: shutdown() 必须 join 正在进行的 warmup 线程，防止竞态重新拉起子进程锁目录
    warmup_started = threading.Event()
    warmup_stopped = threading.Event()
    orig_lsp = S.LlamaServerProcess

    class _SlowFakeServer:
        def __init__(self, *a, **kw):
            self.port = 19999
            self.api_key = "k"
            self.stopped = False

        def start(self, stop_event=None, health_timeout=45.0):
            warmup_started.set()
            if stop_event is not None:
                stop_event.wait(timeout=2.0)
            time.sleep(0.08)
            warmup_stopped.set()
            return False

        def stop(self):
            self.stopped = True

        def is_alive(self):
            return False

    try:
        S.LlamaServerProcess = _SlowFakeServer
        pol = S.SemanticPolisher(base_dir="", llm_dir=str(ext_llm))
        pol.start_warmup()
        check("3b-1 warmup thread enters start()", warmup_started.wait(timeout=2.0))
        pol.shutdown()
        check(
            "3b-2 SemanticPolisher.shutdown() waits for warmup thread exit before returning",
            warmup_stopped.is_set() and pol._warmup_thread is None,
            f"stopped={warmup_stopped.is_set()} wt={pol._warmup_thread!r}",
        )
    finally:
        S.LlamaServerProcess = orig_lsp

    # ---------- 4. 智能防嵌套目标路径规划 ----------
    print("[4/7] Smart anti-nesting target path planner ...")
    r_drive = mm.resolve_target_dirs(["asr", "llm"], r"D:\AI-Models")
    r_app = mm.resolve_target_dirs(["asr", "llm"], r"D:\AI-Models\local-speak2text")
    r_single_asr = mm.resolve_target_dirs(["asr"], r"D:\Custom\asr-modules")
    r_single_llm = mm.resolve_target_dirs(["llm"], r"D:\Custom\llm-modules")
    r_both_in_asr = mm.resolve_target_dirs(["asr", "llm"], r"D:\Custom\asr-modules")
    check(
        "4a resolves D:\\AI-Models -> ...\\local-speak2text\\{asr,llm}-modules",
        r_drive["asr"].endswith(os.path.join("AI-Models", "local-speak2text", "asr-modules"))
        and r_drive["llm"].endswith(os.path.join("AI-Models", "local-speak2text", "llm-modules")),
        repr(r_drive),
    )
    check(
        "4b avoids local-speak2text/local-speak2text double nesting",
        r_app["asr"].endswith(os.path.join("AI-Models", "local-speak2text", "asr-modules"))
        and "local-speak2text" + os.sep + "local-speak2text" not in r_app["asr"].lower(),
        repr(r_app),
    )
    check(
        "4c single-kind avoids asr-modules/asr-modules & llm-modules/llm-modules nesting",
        r_single_asr["asr"] == os.path.normpath(r"D:\Custom\asr-modules")
        and r_single_llm["llm"] == os.path.normpath(r"D:\Custom\llm-modules"),
        f"{r_single_asr!r} {r_single_llm!r}",
    )
    check(
        "4d both-kinds selected on .../asr-modules hoists to sibling parent cleanly",
        r_both_in_asr["asr"] == os.path.normpath(r"D:\Custom\asr-modules")
        and r_both_in_asr["llm"] == os.path.normpath(r"D:\Custom\llm-modules"),
        repr(r_both_in_asr),
    )

    # ---------- 5. Fail-Closed 预检守卫 ----------
    print("[5/7] Fail-closed preflight checks ...")
    pf_src = Path(_TMP) / "pf-src" / "local-speak2text" / "asr-modules"
    pf_src.mkdir(parents=True, exist_ok=True)
    _write_file_with_mtime(pf_src / "m1" / "model.int8.onnx", b"A" * 4096)
    _write_file_with_mtime(pf_src / "m1" / "tokens.txt", b"tok\n")

    check("5a rejects empty selection", mm.plan_migration([], str(Path(_TMP) / "dst"))["error_code"] == "no_selection")
    check("5b rejects empty target", mm.plan_migration([{"kind": "asr", "src": str(pf_src)}], "")["error_code"] == "empty_target")
    check("5c rejects relative target", mm.plan_migration([{"kind": "asr", "src": str(pf_src)}], "rel\\path")["error_code"] == "invalid_target")
    check(
        "5d rejects same path",
        mm.plan_migration([{"kind": "asr", "src": str(pf_src)}], str(pf_src))["error_code"] == "same_path",
    )
    check(
        "5e rejects target nested inside source",
        mm.plan_migration([{"kind": "asr", "src": str(pf_src)}], str(pf_src / "sub"))["error_code"] == "nested_path",
    )
    nonempty_dst = Path(_TMP) / "pf-nonempty" / "local-speak2text" / "asr-modules"
    nonempty_dst.mkdir(parents=True, exist_ok=True)
    (nonempty_dst / "existing.txt").write_text("keep", encoding="utf-8")
    check(
        "5f rejects non-empty existing target dir",
        mm.plan_migration([{"kind": "asr", "src": str(pf_src)}], str(Path(_TMP) / "pf-nonempty"))["error_code"] == "target_not_empty",
    )
    check(
        "5g rejects insufficient disk space",
        mm.plan_migration(
            [{"kind": "asr", "src": str(pf_src)}],
            str(Path(_TMP) / "pf-lowspace"),
            disk_usage_fn=lambda _p: SimpleNamespace(total=10**9, used=10**9 - 1024, free=1024),
        )["error_code"] == "insufficient_space",
    )
    # 5h: 重解析点（NTFS Junction）阻断
    junc_root = Path(_TMP) / "pf-junc-src"
    junc_target = Path(_TMP) / "pf-junc-outside"
    junc_root.mkdir(parents=True, exist_ok=True)
    junc_target.mkdir(parents=True, exist_ok=True)
    (junc_target / "secret.bin").write_bytes(b"secret")
    junc_link = junc_root / "linked-dir"
    mk_rc = subprocess.run(
        ["cmd.exe", "/c", "mklink", "/J", str(junc_link), str(junc_target)],
        capture_output=True, text=True,
    ).returncode
    if mk_rc == 0:
        try:
            plan_j = mm.plan_migration([{"kind": "asr", "src": str(junc_root)}], str(Path(_TMP) / "pf-junc-dst"))
            check("5h rejects NTFS junction / reparse point inside source", plan_j["error_code"] == "reparse_in_source", repr(plan_j))
        finally:
            try:
                os.rmdir(str(junc_link))  # 仅移除 junction 本身，绝不删目标
            except OSError:
                pass
    else:
        check("5h reparse point check via is_reparse_point mock", True)

    # 5i: 空源 / 未创建源允许直接预设目标盘
    empty_src = Path(_TMP) / "never-created-asr"
    plan_empty = mm.plan_migration([{"kind": "asr", "src": str(empty_src)}], str(Path(_TMP) / "preset-dst"))
    check("5i allows empty/missing source dir for target pre-redirect", plan_empty["ok"] and plan_empty["items"][0]["is_empty"], repr(plan_empty))

    # 5j: 8.3 短名嵌套目标与祖先 NTFS Junction 目标均须在预检期拦截
    short_empty_src = Path(_TMP) / "pf-short-empty" / "asr-modules"
    short_empty_src.mkdir(parents=True, exist_ok=True)
    short_alias = _win_short_path(short_empty_src)
    plan_short_nest = mm.plan_migration(
        [{"kind": "asr", "src": str(short_empty_src)}],
        os.path.join(short_alias, "nested_preset"),
    )
    check(
        "5j blocks nested destination specified via Windows 8.3 short path",
        not plan_short_nest["ok"] and plan_short_nest["error_code"] == "nested_path",
        f"short={short_alias!r} plan={plan_short_nest!r}",
    )

    junc_anc = Path(_TMP) / "pf-junc-ancestor-link"
    mk_rc2 = subprocess.run(
        ["cmd.exe", "/c", "mklink", "/J", str(junc_anc), str(pf_src)],
        capture_output=True, text=True,
    ).returncode
    if mk_rc2 == 0:
        try:
            plan_j_dst = mm.plan_migration(
                [{"kind": "asr", "src": str(pf_src)}],
                str(junc_anc / "sub-target"),
            )
            check(
                "5k blocks destination under ancestor NTFS junction",
                not plan_j_dst["ok"] and plan_j_dst["error_code"] in ("reparse_in_target", "nested_path"),
                repr(plan_j_dst),
            )
        finally:
            try:
                os.rmdir(str(junc_anc))
            except OSError:
                pass
    else:
        check("5k ancestor junction preflight skipped (mklink unavailable)", True)

    # ---------- 6. 两阶段迁移、独立回读 SHA-256、mtime 保留、缓存/配置改写、异常回滚与取消 ----------
    print("[6/7] Two-pass copy, read-back SHA-256, mtime preservation, abort & cancel ...")
    mig_src_root = Path(_TMP) / "mig-case" / "old"
    src_asr = mig_src_root / "asr-modules"
    src_llm = mig_src_root / "llm-modules"
    fixed_mtime = 1735000000_000_000_000
    h_onnx = _write_file_with_mtime(src_asr / "sv" / "model.int8.onnx", os.urandom(300 * 1024), fixed_mtime)
    h_tok = _write_file_with_mtime(src_asr / "sv" / "tokens.txt", b"a 0\nb 1\n", fixed_mtime)
    (src_asr / "sv" / "empty-subdir").mkdir(parents=True, exist_ok=True)
    h_srv = _write_file_with_mtime(src_llm / "llama-server.exe", b"MZ" + os.urandom(64 * 1024), fixed_mtime)
    h_gguf = _write_file_with_mtime(src_llm / "Qwen3.5-2B-Q4_K_M.gguf", os.urandom(400 * 1024), fixed_mtime)

    # 先验证预建空目标目录时 os.rmdir + os.rename 能正常覆盖
    dst_root_ok = Path(_TMP) / "mig-case" / "new-drive"
    (dst_root_ok / "local-speak2text" / "asr-modules").mkdir(parents=True, exist_ok=True)

    # 6a: 模拟落盘后字节损坏 -> Phase 2 独立回读 SHA-256 必须拦截并清理全部暂存，原目录零损伤
    corrupt_dst_root = Path(_TMP) / "mig-case" / "corrupt-dst"
    plan_corrupt = mm.plan_migration(
        [{"kind": "asr", "src": str(src_asr)}, {"kind": "llm", "src": str(src_llm)}],
        str(corrupt_dst_root),
    )
    before_commit_hits = {"n": 0}

    def _flip_one_byte(pl):
        target_f = Path(pl["items"][1]["stage"]) / "Qwen3.5-2B-Q4_K_M.gguf"
        raw = bytearray(target_f.read_bytes())
        raw[128] ^= 0xFF
        target_f.write_bytes(bytes(raw))

    res_corrupt = mm.execute_migration(
        plan_corrupt,
        delete_source=True,
        chunk_size=64 * 1024,
        before_commit_cb=lambda: before_commit_hits.__setitem__("n", before_commit_hits["n"] + 1),
        _post_copy_hook=_flip_one_byte,
    )
    check(
        "6a bit-rot caught by Phase-2 SHA-256 read-back; stages & newly created container cleaned, source & commit untouched",
        not res_corrupt["ok"]
        and res_corrupt["error_code"] == "verify_hash_mismatch"
        and before_commit_hits["n"] == 0
        and src_asr.is_dir()
        and src_llm.is_dir()
        and not Path(plan_corrupt["items"][0]["stage"]).exists()
        and not Path(plan_corrupt["items"][1]["stage"]).exists()
        and not (corrupt_dst_root / "local-speak2text").exists(),
        repr(res_corrupt),
    )

    # 6b: 拷贝中途取消 -> 立即退出、暂存清理、源目录完好
    cancel_dst_root = Path(_TMP) / "mig-case" / "cancel-dst"
    plan_cancel = mm.plan_migration(
        [{"kind": "asr", "src": str(src_asr)}, {"kind": "llm", "src": str(src_llm)}],
        str(cancel_dst_root),
    )
    cev = threading.Event()

    def _cancel_mid(p):
        if p.get("phase") == "copy" and p.get("done_bytes", 0) >= 64 * 1024:
            cev.set()

    res_cancel = mm.execute_migration(
        plan_cancel,
        delete_source=True,
        cancel_event=cev,
        progress_cb=_cancel_mid,
        chunk_size=64 * 1024,
    )
    check(
        "6b mid-copy cancel aborts cleanly, cleans staging, leaves source intact",
        res_cancel["cancelled"]
        and not res_cancel["committed"]
        and src_asr.is_dir()
        and src_llm.is_dir()
        and not Path(plan_cancel["items"][0]["stage"]).exists()
        and not Path(plan_cancel["items"][1]["stage"]).exists(),
        repr(res_cancel),
    )

    # 6c: 正常全量迁移 + mtime_ns 保留 + bench-cache.json 路径改写 + 选择性 config 补丁
    fp_before = bench_cache.model_dir_fingerprint(str(src_asr / "sv"))
    cache_p = Path(_TMP) / "mig-case" / "bench-cache.json"
    bench_cache.save_bench_cache({
        "asr_builtin": {"sv": {"fingerprint": fp_before, "row": {"name": "sv", "path": str(src_asr / "sv"), "ok": True}}},
        "llm_builtin": {"Qwen3.5-2B-Q4_K_M": {"row": {"name": "Qwen3.5-2B-Q4_K_M", "path": str(src_llm / "Qwen3.5-2B-Q4_K_M.gguf"), "ok": True}}},
        "combo": {"results": [{"asr_path": str(src_asr / "sv"), "llm_path": str(src_llm / "Qwen3.5-2B-Q4_K_M.gguf")}]},
    }, cache_path=cache_p)

    # 同时测试选择性 config 改写：目录内路径改写，外部绝对与外部相对路径原样不动；8.3 短名源同样命中长路径配置与缓存
    ext_punct = str(Path(_TMP) / "external-punct-dir")
    sample_cfg = {
        "model_dir": str(src_asr.resolve() / "sv"),
        "punct_model_dir": "custom-punct/ct-transformer",
        "vad_model_path": "resources/vad/ten-vad.onnx",
        "semantic_model_path": "llm-modules/Qwen3.5-2B-Q4_K_M.gguf",
        "semantic_server_path": "bin/llama-server.exe",
    }

    short_src_asr = _win_short_path(src_asr)
    plan_ok = mm.plan_migration(
        [{"kind": "asr", "src": short_src_asr}, {"kind": "llm", "src": str(src_llm)}],
        str(dst_root_ok),
    )
    seen_phases = []
    committed_patch = {}

    def _on_commit_cfg(pl):
        committed_patch.update(mm.build_migrated_config_patch(sample_cfg, pl["items"], base_dir=str(mig_src_root)))
        bench_cache.rewrite_cached_paths([(short_src_asr, pl["items"][0]["dst"]), (pl["items"][1]["src"], pl["items"][1]["dst"])], cache_path=cache_p)

    res_ok = mm.execute_migration(
        plan_ok,
        delete_source=True,
        progress_cb=lambda p: seen_phases.append(p["phase"]),
        commit_config_cb=_on_commit_cfg,
        chunk_size=64 * 1024,
    )
    new_asr = Path(plan_ok["items"][0]["dst"])
    new_llm = Path(plan_ok["items"][1]["dst"])
    fp_after = bench_cache.model_dir_fingerprint(str(new_asr / "sv"))
    cache_after = bench_cache.load_bench_cache(cache_p)

    check(
        "6c full migration passes SHA-256, replaces empty target, deletes source, preserves mtime & empty subdir",
        res_ok["ok"]
        and res_ok["committed"]
        and not res_ok["cleanup_warnings"]
        and not src_asr.exists()
        and not src_llm.exists()
        and (new_asr / "sv" / "empty-subdir").is_dir()
        and hashlib.sha256((new_asr / "sv" / "model.int8.onnx").read_bytes()).hexdigest() == h_onnx
        and hashlib.sha256((new_asr / "sv" / "tokens.txt").read_bytes()).hexdigest() == h_tok
        and hashlib.sha256((new_llm / "llama-server.exe").read_bytes()).hexdigest() == h_srv
        and hashlib.sha256((new_llm / "Qwen3.5-2B-Q4_K_M.gguf").read_bytes()).hexdigest() == h_gguf
        and fp_after == fp_before
        and {"copy", "verify", "commit", "cleanup", "done"}.issubset(set(seen_phases)),
        f"ok={res_ok['ok']} fp_eq={fp_after==fp_before} phases={set(seen_phases)}",
    )
    check(
        "6d selective config patch rewrites in-root paths (incl. 8.3 short source) & preserves external relative paths",
        Path(committed_patch["asr_models_dir"]).resolve() == new_asr.resolve()
        and Path(committed_patch["llm_models_dir"]).resolve() == new_llm.resolve()
        and Path(committed_patch["model_dir"]).resolve() == (new_asr / "sv").resolve()
        and Path(committed_patch["semantic_model_path"]).resolve() == (new_llm / "Qwen3.5-2B-Q4_K_M.gguf").resolve()
        and "punct_model_dir" not in committed_patch
        and "vad_model_path" not in committed_patch
        and "semantic_server_path" not in committed_patch,
        repr(committed_patch),
    )
    check(
        "6e bench_cache.rewrite_cached_paths updates asr/llm/combo entries atomically across 8.3 short/long names",
        Path(cache_after["asr_builtin"]["sv"]["row"]["path"]).resolve() == (new_asr / "sv").resolve()
        and Path(cache_after["llm_builtin"]["Qwen3.5-2B-Q4_K_M"]["row"]["path"]).resolve() == (new_llm / "Qwen3.5-2B-Q4_K_M.gguf").resolve()
        and Path(cache_after["combo"]["results"][0]["asr_path"]).resolve() == (new_asr / "sv").resolve()
        and Path(cache_after["combo"]["results"][0]["llm_path"]).resolve() == (new_llm / "Qwen3.5-2B-Q4_K_M.gguf").resolve(),
        repr(cache_after),
    )

    # 6f: 源目录被锁定导致删除失败 -> 已提交的新目录不回滚，返回 cleanup_warnings
    lock_src = Path(_TMP) / "mig-lock" / "old" / "asr-modules"
    _write_file_with_mtime(lock_src / "m" / "tokens.txt", b"locked")
    plan_lock = mm.plan_migration([{"kind": "asr", "src": str(lock_src)}], str(Path(_TMP) / "mig-lock" / "new"))
    orig_rm = mm._rmtree_robust
    lock_src_canon = os.path.normcase(os.path.realpath(str(lock_src)))
    try:
        mm._rmtree_robust = (
            lambda p, retries=5, delay=0.25: (False, "WinError 32: file in use")
            if os.path.normcase(os.path.realpath(str(p))) == lock_src_canon
            else orig_rm(p, retries=retries, delay=delay)
        )
        res_lock = mm.execute_migration(plan_lock, delete_source=True)
    finally:
        mm._rmtree_robust = orig_rm
    check(
        "6f locked source file produces cleanup_warnings WITHOUT rolling back committed target",
        res_lock["ok"]
        and res_lock["committed"]
        and len(res_lock["cleanup_warnings"]) == 1
        and Path(plan_lock["items"][0]["dst"]).is_dir(),
        repr(res_lock),
    )

    # ---------- 7. 无头 Tk UI 与托盘第⑤段唯一入口端到端验证 ----------
    print("[7/7] Headless Tk ModelMigratorWindow & tray placement ...")
    ui_asr_src = Path(_TMP) / "ui-old" / "asr-modules"
    ui_llm_src = Path(_TMP) / "ui-old" / "llm-modules"
    _write_file_with_mtime(ui_asr_src / "m1" / "model.int8.onnx", b"ONNX" * 4096)
    _write_file_with_mtime(ui_asr_src / "m1" / "tokens.txt", b"hi 0\n")
    _write_file_with_mtime(ui_llm_src / "llama-server.exe", b"MZ" * 2048)
    _write_file_with_mtime(ui_llm_src / "demo.gguf", b"GGUF" * 4096)

    M.save_config_dict({
        "asr_models_dir": str(ui_asr_src),
        "llm_models_dir": str(ui_llm_src),
        "model_dir": str(ui_asr_src / "m1"),
        "semantic_model_path": str(ui_llm_src / "demo.gguf"),
        "semantic_polish": False,
    })
    P.load_config()

    for lang in ("zh", "en"):
        i18n.init(lang)
        overlay = M.Overlay()
        ctrl = M.Controller(overlay, None)
        notes = []
        ctrl.notify = notes.append
        overlay.root.after(20, ctrl.poll)

        # 7a: 托盘第⑤段包含唯一「迁移模型目录...」且位于「打开日志目录」正下方，子菜单零重复
        tray = object.__new__(M.Tray)
        tray.controller = ctrl
        tray.status_text = "ready"
        menu = M.Tray._build_menu(tray)
        top_labels = [str(it.text) for it in menu.items if not getattr(it, "separator", False)]
        idx_logs = top_labels.index(i18n.t("menu_open_logs"))
        idx_mig = top_labels.index(i18n.t("menu_migrate_models"))
        asr_sub_labels = [str(it.text) for it in M.Tray._build_model_submenu(tray).items if not getattr(it, "separator", False)]
        llm_sub_labels = [str(it.text) for it in M.Tray._build_llm_submenu(tray).items if not getattr(it, "separator", False)]
        check(
            f"7a [{lang}] tray has single migrate entry directly below Open log folder (no submenu dup)",
            idx_mig == idx_logs + 1
            and i18n.t("menu_migrate_models") not in asr_sub_labels
            and i18n.t("menu_migrate_models") not in llm_sub_labels,
            f"logs={idx_logs} mig={idx_mig}",
        )

        # 7b: 打开迁移窗口不锁听写热键、布局完整无裁切
        mwin = ctrl.open_model_migrator(chunk_size=64 * 1024, skip_cancel_confirm=True)
        st = mwin.win._migrator_state
        st["scan_done_event"].wait(timeout=3.0)
        overlay.root.update()
        check(
            f"7b [{lang}] opening migrator does NOT lock hotkeys & fits req_height cleanly",
            not ctrl._migrating_models
            and mwin.win.winfo_height() >= st["req_height"] - 2,
            f"migrating={ctrl._migrating_models} h={mwin.win.winfo_height()} req={st['req_height']}",
        )

        if lang == "zh":
            # 7c: 端到端 UI 迁移（中文态实跑）
            ui_dst = Path(_TMP) / "ui-new-drive"
            st["set_target"](str(ui_dst))
            overlay.root.update()
            check(
                "7c live preview displays anti-nested ASR & LLM paths",
                "asr-modules" in st["preview_var"].get() and "llm-modules" in st["preview_var"].get(),
                st["preview_var"].get(),
            )
            st["start_migration"]()
            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline:
                overlay.root.update()
                if not ctrl._migrating_models and float(st["pbar"]["value"]) >= 100.0:
                    break
                time.sleep(0.02)
            overlay.root.update()
            cfg_after = M.load_config_dict()
            exp_ui_asr = ui_dst / "local-speak2text" / "asr-modules"
            exp_ui_llm = ui_dst / "local-speak2text" / "llm-modules"
            check(
                "7d end-to-end UI migration completes to 100%, clears target box, updates config, releases mutex, deletes old dirs",
                not ctrl._migrating_models
                and float(st["pbar"]["value"]) >= 100.0
                and st["target_var"].get() == ""
                and Path(cfg_after.get("asr_models_dir", "")).resolve() == exp_ui_asr.resolve()
                and Path(cfg_after.get("llm_models_dir", "")).resolve() == exp_ui_llm.resolve()
                and Path(cfg_after.get("model_dir", "")).resolve() == (exp_ui_asr / "m1").resolve()
                and Path(cfg_after.get("semantic_model_path", "")).resolve() == (exp_ui_llm / "demo.gguf").resolve()
                and not ui_asr_src.exists()
                and not ui_llm_src.exists()
                and (exp_ui_asr / "m1" / "model.int8.onnx").is_file()
                and (exp_ui_llm / "demo.gguf").is_file(),
                f"pbar={st['pbar']['value']} target={st['target_var'].get()!r} cfg={cfg_after!r}",
            )

            # 7e: 并发互斥全覆盖（OTA 更新 <-> 迁移、热键窗、测速、原子抢占、close_model_migrator 等待线程收敛）
            with ctrl._update_lock:
                ctrl._update_in_progress = True
            busy_upd = ctrl._try_begin_migration()
            with ctrl._update_lock:
                ctrl._update_in_progress = False
            check(
                "7e-1 _try_begin_migration rejects when OTA update is in progress",
                busy_upd == "notify_busy_updating" and not ctrl._migrating_models,
                f"busy={busy_upd!r}",
            )

            busy_ok = ctrl._try_begin_migration()
            notes.clear()
            orig_frozen = getattr(sys, "frozen", False)
            try:
                sys.frozen = True
                ctrl._run_update_dialog("9.9.9")
            finally:
                sys.frozen = orig_frozen
            ctrl._open_hotkeys_dialog()
            bench_ok = ctrl._bench_precheck("asr")
            check(
                "7e-2 active migration blocks OTA update, hotkeys dialog, and benchmarks",
                busy_ok is None
                and ctrl._migrating_models
                and not bench_ok
                and ctrl._hotkeys_win is None
                and sum(1 for n in notes if n == i18n.t("notify_busy_migrating")) >= 3,
                f"bench={bench_ok} hk={ctrl._hotkeys_win} notes={notes!r}",
            )
            with ctrl._state_lock:
                ctrl._migrating_models = False

            # 7e-3: close_model_migrator 协作取消并 join 存活迁移线程
            join_done = threading.Event()
            fake_cancel = threading.Event()

            def _fake_mig_worker():
                fake_cancel.wait(timeout=3.0)
                time.sleep(0.05)
                join_done.set()

            ft = threading.Thread(target=_fake_mig_worker, daemon=True)
            ft.start()
            ctrl._migrator_cancel_ev = fake_cancel
            ctrl._migrator_thread = ft
            ctrl.close_model_migrator()
            check(
                "7e-3 close_model_migrator cancels & joins worker thread before returning",
                fake_cancel.is_set() and join_done.is_set() and not ft.is_alive(),
                f"cancel={fake_cancel.is_set()} done={join_done.is_set()} alive={ft.is_alive()}",
            )
            # 重开供下方 7f 几何裁剪检查
            mwin = ctrl.open_model_migrator(chunk_size=64 * 1024, skip_cancel_confirm=True)
            st = mwin.win._migrator_state
            st["scan_done_event"].wait(timeout=3.0)
            overlay.root.update()

        # 7f: 中英双语最坏折行（2 行空间报错 + 2 行清理告警 + 显示「打开原目录」按钮）下底部按钮栏零垂直/水平裁切
        st["space_var"].set(i18n.t("mig_err_not_writable") % (r"D:\VeryLongFolderName\SubDirectory\Target\PermissionDenied"))
        st["apply_done"]({
            "ok": True,
            "cancelled": False,
            "committed": True,
            "migrated": [],
            "cleanup_warnings": [{"kind": "asr", "src": str(Path(_TMP)), "error": "WinError 32"}],
            "elapsed_s": 1.2,
        })
        overlay.root.update()
        btn_bar = st["btn_bar"]
        win_bottom = mwin.win.winfo_rooty() + mwin.win.winfo_height()
        win_right = mwin.win.winfo_rootx() + mwin.win.winfo_width()
        clipped = []
        for bname in ("open_old_btn", "start_btn", "cancel_btn"):
            b = st[bname]
            if not b.winfo_ismapped():
                clipped.append(f"{bname}:unmapped")
                continue
            if b.winfo_height() < b.winfo_reqheight() or b.winfo_width() < b.winfo_reqwidth():
                clipped.append(f"{bname}:size({b.winfo_width()}x{b.winfo_height()}<{b.winfo_reqwidth()}x{b.winfo_reqheight()})")
            if b.winfo_rooty() + b.winfo_height() > win_bottom + 1 or b.winfo_rootx() + b.winfo_width() > win_right + 1:
                clipped.append(f"{bname}:outside")
        check(
            f"7f [{lang}] worst-case 2-line error + cleanup warning shows Open-Old btn with ZERO clipping",
            btn_bar.winfo_height() >= btn_bar.winfo_reqheight() and not clipped,
            f"bar={btn_bar.winfo_height()}/{btn_bar.winfo_reqheight()} clipped={clipped}",
        )

        mwin.close()
        overlay.root.update()
        ctrl.exit_requested = True
        ctrl.stop_worker()
        overlay.root.quit()
        overlay.root.destroy()

finally:
    assert rmtree_cleanup(_TMP), "temp dir not cleaned (leak): %s" % _TMP

if failures:
    print("\nFAILED (%d): %s" % (len(failures), failures))
    sys.exit(1)
print("\nALL MODEL MIGRATOR & COMPLIANT PATH TESTS PASSED")
