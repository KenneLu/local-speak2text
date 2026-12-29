# -*- coding: utf-8 -*-
"""端到端 ASR × LLM 组合实战评测引擎（两阶段 O(M + N) 零重复解码）。

阶段一（M 次 ASR）：每个勾选的 ASR 模型只加载 1 次，走真实听写同款 Silero VAD 断句
（`pipeline.transcribe_clip_realistic`）批量识别全部选中的个人真声用例，缓存原稿与耗时后
释放内存；同时直接生成每款 ASR 的「纯 ASR（不开语义整理）」对照行。

阶段二（N 次 LLM）：依次冷启每个勾选的 `.gguf` 托管 `llama-server`（复用 `semantic.py`
静态前缀、真实 `hotwords.txt`、四重防思考与输出守卫、Win32 Job Object），1 次预热命中
KV 缓存后批量整理全部 M 款 ASR 的原稿，按字数动态超时（25~90s）避免 60 秒长文本误超时。
"""
import gc
import os
from pathlib import Path
import re
import tempfile
import threading
import time

import bench_suite as bench_mod
import pipeline
import semantic as sem_mod
import semantic_bench as sem_bench_mod

_LIST_LINE_RE = re.compile(r"^\s*(?:\d+[\.、\)）]|[一二三四五六七八九十]+[、\.）]|[-•*])\s*\S+")


def score_format_structure(expected_text, actual_text):
    """评估多行分点排版达成度（仅对包含多行/编号列表的期望终稿计分，单行句返回 None）。"""
    exp_lines = [ln.strip() for ln in (expected_text or "").splitlines() if ln.strip()]
    exp_list_cnt = sum(1 for ln in exp_lines if _LIST_LINE_RE.match(ln))
    if len(exp_lines) < 2 or exp_list_cnt < 2:
        return None
    act_lines = [ln.strip() for ln in (actual_text or "").splitlines() if ln.strip()]
    act_list_cnt = sum(1 for ln in act_lines if _LIST_LINE_RE.match(ln))
    if act_list_cnt == 0:
        return 0.0
    # 编号条数覆盖度（70%）+ 多行结构保留度（30%），防把两行压成一行或拆碎
    list_ratio = min(1.0, act_list_cnt / float(exp_list_cnt))
    if act_list_cnt > exp_list_cnt:
        list_ratio = max(0.0, 1.0 - (act_list_cnt - exp_list_cnt) * 0.25)
    line_ratio = min(len(act_lines), len(exp_lines)) / float(max(len(act_lines), len(exp_lines)))
    return round((0.7 * list_ratio + 0.3 * line_ratio) * 100.0, 1)


def dynamic_llm_timeout(raw_text):
    """按待整理文本字数动态估算单条 LLM 超时（25~90 秒，兼容纯 CPU 4B 整理 60 秒长文本）。"""
    n = len((raw_text or "").strip())
    return max(25.0, min(90.0, n * 0.35 + 15.0))


def _aggregate_combo_row(
    asr_name,
    asr_path,
    asr_type,
    llm_name,
    llm_path,
    is_plain_asr,
    case_records,
    ok=True,
    error="",
):
    tot_edit = 0
    tot_denom = 0
    punct_vals = []
    fmt_vals = []
    tot_dur = 0.0
    tot_asr_s = 0.0
    tot_llm_s = 0.0

    for c in case_records:
        tot_dur += float(c.get("dur") or 0.0)
        tot_asr_s += float(c.get("asr_s") or 0.0)
        tot_llm_s += float(c.get("llm_s") or 0.0)
        sc = bench_mod.score_transcript(c.get("expected", ""), c.get("final_text", ""))
        denom = max(sc["ref_tokens"], sc["hyp_tokens"], 1)
        tot_edit += sc["edit_distance"]
        tot_denom += denom
        punct_vals.append(sc["punct_pct"])
        c["acc_pct"] = sc["accuracy_pct"]
        c["punct_pct"] = sc["punct_pct"]
        fmt = score_format_structure(c.get("expected", ""), c.get("final_text", ""))
        c["format_pct"] = fmt
        if fmt is not None:
            fmt_vals.append(fmt)

    final_acc = round(max(0.0, (1.0 - tot_edit / max(tot_denom, 1)) * 100.0), 1) if case_records else 0.0
    punct_pct = round(sum(punct_vals) / max(len(punct_vals), 1), 1) if punct_vals else 0.0
    format_pct = round(sum(fmt_vals) / len(fmt_vals), 1) if fmt_vals else None
    asr_rtf = round(tot_asr_s / tot_dur, 3) if tot_dur > 0 else 0.0
    asr_wait_10s = round(10.0 * asr_rtf, 1)
    avg_llm_s = round(tot_llm_s / max(len(case_records), 1), 2) if case_records else 0.0
    total_wait_10s = round(asr_wait_10s + avg_llm_s, 1)

    combo_id = f"{asr_name}||{llm_name or '__plain__'}"
    return {
        "combo_id": combo_id,
        "asr_name": asr_name,
        "asr_path": asr_path,
        "asr_type": asr_type,
        "llm_name": llm_name or "",
        "llm_path": llm_path or "",
        "is_plain_asr": bool(is_plain_asr),
        "ok": bool(ok and (final_acc >= 15.0 or not case_records)),
        "error": error or "",
        "final_acc_pct": final_acc if ok else 0.0,
        "punct_pct": punct_pct if ok else 0.0,
        "format_pct": format_pct if ok else None,
        "asr_rtf": asr_rtf,
        "asr_wait_10s": asr_wait_10s,
        "avg_llm_s": avg_llm_s,
        "total_wait_10s": total_wait_10s,
        "total_asr_s": round(tot_asr_s, 2),
        "total_llm_s": round(tot_llm_s, 2),
        "total_dur_s": round(tot_dur, 1),
        "cases": case_records,
    }


def run_combo_benchmark(
    asr_models,
    llm_models,
    cases,
    include_plain_asr=True,
    server_path="",
    threads=8,
    n_gpu_layers=0,
    hotwords=None,
    cancel_event=None,
    on_detail_progress=None,
    asr_engine_factory=None,
    llm_endpoint_factory=None,
    cache_path=None,
    use_voice_cache=False,
    force_redecode_asr=False,
    prompt_snapshot=None,
):
    """执行两阶段 O(M + N) 端到端 ASR × LLM 组合实战评测（阶段一复用统一真声解码通道）。

    参数：
      asr_models:        [(name, model_dir, model_type), ...]
      llm_models:        [(stem, gguf_path, size_mb), ...]
      cases:             来自 bench_cache.load_runnable_voice_cases 的已录用例列表
      cache_path:        可选缓存文件路径（与 use_voice_cache=True 配合实现 Tab 2/Tab 3 双向复用）
      use_voice_cache:   是否读写 bench-cache.json 的 asr_voice_decodes 统一真声解码缓存
      force_redecode_asr:是否强制跳过真声解码缓存重新走 ASR
    """
    def _cancelled():
        return cancel_event is not None and cancel_event.is_set()

    if _cancelled():
        return {"cancelled": True, "results": []}
    if not cases:
        return {"error": "no_voice_cases", "results": []}
    if not asr_models:
        return {"error": "no_asr_models", "results": []}

    need_llm = bool(llm_models)
    if need_llm and llm_endpoint_factory is None and (not server_path or not os.path.isfile(server_path)):
        return {"error": "no_server", "results": []}

    t_all = time.perf_counter()
    n_asr = len(asr_models)
    n_llm = len(llm_models)
    n_cases = len(cases)
    total_audio_sec = round(sum(float(c.get("dur") or 0.0) for c in cases), 1)
    total_steps = max(1, n_asr * (n_cases + 1) + n_llm * (n_asr * n_cases + 2))
    done_steps = 0

    def _emit(phase, m_idx, m_total, m_name, c_idx, c_total, lbl_zh, lbl_en):
        if on_detail_progress is None:
            return
        elapsed = max(0.0, time.perf_counter() - t_all)
        frac = min(0.99, max(0.02, done_steps / float(total_steps)))
        if done_steps >= 2 and elapsed > 0.3:
            eta = max(0.0, (total_steps - done_steps) * (elapsed / float(done_steps)))
        else:
            eta = max(2.0, n_asr * 6.0 + n_llm * (4.0 + n_asr * n_cases * 1.8))
        try:
            on_detail_progress({
                "phase": phase,
                "model_idx": m_idx,
                "model_total": m_total,
                "model_name": m_name,
                "case_idx": c_idx,
                "case_total": c_total,
                "case_label": lbl_zh,
                "case_label_zh": lbl_zh,
                "case_label_en": lbl_en,
                "fraction": frac,
                "elapsed_s": elapsed,
                "eta_s": eta,
            })
        except Exception:
            pass

    # ---------- 阶段一：调用统一真声解码通道（自动复用 asr_voice_decodes 缓存，只补解缺失/过期条） ----------
    results = []

    def _on_asr_load(a_idx, m_tot, a_name, _a_path, _a_type, from_c):
        nonlocal done_steps
        lbl_zh = "复用真声解码" if from_c else ""
        lbl_en = "Cached ASR" if from_c else ""
        _emit("load", a_idx, m_tot, f"ASR: {a_name}", 0, n_cases, lbl_zh, lbl_en)
        done_steps += 1

    def _on_asr_step(a_idx, m_tot, a_name, c_idx, c_tot, clip, from_c):
        nonlocal done_steps
        title = clip.get("title") or clip.get("label_zh") or clip["id"]
        lbl_zh = ("复用真声解码 · " + title) if from_c else title
        lbl_en = ("Cached ASR · " + title) if from_c else title
        _emit("case", a_idx, m_tot, f"ASR: {a_name}", c_idx, c_tot, lbl_zh, lbl_en)
        done_steps += 1

    cancelled_asr, decoded_asr = pipeline.decode_voice_clips_cached(
        asr_models,
        cases,
        cache_path=cache_path,
        use_cache=use_voice_cache,
        force_retest=force_redecode_asr,
        cancel_event=cancel_event,
        on_model_load=_on_asr_load,
        on_clip_step=_on_asr_step,
        asr_engine_factory=asr_engine_factory,
    )
    if cancelled_asr or _cancelled():
        return {"cancelled": True, "results": results}

    asr_stage_outputs = []
    reused_asr_clips = 0
    decoded_asr_clips = 0
    for a_name, a_path, a_type, a_ok, a_err, _load_s, per_case in decoded_asr:
        for pc in per_case:
            if pc.get("from_cache"):
                reused_asr_clips += 1
            else:
                decoded_asr_clips += 1
        asr_stage_outputs.append((a_name, a_path, a_type, a_ok, a_err, per_case))
        if include_plain_asr:
            plain_cases = [dict(x) for x in per_case]
            results.append(
                _aggregate_combo_row(
                    a_name, a_path, a_type,
                    llm_name="", llm_path="", is_plain_asr=True,
                    case_records=plain_cases, ok=a_ok, error=a_err,
                )
            )

    # ---------- 阶段二：N 次 LLM（每个 LLM 仅冷启 1 次，批处理全部 M 款 ASR 原稿） ----------
    hw_list = list(hotwords) if hotwords is not None else pipeline.load_hotword_entries()
    prompt_snap = prompt_snapshot if isinstance(prompt_snapshot, dict) else sem_mod.load_active_prompt_config()
    sys_msg = sem_mod.build_static_system_prompt(hw_list, base_prompt=prompt_snap["system_prompt"])
    snap_few_shots = tuple(prompt_snap["few_shot_turns"])

    for l_idx, (l_name, l_path, _l_mb) in enumerate(llm_models, 1):
        if _cancelled():
            return {"cancelled": True, "results": results}
        _emit("load", l_idx, n_llm, f"LLM: {l_name}", 0, n_asr * n_cases, "", "")

        bench_log_dir = Path(tempfile.gettempdir()) / "local-speak2text"
        log_file = bench_log_dir / (
            "l-s2t-combo-llm-%d-%d.log" % (os.getpid(), int(time.monotonic() * 1000) % 1000000)
        )
        holder_lock = threading.Lock()
        conn_holder = {"sock": None, "srv": None}
        done_ev = threading.Event()
        watcher = sem_bench_mod._start_cancel_watcher(cancel_event, done_ev, holder_lock, conn_holder)
        srv = None
        boot_ok = False
        boot_err = ""
        host, port, api_key = "127.0.0.1", 0, ""

        try:
            if llm_endpoint_factory is not None:
                host, port, api_key = llm_endpoint_factory(l_name, l_path)
                boot_ok = True
            else:
                srv = sem_mod.LlamaServerProcess(
                    server_path,
                    str(l_path),
                    threads=threads,
                    n_gpu_layers=n_gpu_layers,
                    log_path=log_file,
                )
                with holder_lock:
                    conn_holder["srv"] = srv
                boot_ok = srv.start(stop_event=cancel_event, health_timeout=60.0)
                if boot_ok:
                    host, port, api_key = "127.0.0.1", srv.port, srv.api_key
                else:
                    boot_err = "llama-server failed to start (rc=%r)" % (srv.last_exit_code,)
            done_steps += 1
            if _cancelled():
                return {"cancelled": True, "results": results}

            if boot_ok:
                # 1 次短预热，确保静态系统提示词 + 热词写入 KV 缓存
                try:
                    sem_bench_mod._call_polish_sse(
                        host, port, api_key, sys_msg, "你好测试一下",
                        timeout=30.0, cancel_event=cancel_event,
                        conn_holder=conn_holder, holder_lock=holder_lock,
                        few_shot_turns=snap_few_shots,
                    )
                except Exception:
                    if _cancelled():
                        return {"cancelled": True, "results": results}
            done_steps += 1

            step_in_llm = 0
            total_in_llm = n_asr * n_cases
            for a_name, a_path, a_type, a_ok, a_err, base_cases in asr_stage_outputs:
                if _cancelled():
                    return {"cancelled": True, "results": results}
                if not boot_ok or not a_ok:
                    err_msg = boot_err if not boot_ok else a_err
                    results.append(
                        _aggregate_combo_row(
                            a_name, a_path, a_type,
                            llm_name=l_name, llm_path=l_path, is_plain_asr=False,
                            case_records=[], ok=False, error=err_msg,
                        )
                    )
                    done_steps += n_cases
                    continue

                combo_cases = []
                for bc in base_cases:
                    if _cancelled():
                        return {"cancelled": True, "results": results}
                    step_in_llm += 1
                    lbl = f"{a_name} · {bc['title']}"
                    _emit("case", l_idx, n_llm, f"LLM: {l_name}", step_in_llm, total_in_llm, lbl, lbl)
                    raw_txt = (bc.get("raw_asr") or "").strip()
                    if not raw_txt:
                        final_txt = ""
                        llm_s = 0.0
                        p_status = "empty_asr"
                    else:
                        t_to = dynamic_llm_timeout(raw_txt)
                        try:
                            out_txt, reas_txt, dt_s, tim = sem_bench_mod._call_polish_sse(
                                host, port, api_key, sys_msg, raw_txt,
                                timeout=t_to, cancel_event=cancel_event,
                                conn_holder=conn_holder, holder_lock=holder_lock,
                                few_shot_turns=snap_few_shots,
                            )
                            final_txt, p_status = sem_mod.validate_polished_output(
                                raw_txt,
                                out_txt,
                                finish_reason=(tim or {}).get("finish_reason", ""),
                                reasoning_text=reas_txt,
                            )
                            llm_s = round(float(dt_s), 3)
                        except Exception as exc:
                            if _cancelled():
                                return {"cancelled": True, "results": results}
                            final_txt = raw_txt
                            llm_s = 0.0
                            p_status = f"fallback:{exc}"
                    rec = dict(bc)
                    rec["final_text"] = final_txt
                    rec["llm_s"] = llm_s
                    rec["total_s"] = round(float(bc.get("asr_s") or 0.0) + llm_s, 3)
                    rec["polish_status"] = p_status
                    combo_cases.append(rec)
                    done_steps += 1

                results.append(
                    _aggregate_combo_row(
                        a_name, a_path, a_type,
                        llm_name=l_name, llm_path=l_path, is_plain_asr=False,
                        case_records=combo_cases, ok=True,
                    )
                )
        finally:
            done_ev.set()
            if watcher is not None:
                watcher.join(timeout=1.0)
            with holder_lock:
                conn_holder["srv"] = None
                conn_holder["sock"] = None
            if srv is not None:
                try:
                    srv.stop()
                except Exception:
                    pass
            try:
                log_file.unlink(missing_ok=True)
            except OSError:
                pass
            gc.collect()

    if _cancelled():
        return {"cancelled": True, "results": results}

    # 阶段一已把全部真声写入 asr_voice_decodes；若含照稿实读 (scope='both') 条目，自动投影回写 asr_custom 与托盘真声徽标
    synced_asr_custom = 0
    if use_voice_cache:
        both_cases = [c for c in cases if c.get("scope", "both") == "both"]
        if both_cases:
            try:
                import bench_cache as _bc
                projected = _bc.project_asr_custom_from_voice_decodes(
                    asr_models,
                    both_cases,
                    asr_language=str(getattr(pipeline, "ASR_LANGUAGE", "zh") or "zh"),
                    num_threads=int(getattr(pipeline, "NUM_THREADS_CFG", 8)),
                    vad_sig=_bc.vad_settings_fingerprint(pipeline.current_vad_settings()),
                    hotwords_sig=_bc.hotwords_fingerprint(pipeline.load_hotwords()),
                    cache_path=cache_path,
                    extra_fp_fn=pipeline._punct_extra_fp,
                )
                synced_asr_custom = len(projected)
            except Exception as exc:
                pipeline.perf_log("project asr_custom after combo failed: %s" % exc)

    # 按最终字准降序 -> 分点格式达成度降序 -> 总等待耗时升序排列（失败沉底）
    results.sort(
        key=lambda r: (
            0 if r.get("ok") else 1,
            -float(r.get("final_acc_pct") or 0.0),
            -(float(r["format_pct"]) if r.get("format_pct") is not None else -1.0),
            float(r.get("total_wait_10s") or 999.0),
        )
    )
    best_id = next((r["combo_id"] for r in results if r.get("ok")), "")
    return {
        "cancelled": False,
        "error": "",
        "case_count": n_cases,
        "total_audio_sec": total_audio_sec,
        "asr_count": n_asr,
        "llm_count": n_llm,
        "reused_asr_clips": reused_asr_clips,
        "decoded_asr_clips": decoded_asr_clips,
        "synced_asr_custom": synced_asr_custom,
        "results": results,
        "best_combo_id": best_id,
    }
