"""Exercise the installed GUI on a real GC553, storing only diagnostic values."""
import json
from pathlib import Path
import sys
import tempfile
import time

from PySide6.QtCore import QSettings, Qt
from PySide6.QtGui import QSurfaceFormat
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import preview
from probe_hdr import DEVICE


def main():
    fmt = QSurfaceFormat()
    fmt.setVersion(3, 3)
    fmt.setProfile(QSurfaceFormat.CoreProfile)
    QSurfaceFormat.setDefaultFormat(fmt)
    app = QApplication([])
    def wait_ms(ms):
        until = time.perf_counter() + ms / 1000
        while time.perf_counter() < until:
            app.processEvents()
            time.sleep(0.002)  # Release the GIL for the Python capture QThread.

    results = []
    with tempfile.TemporaryDirectory() as temp:
        settings = QSettings(str(Path(temp) / "test.ini"), QSettings.IniFormat)
        for key, value in {
            "video/device": DEVICE, "profile/device": DEVICE,
            "profile/codec": "nv12", "profile/width": 3840,
            "profile/height": 2160, "profile/fps": 60,
            "hdr/input": "auto", "hdr/output": "auto",
        }.items():
            settings.setValue(key, value)
        # Explicit test-only isolated settings, preserve the user's preferences.
        preview.QSettings = lambda *args: settings
        win = preview.MainWindow()
        try:
            win.resize(1080, 650)
            win.show()
            wait_ms(2200)
            for target in ('sdr', 'sdr60', 'sdr120', '120', 'sdr'):
                win._apply_preset(win._preset.findData(target))
                wait_ms(2600)
                cap = win._capture
                before = cap.frames
                generated = win._hdr.pacer.count['generated']
                submitted = win._hdr.pacer.count['present']
                wait_ms(1500)
                results.append(dict(requested=target, actual=win._preset.currentData(), codec=cap.codec,
                                    frames=cap.frames-before, gpu_generated=win._hdr.pacer.count['generated']-generated,
                                    submitted=win._hdr.pacer.count['present']-submitted,
                                    state=win._info.text(), recovery=win._recovery_note,
                                    hdr_override_available=win._confirm_hdr.isVisible(),
                                    display=win._hdr.renderer.display_info if win._hdr.renderer else ''))
            if not all(row['frames'] > 0 for row in results):
                raise RuntimeError('Capture stopped during live playback switches')
            if results[3]['actual'] == 'sdr120' and not results[3]['hdr_override_available']:
                raise RuntimeError('Unknown HDR source did not offer source override')
        finally:
            win.close()
            app.processEvents()
    out = Path(__file__).resolve().parents[1] / "evidence/live_auto/playback_switches.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf8")
    print(out)
    return 0


if __name__=="__main__":
    raise SystemExit(main())
