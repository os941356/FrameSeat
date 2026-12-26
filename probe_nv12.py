"""
4K NV12（無損）非列舉模式探測器。
dshow 列舉的模式表不全（4K120 MJPEG 當年沒列舉但可開）→ 直接逐檔請求、量實際交付。

跑法：PS5 確實輸出 4K120（隨便什麼畫面）、關掉 preview.py，然後：
    python probe_nv12.py

判讀每行：
  交付 ≈ 請求 且 p99≈p50          → 模式真可用、節奏乾淨（推薦）
  交付 ≈ 請求 但 p99≈2×p50        → 卡在抽幀湊數（120 來源跳幀）→ 會微頓，自行取捨
  交付明顯 < 請求 / 開啟被拒       → 此檔不可用
最後的 MJPEG@120 對照組用來分辨「驅動鎖 NV12 檔位」vs「PS5 根本沒在輸出 120」。
"""
import re
import time
import threading
import subprocess

import av
import av.logging

W, H = 3840, 2160
FRAME_BYTES = W * H * 3 // 2            # 4K NV12 一幀固定 12,441,600 bytes
CANDIDATES = [120, 110, 105, 100, 96, 90, 85, 80, 72, 60]   # 60=已知可用的對照組
WARM, N = 30, 240


def find_device() -> str:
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


def pct(xs, q):
    if not xs:
        return 0.0
    s = sorted(xs)
    return s[min(len(s) - 1, int(q * len(s)))]


def probe(fps: int, codec: str = 'nv12', w: int = W, h: int = H):
    """回傳 (狀態, 實測fps或None, p50, p99, mx, gbps)。codec: nv12/yuyv422/mjpeg 等。"""
    opts = {
        'video_size': f'{w}x{h}',
        'framerate':  str(fps),
        'rtbufsize':  '64M',              # 4K NV12 一幀 12.4MB，緩衝要裝得下幾幀
        'fflags':     'nobuffer',
        'flags':      'low_delay',
    }
    if codec == 'mjpeg':
        opts['vcodec'] = 'mjpeg'
    else:
        opts['pixel_format'] = codec

    with av.logging.Capture(local=True) as logs:
        try:
            c = av.open(f'video={NAME}', format='dshow', options=opts)
        except Exception as e:
            reason = ''
            for entry in reversed(logs):          # 撈 libav 的真正拒絕原因
                msg = str(entry[-1]) if isinstance(entry, tuple) else str(entry)
                if msg and 'dummy' not in msg:
                    reason = msg.strip()[:90]
                    break
            return (f'開啟被拒：{reason or e}', None, 0, 0, 0, 0)

    # 看門狗：模式被接受但不出資料時，強制關閉解套（cross-thread close 是最後手段）
    finished = threading.Event()
    deadline = max(8.0, (WARM + N) / fps + 5)

    def watchdog():
        if not finished.wait(deadline):
            try:
                c.close()
            except Exception:
                pass

    threading.Thread(target=watchdog, daemon=True).start()

    n = 0
    t0 = prev = None
    iv = []
    tot = 0
    status = 'OK'
    try:
        for pkt in c.demux(c.streams.video[0]):
            if not pkt.size:
                continue
            now = time.perf_counter()
            if prev is not None:
                iv.append((now - prev) * 1000)
            prev = now
            n += 1
            if n > WARM:
                tot += pkt.size
            if n == WARM:
                t0 = time.perf_counter()
                iv.clear()
            if n >= WARM + N:
                break
    except Exception:
        status = '中斷(逾時/無資料)' if not finished.is_set() else 'OK'
    finally:
        finished.set()
        try:
            c.close()
        except Exception:
            pass

    if t0 is None or n <= WARM:
        return (f'{status}：收到 {n} 幀，不足以量測', None, 0, 0, 0, 0)
    el = time.perf_counter() - t0
    real = (min(n, WARM + N) - WARM) / el
    gbps = tot * 8 / el / 1e9
    return (status, real, pct(iv, .5), pct(iv, .99), max(iv) if iv else 0, gbps)


def show(name, fps, res):
    status, real, p50, p99, mx, gbps = res
    if real is None:
        print(f'  {name:16s} -> {status}')
        return None
    clean = real >= fps * 0.97 and p99 <= p50 * 1.35
    judder = real >= fps * 0.97 and not clean
    tag = 'OK 乾淨' if clean else ('抽幀(會微頓)' if judder else '未達標')
    print(f'  {name:16s} -> 交付 {real:6.1f} fps   間隔p50/p99/max '
          f'{p50:5.1f}/{p99:5.1f}/{mx:5.1f} ms   {gbps:4.1f}Gbps  [{tag}]')
    return (fps, real, clean)


def main_nv12_4k():
    """原始 NV12 4K 掃描（已定案：>60 全被驅動拒絕）。要重驗就跑 --nv12。"""
    print(f'=== 4K NV12 非列舉模式探測   裝置「{NAME}」 ===\n')
    for fps in CANDIDATES:
        show(f'NV12 4K@{fps}', fps, probe(fps, 'nv12'))
        time.sleep(0.8)


def main():
    print(f'=== 未列舉模式全掃描   裝置「{NAME}」 ===')
    print('（前提：PS5 此刻輸出 4K120，例如 Apex 訓練場。約 1 分鐘。）\n')

    print('[0] 輸入時序驗證（MJPEG@120 能滿速 = 輸入確實 4K120）')
    mj = show('MJPEG 4K@120', 120, probe(120, 'mjpeg'))
    if not (mj and mj[1] and mj[1] > 110):
        print('\n>> 輸入不是 4K120（PS5 在選單/60fps 遊戲？）。後面的拒絕無法區分'
              '「驅動鎖檔」vs「輸入不符」，請開 Apex 訓練場後重跑。繼續掃但結果僅供參考…')
    time.sleep(0.8)

    # 頻寬內、有實用價值的未列舉組合
    matrix = [
        # (顯示名,              fps, 格式,      w,    h,   為什麼值得測)
        ('YUY2 4K@72',          72, 'yuyv422', 3840, 2160, '4:2:2、9.56G 擦線'),
        ('YUY2 4K@60',          60, 'yuyv422', 3840, 2160, '4:2:2 比 NV12 色度好一倍、7.96G'),
        ('YUY2 2K@120',        120, 'yuyv422', 2560, 1440, '若可開→日常 2K120 直接升級 4:2:2'),
        ('YUY2 2K@144',        144, 'yuyv422', 2560, 1440, '8.5G 內，順手一測'),
        ('NV12 2K@144',        144, 'nv12',    2560, 1440, '6.4G 內，順手一測'),
    ]
    print('\n[1] 頻寬內未列舉組合')
    results = []
    for name, fps, fmt, w, h, why in matrix:
        print(f'    （{why}）')
        r = show(name, fps, probe(fps, fmt, w, h))
        if r:
            results.append((name, fps, r[1], r[2]))
        time.sleep(0.8)

    print('\n=== 判讀 ===')
    if not results:
        print('>> 未列舉組合全數被拒 → 驅動對所有未壓縮格式都鎖列舉表，僅 MJPEG 不驗證。')
        print('>> 結論維持：無損上限 = 列舉表（2K120 NV12 / 4K60 NV12 / 2K60 YUY2）。')
        return
    for name, fps, real, clean in results:
        tag = '乾淨' if clean else '有疑慮(看上面間隔)'
        print(f'>> {name}：交付 {real:.1f} fps（{tag}）')
    print('把結果貼回來，能用的我立刻加進 preview.py 格式選單。')


if __name__ == '__main__':
    import sys as _sys
    if '--nv12' in _sys.argv:
        main_nv12_4k()
    else:
        main()
