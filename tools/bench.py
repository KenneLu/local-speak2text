# -*- coding: utf-8 -*-
"""对比基准：同一 WAV 喂完整流水线（VAD+识别），对比改动前后的出字耗时。

用法: python tools/bench.py [wav路径] [标签]
默认定位仓库内 asr-modules/test_zh.wav，并通过独立临时目录隔离数据根，
不触碰用户真实 %LOCALAPPDATA%\\local-speak2text\\。
"""
import os
import sys
import tempfile
import threading
import time
import wave
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = ROOT / "src"
MODELS_DIR = ROOT / "asr-modules"


def _default_wav():
    preferred = MODELS_DIR / "test_zh.wav"
    if preferred.is_file():
        return preferred
    if MODELS_DIR.is_dir():
        wavs = sorted(MODELS_DIR.glob("*.wav"))
        if wavs:
            return wavs[0]
    return preferred


def run(wav_path, tag="baseline"):
    wav_file = Path(wav_path)
    if not wav_file.is_file():
        print(f"[ERROR] test wav not found: {wav_file}", file=sys.stderr)
        return 1

    with tempfile.TemporaryDirectory(prefix="l-s2t-bench-") as tmp_root:
        data_dir = Path(tmp_root) / "data"
        scratch_dir = Path(tmp_root) / "scratch"
        data_dir.mkdir(parents=True, exist_ok=True)
        scratch_dir.mkdir(parents=True, exist_ok=True)
        os.environ["LOCAL_SPEAK2TEXT_DATA_DIR"] = str(data_dir)
        os.environ["LOCAL_SPEAK2TEXT_SCRATCH_DIR"] = str(scratch_dir)
        if str(SRC_DIR) not in sys.path:
            sys.path.insert(0, str(SRC_DIR))

        import pipeline as P

        with wave.open(str(wav_file), "rb") as w:
            assert w.getnchannels() == 1 and w.getsampwidth() == 2, (
                f"expected 16-bit mono wav, got ch={w.getnchannels()} sw={w.getsampwidth()}"
            )
            assert w.getframerate() == P.SAMPLE_RATE, (
                f"expected {P.SAMPLE_RATE}Hz wav, got {w.getframerate()}Hz"
            )
            data = w.readframes(w.getnframes())
        samples = np.frombuffer(data, dtype=np.int16).astype(np.float32) / 32768.0

        finish_ev = threading.Event()
        events = []

        class Sink:
            def put(self, ev):
                events.append((time.perf_counter(), ev))
                inner = ev[2] if ev and ev[0] == "session" else ev
                if inner and inner[0] == "finish":
                    finish_ev.set()

        print(f"加载模型… ({tag})", flush=True)
        t0 = time.perf_counter()
        engine = P.AsrEngine()
        t_load = time.perf_counter() - t0

        pipe = P.Pipeline(engine, Sink())
        pipe.start("hold", use_audio=False)

        block = int(P.SAMPLE_RATE * 0.1)
        print(f"喂音频… ({wav_file.name})", flush=True)
        t_feed0 = time.perf_counter()
        for i in range(0, len(samples), block):
            pipe.add_samples(samples[i : i + block])
            time.sleep(0.02)
        feed_dur = time.perf_counter() - t_feed0

        time.sleep(0.3)
        t_release = time.perf_counter()
        pipe.finish()
        if not finish_ev.wait(timeout=120):
            print(f"[ERROR] [{tag}] pipeline finish timed out", file=sys.stderr)
            return 1
        t_done = time.perf_counter()

        commits = []
        for t, ev in events:
            inner = ev[2] if ev and ev[0] == "session" else ev
            if inner and inner[0] == "commit":
                commits.append((t, inner[2]))
        audio_sec = len(samples) / P.SAMPLE_RATE
        print(
            f"\n[{tag}] 模型={engine.model_type} | 加载 {t_load:.2f}s | 音频 {audio_sec:.2f}s | 喂入 {feed_dur:.2f}s",
            flush=True,
        )
        for t, txt in commits:
            print(f"  +{t - t_release:6.2f}s commit: {txt}", flush=True)
        print(
            f"[{tag}] 松手→全部出字: {t_done - t_release:.2f}s, 片段数 {len(commits)}",
            flush=True,
        )
    return 0


if __name__ == "__main__":
    wav_arg = sys.argv[1] if len(sys.argv) > 1 else _default_wav()
    tag_arg = sys.argv[2] if len(sys.argv) > 2 else "baseline"
    sys.exit(run(wav_arg, tag_arg))
