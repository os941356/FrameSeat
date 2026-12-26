"""
FrameSeat
- OpenGL GPU 渲染，零額外壓縮
- NV12 / MJPEG 由 DirectShow 擷取，P010 使用 Media Foundation
- 自動偵測解析度 / FPS 變更
- F11 或 Alt+Enter 全螢幕，保持來源比例（黑邊 letterbox）
"""

import sys
import ctypes
import time
import subprocess
import re
import threading
from urllib.parse import quote
import capture_modes as modes

import cv2
import numpy as np
import sounddevice as sd
import av  # PyAV：行程內 libav 擷取，OpenCV 在本卡拿不到 NV12（DShow 強制 RGB→2K 卡 60）

from PySide6.QtWidgets import (
    QApplication, QMainWindow, QWidget,
    QVBoxLayout, QHBoxLayout, QComboBox,
    QLabel, QSizePolicy, QPushButton, QSlider, QProgressBar, QCheckBox, QDialog, QLineEdit,
)
from PySide6.QtOpenGLWidgets import QOpenGLWidget
from PySide6.QtCore import Qt, QThread, Signal, QTimer, QSettings, QProcess
from PySide6.QtGui import QSurfaceFormat
from hdr_player import HDRView
from mirror_view import MirrorView

import OpenGL.GL as gl

import nvc_decode  # GPU 零拷貝 MJPEG；自我守護(缺依賴時 AVAILABLE=False)，不影響 NV12 路徑

# ─── GLSL shaders ─────────────────────────────────────────────────────────────

_VERT = """
#version 330 core
layout(location=0) in vec2 aPos;
layout(location=1) in vec2 aUV;
out vec2 vUV;
void main() { gl_Position = vec4(aPos, 0.0, 1.0); vUV = aUV; }
"""

_FRAG = """
#version 330 core
in vec2 vUV;
out vec4 fragColor;
uniform sampler2D uTex;
void main() { fragColor = texture(uTex, vUV); }
"""

# YUV(I420, full-range BT.601 = MJPEG 軟解的 yuvj420p) → RGB，GPU 轉色。
_FRAG_YUV = """
#version 330 core
in vec2 vUV;
out vec4 fragColor;
uniform sampler2D texY;
uniform sampler2D texU;
uniform sampler2D texV;
void main() {
    float y = texture(texY, vUV).r;
    float u = texture(texU, vUV).r - 0.5;
    float v = texture(texV, vUV).r - 0.5;
    float r = y + 1.402   * v;
    float g = y - 0.344136 * u - 0.714136 * v;
    float b = y + 1.772   * u;
    fragColor = vec4(r, g, b, 1.0);
}
"""

# NV12(Y 平面 + 交錯 UV 平面 = GPU cuvid 解出的格式) → RGB，full-range BT.601。
# 內建可開關的 mpv 風格去色帶（只殺 JPEG 量化假影，不動真細節）：
#   平坦區（鄰域平均與中心差 < 門檻 = 量化色帶）→ 用平均平滑；再加逐幀時變微抖動
#   打散殘餘量化階。MJPEG 暗部的色帶/塊狀感主要靠這個救觀感。
_FRAG_NV12 = """
#version 330 core
in vec2 vUV;
out vec4 fragColor;
uniform sampler2D texY;
uniform sampler2D texUV;
uniform int   uDeband;    // 1=去色帶開（建議只用於 MJPEG 壓縮源）
uniform float uTime;      // 抖動時間種子（逐幀變化）
uniform vec2  uInvSize;   // 1 / Y 貼圖尺寸

float hash(vec3 p) {
    p = fract(p * 0.1031);
    p += dot(p, p.yzx + 33.33);
    return fract((p.x + p.y) * p.z);
}

float deband1(sampler2D tex, vec2 uv, float center, float radius, float thr, float seed) {
    float a = hash(vec3(uv * 977.0, seed)) * 6.2831853;
    vec2  d = vec2(cos(a), sin(a)) * uInvSize * radius;
    float avg = 0.25 * (texture(tex, uv + d).r + texture(tex, uv - d).r
                      + texture(tex, uv + vec2(-d.y, d.x)).r
                      + texture(tex, uv - vec2(-d.y, d.x)).r);
    return (abs(avg - center) < thr) ? avg : center;
}

vec2 deband2(sampler2D tex, vec2 uv, vec2 center, float radius, float thr, float seed) {
    float a = hash(vec3(uv * 877.0, seed)) * 6.2831853;
    vec2  d = vec2(cos(a), sin(a)) * uInvSize * radius;
    vec2  avg = 0.25 * (texture(tex, uv + d).rg + texture(tex, uv - d).rg
                      + texture(tex, uv + vec2(-d.y, d.x)).rg
                      + texture(tex, uv - vec2(-d.y, d.x)).rg);
    vec2  df = abs(avg - center);
    return (max(df.x, df.y) < thr) ? avg : center;
}

void main() {
    float y = texture(texY, vUV).r;
    vec2  c = texture(texUV, vUV).rg;
    if (uDeband == 1) {
        // 溫和參數：暗部真細節與色帶振幅相近，門檻調太高會把暗部抹在一起
        y = deband1(texY,  vUV, y, 8.0, 1.5 / 255.0, uTime);
        c = deband2(texUV, vUV, c, 8.0, 2.0 / 255.0, uTime + 37.0);
    }
    c -= vec2(0.5);
    float r = y + 1.402   * c.y;
    float g = y - 0.344136 * c.x - 0.714136 * c.y;
    float b = y + 1.772   * c.x;
    vec3 rgb = vec3(r, g, b);
    if (uDeband == 1) {  // 微量時變抖動（±0.5/255）打散殘餘量化階，肉眼無顆粒感
        rgb += (hash(vec3(gl_FragCoord.xy, uTime)) - 0.5) / 255.0;
    }
    fragColor = vec4(rgb, 1.0);
}
"""

# ─── Capture thread ───────────────────────────────────────────────────────────

class AudioPassthrough:
    SR        = 48000
    MAX_DELAY = 0.5      # 最大可延遲秒數（環形緩衝大小）

    def __init__(self):
        self._stream = None
        self.lan_stream = None
        self.gain     = 1.0     # 音量倍率（0~2），由滑桿控制
        self.level    = 0.0     # 最新峰值 0~1，供音量條讀取
        self.delay_ms = 0.0     # 音訊延遲（毫秒），用來對齊嘴型（聲音超前就加大）
        self._ring = None
        self._w    = 0

    def set_delay_ms(self, ms: float):
        self.delay_ms = max(0.0, float(ms))

    def start(self, in_idx: int, out_idx, blocksize: int = 256):
        """out_idx 傳 None 代表使用 Windows 預設輸出裝置。"""
        self.stop()

        # 預設輸出改用「與輸入相同 host API」的預設裝置，避免跨 API 的 -9993 組合錯誤
        if out_idx is None:
            try:
                ha = sd.query_devices(in_idx)['hostapi']
                out_dev = sd.query_hostapis(ha)['default_output_device']
                if out_dev is None or out_dev < 0:
                    out_dev = sd.default.device[1]
            except Exception:
                out_dev = sd.default.device[1]
        else:
            out_dev = out_idx

        # 查詢各裝置實際聲道數，避免寫死 2 造成 PaErrorCode -9998
        try:
            in_ch  = min(2, max(1, int(sd.query_devices(in_idx)['max_input_channels'])))
            out_ch = min(2, max(1, int(sd.query_devices(out_dev)['max_output_channels'])))
        except Exception:
            in_ch = out_ch = 2

        # 延遲環形緩衝（即時安全，不在 callback 內配置記憶體）
        C = int(self.SR * self.MAX_DELAY) + blocksize * 4
        self._ring = np.zeros((C, out_ch), dtype='float32')
        self._w = 0

        def cb(indata, outdata, frames, t, status):
            lan = self.lan_stream
            if lan is not None:
                lan.sound(indata)
            x = np.clip(indata * self.gain, -1.0, 1.0)
            if x.shape[1] == out_ch:
                y = x
            elif x.shape[1] == 1:
                y = np.repeat(x, out_ch, axis=1)    # 單聲道→複製到所有輸出聲道
            else:
                y = x[:, :out_ch]

            w   = self._w
            end = w + frames
            if end <= C:                            # 寫入新資料
                self._ring[w:end] = y
            else:
                k = C - w
                self._ring[w:] = y[:k]
                self._ring[:end - C] = y[k:]

            D  = min(int(self.delay_ms * 0.001 * self.SR), C - 1)
            r  = (w - D) % C
            er = r + frames
            if er <= C:                             # 讀出延遲後資料
                outdata[:] = self._ring[r:er]
            else:
                k = C - r
                outdata[:k] = self._ring[r:]
                outdata[k:] = self._ring[:er - C]

            self._w = end % C
            if frames:
                self.level = float(np.abs(y).max())

        try:
            self._stream = sd.Stream(
                samplerate=self.SR, channels=(in_ch, out_ch), dtype='float32',
                device=(in_idx, out_dev), latency='low',
                blocksize=blocksize, callback=cb,
            )
            self._stream.start()
            print(f'[Audio] 啟動  in={in_idx}({in_ch}ch) out={out_dev}({out_ch}ch)  block={blocksize}')
        except Exception as e:
            print(f'[Audio] 失敗: {e}')

    def stop(self):
        if self._stream:
            self._stream.stop()
            self._stream.close()
            self._stream = None


RESOLUTIONS = [
    (3840, 2160), (2560, 1440), (1920, 1080), (1280, 720), (640, 480),
]
FRAMERATES = [240, 144, 120, 60, 30]


def _enum_dshow_video_names() -> list[str]:
    """用 Windows COM API 列舉 DirectShow 視訊擷取裝置，回傳與 cv2 index 對應的名稱清單。"""
    class GUID(ctypes.Structure):
        _fields_ = [('D1', ctypes.c_uint32), ('D2', ctypes.c_uint16),
                    ('D3', ctypes.c_uint16),  ('D4', ctypes.c_uint8 * 8)]

    def G(d1, d2, d3, *d4):
        g = GUID(); g.D1, g.D2, g.D3 = d1, d2, d3
        g.D4 = (ctypes.c_uint8 * 8)(*d4); return g

    SysDevEnum       = G(0x62BE5D10,0x60EB,0x11D0, 0xBD,0x3B,0x00,0xA0,0xC9,0x11,0xCE,0x86)
    VideoCaptureGUID = G(0x860BB310,0x5D01,0x11D0, 0xBD,0x3B,0x00,0xA0,0xC9,0x11,0xCE,0x86)
    IID_CreateDevEnum= G(0x29840822,0x5B84,0x11D0, 0xBD,0x3B,0x00,0xA0,0xC9,0x11,0xCE,0x86)
    IID_PropertyBag  = G(0x55272A00,0x42CB,0x11CE, 0x81,0x35,0x00,0xAA,0x00,0x4B,0xB8,0x51)

    VP   = ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))
    Rel  = lambda p: ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(ctypes.cast(p, VP)[0][2])(p)

    class VAR(ctypes.Structure):          # VARIANT (Win64 = 24 bytes)
        # 8-byte 表頭 + 16-byte union；少算會被 IPropertyBag::Read 寫爆堆疊，
        # 進而導致後續 ctypes 呼叫出現 "int too long to convert"。
        _fields_ = [('vt', ctypes.c_uint16), ('_', ctypes.c_uint16 * 3),
                    ('ptr', ctypes.c_void_p), ('_pad', ctypes.c_void_p)]

    ole32    = ctypes.windll.ole32
    oleaut32 = ctypes.windll.oleaut32
    ole32.CoInitialize(None)

    dev_enum = ctypes.c_void_p()
    if ole32.CoCreateInstance(ctypes.byref(SysDevEnum), None, 1,
                              ctypes.byref(IID_CreateDevEnum), ctypes.byref(dev_enum)) != 0:
        return []

    # ICreateDevEnum::CreateClassEnumerator (vtable[3])
    CCE = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p,
                             ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p), ctypes.c_ulong)
    mon_enum = ctypes.c_void_p()
    if CCE(ctypes.cast(dev_enum, VP)[0][3])(dev_enum, ctypes.byref(VideoCaptureGUID),
                                             ctypes.byref(mon_enum), 0) != 0:
        Rel(dev_enum); return []

    # IEnumMoniker::Next (vtable[3])
    NEXT = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.c_ulong,
                              ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_ulong))
    # IMoniker::BindToStorage (vtable[9])
    BTS  = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.c_void_p,
                              ctypes.c_void_p, ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p))
    # IPropertyBag::Read (vtable[3])
    READ = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.c_wchar_p,
                              ctypes.POINTER(VAR), ctypes.c_void_p)

    next_fn = NEXT(ctypes.cast(mon_enum, VP)[0][3])
    names   = []

    while True:
        mon = ctypes.c_void_p(); fetched = ctypes.c_ulong(0)
        if next_fn(mon_enum, 1, ctypes.byref(mon), ctypes.byref(fetched)) != 0 or not fetched.value:
            break
        pb = ctypes.c_void_p()
        if BTS(ctypes.cast(mon, VP)[0][9])(mon, None, None,
                                            ctypes.byref(IID_PropertyBag), ctypes.byref(pb)) == 0 and pb:
            v = VAR()
            if READ(ctypes.cast(pb, VP)[0][3])(pb, 'FriendlyName', ctypes.byref(v), None) == 0:
                if v.vt == 8 and v.ptr:          # VT_BSTR
                    names.append(ctypes.wstring_at(v.ptr))
                    # 必須把指標包成 c_void_p，否則 64 位元位址會被當 int 溢位
                    oleaut32.SysFreeString(ctypes.c_void_p(v.ptr))
            Rel(pb)
        Rel(mon)

    Rel(mon_enum); Rel(dev_enum)
    return names


def _enum_dshow_video_names_ffmpeg() -> list[str]:
    """用 ffmpeg 列舉 DirectShow 視訊裝置名稱。
    這些名稱與 PyAV 的 libavdevice 完全一致，是 PyAV 開啟裝置所需的字串。"""
    flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
    try:
        out = subprocess.run(
            ['ffmpeg', '-hide_banner', '-f', 'dshow',
             '-list_devices', 'true', '-i', 'dummy'],
            capture_output=True, encoding='utf-8', errors='replace',
            timeout=15, creationflags=flags,
        ).stderr or ''
    except Exception as e:
        print(f'[DShow] ffmpeg 列舉失敗: {e}')
        return []
    names = []
    for line in out.splitlines():
        m = re.search(r'"([^"]+)"\s*\(video\)', line)
        if m:
            names.append(m.group(1))
    return names


def list_dshow_video_devices() -> list[tuple[str, int]]:
    """回傳 [(裝置名稱, index), ...]。名稱務必是 PyAV 能直接開的真實名稱。"""
    # 先用 ffmpeg（最可靠、名稱與 PyAV 一致），再退回 COM 列舉。
    for source, fn in (('ffmpeg', _enum_dshow_video_names_ffmpeg),
                       ('COM', _enum_dshow_video_names)):
        try:
            names = fn()
        except Exception as e:
            print(f'[DShow] {source} 失敗: {e}')
            names = []
        if names:
            print(f'[DShow] {source} 列舉:', names)
            return [(name, i) for i, name in enumerate(names)]

    # Numeric OpenCV indices cannot be opened by name in PyAV.
    return []


def list_msmf_video_devices() -> list[tuple[str, int]]:
    """掃描 MSMF 後端，用 DSHOW 的真實名稱標示（兩者 index 通常一致）。"""
    try:
        dshow_names = _enum_dshow_video_names()
    except Exception:
        dshow_names = []

    result = []
    for i in range(12):
        cap = cv2.VideoCapture(i, cv2.CAP_MSMF)
        if cap.isOpened():
            cap.release()
            name = dshow_names[i] if i < len(dshow_names) else f'裝置 {i}'
            result.append((name, i))
    print('[MSMF] 掃描:', [r[0] for r in result])
    return result


# 各格式在本卡（GC553G2）各解析度的 fps 上限。
# NV12（未壓縮）受 USB 10G 頻寬限制；MJPEG（壓縮）可直接 set 進 SDK 模式，
# 上限遠高於 ffmpeg -list_options 列舉值（4K120 實測可開）。
def _max_fps(codec: str, w: int, device: str) -> float:
    if not modes.is_gc553g2(device):
        return float('inf')
    if codec == 'p010':
        return 30 if w >= 3840 else 60
    if codec in ('mjpeg', 'mjpeg_gpu'):
        return 240 if w < 2560 else 144   # 1080p 240、2K/4K 最高 144
    if w >= 3840:   # 4K
        return 60
    if w >= 2560:   # 2K / UW
        return 120
    if w >= 1920:   # 1080p
        return 240
    return 60       # 720p 以下


def _boost_thread_priority():
    """把目前執行緒拉到 TIME_CRITICAL（配合程序 HIGH_PRIORITY_CLASS）：
    120fps 即時管線的 demux/解碼緒不被其他緒/程式搶走時間片。"""
    try:
        ctypes.windll.kernel32.SetThreadPriority(
            ctypes.windll.kernel32.GetCurrentThread(), 15)  # THREAD_PRIORITY_TIME_CRITICAL
    except Exception:
        pass


class CaptureThread(QThread):
    # 只發低頻的格式變更訊號；影格不走 Qt 佇列（避免 backlog），改由 GUI 端 pull 最新格。
    format_changed = Signal(int, int, float) # w, h, fps
    # GPU 路徑每解出一格發一次「無酬載」通知 → GUI 立即 pull，免去輪詢的 0~4ms 取樣延遲。
    # （update() 會被 Qt 合併，最多一 vsync 畫一次，不會 backlog。）
    frame_ready = Signal()

    def __init__(self, device_name: str, req_w: int, req_h: int, req_fps: int,
                 codec: str = 'nv12'):
        super().__init__()
        self.device_name = device_name
        self.req_w       = req_w
        self.req_h       = req_h
        self.codec       = codec               # 'nv12'(無損) 或 'mjpeg'(壓縮，可上 4K)
        self.req_fps     = min(req_fps, _max_fps(codec, req_w, device_name))
        self._running    = True
        self.sdr_motion = False
        self.lan_stream = None
        self.last_error = ''
        self.open_failures = 0
        self._last_w     = self._last_h = 0
        self._container  = None
        self.frames      = 0     # 累計實際解出的影格數（給 GUI 算實測 fps）
        # 單生產者單消費者：只留最新一格，舊的直接覆蓋丟棄 → 佇列不積壓、記憶體有上限
        self._latest      = None
        self._latest_lock = threading.Lock()
        # GPU 零拷貝路徑用：分緒統計與診斷峰值
        self.demux_count = 0
        self.drop_count  = 0
        self.skip_count  = 0   # 解碼落後時跳過的舊封包數（JPEG 幀獨立，跳過合法）
        self._seq_shown  = 0   # 已交給 GUI 的最大封包序號（雙 worker 防舊蓋新）
        self.peak_pkt_b  = 0    # 量測窗內最大封包 bytes（GUI 讀後歸零）
        self.peak_dec_ms = 0.0  # 量測窗內最大單張解碼 ms（GUI 讀後歸零）

    def get_latest(self):
        """GUI 端呼叫：取出最新一格（取走後清空，沒有新格就回 None，不重畫）。"""
        with self._latest_lock:
            f, self._latest = self._latest, None
        return f

    def run(self):
        if self.codec == 'p010':
            self._run_p010()
        elif self.codec == 'mjpeg_gpu':
            self._run_gpu()
        else:
            self._run_cpu()

    def _run_p010(self):
        from p010_capture import P010Capture
        while self._running:
            try:
                with P010Capture(self.device_name, self.req_w, self.req_h, self.req_fps) as dev:
                    self.format_changed.emit(self.req_w, self.req_h, float(self.req_fps))
                    last_sample = time.monotonic()
                    while self._running:
                        frame = dev.read()
                        if frame is None:
                            if time.monotonic() - last_sample > 3:
                                raise TimeoutError('連續三秒未收到 P010 影格，正在重新連線。')
                            continue
                        last_sample = time.monotonic()
                        with self._latest_lock:
                            notify = self._latest is None
                            if not notify:
                                self.drop_count += 1
                            self._latest = (frame, frame.arrival_seconds)
                        if notify:
                            self.frame_ready.emit()
                        self.frames += 1
                        self.last_error = ''
            except Exception as exc:
                self.last_error = str(exc)
                if self._running:
                    time.sleep(.35)

    def _run_cpu(self):
        while self._running:
            container = self._open()
            if container is None:
                time.sleep(0.3)            # 無訊號 / 開啟失敗 → 稍候重試
                continue
            self._container = container
            try:
                self.last_error = ''
                stream = container.streams.video[0]
                for frame in container.decode(stream):
                    if not self._running:
                        break
                    w, h = frame.width, frame.height
                    if w != self._last_w or h != self._last_h:
                        self._last_w, self._last_h = w, h
                        self.format_changed.emit(w, h, float(self.req_fps))
                    if self.sdr_motion and self.codec == 'nv12':
                        # Keep the PyAV frame alive through upload; no host RGB conversion.
                        payload = (frame, time.perf_counter())
                    elif self.codec == 'mjpeg' and frame.format.name in ('nv12', 'yuvj420p', 'yuv420p') and h % 4 == 0:
                        # to_ndarray() 已配置獨立新陣列（非 decoder 緩衝 view），跨執行緒安全、免 copy。
                        # GPU(cuvid) 解出 nv12（2 平面），CPU 軟解出 yuvj420p/i420（3 平面）→ 各自上 GPU 轉色。
                        buf = frame.to_ndarray()
                        if frame.format.name == 'nv12':
                            payload = ('nv12', buf[:h], buf[h:h + h // 2], w, h)
                        else:
                            y = buf[:h]
                            u = buf[h:h + h // 4].reshape(h // 2, w // 2)
                            v = buf[h + h // 4:h + h // 2].reshape(h // 2, w // 2)
                            payload = ('yuv', y, u, v, w, h)
                    else:
                        # NV12 未壓縮：rawvideo→BGR 轉換本就配置新陣列、2K 又輕，維持 CPU 路徑最穩。
                        payload = frame.to_ndarray(format='bgr24')
                    with self._latest_lock:
                        self._latest = payload
                    self.frames += 1     # 真正解出的影格數（GIL 下單純遞增即可）
            except (av.error.EOFError, av.error.InvalidDataError, StopIteration):
                pass                        # 訊號中斷 / 來源換解析度 → 重開
            except Exception as e:
                print(f"[Video] 解碼例外: {e}")
            finally:
                self._container = None
                try:
                    container.close()
                except Exception:
                    pass
            self._last_w = self._last_h = 0  # 重開後強制再送一次 format_changed
            if self._running:
                time.sleep(0.1)

    def _run_gpu(self):
        """GPU 零拷貝：1 條 demux 緒 + 2 條解碼 worker（乒乓雙 NVDEC session）。
        單 session 解大影格(高熵場景)會超過 8.3ms 預算 → 雙 session 實測 1.9× 擴展，
        互相掩蓋單張的解碼時間。skip-stale 佇列再把延遲釘死在 ~1 格。"""
        import collections
        try:
            nvc_decode.init_context()
        except Exception as e:
            self.open_failures += 1
            self.last_error = 'GPU 初始化失敗，請選用一般 MJPEG 或未壓縮格式。'
            print(f"[Video] GPU 初始化失敗，請改用其他格式: {e}")
            return
        self._pkt_q   = collections.deque(maxlen=4)   # (seq, 壓縮封包 ndarray)
        self._q_lock  = threading.Lock()
        self._q_evt   = threading.Event()
        demux_t = threading.Thread(target=self._demux_loop, name='nvc-demux', daemon=True)
        demux_t.start()
        workers = [threading.Thread(target=self._decode_worker, args=(i,),
                                    name=f'nvc-dec{i}', daemon=True) for i in range(2)]
        for t in workers:
            t.start()
        for t in workers:                  # worker 看到 _running=False 自行退出
            t.join()
        # 等 demux 緒收尾；若它卡在無訊號的 demux()，stop() 會關 self._container 解開它
        demux_t.join(timeout=3)

    def _decode_worker(self, idx: int):
        """解碼 worker：自有 NVDEC session，從佇列取「最新」封包解碼。
        兩條 worker 自然輪流接手（誰閒誰拿），完成順序用 seq 防止舊格蓋新格。"""
        try:
            nvc_decode.make_current()
            _boost_thread_priority()
            dec = nvc_decode.GpuMjpegDecoder()
        except Exception as e:
            print(f"[Video] GPU 解碼 worker{idx} 初始化失敗: {e}")
            return
        y_pitch = uv_pitch = 0
        planes_wh = (0, 0)
        while self._running:
            with self._q_lock:
                if self._pkt_q:
                    # 落後自癒：只解「最新」那張，舊的跳過(MJPEG 每幀獨立，合法)。
                    # 延遲釘死 ~1 格，把「黏手好幾秒」變成「偶爾跳 1 格」。
                    if len(self._pkt_q) > 1:
                        self.skip_count += len(self._pkt_q) - 1
                    seq, arr = self._pkt_q.pop()
                    self._pkt_q.clear()
                else:
                    seq = None
            if seq is None:
                self._q_evt.wait(0.002)   # 佇列空→稍等(也讓 _running 變更即時生效)
                self._q_evt.clear()
                continue
            t0 = time.perf_counter()
            try:
                frames = dec.decode_bytes(arr)
            except Exception as e:
                print(f"[Video] GPU 解碼例外: {e}")
                continue
            dms = (time.perf_counter() - t0) * 1000.0
            if dms > self.peak_dec_ms:
                self.peak_dec_ms = dms     # 診斷：量測窗內最大單張解碼時間
            for frame in frames:
                sh = frame.shape                       # (h*3//2, w)
                w = int(sh[1]); h = int(sh[0]) * 2 // 3
                if (w, h) != planes_wh:
                    # pitch 同解析度固定 → 只在尺寸變更時用 .cuda() 取一次
                    cai = frame.cuda()
                    yi = cai[0].__cuda_array_interface__
                    ui = cai[1].__cuda_array_interface__
                    y_pitch  = int(yi['strides'][0]) if yi.get('strides') else w
                    uv_pitch = int(ui['strides'][0]) if ui.get('strides') else w
                    planes_wh = (w, h)
                y0  = int(frame.GetPtrToPlane(0))
                uv0 = int(frame.GetPtrToPlane(1))
                fmt_emit = False
                with self._latest_lock:
                    if seq > self._seq_shown:          # 雙 worker 完成順序可能顛倒→只收較新
                        self._seq_shown = seq
                        if w != self._last_w or h != self._last_h:
                            self._last_w, self._last_h = w, h
                            fmt_emit = True
                        self._latest = ('nv12_gpu', frame, y0, y_pitch, uv0, uv_pitch, w, h)
                if fmt_emit:
                    self.format_changed.emit(w, h, float(self.req_fps))
                self.frames += 1
                self.frame_ready.emit()   # 通知 GUI 立即取格（取代輪詢等待）

    def _demux_loop(self):
        """專職 demux：持續把 dshow 封包搬進佇列，自己（同緒）負責開關 container。"""
        _boost_thread_priority()
        while self._running:
            container = self._open_demux()
            if container is None:
                time.sleep(0.3)
                continue
            self._container = container
            try:
                self.last_error = ''
                stream = container.streams.video[0]
                for packet in container.demux(stream):
                    if not self._running:
                        break
                    if not packet.size:
                        continue
                    # 零拷貝：ndarray view 直接引用 packet 緩衝（view 保活 packet）
                    arr = np.frombuffer(packet, dtype=np.uint8)
                    lan = self.lan_stream
                    if lan is not None:
                        lan.video(arr, 'jpeg', time.perf_counter())
                    if arr.size > self.peak_pkt_b:
                        self.peak_pkt_b = arr.size   # 診斷：量測窗內最大封包
                    self.demux_count += 1
                    with self._q_lock:
                        if len(self._pkt_q) == self._pkt_q.maxlen:
                            self.drop_count += 1     # 佇列滿(解碼暫時跟不上)→擠掉最舊
                        self._pkt_q.append((self.demux_count, arr))
                    self._q_evt.set()
            except (av.error.EOFError, av.error.InvalidDataError, StopIteration):
                pass
            except Exception as e:
                print(f"[Video] demux 例外: {e}")
            finally:
                self._container = None
                try:
                    container.close()
                except Exception:
                    pass
            self._last_w = self._last_h = 0
            if self._running:
                time.sleep(0.1)

    def _open_demux(self):
        """為 GPU 路徑開 dshow MJPEG 串流（只取壓縮封包，不在 PyAV 內解碼）。
        解碼遠快於來源 → 緩衝給小，延遲最低。"""
        opts = {
            'video_size':   f'{self.req_w}x{self.req_h}',
            'framerate':    modes.rate_string(self.req_fps),
            'vcodec':       'mjpeg',
            'rtbufsize':    '4M',
            'fflags':       'nobuffer',
            'flags':        'low_delay',
        }
        try:
            container = av.open(f'video={self.device_name}', format='dshow', options=opts)
            print(f"[Video] PyAV 開啟(demux→NVDEC GPU零拷貝) 「{self.device_name}」  "
                  f"{self.req_w}×{self.req_h} @ {self.req_fps}fps")
            return container
        except Exception as e:
            self.open_failures += 1
            self.last_error = '無法開啟，請檢查訊號、格式或裝置是否被佔用。'
            print(f"[Video] PyAV 開啟失敗（無訊號或不支援此模式）: {e}")
            return None

    def _open(self):
        opts = {
            'video_size':   f'{self.req_w}x{self.req_h}',
            'framerate':    modes.rate_string(self.req_fps),
            # 緩衝大小要平衡：太小(2M)會餓死 4K MJPEG 解碼(掉到 79)，太大會囤積成延遲。
            # NV12 消費端追得上來源 → 給小的最低延遲；MJPEG 解碼較慢 → 給幾幀餘裕避免餓死。
            'rtbufsize':    '8M' if self.codec == 'mjpeg' else '2M',
            'fflags':       'nobuffer',
            'flags':        'low_delay',
        }
        hwaccel = None
        if self.codec == 'mjpeg':
            opts['vcodec'] = 'mjpeg'           # 走壓縮串流（4K120/144、2K144 才開得到）
            # 用 NVDEC(mjpeg_cuvid) GPU 硬解，拔掉單核軟解的 ~114fps 天花板 → 吃滿 4K120。
            # 失敗(無 N 卡/驅動)自動退回軟解。GPU 解出格式為 nv12，軟解為 yuvj420p。
            try:
                hwaccel = av.codec.hwaccel.HWAccel(device_type='cuda',
                                                   allow_software_fallback=True)
            except Exception as e:
                print(f"[Video] CUDA hwaccel 不可用，改用 CPU 軟解: {e}")
                hwaccel = None
        else:
            opts['pixel_format'] = self.codec
        try:
            container = av.open(f'video={self.device_name}', format='dshow',
                                options=opts, hwaccel=hwaccel)
            gpu = ' (GPU/NVDEC)' if hwaccel is not None else ''
            print(f"[Video] PyAV 開啟  「{self.device_name}」  {self.codec.upper()}{gpu}  "
                  f"{self.req_w}×{self.req_h} @ {self.req_fps}fps")
            return container
        except Exception as e:
            self.open_failures += 1
            self.last_error = '無法開啟，請檢查訊號、格式或裝置是否被佔用。'
            print(f"[Video] PyAV 開啟失敗（無訊號或不支援此模式）: {e}")
            return None

    def request_stop(self):
        self._running = False

    def stop(self):
        self.request_stop()
        # 正常情況：decode 每 8~16ms 回傳一次，run() 會自己看到旗標、跳出、
        # 並在「自己的執行緒」關閉 container。千萬不要從這裡跨執行緒 close()
        # 正在 decode 的 container —— 那會 use-after-free / heap 崩潰。
        self.wait(2000)  # A slow reader stays owned by MainWindow until finished.


# ─── OpenGL video widget ──────────────────────────────────────────────────────

class GLVideoWidget(QOpenGLWidget):
    def __init__(self):
        super().__init__()
        # payload 可能是 BGR ndarray（NV12 路徑）或 ('yuv', y, u, v, w, h)（MJPEG 路徑）
        self._frame = None
        self._tex = self._vao = self._prog = None
        self._prog_yuv = None
        self._prog_nv12 = None
        self._tex_yuv = [None, None, None]   # Y/U/V 三平面貼圖（軟解 i420）
        self._tex_nv12 = [None, None]        # Y / UV 兩平面貼圖（GPU nv12）
        self._bgr_w = self._bgr_h = 0        # BGR 貼圖目前尺寸（決定 realloc）
        self._yuv_w = self._yuv_h = 0        # i420 貼圖目前尺寸
        self._nv12_w = self._nv12_h = 0      # nv12 貼圖目前尺寸
        self._tex_nvc = [None, None]         # GPU 零拷貝 NV12 Y/UV 貼圖（CUDA 寫入）
        self._res_y = self._res_uv = None    # CUDA-GL 註冊資源
        self._nvc_w = self._nvc_h = 0        # GPU 零拷貝貼圖目前尺寸
        self._tex_w = self._tex_h = 0        # 來源顯示尺寸（給 _set_viewport 算比例）
        self.deband = False                  # MJPEG 去色帶（UI 選用，預設關；不影響無損路徑）
        self._u_nv12 = {}                    # _prog_nv12 的 uniform 位置快取
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.setMinimumSize(320, 180)

    def initializeGL(self):
        self._prog = _build_program(_VERT, _FRAG)

        verts = np.array([
            -1,  1,  0, 0,
             1,  1,  1, 0,
             1, -1,  1, 1,
            -1, -1,  0, 1,
        ], dtype=np.float32)
        idx = np.array([0, 1, 2, 0, 2, 3], dtype=np.uint32)

        self._vao = gl.glGenVertexArrays(1)
        gl.glBindVertexArray(self._vao)

        vbo = gl.glGenBuffers(1)
        gl.glBindBuffer(gl.GL_ARRAY_BUFFER, vbo)
        gl.glBufferData(gl.GL_ARRAY_BUFFER, verts.nbytes, verts, gl.GL_STATIC_DRAW)

        ebo = gl.glGenBuffers(1)
        gl.glBindBuffer(gl.GL_ELEMENT_ARRAY_BUFFER, ebo)
        gl.glBufferData(gl.GL_ELEMENT_ARRAY_BUFFER, idx.nbytes, idx, gl.GL_STATIC_DRAW)

        stride = 4 * 4
        gl.glVertexAttribPointer(0, 2, gl.GL_FLOAT, False, stride, ctypes.c_void_p(0))
        gl.glEnableVertexAttribArray(0)
        gl.glVertexAttribPointer(1, 2, gl.GL_FLOAT, False, stride, ctypes.c_void_p(8))
        gl.glEnableVertexAttribArray(1)

        def _make_tex():
            t = gl.glGenTextures(1)
            gl.glBindTexture(gl.GL_TEXTURE_2D, t)
            for p, v in [
                (gl.GL_TEXTURE_MIN_FILTER, gl.GL_LINEAR),
                (gl.GL_TEXTURE_MAG_FILTER, gl.GL_LINEAR),
                (gl.GL_TEXTURE_WRAP_S,     gl.GL_CLAMP_TO_EDGE),
                (gl.GL_TEXTURE_WRAP_T,     gl.GL_CLAMP_TO_EDGE),
            ]:
                gl.glTexParameteri(gl.GL_TEXTURE_2D, p, v)
            return t

        self._tex = _make_tex()                       # BGR 單貼圖（未壓縮 NV12 路徑）
        self._tex_yuv = [_make_tex(), _make_tex(), _make_tex()]  # i420 Y/U/V（軟解 MJPEG）
        self._tex_nv12 = [_make_tex(), _make_tex()]   # nv12 Y/UV（GPU 解 MJPEG）
        self._tex_nvc = []                # GPU 零拷貝貼圖由 _alloc_register_nvc 隨尺寸建立
        # GL context 若被 Qt 重建，舊的 CUDA 註冊已隨舊 context 死亡 → 重置狀態防殘留
        self._res_y = self._res_uv = None
        self._nvc_w = self._nvc_h = 0

        gl.glPixelStorei(gl.GL_UNPACK_ALIGNMENT, 1)

        # i420 YUV→RGB program：三個 sampler 綁到貼圖單元 0/1/2
        self._prog_yuv = _build_program(_VERT, _FRAG_YUV)
        gl.glUseProgram(self._prog_yuv)
        for i, name in enumerate(('texY', 'texU', 'texV')):
            gl.glUniform1i(gl.glGetUniformLocation(self._prog_yuv, name), i)

        # nv12 YUV→RGB program：texY=0, texUV=1
        self._prog_nv12 = _build_program(_VERT, _FRAG_NV12)
        gl.glUseProgram(self._prog_nv12)
        for i, name in enumerate(('texY', 'texUV')):
            gl.glUniform1i(gl.glGetUniformLocation(self._prog_nv12, name), i)
        self._u_nv12 = {n: gl.glGetUniformLocation(self._prog_nv12, n)
                        for n in ('uDeband', 'uTime', 'uInvSize')}
        gl.glUseProgram(0)

    def resizeGL(self, w, h):
        pass  # 視口改在每次 paintGL 開頭以「真實 FBO 尺寸」設定，這裡不需做事

    def paintGL(self):
        # Qt 進 paintGL 前已把 viewport 設成「真實 FBO 尺寸」→ 進場先記下當權威值。
        # 以前用 width()*devicePixelRatio() 手算，DPI 縮放/全螢幕切換時會與 FBO
        # 實際尺寸不一致 → 畫面偏右、全螢幕黑邊（F11 多按幾次才偶爾對齊）。
        vp = gl.glGetIntegerv(gl.GL_VIEWPORT)
        fbo_w, fbo_h = int(vp[2]), int(vp[3])

        gl.glClearColor(0.0, 0.0, 0.0, 1.0)
        gl.glClear(gl.GL_COLOR_BUFFER_BIT)

        f = self._frame
        if f is None:
            return

        if isinstance(f, tuple) and f and f[0] == 'nv12_gpu':
            self._upload_nv12_gpu(f)  # GPU 零拷貝：CUDA 直接把 Y/UV 寫進貼圖
        elif isinstance(f, tuple) and f and f[0] == 'nv12':
            self._upload_nv12(f)    # GPU 解的 MJPEG：Y + 交錯 UV 兩平面
        elif isinstance(f, tuple) and f and f[0] == 'yuv':
            self._upload_yuv(f)     # 軟解 MJPEG：i420 三平面
        else:
            self._upload_bgr(f)     # 未壓縮 NV12：CPU 已轉好的 BGR，直接貼

        self._set_viewport(fbo_w, fbo_h)   # 用進場時讀到的真實 FBO 尺寸做 letterbox
        gl.glBindVertexArray(self._vao)
        gl.glDrawElements(gl.GL_TRIANGLES, 6, gl.GL_UNSIGNED_INT, None)

    def _upload_bgr(self, frame: np.ndarray):
        gl.glUseProgram(self._prog)
        gl.glActiveTexture(gl.GL_TEXTURE0)
        gl.glBindTexture(gl.GL_TEXTURE_2D, self._tex)
        frame = np.ascontiguousarray(frame)
        h, w = frame.shape[:2]
        self._tex_w, self._tex_h = w, h
        if w != self._bgr_w or h != self._bgr_h:
            gl.glTexImage2D(gl.GL_TEXTURE_2D, 0, gl.GL_RGB8, w, h, 0,
                            gl.GL_BGR, gl.GL_UNSIGNED_BYTE, frame)
            self._bgr_w, self._bgr_h = w, h
        else:
            gl.glTexSubImage2D(gl.GL_TEXTURE_2D, 0, 0, 0, w, h,
                               gl.GL_BGR, gl.GL_UNSIGNED_BYTE, frame)

    def _upload_yuv(self, payload):
        _, y, u, v, w, h = payload
        gl.glUseProgram(self._prog_yuv)
        self._tex_w, self._tex_h = w, h
        realloc = (w != self._yuv_w or h != self._yuv_h)
        planes = ((self._tex_yuv[0], y, w,      h),
                  (self._tex_yuv[1], u, w // 2, h // 2),
                  (self._tex_yuv[2], v, w // 2, h // 2))
        for i, (tex, plane, pw, ph) in enumerate(planes):
            gl.glActiveTexture(gl.GL_TEXTURE0 + i)
            gl.glBindTexture(gl.GL_TEXTURE_2D, tex)
            plane = np.ascontiguousarray(plane)
            if realloc:
                gl.glTexImage2D(gl.GL_TEXTURE_2D, 0, gl.GL_R8, pw, ph, 0,
                                gl.GL_RED, gl.GL_UNSIGNED_BYTE, plane)
            else:
                gl.glTexSubImage2D(gl.GL_TEXTURE_2D, 0, 0, 0, pw, ph,
                                   gl.GL_RED, gl.GL_UNSIGNED_BYTE, plane)
        if realloc:
            self._yuv_w, self._yuv_h = w, h

    def _upload_nv12(self, payload):
        _, y, uv, w, h = payload
        gl.glUseProgram(self._prog_nv12)
        self._set_nv12_uniforms(w, h)
        self._tex_w, self._tex_h = w, h
        realloc = (w != self._nv12_w or h != self._nv12_h)
        # Y: R8 (w×h)；UV: RG8 (w/2×h/2)，uv buffer 為 (h/2, w) = 每列 w/2 個 RG texel
        items = ((self._tex_nv12[0], np.ascontiguousarray(y),  gl.GL_R8, gl.GL_RED, w,      h),
                 (self._tex_nv12[1], np.ascontiguousarray(uv), gl.GL_RG8, gl.GL_RG, w // 2, h // 2))
        for i, (tex, plane, ifmt, fmt, pw, ph) in enumerate(items):
            gl.glActiveTexture(gl.GL_TEXTURE0 + i)
            gl.glBindTexture(gl.GL_TEXTURE_2D, tex)
            if realloc:
                gl.glTexImage2D(gl.GL_TEXTURE_2D, 0, ifmt, pw, ph, 0,
                                fmt, gl.GL_UNSIGNED_BYTE, plane)
            else:
                gl.glTexSubImage2D(gl.GL_TEXTURE_2D, 0, 0, 0, pw, ph,
                                   fmt, gl.GL_UNSIGNED_BYTE, plane)
        if realloc:
            self._nv12_w, self._nv12_h = w, h

    def _alloc_register_nvc(self, w: int, h: int):
        """(重)建 GPU 零拷貝貼圖並向 CUDA 註冊（尺寸變更時呼叫）。
        一律刪舊貼圖、換全新 id：已註冊的貼圖不可 respec 儲存（會 GL_INVALID_OPERATION 1282），
        且 unregister 在某些切換時序下會默默失敗 → 全新貼圖最穩。"""
        for attr in ('_res_y', '_res_uv'):
            r = getattr(self, attr)
            if r is not None:
                try:
                    nvc_decode.unregister(r)
                except Exception:
                    pass        # 失敗無妨，舊貼圖整顆丟棄
                setattr(self, attr, None)
        olds = [t for t in self._tex_nvc if t]
        if olds:
            try:
                gl.glDeleteTextures(len(olds), olds)
            except Exception:
                pass
        self._tex_nvc = []
        for ifmt, fmt_, pw, ph in ((gl.GL_R8,  gl.GL_RED, w,      h),
                                   (gl.GL_RG8, gl.GL_RG,  w // 2, h // 2)):
            t = gl.glGenTextures(1)
            gl.glBindTexture(gl.GL_TEXTURE_2D, t)
            for p, v in [(gl.GL_TEXTURE_MIN_FILTER, gl.GL_LINEAR),
                         (gl.GL_TEXTURE_MAG_FILTER, gl.GL_LINEAR),
                         (gl.GL_TEXTURE_WRAP_S,     gl.GL_CLAMP_TO_EDGE),
                         (gl.GL_TEXTURE_WRAP_T,     gl.GL_CLAMP_TO_EDGE)]:
                gl.glTexParameteri(gl.GL_TEXTURE_2D, p, v)
            gl.glTexImage2D(gl.GL_TEXTURE_2D, 0, ifmt, pw, ph, 0,
                            fmt_, gl.GL_UNSIGNED_BYTE, None)
            self._tex_nvc.append(t)
        gl.glFinish()
        self._res_y  = nvc_decode.register_texture(self._tex_nvc[0])
        self._res_uv = nvc_decode.register_texture(self._tex_nvc[1])
        self._nvc_w, self._nvc_h = w, h

    def _upload_nv12_gpu(self, payload):
        # payload: ('nv12_gpu', frame, y_ptr, y_pitch, uv_ptr, uv_pitch, w, h)
        _, _frame, y_ptr, y_pitch, uv_ptr, uv_pitch, w, h = payload
        try:
            nvc_decode.make_current()        # primary context 設為 GUI 緒目前 context
            self._tex_w, self._tex_h = w, h
            if (w, h) != (self._nvc_w, self._nvc_h):
                self._alloc_register_nvc(w, h)
            # device→device：CUDA 直接把 Y/UV 寫進貼圖（unmap 同步給 GL），全程不經 CPU
            nvc_decode.copy_plane_to_texture(self._res_y,  y_ptr,  y_pitch, w, h)
            nvc_decode.copy_plane_to_texture(self._res_uv, uv_ptr, uv_pitch, w, h // 2)
        except Exception as e:
            # 自癒：丟掉這一幀並強制下一幀整套重建（貼圖+註冊），單次失敗不變永久黑屏
            self._nvc_w = self._nvc_h = 0
            print(f"[GL] 零拷貝上傳失敗（下一幀自動重建）: {e}")
            return
        # 綁定供 NV12 shader 取樣（沿用既有 _prog_nv12）
        gl.glUseProgram(self._prog_nv12)
        self._set_nv12_uniforms(w, h)
        gl.glActiveTexture(gl.GL_TEXTURE0)
        gl.glBindTexture(gl.GL_TEXTURE_2D, self._tex_nvc[0])
        gl.glActiveTexture(gl.GL_TEXTURE1)
        gl.glBindTexture(gl.GL_TEXTURE_2D, self._tex_nvc[1])

    def _set_nv12_uniforms(self, w: int, h: int):
        u = self._u_nv12
        gl.glUniform1i(u['uDeband'], 1 if self.deband else 0)
        gl.glUniform1f(u['uTime'], time.time() % 1000.0)
        gl.glUniform2f(u['uInvSize'], 1.0 / max(w, 1), 1.0 / max(h, 1))

    def cleanup_nvc(self):
        """解除 CUDA-GL 註冊（關閉前呼叫；需 GL context 為目前）。"""
        if not nvc_decode.AVAILABLE:
            return
        try:
            nvc_decode.make_current()
        except Exception:
            return
        for attr in ('_res_y', '_res_uv'):
            r = getattr(self, attr)
            if r is not None:
                try:
                    nvc_decode.unregister(r)
                except Exception:
                    pass
                setattr(self, attr, None)
        self._nvc_w = self._nvc_h = 0

    def _set_viewport(self, win_w: int, win_h: int):
        if not (self._tex_w and self._tex_h):
            gl.glViewport(0, 0, win_w, win_h)
            return
        src_ar = self._tex_w / self._tex_h
        win_ar = win_w / win_h
        if win_ar > src_ar:
            vw = int(win_h * src_ar)
            gl.glViewport((win_w - vw) // 2, 0, vw, win_h)
        else:
            vh = int(win_w / src_ar)
            gl.glViewport(0, (win_h - vh) // 2, win_w, vh)

    def put_frame(self, frame: np.ndarray):
        self._frame = frame
        self.update()


# ─── Shader compile helper ────────────────────────────────────────────────────

def _build_program(vert_src: str, frag_src: str) -> int:
    def compile_shader(src, kind):
        s = gl.glCreateShader(kind)
        gl.glShaderSource(s, src)
        gl.glCompileShader(s)
        if not gl.glGetShaderiv(s, gl.GL_COMPILE_STATUS):
            raise RuntimeError(gl.glGetShaderInfoLog(s).decode())
        return s

    v = compile_shader(vert_src, gl.GL_VERTEX_SHADER)
    f = compile_shader(frag_src, gl.GL_FRAGMENT_SHADER)
    prog = gl.glCreateProgram()
    gl.glAttachShader(prog, v)
    gl.glAttachShader(prog, f)
    gl.glLinkProgram(prog)
    if not gl.glGetProgramiv(prog, gl.GL_LINK_STATUS):
        raise RuntimeError(gl.glGetProgramInfoLog(prog).decode())
    gl.glDeleteShader(v)
    gl.glDeleteShader(f)
    return prog


# ─── Main window ──────────────────────────────────────────────────────────────

class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("FrameSeat")
        self.resize(1920, 1080)
        self._settings = QSettings("gc553_preview", "GC553Preview")
        self._capture: CaptureThread | None = None
        self._deferred_capture_action = None
        self._last_sdr = None
        self._catalog = []
        self._probe = None
        self._attempts = []
        self._saved_capture = None
        self._mode_note = ''
        self._hdr_trial_at = None
        self._retry_hdr = None
        self._recovery_note = ''
        self._audio   = AudioPassthrough()
        self._mirror = None
        self._lan = None
        self._lan_dialog = None
        self._lan_render_retry = 0.
        self._is_fullscreen = False
        self._saved_geo = None        # 進全螢幕前的完整視窗狀態（saveGeometry 含框架/最大化）

        central = QWidget()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # ── 控制列 ──
        self._bar = bar = QWidget()
        bar.setStyleSheet('background:#1e1e1e;color:#ddd')
        settings_rows = QVBoxLayout(bar)
        settings_rows.setContentsMargins(0, 0, 0, 0)
        settings_rows.setSpacing(0)
        bl = capture_controls = QHBoxLayout()
        settings_rows.addLayout(bl)
        bl.setContentsMargins(8, 2, 8, 2)
        bl.setSpacing(8)

        bl.addWidget(_lbl("視訊裝置:"))
        self._vid_combo = QComboBox()
        self._vid_combo.setFixedWidth(110)
        bl.addWidget(self._vid_combo)

        bl.addWidget(_lbl("解析度:"))
        self._res_combo = QComboBox()
        self._res_combo.setFixedWidth(120)
        for w, h in RESOLUTIONS:
            self._res_combo.addItem(f"{w}×{h}", (w, h))
        self._res_combo.setCurrentIndex(1)  # 一般裝置保守預設；GC553G2 稍後自動套最佳模式
        bl.addWidget(self._res_combo)

        bl.addWidget(_lbl("FPS:"))
        self._fps_combo = QComboBox()
        self._fps_combo.setFixedWidth(70)
        for f in FRAMERATES:
            self._fps_combo.addItem(str(f), f)
        self._fps_combo.setCurrentIndex(2)  # 預設 120
        bl.addWidget(self._fps_combo)

        bl.addWidget(_lbl("格式:"))
        self._fmt_combo = QComboBox()
        self._fmt_combo.setFixedWidth(130)
        self._fmt_combo.addItem("NV12 未壓縮",   'nv12')   # 未壓縮，2K120 上限
        self._fmt_combo.addItem("MJPEG 4K",    'mjpeg')  # 壓縮，軟解/有 GPU→CPU 來回拷貝
        if nvc_decode.AVAILABLE:
            # NVDEC GPU 常駐零拷貝：4K120 滿格、最低延遲（解碼~270fps，遠超來源）
            self._fmt_combo.addItem("MJPEG 4K 零拷貝", 'mjpeg_gpu')
        self._fmt_combo.addItem('P010 · 10-bit', 'p010')
        self._fmt_combo.setCurrentIndex(0)
        bl.addWidget(self._fmt_combo)

        # MJPEG 去色帶（選用，預設關：會犧牲暗部微細節換取色帶平滑，依個人取捨）
        self._deband_cb = QCheckBox("去色帶")
        self._deband_cb.setStyleSheet("color:#ccc;")
        self._deband_cb.setChecked(False)
        self._deband_cb.toggled.connect(self._on_deband)
        bl.addWidget(self._deband_cb)

        bl = QHBoxLayout()
        bl.setContentsMargins(8, 2, 8, 2)
        settings_rows.addLayout(bl)
        bl.addWidget(_lbl("音訊輸入:"))
        self._ain_combo = QComboBox()
        self._ain_combo.setFixedWidth(200)
        bl.addWidget(self._ain_combo)

        bl.addWidget(_lbl("輸出:"))
        self._aout_combo = QComboBox()
        self._aout_combo.setFixedWidth(160)
        bl.addWidget(self._aout_combo)

        self._audio_btn = QPushButton("▶ 音訊")
        self._audio_btn.setFixedWidth(72)
        self._audio_btn.setCheckable(True)
        self._audio_btn.clicked.connect(self._toggle_audio)
        bl.addWidget(self._audio_btn)

        # ── 音量滑桿 ──
        bl.addWidget(_lbl("音量:"))
        self._vol_slider = QSlider(Qt.Horizontal)
        self._vol_slider.setFixedWidth(90)
        self._vol_slider.setRange(0, 200)       # 0% ~ 200%
        self._vol_slider.setValue(100)
        self._vol_slider.valueChanged.connect(self._on_volume)
        bl.addWidget(self._vol_slider)
        self._vol_lbl = _lbl("100%")
        self._vol_lbl.setFixedWidth(40)
        bl.addWidget(self._vol_lbl)

        # ── 音量條（即時電平表）──
        self._level_bar = QProgressBar()
        self._level_bar.setFixedWidth(120)
        self._level_bar.setFixedHeight(14)
        self._level_bar.setRange(0, 100)
        self._level_bar.setTextVisible(False)
        self._level_bar.setStyleSheet(
            "QProgressBar{background:#000;border:1px solid #333;border-radius:2px;}"
            "QProgressBar::chunk{background:#2ecc40;}")
        bl.addWidget(self._level_bar)

        # ── 音訊延遲（對嘴型：聲音超前畫面就往右加大）──
        bl.addWidget(_lbl("延遲:"))
        self._delay_slider = QSlider(Qt.Horizontal)
        self._delay_slider.setFixedWidth(90)
        self._delay_slider.setRange(-100, 400)
        self._delay_slider.setToolTip('調整音訊延遲；負值可減少補幀的自動補償，總延遲最低為零。')
        self._delay_slider.setValue(0)
        self._delay_slider.valueChanged.connect(self._on_delay)
        bl.addWidget(self._delay_slider)
        self._delay_lbl = _lbl("0ms")
        self._delay_lbl.setFixedWidth(46)
        bl.addWidget(self._delay_lbl)

        bl.addStretch()
        self._info = _lbl("等待訊號…")
        self._info.setStyleSheet("color:#888; font-size:12px;")
        # The current capture rate stays visible on the playback bar.

        hint = _lbl("F11 / Alt+Enter 全螢幕  |  Esc 離開")
        hint.setStyleSheet("color:#444; font-size:11px;")
        bl.addWidget(hint)

        root.addWidget(bar)
        self._advanced = QWidget()
        controls = QHBoxLayout(self._advanced)
        self._advanced.setObjectName('playbackBar')
        self._advanced.setStyleSheet('QWidget#playbackBar{background:#20252b;} '
                                     'QComboBox,QPushButton{min-height:25px;padding:0 7px;}')
        controls.setContentsMargins(10, 4, 10, 4)
        def choice(label, items, key, default, layout=controls):
            layout.addWidget(_lbl(label))
            combo = QComboBox()
            for title, value in items:
                combo.addItem(title, value)
            combo.setCurrentIndex(max(0, combo.findData(self._settings.value(key, default))))
            layout.addWidget(combo)
            return combo
        self._preset = choice('播放模式', [('自訂設定',''), ('SDR 原畫','sdr'), ('SDR 補幀 60','sdr60'),
                                ('SDR 補幀 120','sdr120'), ('HDR 原畫','off'),
                                ('HDR 補幀 60','60'), ('HDR 補幀 120','120')],
                                'hdr/preset', '')
        self._hdr_mode = choice('HDR 輸出', [('自動','auto'), ('原生 HDR','native'),
                                       ('轉 SDR','sdr')], 'hdr/output','auto', capture_controls)
        self._hdr_input = choice('輸入色彩', [('依裝置標記','auto'), ('PS5 HDR10／裝置色階','ps5'), ('指定 PQ 限幅','limited'),
                                         ('指定 PQ 全幅','full')], 'hdr/input','auto', capture_controls)
        self._fg = choice('目標幀率', [('原畫','off'), ('60 fps','60'), ('120 fps','120'),
                                    ('自動調整','auto')], 'hdr/fg','off')
        self._quality = choice('VFG 品質', [('建議檔位','recommended'), ('效能（Low）','low'),
                                         ('均衡（Medium）','medium'), ('高品質（High）','high')],
                               'vfg/quality', 'recommended')
        self._quality.setToolTip('建議檔位：60 fps 使用 High，120 fps／自動使用 Medium。手動品質套用於 SDR 與 HDR。')
        reconnect = QPushButton('重新連線')
        reconnect.setToolTip('用目前的格式重新開啟擷取卡')
        reconnect.clicked.connect(self._restart_capture)
        capture_controls.addWidget(reconnect)
        capture_controls.addStretch()
        controls.addWidget(self._info)
        controls.addStretch()
        self._confirm_hdr = QPushButton('PS5 已輸出 HDR10 · 開啟 HDR')
        self._confirm_hdr.setToolTip('使用主機已確認的 PQ／BT.2020 與擷取卡回報的色階。可在裝置設定手動指定色階。')
        self._confirm_hdr.clicked.connect(self._open_confirmed_hdr)
        controls.addWidget(self._confirm_hdr)
        self._confirm_hdr.hide()
        self._settings_btn = QPushButton('裝置與音訊')
        self._settings_btn.setCheckable(True)
        self._settings_btn.toggled.connect(bar.setVisible)
        controls.addWidget(self._settings_btn)
        self._mirror_btn = QPushButton('第二螢幕')
        self._mirror_btn.setToolTip('F9 開關遊戲副畫面；在副畫面雙擊可切換全螢幕')
        self._mirror_btn.clicked.connect(self._toggle_mirror)
        controls.addWidget(self._mirror_btn)
        self._lan_btn = QPushButton('內網串流')
        self._lan_btn.setToolTip('F10 開啟或管理瀏覽器直播')
        self._lan_btn.clicked.connect(self._open_lan)
        controls.addWidget(self._lan_btn)
        root.insertWidget(0, self._advanced)
        bar.hide()
        self._status = QLabel()
        self._status.setWordWrap(True)
        self._status.setStyleSheet('background:#151515;color:#ddd;padding:3px')
        root.addWidget(self._status)
        self._telemetry = self._settings.value('hdr/telemetry', False, type=bool)
        self._status.hide()

        # ── 影像區 ──
        self._gl = GLVideoWidget()
        root.addWidget(self._gl)
        self._hdr = HDRView()
        self._hdr.set_quality(self._quality.currentData())
        root.addWidget(self._hdr, 1)
        self._hdr.hide()
        self._hdr.status_changed.connect(self._show_hdr_message)
        self._overlay = QLabel(self._hdr)
        self._overlay.setAttribute(Qt.WA_NativeWindow)
        self._overlay.setAttribute(Qt.WA_TransparentForMouseEvents)
        self._overlay.setWordWrap(True)
        self._overlay.setStyleSheet(self._status.styleSheet())
        self._overlay.hide()

        self._populate_video()
        self._select_startup_video_profile()
        self._populate_audio()
        self._auto_start_audio()

        # ── 音量條更新計時器（約 30fps，含緩降）──
        self._meter_val = 0.0
        self._meter_timer = QTimer(self)
        self._meter_timer.timeout.connect(self._update_meter)
        self._meter_timer.start(33)

        # 影格拉取：高頻輪詢「最新格」來重畫，不靠 Qt 佇列遞送 → 不積壓、延遲有上限。
        # 實際重畫頻率被 vsync / 螢幕更新率夾住，輪詢只是確保不漏掉最新格。
        self._render_timer = QTimer(self)
        self._render_timer.setTimerType(Qt.PreciseTimer)
        self._render_timer.timeout.connect(self._pull_frame)
        self._render_timer.start(4)

        # 實測 fps：每秒讀擷取執行緒「真正解出的影格數」差值
        self._fmt_dims = (0, 0, 0)
        self._fps_prev = 0
        self._fps_t = time.time()
        self._fps_val = 0.0
        # 顯示端 fps（與「解碼 fps」對比，定位掉幀在解碼緒還是顯示端）
        self._disp_count = 0
        self._disp_prev = 0
        self._disp_val = 0.0
        self._demux_prev = 0       # GPU 路徑：demux 緒收到的封包率（確認分緒有餵滿 120）
        self._demux_val = 0.0
        self._peak_pkt = 0         # 上個量測窗的最大封包 / 最大單張解碼時間（診斷）
        self._peak_dec = 0.0
        self._fps_timer = QTimer(self)
        self._fps_timer.timeout.connect(self._update_fps)
        self._fps_timer.start(1000)

        self._vid_combo.currentIndexChanged.connect(self._on_video_device_changed)
        self._res_combo.currentIndexChanged.connect(self._on_video_profile_changed)
        self._fps_combo.currentIndexChanged.connect(self._on_video_profile_changed)
        self._fmt_combo.currentIndexChanged.connect(self._on_video_profile_changed)
        self._ain_combo.currentIndexChanged.connect(self._on_audio_dev_change)
        self._aout_combo.currentIndexChanged.connect(self._on_audio_dev_change)
        self._hdr_mode.currentIndexChanged.connect(self._output_changed)
        self._hdr_input.currentIndexChanged.connect(self._output_changed)
        self._fg.currentIndexChanged.connect(self._fg_changed)
        self._quality.currentIndexChanged.connect(self._quality_changed)
        self._preset.activated.connect(self._apply_preset)
        self._vol_slider.setValue(self._settings.value('audio/volume', 100, type=int))
        self._delay_slider.setValue(self._settings.value('audio/delay', 0, type=int))
        self._restart_capture()

    def _show_hdr_message(self, text):
        self._status.setText(text)
        self._display_status(True)

    def _display_status(self, enabled):
        self._status.setVisible(enabled and not self._is_fullscreen)
        floating = enabled and self._is_fullscreen and self._hdr.isVisible()
        if floating:
            self._overlay.setText(self._status.text())
            width = max(120, min(920, self._hdr.width() - 24))
            self._overlay.setGeometry(12, 12, width, max(28, self._overlay.heightForWidth(width)))
            self._overlay.raise_()
        self._overlay.setVisible(floating)

    def _apply_preset(self, index):
        target = self._preset.itemData(index)
        if not target or self._probe or not self._vid_combo.currentData():
            return
        self._recovery_note = ''
        self._confirm_hdr.hide()
        if target in ('sdr', 'sdr60', 'sdr120'):
            self._use_sdr(target[3:] or 'off')
            return
        if self._catalog:
            hdr = [m for m in self._catalog if m.codec == 'p010']
            if not hdr:
                self._sync_mode_label()
                self._show_hdr_message('此裝置沒有列出 P010，請選 SDR 播放。')
                return
            size = tuple(self._res_combo.currentData())
            mode = next((m for m in hdr if m.size == size), hdr[0])
        else:
            mode = (modes.Mode(3840,2160,30,'p010') if self._res_combo.currentData()[0] == 3840
                    else modes.Mode(2560,1440,60,'p010'))
        self._choose_mode(mode)
        for combo, value in ((self._hdr_mode, 'native'), (self._fg, target)):
            combo.blockSignals(True)
            self._set_combo_data(combo, value)
            combo.blockSignals(False)
        self._set_combo_data(self._preset, target)
        self._settings.setValue('hdr/fg', target)
        self._settings.setValue('hdr/output', 'native')
        cap = self._capture
        if (cap and cap.codec == 'p010' and cap.req_fps == self._fps_combo.currentData()
                and tuple(self._res_combo.currentData()) == (cap.req_w, cap.req_h)):
            if self._hdr.mode == 'native' and self._hdr.override == self._hdr_input.currentData():
                self._fg_changed()
            else:
                self._output_changed()
        else:
            self._on_video_profile_changed()

    def _sync_mode_label(self):
        current = self._fmt_combo.currentData()
        fg = self._fg.currentData()
        if current == 'p010':
            target = fg if self._hdr_mode.currentData() == 'native' else ''
        else:
            target = {'off':'sdr', '60':'sdr60', '120':'sdr120'}.get(fg, '')
        self._set_combo_data(self._preset, target if self._preset.findData(target) >= 0 else '')

    def _use_sdr(self, target='off'):
        device = self._vid_combo.currentData()
        size = tuple(self._res_combo.currentData())
        codec, fps = 'nv12', 60
        if self._last_sdr and self._last_sdr[0] == device:
            _, size, fps, codec = self._last_sdr
        if target != 'off':
            codec, fps = 'nv12', min(fps, _max_fps('nv12', size[0], device))
        if self._catalog:
            sdr = [m for m in self._catalog if m.codec != 'p010']
            if not sdr:
                self._sync_mode_label()
                self._show_hdr_message('此裝置沒有列出 SDR 模式，請嘗試轉 SDR 輸出。')
                self._hdr_trial_at = None
                return
            if target != 'off':
                nv12 = [m for m in sdr if m.codec == 'nv12']
                if nv12:
                    sdr = nv12
                else:
                    target = 'off'
                    self._recovery_note = '此卡沒有列出 NV12，已選 SDR 原畫。'
                    self._show_hdr_message(self._recovery_note)
            mode = min(sdr, key=lambda m:(m.size != size, m.codec != codec, abs(m.fps-fps)))
            codec, size, fps = mode.codec, mode.size, mode.fps
        self._settings.setValue('sdr/fg', target)
        self._choose_mode(modes.Mode(*size, fps, codec))
        for combo, value in ((self._fg, target),):
            combo.blockSignals(True)
            self._set_combo_data(combo, value)
            combo.blockSignals(False)
        cap = self._capture
        if not cap or (cap.codec, cap.req_w, cap.req_h, cap.req_fps) != (codec, *size, fps):
            self._on_video_profile_changed()
        else:
            self._fg_changed()
            self._display_status(bool(self._recovery_note))

    def _restore_after_hdr_error(self, reason):
        can_confirm = self._hdr.needs_source_confirmation
        self._retry_hdr = (tuple(self._res_combo.currentData()), self._fg.currentData())
        self._recovery_note = '已切回 SDR。' + reason
        self._use_sdr(self._fg.currentData())
        self._show_hdr_message(self._recovery_note)
        self._confirm_hdr.setVisible(can_confirm)

    def _open_confirmed_hdr(self):
        if self._retry_hdr:
            size, target = self._retry_hdr
            self._res_combo.blockSignals(True)
            self._set_combo_data(self._res_combo, size)
            self._res_combo.blockSignals(False)
            self._set_combo_data(self._hdr_input, 'ps5')
            self._apply_preset(self._preset.findData(target if target in ('off', '60', '120') else 'off'))

    def _output_changed(self):
        self._settings.setValue('hdr/input', self._hdr_input.currentData())
        self._settings.setValue('hdr/output', self._hdr_mode.currentData())
        self._sync_mode_label()
        if self._fmt_combo.currentData() == 'p010':
            self._hdr_trial_at = time.monotonic()
            self._hdr.configure(self._fps_combo.currentData(), self._hdr_mode.currentData(),
                                self._fg.currentData(), self._hdr_input.currentData())
            self._on_delay(self._delay_slider.value())

    def _quality_changed(self):
        quality = self._quality.currentData()
        self._settings.setValue('vfg/quality', quality)
        self._hdr.set_quality(quality)

    def _fg_changed(self):
        self._sync_mode_label()
        target = self._fg.currentData()
        codec = self._fmt_combo.currentData()
        self._settings.setValue('hdr/fg' if codec == 'p010' else 'sdr/fg', target)
        if codec != 'p010' and self._capture:
            if target != 'off' and codec != 'nv12':
                self._use_sdr(target)
                return
            self._capture.sdr_motion = target != 'off'
            self._gl.setVisible(target == 'off')
            self._hdr.setVisible(target != 'off')
            if target != 'off' and self._hdr.mode not in ('nv12', 'nv12_601'):
                self._hdr.configure(self._capture.req_fps, 'nv12', target, 'auto')
            elif target == 'off':
                self._hdr.release()
            self._display_status(bool(self._recovery_note or (target != 'off' and self._telemetry)))
        self._hdr.set_target(target)
        self._on_delay(self._delay_slider.value())

    def _on_audio_dev_change(self):
        self._audio.lan_stream = None
        output = self._aout_combo.currentData()
        name = ''
        if output is not None:
            dev = sd.query_devices(output)
            name = sd.query_hostapis(dev['hostapi'])['name'] + '|' + dev['name']
        self._settings.setValue('audio/output_name', name)
        self._save_audio_selection()
        # 切換輸入/輸出裝置時，若音訊正在播放就用新裝置重啟
        if self._audio_btn.isChecked():
            in_idx = self._ain_combo.currentData()
            if in_idx is not None:
                self._audio.start(in_idx, self._aout_combo.currentData())
            else:
                self._audio.stop()
                self._audio_btn.setChecked(False)
                self._audio_btn.setText("▶ 音訊")
        if self._lan:
            self._set_lan_audio()

    def _populate_video(self):
        # PyAV 走 dshow，需要「裝置名稱」而非 index，故 combo data 存名稱字串。
        self._vid_combo.blockSignals(True)
        self._vid_combo.clear()
        saved_device = self._settings.value("video/device", "", type=str)
        saved_idx = -1
        for label, _dev_id in list_dshow_video_devices():
            self._vid_combo.addItem(label, label)
            if label == saved_device:
                saved_idx = self._vid_combo.count() - 1
        if saved_idx < 0 and self._vid_combo.count():
            names = [self._vid_combo.itemText(i).lower() for i in range(self._vid_combo.count())]
            candidates = [i for i,n in enumerate(names) if 'virtual' not in n and any(t in n for t in
                          ('live gamer', 'gc553', 'elgato', 'avermedia', 'capture', 'hdmi', '擷取', '采集'))]
            if candidates:
                self._vid_combo.setCurrentIndex(next((i for i in candidates if modes.is_gc553g2(names[i])), candidates[0]))
            else:
                self._vid_combo.insertItem(0, '請選擇視訊裝置', '')
                self._vid_combo.setCurrentIndex(0)
        if self._vid_combo.count() == 0:
            self._vid_combo.addItem("無裝置", "")
        elif saved_idx >= 0:
            self._vid_combo.setCurrentIndex(saved_idx)
        self._vid_combo.blockSignals(False)

    @staticmethod
    def _set_combo_data(combo: QComboBox, wanted) -> bool:
        """QVariant 會把 tuple 取回成 list，不能依賴 QComboBox.findData。"""
        for i in range(combo.count()):
            value = combo.itemData(i)
            if isinstance(wanted, tuple) and isinstance(value, (tuple, list)):
                matched = tuple(value) == wanted
            else:
                matched = value == wanted
            if matched:
                combo.setCurrentIndex(i)
                return True
        return False

    def _profile_key(self, name):
        return 'devices/' + quote(self._vid_combo.currentData() or '', safe='') + '/' + name

    def _read_mode(self):
        device = self._vid_combo.currentData()
        key = self._profile_key('video/')
        if not self._settings.contains(key + 'width'):
            if not device or device != self._settings.value('profile/device', ''):
                return None
            key = 'profile/'
        return modes.Mode(self._settings.value(key+'width', 0, type=int),
                          self._settings.value(key+'height', 0, type=int),
                          self._settings.value(key+'fps', 0., type=float),
                          self._settings.value(key+'codec', '', type=str))

    def _replace_options(self, combo, items, selected):
        previous = combo.blockSignals(True)
        try:
            combo.clear()
            for label, data in items:
                combo.addItem(label, data)
            self._set_combo_data(combo, selected)
        finally:
            combo.blockSignals(previous)

    def _choose_mode(self, mode):
        size, fmt, fps = mode.size, mode.codec, mode.fps
        if self._catalog:
            sizes = sorted({m.size for m in self._catalog}, reverse=True)
            if size not in sizes:
                size = self._catalog[0].size
            subset = [m for m in self._catalog if m.size == size]
            codecs = list(dict.fromkeys(m.codec for m in subset))
            if fmt not in codecs:
                fmt = codecs[0]
            rates = sorted({m.fps for m in subset if m.codec == fmt}, reverse=True)
            fps = min(rates, key=lambda n: abs(n - fps))
            labels = {**modes.FORMATS, 'mjpeg_gpu':'MJPEG · GPU'}
        else:
            sizes, rates = RESOLUTIONS, FRAMERATES
            labels = {'nv12':'NV12 未壓縮', 'mjpeg':'MJPEG', 'p010':'P010 · 10-bit', 'yuyv422':'YUY2'}
            if nvc_decode.AVAILABLE:
                labels['mjpeg_gpu'] = 'MJPEG · GPU'
            codecs = list(labels)
        self._replace_options(self._res_combo, [(f'{w}×{h}', (w,h)) for w,h in sizes], size)
        self._replace_options(self._fmt_combo, [(labels[c],c) for c in codecs], fmt)
        self._replace_options(self._fps_combo, [(f'{f:g}', f) for f in rates], fps)

    def _stop_probe(self):
        if self._probe:
            proc, self._probe = self._probe, None
            proc.kill()
            proc.waitForFinished(1000)
            proc.deleteLater()

    def _select_startup_video_profile(self):
        self._stop_probe()
        self._catalog = []
        self._attempts = []
        self._mode_note = ''
        device = self._vid_combo.currentData() or ''
        saved = self._read_mode()
        fields = (self._res_combo, self._fmt_combo, self._fps_combo, self._preset, self._fg)
        for field in fields:
            field.setEnabled(bool(device))
        if not device:
            self._info.setText('請連接擷取卡，再按「重新掃描」。')
            return
        if modes.is_gc553g2(device):
            default = (modes.Mode(3840,2160,120,'mjpeg_gpu') if nvc_decode.AVAILABLE
                       else modes.Mode(2560,1440,120,'nv12'))
            self._choose_mode(saved if saved and (saved.codec != 'mjpeg_gpu' or nvc_decode.AVAILABLE) else default)
            if not saved or saved.codec == 'mjpeg_gpu':
                self._attempts = [modes.Mode(3840,2160,60,'nv12'), modes.Mode(1920,1080,60,'nv12')]
            return

        # Query only the selected device. Discard late answers after a switch.
        for field in fields:
            field.setEnabled(False)
        proc = self._probe = QProcess(self)
        def ready(*_):
            if self._probe is not proc:
                return
            self._probe = None
            found = modes.parse_modes(bytes(proc.readAllStandardError()).decode('utf8','replace'))
            proc.deleteLater()
            self._mode_note = '驅動候選模式' if found else '無法列舉，使用手動候選模式'
            self._catalog = found or modes.manual_modes()
            if nvc_decode.AVAILABLE:
                self._catalog.extend([modes.Mode(*m.size,m.fps,'mjpeg_gpu') for m in self._catalog
                                      if m.codec == 'mjpeg'])
            first = saved if saved in self._catalog else self._catalog[0]
            self._choose_mode(first)
            self._attempts = modes.alternatives(self._catalog, first)
            for field in fields:
                field.setEnabled(True)
            self._restart_capture()
        proc.finished.connect(ready)
        proc.errorOccurred.connect(ready)
        timer = QTimer(proc)
        timer.setSingleShot(True)
        timer.timeout.connect(proc.kill)
        timer.start(5000)
        proc.start('ffmpeg', ['-hide_banner','-f','dshow','-list_options','true','-i','video='+device])

    def _save_video_profile(self, confirmed=False):
        cap = self._capture
        if not confirmed or not cap or cap is self._saved_capture or self._probe:
            return
        if cap.device_name != self._vid_combo.currentData() or self._deferred_capture_action:
            return
        self._saved_capture = cap
        self._attempts.clear()
        self._settings.setValue("video/device", cap.device_name)
        self._settings.setValue("profile/device", cap.device_name)
        for key, value in (('width',cap.req_w), ('height',cap.req_h), ('fps',cap.req_fps), ('codec',cap.codec)):
            self._settings.setValue(self._profile_key('video/'+key), value)
            self._settings.setValue("profile/"+key, value)

    def _on_video_device_changed(self):
        self._last_sdr = None
        self._recovery_note = ''
        self._retry_hdr = None
        self._confirm_hdr.hide()
        self._select_startup_video_profile()
        self._select_matching_audio()
        self._restart_capture()

    def _rescan(self):
        self._populate_video()
        self._on_video_device_changed()

    def _on_video_profile_changed(self):
        self._attempts = []
        if self._catalog:
            self._choose_mode(modes.Mode(*self._res_combo.currentData(), self._fps_combo.currentData(),
                                         self._fmt_combo.currentData()))
        elif self._fmt_combo.currentData() == 'p010':
            is4k = self._res_combo.currentData()[0] == 3840
            self._choose_mode(modes.Mode(3840,2160,30,'p010') if is4k else modes.Mode(2560,1440,60,'p010'))
        self._restart_capture()

    def _after_capture_finished(self):
        if self._deferred_capture_action and self.sender() is self._capture:
            action, self._deferred_capture_action = self._deferred_capture_action, None
            action()

    def _restart_capture(self):
        dev_name     = self._vid_combo.currentData() or ""
        req_w, req_h = self._res_combo.currentData() or (1920, 1080)
        req_fps      = self._fps_combo.currentData() or 60
        codec        = self._fmt_combo.currentData() or 'nv12'
        if self._capture and self._capture.isRunning():
            self._deferred_capture_action = self._restart_capture
            self._capture.request_stop()
            self._info.setText('正在切換擷取模式…')
            return
        self._fmt_dims = (0, 0, 0)
        self._saved_capture = None
        self._deferred_capture_action = None
        if self._probe or not dev_name:
            self._capture = None
            self._info.setText('正在讀取裝置支援的格式…' if self._probe else '請連接擷取卡，再按「重新掃描」。')
            return
        self._info.setText(self._mode_note or '等待訊號…')
        # 切換來源/格式前重置 CUDA-GL 註冊：避免殘留註冊讓下一輪 respec 失敗（1282/黑屏）
        try:
            self._gl.makeCurrent()
            self._gl.cleanup_nvc()
            self._gl.doneCurrent()
        except Exception:
            pass
        is_p010 = codec == 'p010'
        target = self._settings.value('hdr/fg' if is_p010 else 'sdr/fg', 'off') if codec in ('p010','nv12') else 'off'
        self._fg.blockSignals(True)
        self._set_combo_data(self._fg, target)
        self._fg.blockSignals(False)
        sdr_motion = codec == 'nv12' and target != 'off'
        self._hdr.configure(min(req_fps, _max_fps(codec, req_w, dev_name)), self._hdr_mode.currentData() if is_p010 else 'nv12',
                            target, self._hdr_input.currentData())
        self._gl.setVisible(not (is_p010 or sdr_motion))
        self._hdr.setVisible(is_p010 or sdr_motion)
        self._hdr.telemetry_enabled = self._telemetry
        self._hdr_trial_at = time.monotonic() if is_p010 else None
        self._sync_mode_label()
        if is_p010:
            self._recovery_note = ''
            self._confirm_hdr.hide()
        self._display_status(bool(self._recovery_note) or (is_p010 and self._telemetry))
        self._hdr_mode.setEnabled(is_p010)
        self._fg.setEnabled(codec in ('p010','nv12') or not self._catalog)
        self._quality.setEnabled(self._fg.isEnabled())
        self._on_delay(self._delay_slider.value())
        self._fps_prev = self._disp_prev = self._disp_count = self._demux_prev = 0
        self._capture = CaptureThread(dev_name, req_w, req_h, req_fps, codec)
        self._capture.sdr_motion = sdr_motion
        self._capture.lan_stream = self._lan
        self._deferred_capture_action = None
        self._capture.finished.connect(self._after_capture_finished)
        self._capture.format_changed.connect(self._on_format_changed)
        self._capture.frame_ready.connect(self._pull_frame)  # 跨緒 queued：到貨即重繪
        self._capture.start()

    # 同一個 HDMI 音訊會被列舉在多個 host API。MME 最相容（實測可出聲），
    # WDM-KS 用 PortAudio 預設參數最容易 -9996，故排最後。
    _HOSTAPI_RANK = {
        'MME': 0, 'Windows WASAPI': 1, 'Windows DirectSound': 2, 'Windows WDM-KS': 3,
    }

    @classmethod
    def _audio_input_score(cls, video_name: str, audio_name: str, api: str):
        """依產品名稱配對實體擷取音訊；回傳 None 代表絕不能自動選。"""
        video = video_name.lower().strip()
        audio = audio_name.lower().strip()
        if any(marker in audio for marker in ('virtual', 'not to use')):
            return None

        # Live Gamer Ultra 2.1-Video -> Live Gamer Ultra 2.1
        video_base = re.sub(r'[\s_-]*(video|camera)$', '', video).strip()
        score = 0
        if video_base and len(video_base) >= 6 and video_base in audio:
            score += 1000
        elif 'live gamer ultra' in video and 'live gamer ultra' in audio:
            # PortAudio/Windows MME 會把長裝置名截斷，但產品族仍足以唯一配對。
            score += 1000
        elif 'live gamer' in video and 'live gamer' in audio:
            score += 600
        elif 'gc553' in video and ('gc553' in audio or 'live gamer ultra 2.1' in audio):
            score += 600
        else:
            return None                 # 不拿其他麥克風或其他擷取卡來湊

        if 'hdmi/line in' in audio:
            score += 300
        elif 'hdmi' in audio or 'digital audio' in audio:
            score += 200
        elif 'line in' in audio:
            score += 100
        if 'microphone' in audio or '麥克風' in audio:
            score -= 100

        # 同名裝置出現在四種 host API；MME 是本機實測最穩定者。
        score += 100 - 20 * cls._HOSTAPI_RANK.get(api, 10)
        return score

    def _populate_audio(self):
        # 輸出第一項固定為 Windows 預設（device=None），最穩、最不會選錯裝置
        self._ain_combo.addItem("無相符音訊輸入", None)
        self._aout_combo.addItem("Windows 預設", None)
        hostapis = sd.query_hostapis()
        devices  = sd.query_devices()
        self._audio_inputs = []
        for i, d in enumerate(devices):
            if d['max_input_channels'] > 0:
                api = hostapis[d['hostapi']]['name']
                self._ain_combo.addItem(f"{i}: [{api}] {d['name']}", i)
                self._audio_inputs.append({
                    'combo_idx': self._ain_combo.count() - 1,
                    'device_idx': i,
                    'name': d['name'],
                    'api': api,
                })
            if d['max_output_channels'] > 0:
                self._aout_combo.addItem(f"{i}: {d['name']}", i)
        self._select_matching_audio()
        saved = self._settings.value('audio/output_name', '', type=str)
        for idx in range(1, self._aout_combo.count()):
            dev = devices[self._aout_combo.itemData(idx)]
            if saved == hostapis[dev['hostapi']]['name'] + '|' + dev['name']:
                self._aout_combo.setCurrentIndex(idx)
                break

    def _select_matching_audio(self):
        video_name = self._vid_combo.currentData() or ""

        # 使用者若曾針對同一視訊裝置手動選過有效端點，優先沿用穩定名稱，不記易變的 index。
        saved_video = self._settings.value("audio/video_device", "", type=str)
        saved_name = self._settings.value("audio/input_name", "", type=str)
        saved_api = self._settings.value("audio/input_api", "", type=str)
        if self._settings.contains(self._profile_key('audio/name')):
            saved_name = self._settings.value(self._profile_key('audio/name'), '', type=str)
            saved_api = self._settings.value(self._profile_key('audio/api'), '', type=str)
            saved_video = video_name
        if saved_video == video_name:
            for item in self._audio_inputs:
                if item['name'] == saved_name and item['api'] == saved_api and \
                        self._audio_input_score(video_name, item['name'], item['api']) is not None:
                    self._ain_combo.setCurrentIndex(item['combo_idx'])
                    return

        best_item = None
        best_score = -1
        for item in self._audio_inputs:
            score = self._audio_input_score(video_name, item['name'], item['api'])
            if score is not None and score > best_score:
                best_score, best_item = score, item
        self._ain_combo.setCurrentIndex(best_item['combo_idx'] if best_item else 0)
        self._save_audio_selection()

    def _save_audio_selection(self):
        combo_idx = self._ain_combo.currentIndex()
        item = next((x for x in getattr(self, '_audio_inputs', [])
                     if x['combo_idx'] == combo_idx), None)
        if item is None:
            return
        self._settings.setValue("audio/video_device", self._vid_combo.currentData() or "")
        self._settings.setValue("audio/input_name", item['name'])
        self._settings.setValue("audio/input_api", item['api'])
        self._settings.setValue(self._profile_key('audio/name'), item['name'])
        self._settings.setValue(self._profile_key('audio/api'), item['api'])

    def _auto_start_audio(self):
        in_idx = self._ain_combo.currentData()
        if in_idx is not None:
            self._audio.start(in_idx, self._aout_combo.currentData())
            self._audio_btn.setChecked(True)
            self._audio_btn.setText("■ 音訊")

    def _toggle_audio(self, checked: bool):
        if checked:
            in_idx = self._ain_combo.currentData()
            if in_idx is not None:
                self._audio.start(in_idx, self._aout_combo.currentData())
                self._audio_btn.setText("■ 音訊")
        else:
            self._audio.stop()
            self._audio_btn.setText("▶ 音訊")

    def _on_deband(self, checked: bool):
        self._gl.deband = checked

    def _on_volume(self, value: int):
        self._settings.setValue('audio/volume', value)
        self._audio.gain = value / 100.0
        self._vol_lbl.setText(f"{value}%")

    def _on_delay(self, value: int):
        self._settings.setValue('audio/delay', value)
        self._audio.set_delay_ms(value + self._hdr.pacer.lookahead * 1000)
        self._delay_lbl.setText(f"{value}ms")

    def _update_meter(self):
        peak = self._audio.level * 100.0
        # 上升即時、下降緩降，看起來像真正的電平表
        self._meter_val = peak if peak >= self._meter_val else self._meter_val * 0.8
        self._level_bar.setValue(int(self._meter_val))
        # 接近爆音時轉紅
        color = "#ff4136" if self._meter_val > 90 else "#2ecc40"
        self._level_bar.setStyleSheet(
            "QProgressBar{background:#000;border:1px solid #333;border-radius:2px;}"
            f"QProgressBar::chunk{{background:{color};}}")

    def _pull_frame(self):
        cap = self._capture
        renderer = self._hdr.renderer
        if renderer and (self._lan or renderer.lan_enabled):
            stream = self._lan
            enabled = bool(stream and (stream.demand['smooth'] or stream.demand['avc']) and self._hdr.pacer.effective)
            try:
                if not enabled or time.perf_counter() >= self._lan_render_retry:
                    renderer.set_lan(enabled)
                if renderer.lan_enabled:
                    for _ in range(3):
                        result = renderer.read_lan()
                        if result is None:
                            break
                        stream.rendered_video(*result)
                    renderer.pump_lan_midpoint()
                    stream.render_problem = ''
            except RuntimeError as exc:
                renderer.set_lan(False)
                self._lan_render_retry = time.perf_counter() + 2
                if stream:
                    stream.render_problem = str(exc)
        if cap is not None and not self._deferred_capture_action:
            f = cap.get_latest()
            if f is not None:
                if cap.codec != 'p010':
                    self._save_video_profile(confirmed=True)
                if self._lan is not None and cap.codec != 'mjpeg_gpu':
                    if isinstance(f, tuple) and len(f) == 2:
                        source, arrival = f
                        override = self._hdr_input.currentData()
                        full = override == 'full' or (override != 'limited' and source.color_range == 2)
                        self._lan.video(source, cap.codec, arrival, full)
                    else:
                        self._lan.video(f, cap.codec, time.perf_counter())
                if cap.codec == 'p010' or cap.sdr_motion:
                    if not isinstance(f, tuple) or len(f) != 2:
                        return  # Mailbox may contain one original-mode frame during a hot switch.
                    self._hdr.accept(*f)
                    if self._hdr.problem:
                        if cap.codec == 'p010':
                            if (self._hdr_mode.currentData() == 'native' and
                                    'requires Windows HDR' in self._hdr.problem):
                                # The input is valid. Allow selecting Auto without reopening the card.
                                if self._hdr_trial_at is None:
                                    self._hdr_trial_at = time.monotonic()
                                self._show_hdr_message('此螢幕未啟用 HDR。請選「自動」或「轉 SDR」，逾時後切回 SDR 擷取。')
                                return
                            self._restore_after_hdr_error(self._hdr.problem)
                        else:
                            self._recovery_note = '補幀暫停。' + self._hdr.problem
                            self._use_sdr('off')
                            self._show_hdr_message(self._recovery_note)
                        return
                    if self._hdr_trial_at is not None and self._hdr.pacer.count['present']:
                        self._hdr_trial_at = None
                        self._save_video_profile(confirmed=True)
                    self._audio.set_delay_ms(self._delay_slider.value() + self._hdr.pacer.lookahead * 1000)
                    return
                if isinstance(f, tuple) and len(f) == 2:
                    return
                self._last_sdr = (cap.device_name, (cap.req_w, cap.req_h), cap.req_fps, cap.codec)
                self._gl.put_frame(f)
                if self._mirror is not None:
                    self._mirror.gl.deband = self._gl.deband
                    self._mirror.gl.put_frame(f)
                self._disp_count += 1     # 真正送上畫面的影格數

    def _on_format_changed(self, w: int, h: int, fps: float):
        self._fmt_dims = (w, h, fps)
        self._refresh_info()

    def _update_fps(self):
        cap = self._capture
        if cap is None or self._deferred_capture_action:
            return
        if not cap.frames and cap.open_failures:
            if self._attempts and (cap.open_failures >= 2 or not cap.isRunning()):
                self._choose_mode(self._attempts.pop(0))
                self._mode_note = '上一模式未能開啟，正在試下一組設定。'
                self._restart_capture()
            else:
                self._info.setText(cap.last_error)
            return
        now = time.time()
        dt = now - self._fps_t
        if dt > 0:
            self._fps_val = (cap.frames - self._fps_prev) / dt
            self._disp_val = (self._disp_count - self._disp_prev) / dt
            self._demux_val = (cap.demux_count - self._demux_prev) / dt
        self._fps_prev = cap.frames
        self._disp_prev = self._disp_count
        self._demux_prev = cap.demux_count
        self._fps_t = now
        # 讀走並歸零峰值診斷（每秒一窗）
        self._peak_pkt, cap.peak_pkt_b = getattr(cap, 'peak_pkt_b', 0), 0
        self._peak_dec, cap.peak_dec_ms = getattr(cap, 'peak_dec_ms', 0.0), 0.0
        self._refresh_info()
        if cap.codec == 'p010' or cap.sdr_motion:
            if self._hdr_trial_at is not None and time.monotonic() - self._hdr_trial_at > 6 and self.isVisible() and not self.isMinimized():
                self._restore_after_hdr_error(cap.last_error or self._hdr.problem or '六秒內未收到可顯示的 P010 影格。')
                return
            status = cap.last_error or self._hdr.summary(cap.frames, cap.drop_count)
            if self._recovery_note:
                status = self._recovery_note + ('\n' + status if self._telemetry else '')
            self._status.setText(status + f'  ·  音訊 {self._audio.delay_ms:.0f} ms')
            waiting = not self._hdr.last_arrival or time.perf_counter() - self._hdr.last_arrival > 1.5
            fg_failed = self._hdr.pacer.reason.startswith('FG unavailable:')
            self._display_status(bool(self._recovery_note or cap.last_error or self._hdr.problem or
                                      self._telemetry or waiting or fg_failed))
            rates = getattr(self._hdr, 'rates', {})
            state = self._hdr.renderer.output_state if self._hdr.renderer else '等待輸出'
            self._info.setText(f'{cap.req_w}×{cap.req_h} · {state} ｜ 擷取 {self._fps_val:.0f} · '
                               f'生成 {rates.get("generated",0):.0f} · 提交 {rates.get("present",0):.0f} fps')

    def _refresh_info(self):
        w, h, req = self._fmt_dims
        if not w:
            return
        s = f"{w}×{h} @ {req:.0f}fps  ｜  解碼 {self._fps_val:.0f} ｜ 顯示 {self._disp_val:.0f} fps"
        cap = self._capture
        if cap is not None and getattr(cap, 'demux_count', 0):   # GPU 零拷貝路徑才有
            s += f" ｜ 收 {self._demux_val:.0f}"
            if getattr(cap, 'skip_count', 0):
                s += f" 跳{cap.skip_count}"
            if getattr(cap, 'drop_count', 0):
                s += f" 丟{cap.drop_count}"
            if self._peak_pkt:
                s += f" ｜ 峰{self._peak_pkt/1e6:.1f}MB/{self._peak_dec:.0f}ms"
        self._info.setText(s)

    def _open_lan(self):
        if self._lan_dialog is not None:
            self._lan_dialog.show()
            self._lan_dialog.raise_()
            return
        dialog = QDialog(self)
        dialog.setWindowTitle('測試功能 · 內網串流')
        layout = QVBoxLayout(dialog)
        try:
            from lan_stream import LanStream, lan_address
            stream = LanStream(lan_address())
            stream.start()
        except (ImportError, OSError) as exc:
            dialog.setAttribute(Qt.WA_DeleteOnClose)
            layout.addWidget(QLabel(f'無法啟動內網串流：{exc}'))
            dialog.show()
            return
        self._lan = stream
        self._lan_dialog = dialog
        self._lan_btn.setText('串流中')
        if self._capture:
            self._capture.lan_stream = stream
        self._set_lan_audio()
        layout.addWidget(QLabel('在內網瀏覽器開啟此網址'))
        row = QHBoxLayout()
        url = QLineEdit(stream.url)
        url.setReadOnly(True)
        row.addWidget(url)
        copy = QPushButton('複製網址')
        copy.clicked.connect(lambda: QApplication.clipboard().setText(stream.url))
        row.addWidget(copy)
        layout.addLayout(row)
        status = QLabel()
        layout.addWidget(status)
        timer = QTimer(dialog)
        def refresh():
            status.setText(stream.problem or stream.render_problem or
                           f'{stream.viewers} 人觀看 · 擷取 {stream.source_fps} fps\n{stream.viewer_summary}')
        timer.timeout.connect(refresh)
        refresh()
        timer.start(500)
        stop = QPushButton('停止串流')
        stop.clicked.connect(self._stop_lan)
        layout.addWidget(stop)
        dialog.show()

    def _set_lan_audio(self):
        item = next((i for i in self._audio_inputs if i['combo_idx'] == self._ain_combo.currentIndex()), None)
        is_card = item and self._audio_input_score(self._vid_combo.currentData() or '',
                                                  item['name'], item['api']) is not None
        self._audio.lan_stream = self._lan if is_card else None

    def _stop_lan(self):
        if self._lan is None:
            return
        self._audio.lan_stream = None
        if self._capture:
            self._capture.lan_stream = None
        self._lan.stop()
        self._lan = None
        self._lan_dialog.close()
        self._lan_dialog.deleteLater()
        self._lan_dialog = None
        self._lan_btn.setText('內網串流')

    def _toggle_mirror(self):
        if self._mirror is not None:
            self._mirror.close()
            return
        target = next((s for s in QApplication.screens() if s != self.screen()), None)
        if target is None:
            self.statusBar().showMessage('請接上第二台螢幕，並將 Windows 顯示模式設為延伸。', 5000)
            return
        try:
            self._mirror = MirrorView(self._hdr, GLVideoWidget(), target)
        except OSError as error:
            self.statusBar().showMessage(str(error), 5000)
            return
        self._mirror.destroyed.connect(self._mirror_closed)
        self._mirror_btn.setText('關閉第二畫面')
        self._mirror.show()

    def _mirror_closed(self):
        self._mirror = None
        self._mirror_btn.setText('第二螢幕')

    def keyPressEvent(self, e):
        key = e.key()
        if key in (Qt.Key_F5, Qt.Key_F6, Qt.Key_F7):
            if self._probe or not self._vid_combo.currentData():
                return
            if not self._fg.isEnabled():
                self._use_sdr({Qt.Key_F5:'off', Qt.Key_F6:'60', Qt.Key_F7:'120'}[key])
                return
            self._set_combo_data(self._fg, {Qt.Key_F5:'off', Qt.Key_F6:'60', Qt.Key_F7:'120'}[key])
        elif key == Qt.Key_F8:
            self._telemetry = not self._telemetry
            self._settings.setValue('hdr/telemetry', self._telemetry)
            self._hdr.telemetry_enabled = self._telemetry
            if self._hdr.renderer:
                self._hdr.renderer.set_telemetry(self._telemetry)
            self._display_status(bool(self._recovery_note or (self._hdr.isVisible() and (self._telemetry or self._hdr.problem))))
        elif key == Qt.Key_F9:
            self._toggle_mirror()
        elif key == Qt.Key_F10:
            self._open_lan()
        elif key == Qt.Key_F11 or (key == Qt.Key_Return and e.modifiers() & Qt.AltModifier):
            self._toggle_fullscreen()
        elif key == Qt.Key_Escape and self._is_fullscreen:
            self._toggle_fullscreen()
        else:
            super().keyPressEvent(e)

    def _toggle_fullscreen(self):
        # Windows 上 showFullScreen/showNormal 來回會弄壞視窗框架與幾何
        # （無標題列假視窗化、下次全螢幕偏移、視窗縮小——最大化與一般視窗都會中）。
        # 官方強健做法：進場前 saveGeometry() 存完整狀態，退出後 restoreGeometry() 整包還原。
        if not self._is_fullscreen:
            self._is_fullscreen = True
            self._saved_geo = self.saveGeometry()
            self._bar.hide()
            self._advanced.hide()
            self.showFullScreen()
        else:
            self._is_fullscreen = False
            self.showNormal()
            if self._saved_geo is not None:
                # showNormal 的狀態轉換是非同步的：立刻還原一次，
                # 50ms 後（WM 完成退場）再補一次，避免被 WM 的幾何更新蓋掉（大小跑掉）
                self.restoreGeometry(self._saved_geo)
                QTimer.singleShot(
                    50, lambda g=self._saved_geo: self.restoreGeometry(g))
            self._bar.setVisible(self._settings_btn.isChecked())
            self._advanced.show()
        self._display_status(bool(self._recovery_note or (self._hdr.isVisible() and (self._telemetry or self._hdr.problem))))

    def closeEvent(self, e):
        self._stop_probe()
        self._stop_lan()
        if self._mirror is not None:
            self._mirror.close()
        self._hdr.release()
        self._meter_timer.stop()
        self._render_timer.stop()
        self._fps_timer.stop()
        if self._capture:
            self._capture.stop()
            if self._capture.isRunning():
                self._show_hdr_message('等待擷取裝置關閉。')
                self._deferred_capture_action = self.close
                e.ignore()
                return
        try:
            self._gl.makeCurrent()
            self._gl.cleanup_nvc()
            self._gl.doneCurrent()
        except Exception:
            pass
        nvc_decode.release_context()
        self._audio.stop()
        super().closeEvent(e)


def _lbl(text: str) -> QLabel:
    l = QLabel(text)
    l.setStyleSheet("color:#ccc;")
    return l


# ─── Entry point ──────────────────────────────────────────────────────────────

if __name__ == '__main__':
    # ── Windows 即時性強化（對 NV12/MJPEG 全路徑都有利）──
    # 1ms 系統計時器：讓 Event.wait / QTimer 的喚醒誤差從 ~15.6ms 降到 ~1ms
    try:
        ctypes.windll.winmm.timeBeginPeriod(1)
    except Exception:
        pass
    # 高優先權：120fps 即時管線不被背景程式搶走時間片
    try:
        ctypes.windll.kernel32.SetPriorityClass(
            ctypes.windll.kernel32.GetCurrentProcess(), 0x00000080)  # HIGH_PRIORITY_CLASS
    except Exception:
        pass
    # GIL 切換間隔 5ms→1ms：三條執行緒(demux/decode/GUI)互等 GIL 的尖峰變小
    sys.setswitchinterval(0.001)

    fmt = QSurfaceFormat()
    fmt.setVersion(3, 3)
    fmt.setProfile(QSurfaceFormat.OpenGLContextProfile.CoreProfile)
    # vsync 預設開（畫面穩、不撕裂）。要榨最低顯示延遲：
    #   python preview.py --novsync     （可能輕微撕裂；若螢幕開 G-Sync/VRR 幾乎無感）
    fmt.setSwapInterval(0 if '--novsync' in sys.argv else 1)
    QSurfaceFormat.setDefaultFormat(fmt)

    app = QApplication(sys.argv)
    app.setStyle('Fusion')

    win = MainWindow()
    win.show()
    sys.exit(app.exec())
