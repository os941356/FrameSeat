"""
GC553 輸入訊號探針 —— 用 ffmpeg 直接量卡片「現在實際收到」幾 fps。
與軟體無關,純看 HDMI 輸入訊號。改完主機輸出設定後跑這個確認。
用法:  python check_signal.py
"""
import subprocess, re, sys

DEVICE = "Live Gamer Ultra 2.1-Video"
TESTS = [
    ("1920x1080", 240),
    ("2560x1440", 120),
]

def measure(size, fps):
    cmd = [
        "ffmpeg", "-hide_banner", "-f", "dshow",
        "-pixel_format", "nv12", "-video_size", size,
        "-framerate", str(fps),
        "-i", f"video={DEVICE}", "-t", "4", "-f", "null", "-",
    ]
    p = subprocess.run(cmd, capture_output=True, text=True)
    last = None
    for line in p.stderr.splitlines():
        m = re.search(r"fps=\s*([\d.]+)", line)
        if m:
            last = float(m.group(1))
    return last

print(f"探測裝置: {DEVICE}\n")
for size, req in TESTS:
    got = measure(size, req)
    if got is None:
        print(f"  {size} 要求{req:>3}fps -> 抓不到畫面(訊號源沒輸出此解析度?)")
        continue
    verdict = "✅ 輸入是高更新率" if got >= req * 0.8 else "⚠️ 訊號源只送了約 60Hz"
    print(f"  {size} 要求{req:>3}fps -> 實際 {got:5.1f} fps   {verdict}")
print("\n若 2560x1440 顯示接近 120 = 訊號 OK,接著就改 App 走 ffmpeg/NV12。")
print("若還是 ~60 = 問題在主機輸出設定或 EDID,App 改了也沒用。")
