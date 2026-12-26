"""Run real Qt profile discovery against two synthetic DirectShow listings."""
from contextlib import ExitStack
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
import numpy as np
from PySide6.QtCore import QProcess, QSettings, Qt
from PySide6.QtWidgets import QApplication
from PySide6.QtTest import QTest
import preview


class DeviceUI(unittest.TestCase):
    def test_discovery_switch_and_confirmed_mode(self):
        app = QApplication.instance() or QApplication([])
        real_start = QProcess.start
        reports = {
            "HDMI Capture A": "pixel_format=yuyv422 min s=1360x768 fps=59.94 max s=1360x768 fps=59.94",
            "USB Capture B": ("pixel_format=nv12 min s=1920x1080 fps=60 max s=1920x1080 fps=60\n"
                              "vcodec=mjpeg min s=640x480 fps=30 max s=640x480 fps=30"),
        }

        def fake_probe(proc, cmd, args):
            self.assertEqual(cmd, "ffmpeg")
            query = reports[args[-1].removeprefix("video=")]
            real_start(proc, sys.executable, ["-c", f"import sys; print({query!r}, file=sys.stderr)"])

        rejected = []
        def fake_video(cap):
            if cap.device_name == 'USB Capture B' and cap.codec == 'nv12':
                rejected.append(cap.codec)
                cap.open_failures = 2
                return
            with cap._latest_lock:
                cap._latest = np.zeros((32, 32, 3), np.uint8)
            cap.frames += 1

        def wait_for(check):
            deadline = time.monotonic() + 5
            while not check() and time.monotonic() < deadline:
                QTest.qWait(15)
            self.assertTrue(check())

        with tempfile.TemporaryDirectory() as tmp, ExitStack() as ctx:
            settings = QSettings(str(Path(tmp)/"test.ini"), QSettings.IniFormat)
            ctx.enter_context(patch.object(preview, "QSettings", return_value=settings))
            devices = ctx.enter_context(patch.object(preview, "list_dshow_video_devices", return_value=[]))
            ctx.enter_context(patch.object(preview.sd, "query_devices", return_value=[]))
            ctx.enter_context(patch.object(preview.sd, "query_hostapis", return_value=[]))
            ctx.enter_context(patch.object(preview.CaptureThread, "run", fake_video))
            ctx.enter_context(patch.object(QProcess, "start", fake_probe))
            win = preview.MainWindow()
            ctx.callback(win.close)
            win.setAttribute(Qt.WA_ShowWithoutActivating)
            win.resize(800, 480)
            win.show()
            self.assertIsNone(win._capture)
            self.assertFalse(win._fg.isEnabled())
            devices.return_value = [(name, i) for i, name in enumerate(reports)]
            win._rescan()
            wait_for(lambda: settings.value("profile/device") == "HDMI Capture A")
            self.assertEqual(win._capture.req_fps, 59.94)
            self.assertEqual(win._fmt_combo.currentData(), "yuyv422")
            self.assertEqual(tuple(win._res_combo.currentData()), (1360,768))
            self.assertFalse(win._rate_group.button(2).isEnabled())
            win._settings_btn.click()
            self.assertTrue(win._bar.isVisible())
            self.assertLess(win.minimumSizeHint().width(), 800)
            win._vid_combo.setCurrentIndex(1)
            wait_for(lambda: settings.value("profile/device") == "USB Capture B")
            self.assertEqual(rejected, ["nv12"])
            self.assertEqual(win._capture.codec, "mjpeg")
            self.assertEqual(win._capture.req_fps, 30)
            self.assertEqual(settings.value("devices/HDMI%20Capture%20A/video/codec"), "yuyv422")
            win._vid_combo.setCurrentIndex(0)
            wait_for(lambda: settings.value("profile/device") == "HDMI Capture A")
            self.assertEqual(win._read_mode().fps, 59.94)
            win._vid_combo.setCurrentIndex(1)
            wait_for(lambda: settings.value("profile/device") == "USB Capture B")
            self.assertEqual(rejected, ["nv12"])  # Reopen the last confirmed mode directly.
            self.assertEqual(win._read_mode().codec, "mjpeg")
            app.processEvents()
