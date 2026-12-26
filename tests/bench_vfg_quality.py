"""Compare actual NVIDIA VFG output with known intermediate images (GPU readback only here)."""
import ctypes as ct
import json
from pathlib import Path
import sys

import cv2
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from bench_motion import frames
from hdr_renderer import Renderer
from native.validate_renderer import window


def read_output(sink, t):
    sink._generate(t)
    vfg = sink._vfg
    cuda = vfg.cuda
    resources = (ct.c_void_p * 1)(vfg.resources[2])
    from nvidia_vfg import checked
    checked(cuda.cudaGraphicsMapResources, 1, resources, vfg.stream)
    try:
        pointer, size = ct.c_void_p(), ct.c_size_t()
        checked(cuda.cudaGraphicsResourceGetMappedPointer, ct.byref(pointer), ct.byref(size), resources[0])
        w, h = vfg.size
        out = np.empty((h, w), np.uint32)
        copy = cuda.cudaMemcpyAsync
        copy.argtypes = [ct.c_void_p, ct.c_void_p, ct.c_size_t, ct.c_int, ct.c_void_p]
        checked(copy, out.ctypes.data, pointer, out.nbytes, 2, vfg.stream)
        checked(cuda.cudaStreamSynchronize, vfg.stream)
        return out
    finally:
        checked(cuda.cudaGraphicsUnmapResources, 1, resources, vfg.stream)


def main():
    folder = ROOT / "results/nvidia_vfg"
    folder.mkdir(exist_ok=True, parents=True)
    user, hwnd = window()
    report = {}
    rows = []
    try:
        for mode, quality in (("native", 2), ("native", 1), ("nv12", 2)):
            sink = Renderer(hwnd, 640, 360, mode)
            try:
                sink.set_vfg_quality(quality)
                for case in ("fast_pan", "driving", "occlusion", "hud", "nearblack"):
                    a, q, mid, z, b = frames(case, 640, 360, (0,.25,.5,.75,1))
                    for y in (a, b):
                        if mode == "nv12":
                            y = (y >> 2).astype(np.uint8)
                            uv = np.full((180,640), 128, np.uint8)
                        else:
                            y = y << 6
                            uv = np.full((180,640), 512 << 6, np.uint16)
                        sink.upload(y.ctypes.data, y.strides[0], uv.ctypes.data, uv.strides[0], 640, 360)
                    for t, truth in ((.25,q),(.5,mid),(.75,z)):
                        packed = read_output(sink, t)
                        rgb = np.stack([(packed >> shift) & 1023 for shift in (0,10,20)], axis=-1)
                        got = rgb.mean(axis=-1) * (876/1023) + 64
                        error = np.abs(got-truth)[8:-8,8:-8]
                        report[f"{mode}/{quality}/{case}/{t}"] = {
                            "mae_limited_10bit_luma":float(error.mean()), "p95":float(np.percentile(error,95))}
                        if case == "driving" and t == .5:
                            assert error.mean() < 15, (mode, quality, float(error.mean()))
                        if case == "fast_pan":
                            assert error.mean() < np.abs(a.astype(float)-truth)[8:-8,8:-8].mean()
                        if t == .5 and mode == "native" and quality == 2:
                            row = np.hstack([cv2.resize(im.astype(np.float32), (320,180))
                                             for im in (a, truth, got)])
                            rows.append(np.uint8(np.clip((row-64)*255/876, 0, 255)))
            finally:
                sink.close()
    finally:
        user.DestroyWindow(hwnd)
    (folder / "quality.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    cv2.imwrite(str(folder / "midpoints.png"), np.vstack(rows))


if __name__ == "__main__":
    main()
