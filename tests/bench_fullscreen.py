"""Synthetic HDR source through the normal Qt timers, capture mailbox and fullscreen DXGI view."""
import argparse
from contextlib import ExitStack
import json
from pathlib import Path
import sys
import tempfile
import time
from unittest.mock import patch

from PySide6.QtCore import QEventLoop, QSettings, QTimer, Qt
from PySide6.QtGui import QSurfaceFormat
from PySide6.QtWidgets import QApplication

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import preview
from bench_player import patterns


def run(seconds, card_clock=False, only_4k120=False):
    fmt = QSurfaceFormat()
    fmt.setVersion(3, 3)
    fmt.setProfile(QSurfaceFormat.CoreProfile)
    QSurfaceFormat.setDefaultFormat(fmt)
    app = QApplication([])
    device = 'Live Gamer Ultra 2.1-Video'
    rows = []
    with tempfile.TemporaryDirectory() as directory, ExitStack() as cleanup:
        preferences = QSettings(str(Path(directory)/'profile.ini'), QSettings.IniFormat)
        for key, value in {'video/device': device, 'profile/device': device, 'profile/codec': 'p010',
                           'profile/width': 2560, 'profile/height': 1440, 'profile/fps': 60,
                           'hdr/output': 'native', 'hdr/fg': 'off'}.items():
            preferences.setValue(key, value)

        def stream(cap):
            frames = patterns(cap.req_w, cap.req_h)
            origin = time.perf_counter()
            seq = 0
            while cap._running:
                arrival = time.perf_counter()
                delay = origin + seq/cap.req_fps - arrival
                if delay > 0:
                    time.sleep(min(delay, .002))
                    continue
                with cap._latest_lock:
                    notify = cap._latest is None
                    cap.drop_count += int(not notify)
                    cap._latest = frames[seq % len(frames)], arrival
                if notify:
                    cap.frame_ready.emit()
                cap.frames += 1
                seq += 1

        if card_clock:
            # Keep the production capture, copy, mailbox, timestamps and UI event path.
            # Replace only the pixel content before upload so the HDR color contract is known.
            fixtures = {(w,h): patterns(w,h) for w,h in ((2560,1440),(3840,2160))}
            accept = preview.HDRView.accept
            sequence = 0

            def known_pixels(view, frame, arrival):
                nonlocal sequence
                source = fixtures[(frame.width, frame.height)][sequence % 8]
                source.timestamp_seconds = frame.timestamp_seconds
                source.chroma_siting = frame.chroma_siting
                sequence += 1
                accept(view, source, arrival)

            cleanup.enter_context(patch.object(preview.HDRView, 'accept', known_pixels))
        else:
            cleanup.enter_context(patch.object(preview.CaptureThread, 'run', stream))
            cleanup.enter_context(patch.object(preview, 'list_dshow_video_devices', lambda: [(device, 'virtual')]))

        for obj, name, substitution in (
            (preview, 'QSettings', lambda *args: preferences),
            # Audio output is tested independently with the physical HDMI endpoint.
            (preview.AudioPassthrough, 'start', lambda *args: None),
        ):
            cleanup.enter_context(patch.object(obj, name, substitution))
        win = preview.MainWindow()
        cleanup.callback(win.close)
        screen = next((s for s in app.screens() if 'FO32U2P' in s.model()), app.primaryScreen())
        win.setScreen(screen)
        win.move(screen.availableGeometry().center() - win.rect().center())
        win.show()
        win._toggle_fullscreen()

        def pump(duration):
            loop = QEventLoop()
            timer = QTimer()
            timer.setTimerType(Qt.PreciseTimer)
            timer.setSingleShot(True)
            timer.timeout.connect(loop.quit)
            timer.start(round(duration*1000))
            loop.exec()

        for w, h, target in [(2560,1440,'off'), (2560,1440,'120'), (3840,2160,'off'),
                             (3840,2160,'60'), (3840,2160,'120')]:
            if only_4k120 and (w, target) != (3840, '120'):
                continue
            win._set_combo_data(win._res_combo, (w, h))
            idx = win._preset.findData(target)
            win._apply_preset(idx)
            pump(1.2)
            cap = win._capture
            p = win._hdr.pacer
            before = p.count.copy()
            captured, dropped = cap.frames, cap.drop_count
            p.latency.clear()
            p.frame_time.clear()
            start = time.perf_counter()
            memory = []
            if seconds >= 60:
                import gpu_usage
                from soak_capture import private_mib
                def sample_memory():
                    memory.append(dict(seconds=round(time.perf_counter()-start, 2), private_mib=private_mib(),
                                       adapter_usage=gpu_usage.get_usage(), counts=dict(p.count-before)))
                timer = QTimer()
                timer.timeout.connect(sample_memory)
                timer.start(10000)
                sample_memory()
            pump(seconds)
            dt = time.perf_counter() - start
            if seconds >= 60:
                timer.stop()
                sample_memory()
            counts = p.count - before
            sink = win._hdr.renderer
            stats = sink.present_stats if sink else None
            row = dict(scope='physical GC553 timestamps / synthetic PQ pixels' if card_clock else 'synthetic source / synthetic PQ pixels',
                       input=[w,h,cap.req_fps], target=target, duration_s=dt,
                       fullscreen=win.isFullScreen(), monitor=win.screen().model(), viewport=win._hdr.dimensions,
                       display=sink.display_info if sink else '', output=sink.output_state if sink else '',
                       issue=win._hdr.problem, capture_fps=(cap.frames-captured)/dt,
                       generated_fps=counts['generated']/dt, submitted_fps=counts['present']/dt,
                       mailbox_drops=cap.drop_count-dropped, counts=dict(counts), queue_max=p.max_queue,
                       software_latency_ms=p.percentiles(p.latency), frame_interval_ms=p.percentiles(p.frame_time),
                       recent_latency_samples_ms=list(p.latency), recent_interval_samples_ms=list(p.frame_time),
                       effective=p.effective, fallback=p.reason, dxgi_stats=stats, memory_samples=memory)
            rows.append(row)
            print(w, target, round(row['submitted_fps'],2), repr(row['issue']), cap.frames, flush=True)
    return rows


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--seconds', type=float, default=10)
    parser.add_argument('--card-clock', action='store_true', help='Use real MF delivery and replace only pixel content with known PQ fixtures')
    parser.add_argument('--only-4k120', action='store_true')
    parser.add_argument('--report', type=Path)
    args = parser.parse_args()
    if args.report is None:
        args.report = ROOT/'results/player'/('card_clock.json' if args.card_clock else 'fullscreen.json')
    result = run(args.seconds, args.card_clock, args.only_4k120)
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(json.dumps(result, indent=2), encoding='utf8')
    sys.exit(int(any(not r['fullscreen'] or not r['counts'].get('present') or r['issue'] for r in result)))
