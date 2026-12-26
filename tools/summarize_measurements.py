"""Recompute FrameSeat's published rates from the included logs (no hardware needed)."""
from pathlib import Path
import json
import re
from statistics import median

ROOT = Path(__file__).resolve().parents[1]


def load(relative):
    return json.loads((ROOT / relative).read_text(encoding="utf-8-sig"))


def summarize():
    for mode in ("1440nv", "4knv", "4kmj60", "4kmjgpu60", "4kmj"):
        log = load(f"evidence/sdr_current_{mode}.json")
        width, height, fps, path = log["requested"]
        stream = next(iter(log["stream_descriptions"]), None)
        desc = f"{stream['codec']}/{stream['pixel_format']}" if stream else "no stream"
        print(f"{width}x{height} {fps} {path} -> {desc} | "
              f"received {log['capture_fps']:.2f} fps, swaps {log['qt_swap_fps']:.2f}/s "
              f"({log['duration_s']:.1f} s)")
    data = load("results/nvidia_vfg/cached_high/live_high120.json")
    print(f"P010 4K HDR, VFG High | {len(data)} windows")
    for label, field in (("capture", "擷取"), ("generated", "生成"), ("repeated", "重送"),
                         ("submitted", "提交"), ("software p50 (ms)", r"軟體延遲 p50/95/99 \[")):
        values = []
        for window in data:
            match = re.search(field + r"\s*(\d+(?:\.\d+)?)", window["detail"])
            if not match:
                raise ValueError(f"Missing {label} at {window['time']}")
            values.append(float(match.group(1)))
        print(f"{label}: median {median(values):.2f} (range {min(values):.2f}-{max(values):.2f})")


if __name__ == "__main__":
    summarize()
