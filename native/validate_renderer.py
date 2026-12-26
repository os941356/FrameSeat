"""Exercise the production P010 shaders and DXGI swap chain on the current Windows GPU.

python native/validate_renderer.py [--seconds 120] [--json path] [--pattern path.p010]
Window is private and hidden. Results do not prove scanout or optical display accuracy.
"""
import argparse
import ctypes as ct
from ctypes import wintypes as wt
import json
from pathlib import Path
import sys
import time

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from hdr_renderer import Renderer


def window():
    user = ct.WinDLL("user32", use_last_error=True)
    user.CreateWindowExW.argtypes = [wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD,
                                     ct.c_int, ct.c_int, ct.c_int, ct.c_int, wt.HWND,
                                     wt.HMENU, wt.HINSTANCE, ct.c_void_p]
    user.CreateWindowExW.restype = wt.HWND
    user.DestroyWindow.argtypes = [wt.HWND]
    hwnd = user.CreateWindowExW(0, "STATIC", "GC553 HDR numerical test", 0x80000000,
                                10,10,2560,1440,None,None,None,None)
    if not hwnd:
        raise ct.WinError(ct.get_last_error())
    return user, hwnd


def decode_pq(p):
    p = np.clip(p,0,1) ** (1/78.84375)
    return (np.maximum(p-.8359375,0)/(18.8515625-18.6875*p)) ** (1/.1593017578125)


def encode_pq(nits):
    p=(np.asarray(nits)/10000)**.1593017578125
    return ((.8359375+18.8515625*p)/(1+18.6875*p))**78.84375


def sdr(rgb_pq):
    light=decode_pq(rgb_pq)*100
    light=light/(1+np.dot(light,[.2627,.678,.0593]))
    channels=np.clip(np.array([[1.660491,-.587641,-.072850],[-.124550,1.132900,-.008349],
                               [-.018151,-.100579,1.118730]])@light,0,1)
    return np.where(channels<=.0031308,12.92*channels,1.055*channels**(1/2.4)-.055)


def pattern(full):
    # Unpadded transport width is 1024. Extra words deliberately test padded, unequal strides.
    y=np.zeros((128,1040),np.uint16)
    uv=np.full((64,1056),512<<6,np.uint16)
    low,span,chroma_scale=(0,1023,1023) if full else (64,876,896)
    x=np.arange(1024)
    y[:64,:1024]=np.uint16(np.rint(low+span*x/1023))<<6
    cases=[]
    for i in [0,1,2,3,6,12,20,37,64,128,256,512,768,1023]:
        cases.append((i,16,f"ramp_{i}"))
    patches=[]
    for nits in [0,.005,.1,1,10,100,203,400,1000,4000,10000]:
        patches.append((f"{nits}_nits",np.full(3,encode_pq(nits))))
    for name,nits in [("red",[400,1,1]),("green",[1,400,1]),("blue",[1,1,400]),
                      ("orange",[700,110,10]),("cyan",[1,400,400])]:
        patches.append((name,encode_pq(nits)))
    for i,(name,rgb) in enumerate(patches):
        l=np.dot(rgb,[.2627,.678,.0593])
        start=i*64; y[64:,start:start+64]=int(round(low+span*l))<<6
        uv[32:,start:start+64:2]=int(round(512+(rgb[2]-l)/1.8814*chroma_scale))<<6
        uv[32:,start+1:start+64:2]=int(round(512+(rgb[0]-l)/1.4746*chroma_scale))<<6
        cases.append((start+32,100,name))
    return y,uv,cases


def expected(y,uv,x,row,full):
    code=float(y[row,x]>>6)
    l=(code-(0 if full else 64))/(1023 if full else 876)
    cb,cr=((uv[row//2,x//2*2:x//2*2+2].astype(float)/64)-512)/(1023 if full else 896)
    return np.clip([l+1.4746*cr,l-.1645531*cb-.5713531*cr,l+1.8814*cb],0,1)


def upload(r,y,uv,width,height,full=False):
    r.upload(y.ctypes.data,y.strides[0],uv.ctypes.data,uv.strides[0],width,height,full)


def check_siting(r, mode):
    w, h = 1024, 128
    y = np.full((h,w), 460 << 6, np.uint16)
    uv = np.full((h//2,w), 440 << 6, np.uint16)
    uv[32:,512::2] = 600 << 6
    uv[32:,513::2] = 570 << 6

    def edge_mix(x, row, component, flags):
        shift_x = .5 if flags & 4 else 0
        shift_y = .5 if flags & 2 else 0
        if component and not flags & 1:
            shift_y -= 1
        u = (x + .5 + shift_x) / 2 - .5
        v = (row + .5 + shift_y) / 2 - .5
        # Independent bilinear reference for the two-dimensional quadrant edge.
        return np.clip(u-255,0,1)*np.clip(v-31,0,1)

    errors = {}
    prior = None
    for flags in (1,5,3,7,6,0):
        r.set_chroma_siting(flags)
        upload(r,y,uv,w,h)
        source = flags or 5
        samples = [(1,source)] if prior is None else [(0,prior),(1,source)]
        max_error = 0
        for t,placement in samples:
            for row in range(62,67):
                for x in range(510,515):
                    cb = (440+160*edge_mix(x,row,0,placement)-512)/896
                    cr = (440+130*edge_mix(x,row,1,placement)-512)/896
                    luma = (460-64)/876
                    rgb = np.clip([luma+1.4746*cr, luma-.1645531*cb-.5713531*cr, luma+1.8814*cb], 0,1)
                    reference = np.rint(1023*(sdr(rgb) if mode == "sdr" else rgb))
                    actual = r.read_test_pixel(t,x,row)
                    max_error = max(max_error,int(max(abs(actual-reference))))
        errors[str(flags)] = {"pixels":len(samples)*25, "max_rgb10_error":max_error}
        prior = source
    return errors


def check_pixels(hwnd,save_pattern):
    modes={}
    for mode in ["native","sdr"]:
        try:
            r=Renderer(hwnd,1024,128,mode)
        except RuntimeError as exc:
            if mode=="native" and "requires Windows HDR" in str(exc):
                modes[mode]={"status":"Blocked","reason":str(exc)}
                continue
            raise
        try:
            result={"state":r.output_state,"display":r.display_info,"samples":[]}
            modes[mode]=result
            for full in [False,True]:
                y,uv,cases=pattern(full)
                if save_pattern and not full and mode=="sdr":
                    Path(save_pattern).write_bytes(y[:,:1024].tobytes()+uv[:,:1024].tobytes())
                upload(r,y,uv,1024,128,full)
                for x,row,name in cases:
                    rgb=expected(y,uv,x,row,full)
                    ref=np.rint(1023*(sdr(rgb) if mode=="sdr" else rgb)).astype(int)
                    actual=r.read_test_pixel(1,x,row)
                    result["samples"].append(dict(name=name,full=full,expected=ref.tolist(),actual=actual,
                                                  error=int(max(abs(ref-actual)))))
                # Only the upper part moves; the lower half is a persistent HDR HUD.
                # At every arbitrary step its near-black, highlights, and colors must stay stable.
                second=y.copy(); second[:48,:1024]=np.roll(y[:48,:1024],16,axis=1)
                upload(r,second,uv,1024,128,full)
                for t in [.25,.5,.75]:
                    for x,row,name in cases:
                        if row!=100:continue
                        rgb=expected(y,uv,x,row,full)
                        ref=np.rint(1023*(sdr(rgb) if mode=="sdr" else rgb)).astype(int)
                        actual=r.read_test_pixel(t,x,row)
                        result["samples"].append(dict(name="static_"+name,t=t,full=full,
                                                      expected=ref.tolist(),actual=actual,error=int(max(abs(ref-actual)))))
            result["max_rgb10_error"]=max(s["error"] for s in result["samples"])
            result["chroma_edges"]=check_siting(r,mode)
            result["max_rgb10_error"]=max(result["max_rgb10_error"],
                                          *(e["max_rgb10_error"] for e in result["chroma_edges"].values()))
            result["status"]="PASS" if result["max_rgb10_error"]<=2 else "Failed"
        finally:
            r.close()
    return modes


def exercise(hwnd,seconds):
    r=Renderer(hwnd,2560,1440,"auto")
    try:
        w,h=2560,1440
        y=np.full((h,w),128<<6,dtype=np.uint16)
        uv=np.full((h//2,w),512<<6,dtype=np.uint16)
        times=[]; started=time.monotonic(); frames=0; accepted=0
        last_serial=0; mode=""; i=0
        while time.monotonic()-started<seconds:
            if frames%300==0:
                i+=1; mode="sdr" if i%2==0 else "auto"
                r.set_mode(mode); r.set_history(i%3!=0); r.resize(w if i%2==0 else w-2,h)
            x=2*(frames%500)
            y[200:240,x:x+60]=((frames%700)+64)<<6
            upload(r,y,uv,w,h)
            for t in ([.25,.5,.75,1] if i%3!=0 and frames%300 else [1]):
                accepted+=int(r.draw(t))
                serial,ms,_,_=r.gpu_timing
                if serial!=last_serial:
                    last_serial=serial;times.append(ms)
                time.sleep(.002)
            frames+=1
        return {"seconds":round(time.monotonic()-started,2),"uploads":frames,"dxgi_present_submissions":accepted,
                "mode_switches":i,"gpu_draw_ms_p50_p95_p99":np.percentile(times,[50,95,99]).tolist() if times else [],
                "scope":"Synthetic stress only, alternates resolutions / modes; hidden HWND, no scanout claim"}
    finally:
        r.close()


def check_displays():
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication, QWidget
    app=QApplication.instance() or QApplication([])
    results=[]
    for screen in app.screens():
        host=QWidget()
        host.setScreen(screen)
        center=screen.geometry().center()
        host.setGeometry(center.x()-100,center.y()-60,200,120)
        child=QWidget(host)
        child.setAttribute(Qt.WA_NativeWindow)
        child.setGeometry(0,0,200,120)
        host.winId()
        # Qt applies native geometry when platform surface is shown. Keep the quiet
        # test window behind all other windows and prevent stealing input focus.
        host.setWindowFlags(Qt.Tool|Qt.FramelessWindowHint|Qt.WindowStaysOnBottomHint|
                            Qt.WindowDoesNotAcceptFocus)
        host.setAttribute(Qt.WA_ShowWithoutActivating)
        host.show()
        app.processEvents()
        try:
            r=Renderer(int(child.winId()),200,120,"auto")
            try:
                row=dict(qt_name=screen.name(),qt_model=screen.model(),backend=r.display_info,auto=r.output_state)
                try:
                    r.set_mode("native")
                    row["explicit_native"]=r.output_state
                except RuntimeError as exc:
                    row["explicit_native"]=str(exc)
                results.append(row)
            finally:
                r.close()
        finally:
            host.close()
            app.processEvents()
    return results


def main():
    ap=argparse.ArgumentParser()
    ap.add_argument("--seconds",type=float,default=0)
    ap.add_argument("--json")
    ap.add_argument("--pattern",help="write 1024x128 P010 LE PQ/2020 limited reference pattern")
    ap.add_argument("--displays",action="store_true",help="test a real Qt child HWND on each display")
    args=ap.parse_args()
    user,hwnd=window()
    try:
        results={"pixels":check_pixels(hwnd,args.pattern)}
        if args.seconds>0:
            results["stress"]=exercise(hwnd,args.seconds)
        if args.displays:
            results["displays"]=check_displays()
    finally:
        user.DestroyWindow(hwnd)
    if args.json:
        Path(args.json).write_text(json.dumps(results,indent=2),encoding="utf-8")
    print(json.dumps({k:{a:b for a,b in v.items() if a!="samples"} for k,v in results["pixels"].items()},indent=2))
    if "stress" in results:print(results["stress"])
    if "displays" in results:print(json.dumps(results["displays"],indent=2))
    return int(any(v.get("status")=="Failed" for v in results["pixels"].values()))


if __name__=="__main__":
    raise SystemExit(main())
