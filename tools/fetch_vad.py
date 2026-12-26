# -*- coding: utf-8 -*-
"""获取并强校验内置神经 VAD 模型（resources/vad/silero_vad.onnx）。

规则：
  - 若目标文件已存在且字节数 + SHA-256 完全匹配，直接跳过下载（幂等、离线可用）；
  - 否则按候选镜像顺序下载到临时文件，逐字节校验体积与 SHA-256，校验通过后原子替换；
  - 任意来源校验失败立即删除临时文件并 fail-closed 返回非零退出码，绝不留存损坏文件。
"""
import hashlib
import os
import sys
import urllib.request
from pathlib import Path

SILERO_VAD_FILENAME = "silero_vad.onnx"
SILERO_VAD_BYTES = 1807522
SILERO_VAD_SHA256 = "a35ebf52fd3ce5f1469b2a36158dba761bc47b973ea3382b3186ca15b1f5af28"

# 所有源必须产出完全一致的 SHA-256 资产，否则拒绝落盘
SILERO_VAD_URLS = (
    "https://huggingface.co/csukuangfj/vad/resolve/fba88cd2e921609e7675c3aaf51e0b9b295da4bc/silero_vad.onnx",
    "https://hf-mirror.com/csukuangfj/vad/resolve/fba88cd2e921609e7675c3aaf51e0b9b295da4bc/silero_vad.onnx",
    "https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/silero_vad.onnx",
)

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_TARGET = REPO_ROOT / "resources" / "vad" / SILERO_VAD_FILENAME


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest().lower()


def verify_silero_vad(path: Path) -> tuple[bool, str]:
    if not path.is_file():
        return False, "missing"
    size = path.stat().st_size
    if size != SILERO_VAD_BYTES:
        return False, f"size mismatch ({size} != {SILERO_VAD_BYTES})"
    digest = sha256_file(path)
    if digest != SILERO_VAD_SHA256:
        return False, f"sha256 mismatch ({digest[:16]}... != {SILERO_VAD_SHA256[:16]}...)"
    return True, "ok"


def _download_to(url: str, dest: Path, timeout: float = 45.0) -> None:
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "local-speak2text-fetch-vad/1.0"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        with open(dest, "wb") as out:
            while True:
                buf = resp.read(65536)
                if not buf:
                    break
                out.write(buf)


def ensure_silero_vad(target: Path = DEFAULT_TARGET, urls=SILERO_VAD_URLS) -> Path:
    ok, reason = verify_silero_vad(target)
    if ok:
        print(f"[VAD] verified existing {target} ({SILERO_VAD_BYTES} bytes, sha256={SILERO_VAD_SHA256[:12]}...)")
        return target

    if target.exists():
        print(f"[VAD] existing file invalid ({reason}), re-fetching: {target}")

    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.with_suffix(target.suffix + ".tmp")
    errors = []
    for url in urls:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
            print(f"[VAD] downloading {url} ...")
            _download_to(url, tmp_path)
            ok, reason = verify_silero_vad(tmp_path)
            if not ok:
                errors.append(f"{url}: {reason}")
                try:
                    tmp_path.unlink()
                except OSError:
                    pass
                continue
            os.replace(tmp_path, target)
            print(f"[VAD] saved & verified {target} ({SILERO_VAD_BYTES} bytes, sha256={SILERO_VAD_SHA256[:12]}...)")
            return target
        except Exception as exc:
            errors.append(f"{url}: {exc}")
            try:
                if tmp_path.exists():
                    tmp_path.unlink()
            except OSError:
                pass

    raise RuntimeError("failed to fetch verified silero_vad.onnx:\n  " + "\n  ".join(errors))


def main(argv=None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    target = Path(args[0]) if args else DEFAULT_TARGET
    try:
        ensure_silero_vad(target)
        return 0
    except Exception as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
