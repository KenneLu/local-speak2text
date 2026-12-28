# -*- coding: utf-8 -*-
"""离线语义整理纯 CPU / GPU 量化评测 CLI 入口（复用 `src/semantic_bench.py` 单一事实源）。

用法:
  python tools/bench_semantic.py --server <llama-server.exe> --model <model.gguf> [--threads 8] [--ngl 0] [--out-json <path>]
"""
import argparse
import json
from pathlib import Path
import sys

_SRC = str(Path(__file__).resolve().parents[1] / "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

import semantic_bench as sb  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--server", required=True)
    ap.add_argument("--model", required=True)
    ap.add_argument("--threads", type=int, default=8)
    ap.add_argument("--ngl", type=int, default=0)
    ap.add_argument("--out-json", default="")
    args = ap.parse_args()

    res = sb.eval_single_model(
        args.server,
        args.model,
        threads=args.threads,
        n_gpu_layers=args.ngl,
        verbose=True,
    )
    if args.out_json:
        p = Path(args.out_json)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"[SAVED] {p}", flush=True)
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
