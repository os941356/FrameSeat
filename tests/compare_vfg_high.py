"""Sample all three cached subframes from changing SDR/HDR inputs against native CUDA High."""
import json
import sys
import time
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from bench_motion import frames
from hdr_renderer import Renderer
from native.validate_renderer import window


def upload(sink, luma, mode):
    h, w = luma.shape
    if mode == 'nv12':
        y = (luma >> 2).astype(np.uint8)
        uv = np.tile(np.array([111, 155], np.uint8), (h//2, w//2))
    else:
        y = luma << 6
        uv = np.tile(np.array([444 << 6, 620 << 6], np.uint16), (h//2, w//2))
    sink.upload(y.ctypes.data, y.strides[0], uv.ctypes.data, uv.strides[0], w, h)


def run(mode, cached):
    user, hwnd = window()
    sink = Renderer(hwnd, 640, 360, mode)
    try:
        sink.set_vfg_quality(2, cached)
        rng = np.random.default_rng(553)
        xy = [(int(x), int(y)) for x, y in zip(rng.integers(8, 632, 128), rng.integers(8, 352, 128))]
        result = []
        for f, img in enumerate(frames('driving', 640, 360, [0, .25, .75, 1])):
            upload(sink, img, mode)
            if f == 0:
                continue
            if cached:
                until = time.monotonic() + 30
                while not sink.begin_four():
                    if sink.dml_fallback or time.monotonic() >= until:
                        raise RuntimeError(sink.dml_fallback or 'DML model did not initialize')
                    time.sleep(.002)
            for t in [.25, .5, .75]:
                if cached:
                    until = time.monotonic() + 2
                    while not sink._generate(t):
                        if time.monotonic() >= until:
                            raise RuntimeError('GPU subframe timed out')
                        time.sleep(.0005)
                result.append([sink.read_test_pixel(t, x, y) for x, y in xy])
        return np.array(result, dtype=float)
    finally:
        sink.close()
        user.DestroyWindow(hwnd)


if __name__ == '__main__':
    report = {}
    for mode in ('native', 'nv12'):
        reference = run(mode, False)
        accelerated = run(mode, True)
        delta = np.abs(reference - accelerated)
        report[mode] = dict(points_per_time=128, pairs=3, fractions=[.25,.5,.75],
                            mae_rgb10=float(delta.mean()), p99_rgb10=float(np.percentile(delta,99)),
                            max_rgb10=float(delta.max()))
        print(mode, report[mode], flush=True)
        assert delta.mean() < 3 and np.percentile(delta, 99) < 14
    folder = ROOT / 'results/nvidia_vfg/cached_high'
    folder.mkdir(parents=True, exist_ok=True)
    (folder/'cuda_comparison.json').write_text(json.dumps(report, indent=2), encoding='utf-8')
