"""Bounded live-rate GPU stability exercise. No capture device, window, or game."""
import argparse
import ctypes as ct
import json

import time
from pathlib import Path

import numpy as np
class ProcessMemory(ct.Structure):
    _fields_=[("cb",ct.c_ulong),("page_faults",ct.c_ulong)]+[
        (name,ct.c_size_t) for name in ("peak_working_set","working_set","peak_paged_pool",
        "paged_pool","peak_nonpaged_pool","nonpaged_pool","pagefile","peak_pagefile","private")]
def private_mb():
    info=ProcessMemory()
    info.cb=ct.sizeof(info)
    if not ct.windll.psapi.GetProcessMemoryInfo(ct.c_void_p(-1),ct.byref(info),info.cb):
        raise ct.WinError()
    return info.private/2**20

from bench_motion import Gpu, diagnostic_library, frames, stats


def main():
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--seconds",type=int,default=180)
    ap.add_argument("--report",type=Path,required=True)
    args=ap.parse_args()
    if args.seconds<10: ap.error("use at least 10 seconds")
    args.report.parent.mkdir(parents=True,exist_ok=True)

    rows=[]
    with diagnostic_library() as lib:
        lib.gc_vram.argtypes=[ct.c_void_p]
        lib.gc_vram.restype=ct.c_ulonglong
        begin=time.monotonic()
        total=0
        i=0
        while time.monotonic()-begin<args.seconds-1:
            w,h=([(3840,2160),(2560,1440)])[i%2]
            rate=30 if i%2==0 else 60
            steps=[.25,.5,.75] if rate==30 else [.5]
            # Six short pans with fixed HUD and moving edges.
            source=[x<<6 for x in frames("hud",w,h,np.arange(6)/5)]
            mark=time.monotonic()
            gpu=Gpu(lib,w,h)
            init_s=time.monotonic()-mark
            now=time.monotonic()
            end=min(begin+args.seconds,now+30)
            due=now
            count=miss=0
            t=[]
            usage=[]
            while time.monotonic()<end:
                idx=count%len(source)
                check=count%120==0
                im,stamps=gpu.run(source[idx],source[(idx+1)%len(source)],steps,read=check)
                if check:
                    assert np.isfinite(im).all() and 63.8<=im.min()<=940 and im.max()<=940.2
                    usage.append({"n":count,"vram_mib":lib.gc_vram(gpu.ptr)/2**20,
                                  "private_mib":private_mb()})
                t.append(stamps.sum()); count+=1; total+=1
                due+=1/rate
                slack=due-time.monotonic()
                if slack>0: time.sleep(slack)
                else:
                    miss+=1
                    due=time.monotonic()
            gpu.close()
            rows.append({"resolution":[w,h],"source_hz":rate,"warps_per_pair":len(steps),
                         "pairs":count,"wall_seconds":time.monotonic()-now,
                         "shader_device_init_s":init_s,"gpu_pair_ms":stats(t),
                         "host_deadline_misses":miss,"memory_samples":usage})
            i+=1
    out={"wall_s":time.monotonic()-begin,"pairs":total,"epochs":rows,
         "note":"D3D11 device re-created every epoch. CPU upload of two 10-bit luma frames per pair. Periodic staging readbacks and query waits are diagnostic-only. No UV/PQ conversion or display Present in this exercise; OS scheduling or readbacks can miss host deadlines. Local VRAM is process usage from DXGIAdapter3; private memory is process private bytes."}
    args.report.write_text(json.dumps(out,indent=2),encoding="utf-8")
    print("epochs",len(rows),"pairs",total,"seconds",out["wall_s"])


if __name__=="__main__":
    main()
