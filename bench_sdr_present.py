"""Instrument existing SDR PyAV -> OpenGL pipeline, preserving actual capture/decode/render.
Host callback = first access to PyAV's decoded NV12 frame or compressed MJPEG packet.
frameSwapped is Qt completion of swap, not a physical display timestamp.
"""

import argparse
import collections
import ctypes
import json
from pathlib import Path
import subprocess
import sys
import threading
import time
import types

import numpy as np
import sounddevice as sd
from PySide6.QtCore import QTimer, Qt
from PySide6.QtGui import QSurfaceFormat
from PySide6.QtWidgets import QApplication
from probe_hdr import DEVICE, percentiles

MODES = {
    "1440nv": (2560, 1440, 120, "nv12"),
    "4knv": (3840, 2160, 60, "nv12"),
    "4kmj": (3840, 2160, 120, "mjpeg_gpu"),
    "4kmj60": (3840, 2160, 60, "mjpeg"),
    "4kmjgpu60": (3840, 2160, 60, "mjpeg_gpu"),
}


def load_preview(revision):
    if revision == "working":
        import preview

        return preview
    source = subprocess.check_output(
        ["git", "show", f"{revision}:preview.py"], cwd=Path(__file__).parent
    )
    mod = types.ModuleType("legacy_preview")
    sys.modules[mod.__name__] = mod
    mod.__file__ = str(Path(__file__).with_name("preview.py"))
    exec(compile(source, mod.__file__, "exec"), mod.__dict__)
    return mod


def run(args):
    preview = load_preview(args.revision)
    Q = QSurfaceFormat()
    Q.setVersion(3, 3)
    Q.setProfile(QSurfaceFormat.CoreProfile)
    Q.setSwapInterval(1)
    QSurfaceFormat.setDefaultFormat(Q)
    app = QApplication([])
    ctypes.windll.winmm.timeBeginPeriod(1)
    sys.setswitchinterval(0.001)

    arrival_times = collections.deque(maxlen=128)
    callback_list = []
    swaps = []
    ages = []
    submit_ages = []
    phase_start = 0.0
    last_frame_stamp = None
    counts_at_start = None
    audio = preview.AudioPassthrough()
    stream_descriptions = []
    peak_audio = []
    gpu = []
    done = threading.Event()

    def poll_gpu():
        while not done.is_set():
            try:
                r = subprocess.run(
                    [
                        "nvidia-smi",
                        "--query-gpu=utilization.gpu,memory.used",
                        "--format=csv,noheader,nounits",
                    ],
                    capture_output=True,
                    text=True,
                    timeout=3,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                )
                gpu.append([int(v.strip()) for v in r.stdout.strip().split(",")])
            except (OSError, ValueError, subprocess.TimeoutExpired):
                pass
            done.wait(1)

    class Container:
        def __init__(self, c, cap):
            self.c, self.cap = c, cap
            s = c.streams.video[0]
            stream_descriptions.append(
                dict(
                    codec=s.codec_context.name,
                    pixel_format=s.codec_context.format.name
                    if s.codec_context.format
                    else None,
                )
            )

        def __getattr__(self, name):
            return getattr(self.c, name)

        def decode(self, stream):
            for frame in self.c.decode(stream):
                now = time.perf_counter()
                self.cap.callback_stamp = now
                callback_list.append(now)
                yield frame

        def demux(self, stream):
            for packet in self.c.demux(stream):
                if packet.size:
                    now = time.perf_counter()
                    arrival_times.append((self.cap.demux_count + 1, now))
                    callback_list.append(now)
                yield packet

    class MeasuredCapture(preview.CaptureThread):
        callback_stamp = None

        def _open(self):
            c = super()._open()
            return Container(c, self) if c else None

        def _open_demux(self):
            c = super()._open_demux()
            return Container(c, self) if c else None

        @property
        def _latest(self):
            return self._payload

        @_latest.setter
        def _latest(self, payload):
            self._payload = payload
            if payload is not None:
                self.payload_time = (
                    dict(arrival_times).get(self._seq_shown)
                    if self.codec == "mjpeg_gpu"
                    else self.callback_stamp
                )

        def consume(self):
            with self._latest_lock:
                obj, self._payload = self._payload, None
                return obj, getattr(self, "payload_time", None)

    class Widget(preview.GLVideoWidget):
        stamp = None

        def paintGL(self):
            super().paintGL()
            if self.stamp is not None and phase_start:
                now = time.perf_counter()
                submit_ages.append((now - self.stamp) * 1000)
                self.afterpaint_stamp = self.stamp
                self.stamp = None

    w, h, fps, codec = MODES[args.mode]
    cap = MeasuredCapture(DEVICE, w, h, fps, codec)
    widget = Widget()
    widget.resize(960, 540)
    widget.setWindowTitle("GC553 SDR validation")
    screens = app.screens()
    dest = next((s for s in screens if "FO32U2P" in s.name()), app.primaryScreen())
    widget.move(dest.availableGeometry().topLeft())
    widget.show()

    def swapped():
        stamp = getattr(widget, "afterpaint_stamp", None)
        now = time.perf_counter()
        if stamp is not None and phase_start:
            ages.append((now - stamp) * 1000)
            swaps.append(now)
            widget.afterpaint_stamp = None

    widget.frameSwapped.connect(swapped)

    def pull():
        obj, stamp = cap.consume()
        if obj is not None:
            widget.stamp = stamp
            widget.put_frame(obj)

    cap.frame_ready.connect(pull, Qt.QueuedConnection)
    t = QTimer()
    t.setTimerType(Qt.PreciseTimer)
    t.timeout.connect(pull)
    t.start(4)
    ga = threading.Thread(target=poll_gpu, daemon=True)
    ga.start()
    sample = QTimer()
    sample.timeout.connect(lambda: peak_audio.append(audio.level))
    sample.start(150)
    idx = next(
        (
            i
            for i, d in enumerate(sd.query_devices())
            if "HDMI/Line In (Live Gamer Ultra" in d["name"]
            and sd.query_hostapis(d["hostapi"])["name"] == "MME"
        ),
        None,
    )
    if idx is not None:
        audio.start(idx, None)
    cap.start()
    proc_start = None

    def start():
        nonlocal phase_start, counts_at_start, proc_start
        phase_start = time.perf_counter()
        proc_start = time.process_time()
        counts_at_start = (cap.frames, cap.skip_count, cap.drop_count)

    QTimer.singleShot(1800, start)
    QTimer.singleShot(1800 + int(args.seconds * 1000), app.quit)
    app.exec()
    end = time.perf_counter()
    elapsed = end - phase_start
    duration_cpu = time.process_time() - proc_start
    done.set()
    t.stop()
    sample.stop()
    audio_active = bool(audio._stream and audio._stream.active)
    audio.stop()
    decoded = cap.frames - counts_at_start[0]
    skipped = cap.skip_count - counts_at_start[1]
    dropped = cap.drop_count - counts_at_start[2]
    cap.stop()
    widget.makeCurrent()
    widget.cleanup_nvc()
    widget.doneCurrent()
    preview.nvc_decode.release_context()
    widget.close()
    ctypes.windll.winmm.timeEndPeriod(1)
    ga.join(3)
    callbacks = [s for s in callback_list if phase_start <= s <= end]
    result = dict(
        revision=args.revision,
        mode=args.mode,
        requested=[w, h, fps, codec],
        duration_s=elapsed,
        source_observed="Inspect source separately. Delivery FPS does not establish unique game FPS.",
        screen=dest.name(),
        widget_size_pixels="960x540 logical",
        capture_fps=len(callbacks) / elapsed,
        decode_fps=decoded / elapsed,
        qt_swap_fps=len(swaps) / elapsed,
        present_interval_ms=percentiles(np.diff(swaps) * 1000),
        capture_interval_ms=percentiles(np.diff(callbacks) * 1000),
        callback_to_GL_submission_ms=percentiles(submit_ages),
        callback_to_qt_swap_ms=percentiles(ages),
        callbacks_s=callbacks,
        qt_swaps_s=swaps,
        raw_submission_ages_ms=submit_ages,
        gpu_path_skipped=skipped,
        gpu_path_dropped=dropped,
        decoded_not_swapped_estimate=max(0, decoded - len(swaps)),
        process_cpu_pct_one_core=100 * duration_cpu / elapsed,
        gpu_total_util_vram_mib=gpu,
        stream_descriptions=stream_descriptions,
        audio_active=audio_active,
        audio_peak=max(peak_audio, default=0),
        audio_sync_measured_ms=None,
        controller_to_photon_ms=None,
        unique_source_fps=None,
    )
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, indent=2), encoding="utf8")
    print(
        args.mode,
        result["capture_fps"],
        result["qt_swap_fps"],
        result["present_interval_ms"],
        flush=True,
    )


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--mode", choices=list(MODES), required=True)
    p.add_argument("--revision", default="working")
    p.add_argument("--seconds", type=float, default=10)
    p.add_argument("--output", type=Path, required=True)
    run(p.parse_args())
