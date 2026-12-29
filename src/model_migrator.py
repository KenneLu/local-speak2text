# -*- coding: utf-8 -*-
"""模型目录安全迁移引擎（纯标准库、无 UI 依赖、两阶段流式拷贝 + 独立回读 SHA-256 校验）。

安全契约：
  1. 预检全部失败闭环（Fail-Closed）：
     - 拒绝符号链接 / NTFS Junction / 重解析点（防止跨卷/逃逸误删）；
     - 拒绝同路径、目标位于源目录内、源目录位于目标目录内（防止无限递归拷贝）；
     - 拒绝非空目标目录或已存在同名文件（绝不静默合并/覆盖已有数据）；
     - 拒绝剩余磁盘空间不足（合并所需容量 × 1.05 + 100 MiB 余量）；
     - 拒绝目标盘不可写（真实探测文件写入并清理）；
     - 允许空目录/未建目录走「直接预设目标路径」快路径（新用户未下模型即可先改到 D 盘）。
  2. 两阶段原子切换（不损坏原目录）：
     - 阶段一（0%~60%）：4 MiB 流式拷贝至同盘暂存目录 `.<name>.__migrating__`，边读边算源 SHA-256，
       并保留文件与子目录 `(atime_ns, mtime_ns)`（确保 `bench-cache.json` 指纹原样命中）；
     - 阶段二（60%~95%）：独立重开目标暂存文件回读计算 SHA-256，与源哈希、文件总数与体积 100% 逐一比对，
       同时复核源目录未在拷贝期间被外部增删改（防 TOCTOU）；任一异常立即清理暂存目录、源目录与配置零改动；
     - 阶段三（95%~100%）：全部所选目录均通过校验后才调用 `before_commit_cb()` 释放模型句柄，
       若目标为空目录先 `os.rmdir` 再同盘原子 `os.rename(stage, dst)`，再调用 `commit_config_cb(plan)` 落盘配置与改写缓存；
       若多目录切换或配置落盘出错，自动逆向回滚已提升目录；
     - 阶段四（可选源清理）：仅在配置落盘成功后且 `delete_source=True` 时带只读位清除与退避重试删除旧目录；
       若个别文件被资源管理器/杀毒锁住，保留已生效的新目录并返回 `cleanup_warnings` 供用户打开清理，绝不回滚已成功切换。
"""
import hashlib
import os
from pathlib import Path
import shutil
import stat
import sys
import time

DEFAULT_CHUNK_SIZE = 4 * 1024 * 1024  # 4 MiB：兼顾大 GGUF 吞吐与快速取消响应
DEFAULT_SPACE_MARGIN_RATIO = 0.05
DEFAULT_SPACE_MARGIN_BYTES = 100 * 1024 * 1024  # 100 MiB
_FILE_ATTRIBUTE_REPARSE_POINT = 0x0400

_KIND_DIR_NAME = {
    "asr": "asr-modules",
    "llm": "llm-modules",
}


class MigrationError(RuntimeError):
    def __init__(self, code, message=""):
        super().__init__(message or code)
        self.code = code
        self.detail = message or code


class MigrationCancelled(Exception):
    pass


def format_bytes(num_bytes):
    """格式化字节数为人类可读文本（B / KB / MB / GB）。"""
    n = max(0.0, float(num_bytes or 0))
    if n < 1024.0:
        return "%d B" % int(n)
    if n < 1024.0 * 1024.0:
        return "%.1f KB" % (n / 1024.0)
    if n < 1024.0 * 1024.0 * 1024.0:
        return "%.1f MB" % (n / (1024.0 * 1024.0))
    return "%.2f GB" % (n / (1024.0 * 1024.0 * 1024.0))


def is_reparse_point(path):
    """检测路径是否为符号链接、NTFS 目录联接（Junction）或挂载重解析点。"""
    p = str(path or "")
    if not p:
        return False
    try:
        if os.path.islink(p):
            return True
        st = os.lstat(p)
        attrs = getattr(st, "st_file_attributes", 0)
        if attrs & _FILE_ATTRIBUTE_REPARSE_POINT:
            return True
    except OSError:
        return False
    return False


def _norm_abs(path):
    return os.path.normpath(os.path.abspath(str(path)))


def _canonical_path(path):
    """规范化路径：沿最近已存在祖先调用 `os.path.realpath()` 展开 Windows 8.3 短名、subst 与上游 Junction，再拼回待建相对尾部。"""
    abs_p = _norm_abs(path)
    p = Path(abs_p)
    tail = []
    cur = p
    while not cur.exists():
        if cur.parent == cur:
            break
        tail.append(cur.name)
        cur = cur.parent
    try:
        real_base = os.path.realpath(str(cur)) if cur.exists() else str(cur)
    except OSError:
        real_base = str(cur)
    if tail:
        return os.path.normpath(os.path.join(real_base, *reversed(tail)))
    return os.path.normpath(real_base)


def _norm_cmp(path):
    return os.path.normcase(_canonical_path(path))


def _paths_overlap(path_a, path_b):
    """判断两目录（展开 8.3 短名与祖先联接后）是否存在相同或父子嵌套关系（返回 `'same' | 'a_in_b' | 'b_in_a' | ''`）。"""
    na = _norm_cmp(path_a)
    nb = _norm_cmp(path_b)
    if na == nb:
        return "same"
    try:
        common = os.path.commonpath([na, nb])
    except ValueError:
        return ""
    if common == na:
        return "b_in_a"
    if common == nb:
        return "a_in_b"
    return ""


def _find_reparse_in_chain(target_path, stop_at=None):
    """检查目标路径及其已存在祖先链（含 `stop_at` 与目标之间的中间目录）是否存在重解析点。"""
    p = Path(_norm_abs(target_path))
    stop_cmp = _norm_cmp(stop_at) if stop_at else None
    cur = p
    while True:
        if cur.exists() and cur.parent != cur:
            if is_reparse_point(str(cur)):
                return str(cur)
        if stop_cmp is not None and cur.exists() and os.path.normcase(os.path.realpath(str(cur))) == stop_cmp:
            break
        if cur.parent == cur:
            break
        cur = cur.parent
    return ""


def _volume_key(path):
    """按 Windows 盘符 / UNC 共享根分组，用于合并计算同一目标卷所需可用空间。"""
    drive, _ = os.path.splitdrive(_norm_abs(path))
    return drive.lower() if drive else os.sep


def _nearest_existing_ancestor(path):
    cur = Path(_norm_abs(path))
    while True:
        if cur.exists():
            return cur
        if cur.parent == cur:
            return None
        cur = cur.parent


def _probe_writable_dir(target_path):
    """校验目标路径及其待建父链均无同名文件挡路，且最近已存在祖先目录具备真实写/删权限。"""
    p = Path(_norm_abs(target_path))
    # 沿待建祖先向上检查：绝不能把文件当父目录
    cur = p
    while not cur.exists():
        if cur.parent == cur:
            return False, f"drive or root does not exist: {cur}"
        cur = cur.parent
    if not cur.is_dir():
        return False, f"ancestor is a file, not a directory: {cur}"
    if is_reparse_point(str(cur)):
        return False, f"ancestor is a reparse point: {cur}"

    probe = cur / (".local-speak2text-write-probe-%d-%d.tmp" % (os.getpid(), time.time_ns() % 1000000))
    try:
        probe.write_bytes(b"ok")
        probe.unlink()
    except OSError as exc:
        try:
            if probe.exists():
                probe.unlink()
        except OSError:
            pass
        return False, str(exc)
    return True, ""


def inspect_model_dir(path, kind="asr", count_models_fn=None):
    """只读探测单个模型目录的文件数、总体积、模型数量及重解析点状态（followlinks=False）。"""
    abs_p = _norm_abs(path) if path else ""
    info = {
        "kind": str(kind),
        "path": abs_p,
        "exists": False,
        "is_empty": True,
        "file_count": 0,
        "dir_count": 0,
        "total_bytes": 0,
        "model_count": 0,
        "has_reparse_point": False,
        "reparse_path": "",
        "error": "",
    }
    if not abs_p:
        return info
    if is_reparse_point(abs_p):
        info["exists"] = True
        info["has_reparse_point"] = True
        info["reparse_path"] = abs_p
        return info
    if not os.path.isdir(abs_p):
        return info
    info["exists"] = True

    file_count = 0
    dir_count = 0
    total_bytes = 0
    try:
        for cur_root, dirnames, filenames in os.walk(abs_p, topdown=True, followlinks=False):
            # 检查并剪枝子目录重解析点，绝不跟进循环联接
            safe_dirs = []
            for dname in sorted(dirnames):
                full_d = os.path.join(cur_root, dname)
                if is_reparse_point(full_d):
                    info["has_reparse_point"] = True
                    info["reparse_path"] = full_d
                    return info
                dir_count += 1
                safe_dirs.append(dname)
            dirnames[:] = safe_dirs

            for fname in sorted(filenames):
                full_f = os.path.join(cur_root, fname)
                if is_reparse_point(full_f):
                    info["has_reparse_point"] = True
                    info["reparse_path"] = full_f
                    return info
                st = os.lstat(full_f)
                file_count += 1
                total_bytes += int(st.st_size)
    except OSError as exc:
        info["error"] = str(exc)
        return info

    info["file_count"] = file_count
    info["dir_count"] = dir_count
    info["total_bytes"] = total_bytes
    info["is_empty"] = (file_count == 0 and dir_count == 0)
    if callable(count_models_fn) and file_count > 0:
        try:
            info["model_count"] = int(count_models_fn(abs_p))
        except Exception:
            info["model_count"] = 0
    return info


def resolve_target_dirs(selected_kinds, target_root):
    """智能防嵌套目标路径规划：

    - 选 `D:\\` 或 `D:\\AI-Models` -> `...\\local-speak2text\\{asr-modules, llm-modules}`
    - 选 `D:\\AI-Models\\local-speak2text` -> 直接落在其下 `{asr-modules, llm-modules}`（不套娃）
    - 仅选单类且用户直接选了同名目录 `...\\asr-modules` 或 `...\\llm-modules` -> 直接落在该目录
    - 同时选两类且用户误选了 `...\\asr-modules` 或 `...\\llm-modules` -> 自动上提到其同级父目录分放两类
    """
    kinds = [k for k in selected_kinds if k in _KIND_DIR_NAME]
    raw = str(target_root or "").strip()
    if not raw or not kinds:
        return {}
    norm_root = _norm_abs(raw)
    root_path = Path(norm_root)
    base_low = root_path.name.lower()

    if len(kinds) == 1:
        k = kinds[0]
        want_name = _KIND_DIR_NAME[k]
        if base_low == want_name:
            return {k: norm_root}
        if base_low == "local-speak2text":
            return {k: _norm_abs(root_path / want_name)}
        return {k: _norm_abs(root_path / "local-speak2text" / want_name)}

    # 同时迁移 ASR + LLM
    if base_low == "local-speak2text":
        container = root_path
    elif base_low in ("asr-modules", "llm-modules") and root_path.parent != root_path:
        container = root_path.parent
    else:
        container = root_path / "local-speak2text"
    return {k: _norm_abs(container / _KIND_DIR_NAME[k]) for k in kinds}


def _scan_source_tree(src_abs):
    """扫描源目录并返回 `(files, dirs, total_bytes)`，发现任何重解析点立即抛 `MigrationError`。"""
    if is_reparse_point(src_abs):
        raise MigrationError("reparse_in_source", src_abs)
    if not os.path.isdir(src_abs):
        return [], [], 0

    files = []
    dirs = []
    total_bytes = 0
    for cur_root, dirnames, filenames in os.walk(src_abs, topdown=True, followlinks=False):
        dirnames.sort()
        filenames.sort()
        for dname in dirnames:
            full_d = os.path.join(cur_root, dname)
            if is_reparse_point(full_d):
                raise MigrationError("reparse_in_source", full_d)
            rel_d = os.path.relpath(full_d, src_abs).replace("\\", "/")
            st_d = os.lstat(full_d)
            dirs.append((rel_d, int(st_d.st_atime_ns), int(st_d.st_mtime_ns)))
        for fname in filenames:
            full_f = os.path.join(cur_root, fname)
            if is_reparse_point(full_f):
                raise MigrationError("reparse_in_source", full_f)
            st_f = os.lstat(full_f)
            rel_f = os.path.relpath(full_f, src_abs).replace("\\", "/")
            sz = int(st_f.st_size)
            files.append((rel_f, sz, int(st_f.st_atime_ns), int(st_f.st_mtime_ns)))
            total_bytes += sz
    return files, dirs, total_bytes


def _fail_plan(code, detail="", extra=None, target_root="", items=None):
    return {
        "ok": False,
        "error_code": code,
        "error_detail": str(detail or code),
        "error_extra": dict(extra or {}),
        "target_root": str(target_root or ""),
        "total_bytes": 0,
        "required_bytes": 0,
        "free_bytes": 0,
        "items": list(items or []),
    }


def plan_migration(
    items,
    target_root,
    space_margin_ratio=DEFAULT_SPACE_MARGIN_RATIO,
    space_margin_bytes=DEFAULT_SPACE_MARGIN_BYTES,
    disk_usage_fn=None,
):
    """Fail-Closed 迁移预检与执行计划生成（全程只读，除目标盘可写探针文件即建即删外零副作用）。"""
    clean_items = [it for it in (items or ()) if isinstance(it, dict) and it.get("kind") in _KIND_DIR_NAME]
    if not clean_items:
        return _fail_plan("no_selection", "no model folder selected")

    raw_target = str(target_root or "").strip()
    if not raw_target:
        return _fail_plan("empty_target", "target folder is empty")
    if not os.path.isabs(raw_target):
        return _fail_plan("invalid_target", f"target path must be absolute: {raw_target}", target_root=raw_target)

    # 校验目标盘符/根确实存在，并拦截目标或其已存在祖先链上的重解析点
    anchor = _nearest_existing_ancestor(raw_target)
    if anchor is None or not anchor.exists():
        return _fail_plan("invalid_target", f"target drive or root does not exist: {raw_target}", target_root=raw_target)
    rp_target = _find_reparse_in_chain(raw_target)
    if rp_target:
        return _fail_plan("reparse_in_target", rp_target, target_root=raw_target)

    kinds = [it["kind"] for it in clean_items]
    dst_map = resolve_target_dirs(kinds, raw_target)
    if len(dst_map) != len(clean_items):
        return _fail_plan("invalid_target", "duplicate or invalid model kind", target_root=raw_target)

    planned = []
    vol_bytes = {}
    vol_anchor = {}
    seen_dsts = []

    for it in clean_items:
        kind = it["kind"]
        src_abs = _canonical_path(it["src"])
        dst_abs = _canonical_path(dst_map[kind])

        # 路径重叠校验（展开 8.3 短名与祖先联接后的同路径 / 父子嵌套）
        overlap = _paths_overlap(src_abs, dst_abs)
        if overlap == "same":
            return _fail_plan("same_path", dst_abs, {"kind": kind, "src": src_abs, "dst": dst_abs}, target_root=raw_target)
        if overlap in ("a_in_b", "b_in_a"):
            return _fail_plan("nested_path", f"{src_abs} <-> {dst_abs}", {"kind": kind, "src": src_abs, "dst": dst_abs}, target_root=raw_target)

        # 多目录目标互撞校验
        for prev_dst in seen_dsts:
            if _paths_overlap(prev_dst, dst_abs):
                return _fail_plan("target_collision", f"{prev_dst} <-> {dst_abs}", target_root=raw_target)
        seen_dsts.append(dst_abs)

        # 目标目录冲突校验（祖先链或目标自身重解析点、存在文件或非空目录一律拒跑）
        rp_dst = _find_reparse_in_chain(dst_abs)
        if rp_dst:
            return _fail_plan("reparse_in_target", rp_dst, target_root=raw_target)
        if os.path.exists(dst_abs):
            if not os.path.isdir(dst_abs):
                return _fail_plan("target_not_empty", dst_abs, {"kind": kind, "dst": dst_abs}, target_root=raw_target)
            try:
                with os.scandir(dst_abs) as sit:
                    if next(sit, None) is not None:
                        return _fail_plan("target_not_empty", dst_abs, {"kind": kind, "dst": dst_abs}, target_root=raw_target)
            except OSError as exc:
                return _fail_plan("target_not_writable", str(exc), {"kind": kind, "dst": dst_abs}, target_root=raw_target)

        # 源目录扫描（含重解析点阻断）
        src_exists = os.path.isdir(src_abs)
        if os.path.exists(src_abs) and not src_exists:
            return _fail_plan("source_scan_error", f"source is not a directory: {src_abs}", target_root=raw_target)
        try:
            files, dirs, total_bytes = _scan_source_tree(src_abs)
        except MigrationError as exc:
            return _fail_plan(exc.code, exc.detail, {"kind": kind, "src": src_abs}, target_root=raw_target)
        except OSError as exc:
            return _fail_plan("source_scan_error", str(exc), {"kind": kind, "src": src_abs}, target_root=raw_target)

        # 可写探针校验
        ok_w, err_w = _probe_writable_dir(dst_abs)
        if not ok_w:
            return _fail_plan("target_not_writable", err_w, {"kind": kind, "dst": dst_abs}, target_root=raw_target)

        dst_parent = os.path.dirname(dst_abs)
        dst_name = os.path.basename(dst_abs)
        stage_abs = os.path.join(dst_parent, f".{dst_name}.__migrating__")

        planned.append({
            "kind": kind,
            "src": src_abs,
            "dst": dst_abs,
            "stage": stage_abs,
            "src_exists": src_exists,
            "is_empty": (len(files) == 0 and len(dirs) == 0),
            "file_count": len(files),
            "total_bytes": total_bytes,
            "files": files,
            "dirs": dirs,
        })

        vkey = _volume_key(dst_abs)
        vol_bytes[vkey] = vol_bytes.get(vkey, 0) + total_bytes
        if vkey not in vol_anchor:
            vol_anchor[vkey] = str(_nearest_existing_ancestor(dst_abs))

    # 合并检查每个目标卷的剩余可用空间（所有选中目录总大小 × 1.05 + 100 MiB）
    du_fn = disk_usage_fn or shutil.disk_usage
    total_all = sum(p["total_bytes"] for p in planned)
    required_all = (
        int(total_all * (1.0 + float(space_margin_ratio))) + int(space_margin_bytes)
        if total_all > 0
        else 0
    )
    min_free = None
    for vkey, v_need_raw in vol_bytes.items():
        try:
            usage = du_fn(vol_anchor[vkey])
            free_b = int(usage.free)
        except OSError as exc:
            return _fail_plan("target_not_writable", str(exc), target_root=raw_target)
        if min_free is None or free_b < min_free:
            min_free = free_b
        if v_need_raw > 0:
            v_req = int(v_need_raw * (1.0 + float(space_margin_ratio))) + int(space_margin_bytes)
            if free_b < v_req:
                return _fail_plan(
                    "insufficient_space",
                    f"need {format_bytes(v_req)}, free {format_bytes(free_b)}",
                    {"needed_bytes": v_req, "free_bytes": free_b, "volume": vkey},
                    target_root=raw_target,
                    items=planned,
                )

    return {
        "ok": True,
        "error_code": "",
        "error_detail": "",
        "error_extra": {},
        "target_root": _norm_abs(raw_target),
        "total_files": sum(int(it.get("file_count") or 0) for it in planned),
        "total_bytes": total_all,
        "required_bytes": required_all,
        "free_bytes": int(min_free or 0),
        "items": planned,
    }


def _rmtree_robust(path, retries=5, delay=0.25):
    """清除只读属性并带退避重试删除目录树；若仍被外部句柄占用返回 `(False, err)`。"""
    target = str(path or "")
    if not target or not os.path.exists(target):
        return True, ""

    def _on_exc(func, fpath, _exc):
        try:
            os.chmod(fpath, stat.S_IWRITE | stat.S_IREAD)
            func(fpath)
        except OSError:
            pass

    last_err = ""
    for attempt in range(max(1, int(retries))):
        try:
            if sys.version_info >= (3, 12):
                shutil.rmtree(target, onexc=_on_exc)
            else:
                shutil.rmtree(target, onerror=_on_exc)
            if not os.path.exists(target):
                return True, ""
        except OSError as exc:
            last_err = str(exc)
        if attempt + 1 < retries:
            time.sleep(delay)
    return (not os.path.exists(target)), last_err


def _verify_source_unchanged(item):
    """TOCTOU 复核：确认源目录在拷贝期间未被增删文件或改写体积。"""
    if item["is_empty"] and not item["src_exists"]:
        return
    cur_files, _cur_dirs, _cur_bytes = _scan_source_tree(item["src"])
    expected_map = {rel: sz for rel, sz, _a, _m in item["files"]}
    actual_map = {rel: sz for rel, sz, _a, _m in cur_files}
    if expected_map != actual_map:
        raise MigrationError("source_changed", f"source modified during migration: {item['src']}")


def _verify_stage_file_set(item):
    """核对暂存目录的文件清单与计划完全一致（不多不少）。"""
    stage = item["stage"]
    expected = {rel: sz for rel, sz, _a, _m in item["files"]}
    actual = {}
    for cur_root, _dirnames, filenames in os.walk(stage, topdown=True, followlinks=False):
        for fname in filenames:
            full_f = os.path.join(cur_root, fname)
            rel_f = os.path.relpath(full_f, stage).replace("\\", "/")
            actual[rel_f] = int(os.lstat(full_f).st_size)
    if expected != actual:
        raise MigrationError("verify_file_mismatch", f"staged file list mismatch in {stage}")


def execute_migration(
    plan,
    delete_source=True,
    cancel_event=None,
    progress_cb=None,
    before_commit_cb=None,
    commit_config_cb=None,
    after_commit_cb=None,
    on_abort_cb=None,
    chunk_size=DEFAULT_CHUNK_SIZE,
    _post_copy_hook=None,
):
    """执行已预检通过的迁移计划（两阶段流式拷贝 + 独立回读 SHA-256 校验 + 原子切换）。"""
    t0 = time.perf_counter()
    if not isinstance(plan, dict) or not plan.get("ok") or not plan.get("items"):
        return {
            "ok": False,
            "cancelled": False,
            "committed": False,
            "error_code": (plan or {}).get("error_code", "invalid_plan"),
            "error": (plan or {}).get("error_detail", "invalid migration plan"),
            "migrated": [],
            "cleanup_warnings": [],
            "elapsed_s": 0.0,
        }

    items = plan["items"]
    total_bytes = int(plan.get("total_bytes") or 0)
    total_files = sum(int(it.get("file_count") or 0) for it in items)
    csize = max(64 * 1024, int(chunk_size or DEFAULT_CHUNK_SIZE))

    last_emit = {"t": 0.0, "phase": ""}

    def _check_cancel():
        if cancel_event is not None and cancel_event.is_set():
            raise MigrationCancelled()

    def _emit(phase, pct, done_b=0, tot_b=0, cur_file="", kind="", phase_t0=None, force=False):
        if progress_cb is None:
            return
        now = time.perf_counter()
        if not force and phase == last_emit["phase"] and (now - last_emit["t"]) < 0.10:
            return
        last_emit["t"] = now
        last_emit["phase"] = phase
        speed_bps = 0.0
        eta_s = None
        if phase_t0 is not None and tot_b > 0:
            dt = max(0.001, now - phase_t0)
            if done_b > 0:
                speed_bps = done_b / dt
                rem_phase_s = max(0.0, (tot_b - done_b) / max(speed_bps, 1.0))
                if phase == "copy":
                    # 估算校验阶段约需拷贝耗时的 45%（顺序读通常快于边读边写）
                    eta_s = rem_phase_s + (tot_b / max(speed_bps, 1.0)) * 0.45
                else:
                    eta_s = rem_phase_s
        try:
            progress_cb({
                "phase": phase,
                "percent": max(0.0, min(100.0, float(pct))),
                "done_bytes": int(done_b),
                "total_bytes": int(tot_b),
                "speed_bps": float(speed_bps),
                "eta_s": eta_s,
                "current_file": cur_file,
                "kind": kind,
                "elapsed_s": max(0.0, now - t0),
            })
        except Exception:
            pass

    created_stages = []
    created_parents = []  # 仅记录本次新建的父容器目录，失败/取消时按逆序 rmdir 清空，绝不删原有目录
    promoted = []  # [(stage, dst, dst_existed_empty)]
    before_commit_ran = False
    committed = False
    expected_hashes = {}  # (kind, rel_posix) -> (sha256_hex, size)

    def _mkdirs_tracked(target_dir):
        p = Path(_norm_abs(target_dir))
        missing = []
        cur = p
        while not cur.exists():
            missing.append(str(cur))
            if cur.parent == cur:
                break
            cur = cur.parent
        for d in reversed(missing):
            os.mkdir(d)
            created_parents.append(d)

    def _cleanup_stages():
        for stg in reversed(created_stages):
            if os.path.exists(stg):
                _rmtree_robust(stg, retries=3, delay=0.1)
        for pdir in reversed(created_parents):
            try:
                if os.path.isdir(pdir):
                    os.rmdir(pdir)
            except OSError:
                pass

    def _rollback_promoted():
        for stg, dst, _was_empty in reversed(promoted):
            try:
                if os.path.exists(dst) and not os.path.exists(stg):
                    os.rename(dst, stg)
            except OSError:
                pass
        promoted.clear()

    try:
        _check_cancel()
        # 准备所有暂存目录
        for it in items:
            dst_parent = os.path.dirname(it["dst"])
            _mkdirs_tracked(dst_parent)
            stage = it["stage"]
            if os.path.exists(stage):
                ok_rm, err_rm = _rmtree_robust(stage, retries=3, delay=0.1)
                if not ok_rm:
                    raise MigrationError("stage_clean_failed", f"cannot clean stale staging dir {stage}: {err_rm}")
            os.makedirs(stage, exist_ok=True)
            created_stages.append(stage)

        # ---------- 阶段一：流式拷贝（0% -> 60%） ----------
        if total_bytes > 0 or total_files > 0:
            t_copy = time.perf_counter()
            copied_bytes = 0
            _emit("copy", 1.0, 0, total_bytes, "", items[0]["kind"], phase_t0=t_copy, force=True)

            for it in items:
                _check_cancel()
                src_root = it["src"]
                stage_root = it["stage"]
                kind = it["kind"]
                # 先建齐所有子目录（包含空子目录）
                for rel_d, _at, _mt in it["dirs"]:
                    os.makedirs(os.path.join(stage_root, rel_d.replace("/", os.sep)), exist_ok=True)

                for rel_f, exp_sz, at_ns, mt_ns in it["files"]:
                    _check_cancel()
                    src_f = os.path.join(src_root, rel_f.replace("/", os.sep))
                    dst_f = os.path.join(stage_root, rel_f.replace("/", os.sep))
                    os.makedirs(os.path.dirname(dst_f), exist_ok=True)
                    if is_reparse_point(src_f):
                        raise MigrationError("reparse_in_source", src_f)

                    h = hashlib.sha256()
                    written = 0
                    with open(src_f, "rb") as fin, open(dst_f, "wb") as fout:
                        while True:
                            _check_cancel()
                            buf = fin.read(csize)
                            if not buf:
                                break
                            fout.write(buf)
                            h.update(buf)
                            written += len(buf)
                            copied_bytes += len(buf)
                            pct = (copied_bytes / float(total_bytes) * 60.0) if total_bytes > 0 else 60.0
                            _emit("copy", pct, copied_bytes, total_bytes, rel_f, kind, phase_t0=t_copy)
                    if written != exp_sz:
                        raise MigrationError(
                            "source_changed",
                            f"file size changed during copy: {rel_f} ({written} != {exp_sz})",
                        )
                    try:
                        os.utime(dst_f, ns=(at_ns, mt_ns))
                    except OSError:
                        pass
                    expected_hashes[(kind, rel_f)] = (h.hexdigest(), written)

                # 自底向上还原目录 mtime_ns（确保 tokenizer 等子目录的 bench_cache 指纹保持一致）
                for rel_d, at_ns, mt_ns in sorted(it["dirs"], key=lambda x: x[0].count("/"), reverse=True):
                    try:
                        os.utime(os.path.join(stage_root, rel_d.replace("/", os.sep)), ns=(at_ns, mt_ns))
                    except OSError:
                        pass

            _emit("copy", 60.0, total_bytes, total_bytes, "", items[-1]["kind"], phase_t0=t_copy, force=True)

            if callable(_post_copy_hook):
                _post_copy_hook(plan)

            # ---------- 阶段二：独立回读 SHA-256 校验（60% -> 95%） ----------
            t_ver = time.perf_counter()
            verified_bytes = 0
            _emit("verify", 60.0, 0, total_bytes, "", items[0]["kind"], phase_t0=t_ver, force=True)

            for it in items:
                _check_cancel()
                _verify_stage_file_set(it)
                _verify_source_unchanged(it)
                stage_root = it["stage"]
                kind = it["kind"]
                for rel_f, exp_sz, _at, _mt in it["files"]:
                    _check_cancel()
                    dst_f = os.path.join(stage_root, rel_f.replace("/", os.sep))
                    exp_hex, exp_written = expected_hashes[(kind, rel_f)]
                    h2 = hashlib.sha256()
                    read_b = 0
                    with open(dst_f, "rb") as fv:
                        while True:
                            _check_cancel()
                            buf = fv.read(csize)
                            if not buf:
                                break
                            h2.update(buf)
                            read_b += len(buf)
                            verified_bytes += len(buf)
                            pct = 60.0 + ((verified_bytes / float(total_bytes)) * 35.0 if total_bytes > 0 else 35.0)
                            _emit("verify", pct, verified_bytes, total_bytes, rel_f, kind, phase_t0=t_ver)
                    if read_b != exp_written or h2.hexdigest() != exp_hex:
                        raise MigrationError(
                            "verify_hash_mismatch",
                            f"SHA-256 mismatch for {rel_f}",
                        )

            _emit("verify", 95.0, total_bytes, total_bytes, "", items[-1]["kind"], phase_t0=t_ver, force=True)

        # ---------- 阶段三：原子切换与落盘（95% -> 100%，不可逆点前最后一次检查取消） ----------
        _check_cancel()
        _emit("commit", 96.0, total_bytes, total_bytes, "", "", force=True)

        if callable(before_commit_cb):
            before_commit_ran = True
            before_commit_cb()

        for it in items:
            stage = it["stage"]
            dst = it["dst"]
            existed_empty = False
            if os.path.exists(dst):
                if not os.path.isdir(dst):
                    raise MigrationError("target_not_empty", dst)
                with os.scandir(dst) as sit:
                    if next(sit, None) is not None:
                        raise MigrationError("target_not_empty", dst)
                os.rmdir(dst)
                existed_empty = True
            os.rename(stage, dst)
            promoted.append((stage, dst, existed_empty))

        if callable(commit_config_cb):
            commit_config_cb(plan)

        committed = True

    except MigrationCancelled:
        _rollback_promoted()
        _cleanup_stages()
        if before_commit_ran and callable(on_abort_cb):
            try:
                on_abort_cb()
            except Exception:
                pass
        return {
            "ok": False,
            "cancelled": True,
            "committed": False,
            "error_code": "cancelled",
            "error": "cancelled",
            "migrated": [],
            "cleanup_warnings": [],
            "elapsed_s": round(time.perf_counter() - t0, 2),
        }
    except MigrationError as exc:
        _rollback_promoted()
        _cleanup_stages()
        if before_commit_ran and callable(on_abort_cb):
            try:
                on_abort_cb()
            except Exception:
                pass
        return {
            "ok": False,
            "cancelled": False,
            "committed": False,
            "error_code": exc.code,
            "error": exc.detail,
            "migrated": [],
            "cleanup_warnings": [],
            "elapsed_s": round(time.perf_counter() - t0, 2),
        }
    except Exception as exc:
        _rollback_promoted()
        _cleanup_stages()
        if before_commit_ran and callable(on_abort_cb):
            try:
                on_abort_cb()
            except Exception:
                pass
        return {
            "ok": False,
            "cancelled": False,
            "committed": False,
            "error_code": "io_error",
            "error": str(exc),
            "migrated": [],
            "cleanup_warnings": [],
            "elapsed_s": round(time.perf_counter() - t0, 2),
        }

    # ---------- 阶段四：可选源目录清理 + 运行时热重载（已提交，失败仅记告警不回滚） ----------
    cleanup_warnings = []
    if delete_source:
        _emit("cleanup", 98.0, total_bytes, total_bytes, "", "", force=True)
        for it in items:
            src = it["src"]
            if it["src_exists"] and os.path.isdir(src):
                ok_rm, err_rm = _rmtree_robust(src, retries=5, delay=0.25)
                if not ok_rm:
                    cleanup_warnings.append({
                        "kind": it["kind"],
                        "src": src,
                        "error": err_rm or "locked",
                    })

    if callable(after_commit_cb):
        try:
            after_commit_cb(plan)
        except Exception:
            pass

    _emit("done", 100.0, total_bytes, total_bytes, "", "", force=True)
    return {
        "ok": True,
        "cancelled": False,
        "committed": True,
        "error_code": "",
        "error": "",
        "migrated": [
            {
                "kind": it["kind"],
                "src": it["src"],
                "dst": it["dst"],
                "files": it["file_count"],
                "bytes": it["total_bytes"],
            }
            for it in items
        ],
        "cleanup_warnings": cleanup_warnings,
        "elapsed_s": round(time.perf_counter() - t0, 2),
    }


def _rewrite_if_inside(raw_val, old_root, new_root, base_dir="", root_alias=""):
    """仅当配置值规范解析后确实位于 `old_root` 内部时，改写为 `new_root` 下对应路径；外部路径（含外部相对路径）原样不动。"""
    if not raw_val or not isinstance(raw_val, str):
        return None
    val = raw_val.strip()
    if not val:
        return None

    old_canon = _canonical_path(old_root)
    new_canon = _canonical_path(new_root)
    old_norm = os.path.normcase(old_canon)
    old_prefix = old_norm.rstrip("\\/") + os.sep

    candidates = []
    if os.path.isabs(val):
        candidates.append(_canonical_path(val))
    else:
        val_norm = os.path.normpath(val)
        parts = Path(val_norm).parts
        if root_alias and len(parts) >= 2 and parts[0].lower() == root_alias.lower():
            candidates.append(_canonical_path(os.path.join(old_canon, *parts[1:])))
        elif base_dir:
            # 对不带 root_alias 前缀的相对路径（如 resources/vad/ten-vad.onnx），仅当基于 base_dir 解析确实落入 old_root 内才改写
            candidates.append(_canonical_path(os.path.join(base_dir, val_norm)))

    for cand in candidates:
        cnorm = os.path.normcase(cand)
        if cnorm == old_norm:
            return new_canon
        if cnorm.startswith(old_prefix):
            rel = cand[len(old_prefix):]
            return os.path.normpath(os.path.join(new_canon, rel))
    return None


def build_migrated_config_patch(cfg, migrated_items, base_dir=""):
    """基于已提交的迁移条目构造 `config.json` 补丁字典（外部无关路径绝不误改）。"""
    cur = cfg if isinstance(cfg, dict) else {}
    patch = {}
    for it in (migrated_items or ()):
        kind = it.get("kind")
        old_root = it.get("src", "")
        new_root = it.get("dst", "")
        if kind == "asr":
            patch["asr_models_dir"] = _norm_abs(new_root)
            for key in ("model_dir", "punct_model_dir", "vad_model_path"):
                rewritten = _rewrite_if_inside(
                    cur.get(key), old_root, new_root, base_dir=base_dir, root_alias="asr-modules"
                )
                if rewritten is not None:
                    patch[key] = rewritten
        elif kind == "llm":
            patch["llm_models_dir"] = _norm_abs(new_root)
            for key in ("semantic_model_path", "semantic_server_path"):
                rewritten = _rewrite_if_inside(
                    cur.get(key), old_root, new_root, base_dir=base_dir, root_alias="llm-modules"
                )
                if rewritten is not None:
                    patch[key] = rewritten
    return patch
