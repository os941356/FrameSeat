"""Timed synthetic P010 -> production FramePacer -> production DXGI; no capture card.
Use --live to measure the same path with native MF samples. Select --source limited
only after independently identifying a PQ signal; this explicitly overrides metadata.
"""
import argparse
from collections import Counter
import csv
import json
from pathlib import Path
import sys
import threading
import time
from types import SimpleNamespace

import numpy as np

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from hdr_renderer import Renderer
from hdr_player import hdr_input
from nvidia_vfg import selected_model
from frame_pacing import FramePacer
from native.validate_renderer import window


def patterns(w,h):
    # Shared chroma, eight translated luma frames. P010 10-bit limited PQ.
    x=np.arange(w,dtype=np.int32)[None,:]
    y=np.arange(h,dtype=np.int32)[:,None]
    base=((x//11+y//19)%500+80).astype(np.uint16)<<6
    uv=np.full((h//2,w),512<<6,np.uint16)
    out=[]
    for i in range(8):
        a=np.roll(base,i*8,axis=1)
        out.append(SimpleNamespace(width=w,height=h,owner=(a,uv),
            planes=[SimpleNamespace(buffer_ptr=p.ctypes.data,line_size=p.strides[0]) for p in (a,uv)],
            color_trc=16,color_range=1,color_primaries=9,colorspace=9))
    return out


class Recorder:
    def __init__(self,renderer):
        self.renderer=renderer
        self.rows=[]
        self.start=time.perf_counter()
        self.timing=[]
        self.motion=[]
        self.serial=self.ms_serial=0
    def upload(self,*args):
        self.renderer.upload(*args)
    def begin_four(self):
        return self.renderer.begin_four()
    def prepare(self,t):
        self.renderer.prepare(t)
    def draw(self,t):
        start=time.perf_counter()
        result=self.renderer.draw(t)
        stop=time.perf_counter()
        self.rows.append((stop-self.start,t,int(result),(stop-start)*1000))
        serial,ms,mserial,motion=self.renderer.gpu_timing
        if serial!=self.serial:
            self.timing.append(ms)
        if mserial!=self.ms_serial:
            self.motion.append(motion)
        self.serial,self.ms_serial=serial,mserial
        return result


def run_case(hwnd,w,h,hz,target,unique,seconds,args):
    live=args.live
    sink=Renderer(hwnd,w,h,args.output)
    p=FramePacer(hz,target)
    sink.set_history(target!='off')
    quality, model_name = selected_model(target, args.quality)
    sink.set_vfg_quality(quality, quality == 2 and target in ('120', 'auto'))
    sink.set_telemetry(True)
    record=Recorder(sink)
    error=[]
    stop=threading.Event()
    lock=threading.Lock()
    latest=[]
    source_count=0
    mailbox_drop=0
    source_label=''
    fixtures=None if live else patterns(w,h)
    def publish(f,arrival,pts):
        nonlocal source_count,mailbox_drop
        with lock:
            source_count+=1
            mailbox_drop+=int(bool(latest))
            latest[:]=[(f,arrival,pts)]
    def produce():
        try:
            if live:
                from p010_capture import P010Capture
                with P010Capture('Live Gamer Ultra 2.1-Video',w,h,hz) as cap:
                    while not stop.is_set():
                        f=cap.read()
                        if f:
                            publish(f,f.arrival_seconds,f.timestamp_seconds)
            else:
                n=0
                origin=time.perf_counter()
                while not stop.is_set():
                    at=origin+n/hz
                    if stop.wait(max(0,at-time.perf_counter())):
                        return
                    publish(fixtures[(n*unique//hz)%8],time.perf_counter(),n/hz)
                    n+=1
        except Exception as exc:
            error.append(str(exc))
    thread=threading.Thread(target=produce)
    thread.start()
    start=time.perf_counter()
    try:
        while time.perf_counter()-start<seconds and not error:
            with lock:
                item=latest.pop() if latest else None
            if item:
                f,arrival,pts=item
                full,source_label=hdr_input(f,args.source)
                sink.set_chroma_siting(getattr(f,'chroma_siting',0))
                p.push(record,f,arrival,pts,full)
            p.poll(record,time.perf_counter())
            time.sleep(.0005)
    except Exception as exc:
        error.append(str(exc))
    finally:
        stop.set()
        thread.join(5)
        state=sink.output_state
        display=sink.display_info
        sink.close()
    duration=time.perf_counter()-start
    label=f'{w}x{h}_{hz}_{unique}_{target}'
    rows=record.rows
    with (args.dir/(label+'.csv')).open('w',newline='') as fp:
        writer=csv.writer(fp); writer.writerow(['time_s','pair_fraction','submit_accepted','draw_call_ms']);writer.writerows(rows)
    def pct(vals):
        return np.round(np.percentile(vals,[50,95,99]),3).tolist() if len(vals) else []
    return dict(case=label,scope='live capture' if live else 'synthetic',duration=duration,
                issue=error,source_label=source_label,output=state,display=display,vfg_model=model_name,
                effective=p.effective,fallback=p.reason,mailbox_drop=mailbox_drop,counts=dict(p.count),
                capture_fps=source_count/duration,submitted_fps=p.count['present']/duration,
                generated_fps=p.count['generated']/duration,queue_max=p.max_queue,
                software_latency_ms=pct(p.latency),frame_interval_ms=pct(p.frame_time),
                gpu_draw_ms=pct(record.timing),motion_plus_first_warp_ms=pct(record.motion),
                recent_latency_samples_ms=list(p.latency), recent_interval_samples_ms=list(p.frame_time),
                latency_scope='callback (synthetic delivery when simulated) to accepted Present submission; generated timestamps interpolated')


def main():
    ap=argparse.ArgumentParser()
    ap.add_argument('--seconds',type=float,default=10)
    ap.add_argument('--dir',type=Path,default=ROOT/'results'/'player')
    ap.add_argument('--live',action='store_true')
    ap.add_argument('--quality',choices=['recommended','low','medium','high'],default='recommended')
    ap.add_argument('--output',choices=['auto','native','sdr'],default='auto')
    ap.add_argument('--source',choices=['auto','limited','full'],default='auto')
    args=ap.parse_args()
    args.dir.mkdir(parents=True,exist_ok=True)
    user,hwnd=window()
    rows=[]
    try:
        for w,h,hz,target,unique in [(2560,1440,60,'off',60),(2560,1440,60,'120',60),
               (3840,2160,30,'off',30),(3840,2160,30,'60',30),(3840,2160,30,'120',30),
               (2560,1440,60,'120',30)]:
            if args.live and unique!=hz: continue
            row=run_case(hwnd,w,h,hz,target,unique,args.seconds,args)
            rows.append(row)
            print(row['case'],round(row['submitted_fps'],2),row['issue'],flush=True)
            (args.dir/'matrix.json').write_text(json.dumps(rows,indent=2),encoding='utf-8')
    finally:
        user.DestroyWindow(hwnd)
    return int(any(r['issue'] for r in rows))
if __name__=='__main__':
    raise SystemExit(main())
