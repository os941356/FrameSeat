"""
對真實 4K120 訊號分段量 MJPEG 管線，精準定位瓶頸：USB上游 / NVDEC解碼 / GPU→CPU下載。
無 GUI。開著 Apex（或任何 4K120 來源）後直接執行：  python bench_pipeline.py

新增的關鍵診斷：
  • demux-only：不解碼只解多工，單獨量「USB/卡」到底送不送得進 120 fps（送不進=程式無解）。
  • 逐呼叫計時：把 decode() 生成（demux+NVDEC+自動下載）與 to_ndarray() 取出分開計時。
  • 退回偵測：印出實際影格格式 —— nv12=NVDEC 真的在跑；yuvj*=cuvid 已退回單核軟解。
  • 緩衝實驗：@8M vs @2M，看縮緩衝降延遲會不會犧牲 fps。
"""
import re
import time
import subprocess
import av

W, H, FPS = 3840, 2160, 120
N       = 400     # 正式量測影格數
WARMUP  = 40      # 跳過開頭（開啟/快取/自動曝光抖動）


def find_device() -> str:
    """用 ffmpeg 列舉 dshow 視訊裝置，挑出擷取卡；失敗則回退預設名。"""
    default = "Live Gamer Ultra 2.1-Video"
    flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
    try:
        out = subprocess.run(
            ['ffmpeg', '-hide_banner', '-f', 'dshow',
             '-list_devices', 'true', '-i', 'dummy'],
            capture_output=True, encoding='utf-8', errors='replace',
            timeout=15, creationflags=flags,
        ).stderr or ''
    except Exception:
        return default
    names = re.findall(r'"([^"]+)"\s*\(video\)', out)
    for n in names:
        low = n.lower()
        if 'gc553' in low or 'live gamer' in low or ('avermedia' in low and 'virtual' not in low):
            return n
    return names[0] if names else default


NAME = find_device()


def opts(rtbuf: str):
    return {'vcodec': 'mjpeg', 'video_size': f'{W}x{H}', 'framerate': str(FPS),
            'rtbufsize': rtbuf, 'fflags': 'nobuffer', 'flags': 'low_delay'}


def pct(xs, q):
    if not xs:
        return 0.0
    s = sorted(xs)
    return s[min(len(s) - 1, int(q * len(s)))]


def jit(iv):
    return f'p50/p99/max 間隔 {pct(iv, .5):.1f}/{pct(iv, .99):.1f}/{(max(iv) if iv else 0):.1f} ms'


def demux_only(rtbuf='8M'):
    """只解多工（不解碼）：量 USB/卡 端真正送進來的影格率。"""
    label = 'demux-only (USB上游)'
    try:
        c = av.open(f'video={NAME}', format='dshow', options=opts(rtbuf))
    except Exception as e:
        print(f'  {label:30s} -> 開啟失敗: {e}', flush=True)
        return None
    s = c.streams.video[0]
    n = 0
    t0 = prev = None
    iv = []
    try:
        for pkt in c.demux(s):
            if not pkt.size:
                continue
            now = time.perf_counter()
            if prev is not None:
                iv.append((now - prev) * 1000)
            prev = now
            n += 1
            if n == WARMUP:
                t0 = time.perf_counter(); iv.clear()
            if n >= WARMUP + N:
                break
    except Exception as e:
        print(f'  {label:30s} -> 中斷: {e}', flush=True)
    finally:
        c.close()
    if t0 is None:
        print(f'  {label:30s} -> 影格不足（無訊號？確認 PS5 正在輸出 4K120）', flush=True)
        return None
    fps = N / (time.perf_counter() - t0)
    print(f'  {label:30s} -> {fps:6.1f} fps   {jit(iv)}', flush=True)
    time.sleep(0.5)
    return fps


def decode_run(label, use_gpu, do_extract, rtbuf='8M'):
    hw = None
    if use_gpu:
        hw = av.codec.hwaccel.HWAccel(device_type='cuda', allow_software_fallback=True)
    try:
        c = av.open(f'video={NAME}', format='dshow', options=opts(rtbuf), hwaccel=hw)
    except Exception as e:
        print(f'  {label:30s} -> 開啟失敗: {e}', flush=True)
        return None
    s = c.streams.video[0]
    n = 0
    t0 = prev = None
    iv = []
    t_gen = t_ext = 0.0
    fmt = '?'
    mark = time.perf_counter()
    try:
        for frame in c.decode(s):
            now = time.perf_counter(); t_gen += now - mark   # 生成此格：demux+解碼+(自動)下載
            fmt = frame.format.name
            if do_extract:
                t = time.perf_counter()
                buf = frame.to_ndarray()
                h, w = frame.height, frame.width
                if fmt == 'nv12':
                    _ = (buf[:h], buf[h:h + h // 2])
                elif fmt in ('yuvj420p', 'yuv420p'):
                    _ = (buf[:h],
                         buf[h:h + h // 4].reshape(h // 2, w // 2),
                         buf[h + h // 4:h + h // 2].reshape(h // 2, w // 2))
                # 其他色度（如 yuvj422p）只計 to_ndarray 成本，不切片
                t_ext += time.perf_counter() - t
            tick = time.perf_counter()
            if prev is not None:
                iv.append((tick - prev) * 1000)
            prev = tick
            n += 1
            if n == WARMUP:
                t0 = time.perf_counter(); iv.clear(); t_gen = t_ext = 0.0
            if n >= WARMUP + N:
                break
            mark = time.perf_counter()
    except Exception as e:
        print(f'  {label:30s} -> 中斷: {e}', flush=True)
    finally:
        c.close()
    if t0 is None:
        print(f'  {label:30s} -> 影格不足（無訊號 / 此模式開不起來）', flush=True)
        return None
    fps = N / (time.perf_counter() - t0)
    extra = f'  | 解碼+下載 {t_gen / N * 1000:.2f} ms/張'
    if do_extract:
        extra += f' + 取出 {t_ext / N * 1000:.2f} ms/張'
    print(f'  {label:30s} -> {fps:6.1f} fps   ({fmt}){extra}', flush=True)
    print(f'  {"":30s}    {jit(iv)}', flush=True)
    time.sleep(0.5)
    return fps, fmt


def main():
    print(f'=== MJPEG 4K{FPS} 管線分段量測   裝置「{NAME}」 ===', flush=True)
    print(f'(每段量 {N} 張，跳過開頭 {WARMUP} 張暖機。確認來源正在輸出 4K{FPS}。)\n', flush=True)

    print('[1] USB/卡 上游（只解多工，不解碼）', flush=True)
    f_demux = demux_only()

    print('\n[2] GPU(NVDEC) 解碼', flush=True)
    r_gpu   = decode_run('GPU 解碼（不取出）',      True, False)
    r_gpu_x = decode_run('GPU 解碼 + 取出/切片',    True, True)

    print('\n[3] 軟解對照（單執行緒上限）', flush=True)
    decode_run('軟解（不取出）',                    False, False)

    print('\n[4] 低延遲緩衝實驗', flush=True)
    r_gpu_2m = decode_run('GPU 解碼 + 取出 @rtbuf=2M', True, True, rtbuf='2M')

    # ── 自動判讀 ──
    print('\n=== 判讀 ===', flush=True)
    g    = r_gpu_x[0] if r_gpu_x else 0
    gfmt = r_gpu_x[1] if r_gpu_x else '?'
    ok   = FPS * 0.93

    if f_demux is not None and f_demux < ok:
        print(f'★ 瓶頸在【USB / 卡 上游】：只送進 {f_demux:.0f} fps（< {FPS}）。')
        print('  → 程式端無法解決。優先檢查：是否插在獨立 USB3.2 Gen2 控制器（非與其他裝置共享）、')
        print('    換高品質 USB 線、避開 hub；或這張卡 4K120 MJPEG 編碼本身就到頂。')
    elif gfmt and gfmt != 'nv12':
        print(f'★ GPU 解碼【退回了軟解】（格式={gfmt}，非 nv12）—— NVDEC 根本沒吃到這條流。')
        print('  → 多半是這張卡的 MJPEG 色度（很可能 4:2:2）mjpeg_cuvid 不支援。')
        print(f'    這代表你現在跑的其實是單核軟解 → 完美解釋 70~100 fps。')
        print('    修法：強制相容的解碼參數，或 4K 改走別的取得方式。')
    elif g < ok:
        print(f'★ 瓶頸在【GPU 解碼 + 下載】：上游送得進，但解到 CPU 只剩 {g:.0f} fps。')
        print('  看上面「解碼+下載」與「取出」哪個 ms/張 大：')
        print('   - 若「取出(to_ndarray)」大 → GPU→CPU 下載是兇手 → 零拷貝 CUDA-GL interop 直接砍掉它。')
        print('   - 若「解碼+下載」大而取出小 → 下載已併在 decode() 內，interop 一樣能省那一段。')
    else:
        print(f'★ 擷取/解碼管線可達 {g:.0f} fps（≈{FPS}）—— 解碼端沒問題。')
        print('  若實際遊玩仍只有 70~100，瓶頸在【顯示端】：vsync(swapInterval=1) + QOpenGLWidget')
        print('  合成延遲在丟幀。下一步調 swapInterval / 改直出視窗。')

    if r_gpu_x and r_gpu_2m:
        d = r_gpu_x[0] - r_gpu_2m[0]
        print(f'\n延遲：@8M={r_gpu_x[0]:.0f}  @2M={r_gpu_2m[0]:.0f} fps（差 {d:+.0f}）。')
        print('  若 2M 幾乎不掉 fps → 可安心縮緩衝，直接砍掉數十 ms 的囤積延遲。')


if __name__ == '__main__':
    main()
