"""Synthetic A/B motion tests. Does not access the capture device or screen.

python tests/bench_motion.py --report results/motion --iterations 30
Builds a tiny diagnostic DLL with the same D3D11 motion shader as the player.
Requires llvm-mingw build tools (see native build steps), OpenCV and NumPy.
Readback exists only in this harness to compare the generated image to truth.
"""
import argparse
import ctypes as ct
import json
import os
from pathlib import Path
import shutil
import sys
from types import SimpleNamespace
import subprocess
import tempfile
import time

from contextlib import contextmanager

import cv2
import numpy as np


ROOT = Path(__file__).resolve().parents[1]
PTR = ct.c_void_p


def build(tmpdir):
    cc = next((Path(os.environ["LOCALAPPDATA"]) / "gc553_preview" / "build-tools").glob(
        "llvm-mingw-*/bin/clang++.exe"), None) or shutil.which("clang++")
    if not cc:
        raise RuntimeError("llvm-mingw clang++ required")
    dll = Path(tmpdir) / "motion_probe.dll"
    subprocess.run([str(cc), "-std=c++17", "-O2", "-shared", "-static",
                    str(ROOT / "tests" / "motion_probe.cpp"), "-o", str(dll),
                    "-ld3d11", "-ldxgi", "-ld3dcompiler", "-ldxguid"], check=True)
    lib = ct.CDLL(str(dll))
    lib.gc_open.argtypes = [ct.c_uint, ct.c_uint]
    lib.gc_open.restype = PTR
    lib.gc_run.argtypes = [PTR, PTR, PTR, PTR, ct.c_int, PTR, PTR]
    lib.gc_close.argtypes = [PTR]
    lib.gc_err.restype = ct.c_char_p
    lib.gc_adapter.argtypes = [PTR]
    lib.gc_adapter.restype = ct.c_char_p
    return lib


@contextmanager
def diagnostic_library():
    from _ctypes import FreeLibrary
    with tempfile.TemporaryDirectory() as tmp:
        lib = build(tmp)
        try:
            yield lib
        finally:
            # The diagnostic process owns its DLL; all devices must be released
            # before this point. Windows will then allow the temp file removal.
            FreeLibrary(lib._handle)


class Gpu:
    def __init__(self, lib, w, h):
        self.lib = lib
        self.ptr = lib.gc_open(w, h)
        if not self.ptr:
            raise RuntimeError(lib.gc_err().decode())

    def run(self, a, b, steps, read=False):
        ticks = np.zeros(2, np.float64)
        dst = np.empty(a.shape, np.float32) if read else None
        steps = np.asarray(steps, np.float32)
        ok = self.lib.gc_run(self.ptr, a.ctypes.data, b.ctypes.data, steps.ctypes.data,
                             len(steps), dst.ctypes.data if read else None, ticks.ctypes.data)
        if not ok:
            raise RuntimeError(self.lib.gc_err().decode())
        return dst, ticks

    def close(self):
        if self.ptr:
            self.lib.gc_close(self.ptr)
            self.ptr = None


def frames(case, w, h, ts):
    # Code-space patches with exact known discrete frame positions. Values are
    # legal-range P010 Y. Motion probes work on PQ luma, not a tone-mapped image.
    rng = np.random.default_rng(553)
    noise = cv2.resize(rng.uniform(size=(max(h//12, 2), max(w//12, 2))).astype(np.float32),
                       (w, h), interpolation=cv2.INTER_CUBIC)
    bases = np.clip(100 + 440*noise, 64, 700).astype(np.float32)
    if case == "nearblack":
        bases = np.rint(64 + np.maximum(0, noise)*24)
    speed = {"static":0, "slow_pan":8, "fast_pan":48, "driving":24, "occlusion":16,
             "hud":32, "highlight":16, "nearblack":8, "cut":0}[case]
    out = []
    for t in ts:
        im = np.roll(bases, round(speed*t), axis=1).copy()
        if case == "driving":
            # Forward drive proxy: zoom + pan and a moving foreground vehicle.
            m = cv2.getRotationMatrix2D((w*.5, h*.5), 1.5*t, 1+.065*t)
            im = cv2.warpAffine(im, m, (w,h), borderMode=cv2.BORDER_REFLECT)
        if case in ("occlusion","driving","highlight"):
            x=int(w*.42 - 36*t)
            cv2.rectangle(im, (x, h//3), (x+w//8, 2*h//3), 900, -1)
            cv2.line(im, (x,h//3), (x+w//8,2*h//3), 680, 3)
        if case == "hud":
            cv2.rectangle(im, (45,h-74), (w//2,h-28), 92, -1)
            cv2.putText(im, "HUD  120  SUBTITLE", (53,h-44),
                        cv2.FONT_HERSHEY_SIMPLEX, .8, 920, 2)
        if case == "cut" and t>=1:
            im = 1000 - im
        out.append(np.rint(im).clip(64,940).astype(np.uint16))
    return out


class DIS:
    """Alternative same-input method: CPU quarter-size dense inverse search
    and full-resolution floating warps. CPU uploads/present excluded."""
    def __init__(self, a, b):
        self.a, self.b = a.astype(np.float32), b.astype(np.float32)
        h,w = a.shape
        def down(x):
            return (cv2.resize(x,(w//4,h//4),interpolation=cv2.INTER_AREA)/4).astype(np.uint8)
        aa,bb = down(self.a),down(self.b)
        engine = cv2.DISOpticalFlow_create(cv2.DISOPTICAL_FLOW_PRESET_FAST)
        self.f = cv2.resize(engine.calc(aa, bb, None), (w,h))*4
        self.r = cv2.resize(engine.calc(bb, aa, None), (w,h))*4
        self.grid = np.stack(np.meshgrid(np.arange(w,dtype=np.float32),
                                         np.arange(h,dtype=np.float32)), axis=-1)

    def at(self,t):
        f = cv2.remap(self.a, self.grid-t*self.f, None, cv2.INTER_LINEAR,
                      borderMode=cv2.BORDER_REPLICATE)
        r = cv2.remap(self.b, self.grid-(1-t)*self.r, None, cv2.INTER_LINEAR,
                      borderMode=cv2.BORDER_REPLICATE)
        return f*(1-t)+r*t


def classify_pair(a, b):
    # Exercise the actual scheduler gate on synthetic P010 planes, separately
    # from the raw field-quality benchmark (which always dispatches both frames).
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from frame_pacing import Cadence
    def make_frame(im):
        h, w = im.shape
        y = np.ascontiguousarray(im << 6)
        uv = np.full((h//2, w), 512 << 6, dtype=np.uint16)
        planes = [SimpleNamespace(buffer_ptr=p.ctypes.data, line_size=p.strides[0])
                  for p in (y, uv)]
        return SimpleNamespace(width=w, height=h, planes=planes, owners=(y, uv))
    detector=Cadence(30)
    detector.observe(make_frame(a),0.)
    return detector.observe(make_frame(b),1/30)


def stats(vals):
    return dict(zip(["p50","p95","p99"], map(float,np.percentile(vals,[50,95,99]))))


def main():
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--report",type=Path,required=True)
    ap.add_argument("--iterations",type=int,default=30)
    ap.add_argument("--quick", action="store_true")
    ns=ap.parse_args()
    if ns.iterations<1: ap.error("iterations must be positive")
    ns.report.mkdir(parents=True,exist_ok=True)
    with diagnostic_library() as lib:
        fg=Gpu(lib,640,360)
        report={"adapter":lib.gc_adapter(fg.ptr).decode(), "opencv":cv2.__version__,
                "metric":"MAE original PQ luma code (10-bit), 8px outer border excluded",
                "quality":{}, "timings":{}, "pair_decisions":{}}
        panel=[]
        for case in ("static","slow_pan","fast_pan","driving","occlusion","hud","highlight","nearblack","cut"):
            a,q,mid,z,b=frames(case,640,360,[0,.25,.5,.75,1])
            a16,b16=a<<6,b<<6
            report["pair_decisions"][case] = classify_pair(a,b)
            alternative=DIS(a,b)
            for t,truth in ((.25,q),(.5,mid),(.75,z)):
                got,_=fg.run(a16,b16,[t],read=True)
                alt=alternative.at(t)
                # Hard cuts must be gated by the scheduler, not scored as motion.
                def mae(x,y):
                    return float(np.abs(x.astype(np.float32)-y)[8:-8,8:-8].mean())
                key=f"{case}:{t}"
                report["quality"][key]={"d3d_motion":mae(got,truth),"dis_cpu":mae(alt,truth),
                                        "hold_A":mae(a,truth),"blend":mae(a*(1-t)+b*t,truth),
                                        "p95_abs_d3d":float(np.percentile(np.abs(got-truth)[8:-8,8:-8],95)),
                                        "mean_signed_d3d":float(np.mean((got-truth)[8:-8,8:-8])),
                                        "max_code":float(got.max()),"min_code":float(got.min())}
                if case=="static": assert mae(got,truth)<.001
                if case=="nearblack": assert got.min()>=63.9 and got.max()<100
                if case=="highlight": assert got.max()>899
                if case in ("slow_pan","fast_pan"):
                    assert mae(got,truth)<mae(a,truth), (case,t,report["quality"][key])
                if t==.5 and case!="cut":
                    def thumb(x):
                        return cv2.resize(np.uint8(np.clip((x.astype(float)-64)*255/876,0,255)),
                                          (240,135),interpolation=cv2.INTER_AREA)
                    row=np.hstack([thumb(j) for j in (a,truth,got,alt)])
                    cv2.putText(row,case,(3,128),cv2.FONT_HERSHEY_SIMPLEX,.45,255,1)
                    panel.append(row)
        fg.close()
        report["quality_note"]="cut rows intentionally show ungated shader; scheduler must bypass. Grayscale SDR PNG visualizes PQ codes for motion only; no evidence of display HDR."
        header=np.full((27,960),24,np.uint8)
        for i,label in enumerate(("Source A","Ground truth (t=0.5)","GPU block matching","CPU DIS")):
            cv2.putText(header,label,(i*240+5,19),cv2.FONT_HERSHEY_SIMPLEX,.46,240,1)
        cv2.imwrite(str(ns.report/"motion_examples.png"),np.vstack([header,*panel]))
        for w,h in ([(640,360)] if ns.quick else [(2560,1440),(3840,2160)]):
            a,b=frames("driving",w,h,[0,1]); a16,b16=a<<6,b<<6
            start=time.perf_counter();fg=Gpu(lib,w,h)
            warm=(time.perf_counter()-start)*1000
            for steps in ([.5],[.25,.5,.75]):
                fg.run(a16,b16,steps)
                vals=[]
                for _ in range(ns.iterations):
                    _,ticks=fg.run(a16,b16,steps)
                    vals.append(ticks.tolist())
                arr=np.array(vals)
                # Use same pair, same step list for the CPU DIS reference.
                alt_times=[]
                for _ in range(min(3,ns.iterations)):
                    t0=time.perf_counter();alternative=DIS(a,b)
                    for t in steps: alternative.at(t)
                    alt_times.append((time.perf_counter()-t0)*1000)
                report["timings"][f"{w}x{h}:{len(steps)+1}x"]={
                    "GPU_motion_ms":stats(arr[:,0]),"GPU_warps_ms":stats(arr[:,1]),
                    "GPU_pair_total_ms":stats(arr.sum(axis=1)),"CPU_DIS_pair_total_ms":stats(alt_times),
                    "raw_gpu_ms":vals,"raw_dis_ms":alt_times, "shader_device_init_ms":warm}
            fg.close()
        report["timing_note"]="D3D disjoint timestamp queries, uploads excluded. Shared pair field + 1/3 luma-only warps. No swapchain/PQ-to-display conversion, waits or capture in timing. CPU alternative wall time, no upload/composition. same synthetic pairs."
        (ns.report/"motion.json").write_text(json.dumps(report,indent=2),encoding="utf-8")
        print(json.dumps({k:{p:round(x["p95"],3) for p,x in v.items() if isinstance(x,dict)}
                          for k,v in report["timings"].items()},indent=2))


if __name__=="__main__":
    main()
