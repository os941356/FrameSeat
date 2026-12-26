"""Qt host for P010 capture and DXGI presentation. Existing SDR modes stay in OpenGL."""
from collections import Counter, deque
import ctypes
from ctypes import wintypes
import time

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import QWidget

from frame_pacing import FramePacer
from nvidia_vfg import selected_model


class HDRSourceUnconfirmed(ValueError):
    pass


def hdr_input(frame, override):
    if override == 'ps5':
        if int(frame.color_range) not in (1, 2):
            raise ValueError('裝置未提供色階範圍；請在「裝置與音訊」指定限幅或全幅，再選 HDR。')
        full = int(frame.color_range) == 2
        return full, 'PS5 指定 PQ/2020 · ' + ('Full' if full else 'Limited')
    if override != 'auto':
        return override == 'full', 'PQ/2020 · 手動 ' + ('Full' if override == 'full' else 'Limited')
    trc, matrix = int(frame.color_trc), int(frame.colorspace)
    if trc != 16 or matrix != 9 or int(frame.color_primaries) not in (2, 9):
        raise HDRSourceUnconfirmed('擷取卡未標記 PQ/BT.2020。若 PS5 的目前影像輸出是 HDR10，可直接指定。')
    if int(frame.color_range) not in (1, 2):
        raise ValueError('裝置未提供色階範圍；請在「裝置與音訊」指定 PS5 的 PQ 限幅或全幅。')
    return int(frame.color_range) == 2, 'PQ/2020 · ' + ('Full' if frame.color_range == 2 else 'Limited')


class HDRView(QWidget):
    status_changed = Signal(str)
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WA_NativeWindow)
        self.setAttribute(Qt.WA_PaintOnScreen)
        self.setAttribute(Qt.WA_NoSystemBackground)
        self.setFocusPolicy(Qt.NoFocus)
        self.renderer = None
        self.pacer = FramePacer(60)
        self.quality = 'recommended'
        self.mode = 'auto'
        self.override = 'auto'
        self.problem = ''
        self.source = '待訊號'
        self.retry_at = 0.
        self.needs_source_confirmation = False
        self.last_arrival = 0.
        self.dimensions = (0, 0)
        self.last_counts = Counter()
        self.last_report = time.perf_counter()
        self.last_ts = None
        self.telemetry_enabled = False
        self.dxgi_sample = None
        self.input_size = (0, 0)
        self.serials = (0, 0)
        self.gpu_samples = deque(maxlen=300)
        self.motion_samples = deque(maxlen=300)
        self._tick = QTimer(self)
        self._tick.setTimerType(Qt.PreciseTimer)
        self._tick.setInterval(1)
        self._tick.timeout.connect(self.tick)

    def paintEngine(self):
        return None

    def paintEvent(self, event):
        pass  # Owned by the HWND swap chain

    def configure(self, hz, mode, target, override):
        self.release()
        self.pacer = FramePacer(hz, target)
        self.mode, self.override = mode, override
        self.retry_at = self.last_arrival = 0.
        self.needs_source_confirmation = False
        self.last_ts = None
        self.problem = ''
        self.source = '待訊號'
        self.last_counts = Counter()
        self.last_report = time.perf_counter()
        self.dxgi_sample = None
        self.serials = (0, 0)
        self.gpu_samples.clear()
        self.motion_samples.clear()

    def set_target(self, mode):
        self.pacer.set_target(mode)
        if self.renderer:
            self.renderer.set_history(mode != 'off')
            self._set_renderer_model()
        self._tick.stop()

    def _set_renderer_model(self):
        target = self.pacer.requested
        model, _ = selected_model(target, self.quality)
        self.renderer.set_vfg_quality(model, model == 2 and target in ('120', 'auto'))

    def set_quality(self, preference):
        if preference != self.quality:
            self.quality = preference
            self.set_target(self.pacer.requested)

    def release(self):
        self._tick.stop()
        self.pacer.reset_pair()
        if self.renderer is not None:
            self.renderer.close()
            self.renderer = None

    def _error(self, message):
        if self.problem != message:
            self.problem = message
            self.status_changed.emit(message)

    def _size(self):
        rect = wintypes.RECT()
        hwnd = int(self.winId())
        if not ctypes.windll.user32.GetClientRect(wintypes.HWND(hwnd), ctypes.byref(rect)):
            raise OSError('GetClientRect failed')
        return max(1, rect.right), max(1, rect.bottom)

    def _ensure(self):
        from hdr_renderer import Renderer
        size = self._size()
        if self.renderer is None:
            self.renderer = Renderer(int(self.winId()), *size, self.mode)
            self.renderer.set_history(self.pacer.requested != 'off')
            self._set_renderer_model()
            self.renderer.set_telemetry(self.telemetry_enabled)
        elif size != self.dimensions:
            self.renderer.resize(*size)
        self.dimensions = size

    def accept(self, frame, arrival):
        now = time.perf_counter()
        if not self.isVisible() or now < self.retry_at:
            return
        try:
            if self.mode in ('nv12', 'nv12_601'):
                if getattr(getattr(frame, 'format', None), 'name', None) != 'nv12':
                    raise ValueError('SDR 補幀需要 NV12 影像。')
                matrix = int(frame.colorspace)
                use_601 = matrix in (5, 6) or (matrix == 2 and frame.height <= 576)
                next_mode = 'nv12_601' if use_601 else 'nv12'
                if self.mode != next_mode:
                    self.mode = next_mode
                    if self.renderer:
                        self.renderer.set_mode(next_mode)
                    self.pacer.reset_pair()
                full = int(frame.color_range) == 2
                self.source = 'SDR ' + ('BT.601' if use_601 else 'BT.709') + (' Full' if full else ' Limited')
            else:
                full, self.source = hdr_input(frame, self.override)
            self._ensure()
            self.renderer.set_chroma_siting(getattr(frame, 'chroma_siting', 0))
            ts = getattr(frame, 'timestamp_seconds', None) if self.mode not in ('nv12', 'nv12_601') else frame.time
            if ts is None:
                ts = arrival
            if self.last_ts is not None and (ts <= self.last_ts or ts - self.last_ts > .25):
                self.pacer.reset_pair()
            self.last_ts = ts
            self.last_arrival = arrival
            self.input_size = (frame.width, frame.height)
            self.pacer.monitor_native = self.telemetry_enabled
            self.pacer.push(self.renderer, frame, arrival, ts, full)
            if self.pacer.slots and not self._tick.isActive():
                self._tick.start()
            self.problem = ''
            if self.telemetry_enabled:
                gs, gpu, ms, motion = self.renderer.gpu_timing
                if gs != self.serials[0] and gpu >= 0:
                    self.gpu_samples.append(gpu)
                if ms != self.serials[1] and motion >= 0:
                    self.motion_samples.append(motion)
                self.serials = gs, ms
        except Exception as e:
            self.needs_source_confirmation = isinstance(e, HDRSourceUnconfirmed)
            self.release()
            self._error(str(e))
            self.retry_at = now + 1.

    def tick(self):
        if self.renderer is None or not self.pacer.slots:
            self._tick.stop()
            return
        try:
            self.pacer.poll(self.renderer, time.perf_counter())
        except Exception as e:
            # Motion shader failure must not prevent native playback.
            self.pacer.effective = 0
            self.pacer.reason = 'FG: ' + str(e)
            self.pacer.reset_pair()
            self._tick.stop()

    def summary(self, capture_frames, mailbox_drops):
        p = self.pacer
        now = time.perf_counter()
        counts = p.count.copy()
        counts['capture'] = capture_frames
        dt = max(.001, now - self.last_report)
        rates = {k: round((counts[k] - self.last_counts[k])/dt, 1)
                 for k in ('capture','unique','generated','repeat','present','duplicate')}
        self.last_report, self.last_counts = now, counts
        self.rates = rates
        output = self.renderer.output_state if self.renderer else '待顯示'
        if self.problem:
            return self.problem
        if not self.last_arrival or now - self.last_arrival > 1.5:
            return '等待擷取影格／請檢查訊號'
        if not self.telemetry_enabled:
            return (output + ' · 原畫播放 · ' + p.reason) if p.count['fg_error'] and not p.effective else output
        timing = p.percentiles(p.latency)
        frame_time = p.percentiles(p.frame_time)
        unique = str(rates['unique'])
        dup = rates['duplicate'] / max(rates['capture'], .01)
        import gpu_usage
        stats = self.renderer.present_stats if self.renderer else None
        dxgi = 'DXGI 顯示統計暫無'
        if stats and self.dxgi_sample:
            old_count, old_time = self.dxgi_sample
            if stats[0] >= old_count and now > old_time:
                dxgi = f'DXGI 顯示計數 {((stats[0]-old_count)/(now-old_time)):.1f} fps'
        self.dxgi_sample = (stats[0], now) if stats else None
        w, h = self.input_size
        fmt = 'NV12' if self.mode in ('nv12', 'nv12_601') else 'P010'
        model, name = selected_model(p.requested, self.quality)
        engine = name if model is None else "NVIDIA VFG " + name
        if self.renderer and model == 2 and p.requested in ("auto", "120"):
            engine += " · CUDA 備援" if self.renderer.dml_fallback else " · DirectML"
        return (f'{w}×{h} {fmt} · {self.source} → {output} | {engine} · FG {p.requested} → {p.effective or "Off"} '
                f'| 擷取 {rates["capture"]} · 估計相異 {unique} · 生成 {rates["generated"]} '
                f'· 重送 {rates["repeat"]} · 提交 {rates["present"]} fps\n'
                f'{p.cadence.state} · 來源週期 {1000*p.cadence.period:.1f} ms · 佇列 {len(p.slots)} · 丟 {mailbox_drops} · 逾時 {counts["miss"]} '
                f'· 忙碌 {counts["busy"]} · 軟體延遲 p50/95/99 {timing} ms '
                f'· 提交間隔 {frame_time} ms · 前看 {p.lookahead*1000:.1f} ms {p.reason} '
                f'· 重複比例 {dup:.0%} · GPU p50/95/99 {p.percentiles(self.gpu_samples)} ms '
                f'· 生成幀 D3D11 繪製（不含 VFG 推論） {p.percentiles(self.motion_samples)} ms · {dxgi} · {gpu_usage.get_usage()}')
