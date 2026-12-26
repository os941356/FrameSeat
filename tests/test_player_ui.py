"""Windows integration smoke with a synthetic card, real MainWindow, GL and DXGI."""
from contextlib import ExitStack
import ctypes
from ctypes import wintypes
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import numpy as np
from PySide6.QtCore import QSettings, Qt
from PySide6.QtGui import QSurfaceFormat
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]
import preview
from bench_player import patterns


def hwnd_device(hwnd):
    class Monitor(ctypes.Structure):
        _fields_ = [('size', wintypes.DWORD), ('monitor', wintypes.RECT),
                    ('work', wintypes.RECT), ('flags', wintypes.DWORD), ('name', wintypes.WCHAR * 32)]
    user = ctypes.windll.user32
    user.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
    user.MonitorFromWindow.restype = wintypes.HANDLE
    info = Monitor()
    info.size = ctypes.sizeof(info)
    handle = user.MonitorFromWindow(int(hwnd), 2)
    if not user.GetMonitorInfoW(wintypes.HANDLE(handle), ctypes.byref(info)):
        raise ctypes.WinError()
    return info.name


class PlayerSmoke(unittest.TestCase):
    def test_player_controls(self):
        fmt = QSurfaceFormat()
        fmt.setVersion(3, 3)
        fmt.setProfile(QSurfaceFormat.CoreProfile)
        fmt.setSwapInterval(1)
        QSurfaceFormat.setDefaultFormat(fmt)
        app = QApplication.instance() or QApplication([])
        device = "Live Gamer Ultra 2.1-Video"
        cards = []
        devices = [dict(name="Live Gamer Ultra 2.1", max_input_channels=2, max_output_channels=0, hostapi=0),
                   dict(name="Test speakers", max_input_channels=0, max_output_channels=2, hostapi=0)]
        hostapis = [dict(name="MME")]
        green = np.full((180, 320, 3), (0, 220, 0), np.uint8)
        hdr = patterns(640, 360)
        sdr = [preview.av.VideoFrame.from_ndarray(np.vstack((f.owner[0] >> 8, f.owner[1] >> 8)).astype(np.uint8), format='nv12') for f in hdr]

        def stream(cap):
            cards.append(cap)
            cap.format_changed.emit(cap.req_w, cap.req_h, float(cap.req_fps))
            origin = time.perf_counter()
            while cap._running:
                now = time.perf_counter()
                seq = int((now - origin) * cap.req_fps)
                if seq >= cap.frames:
                    arrival = origin + seq / cap.req_fps
                    payload = (hdr[int(seq * 30 / cap.req_fps) % len(hdr)], arrival)
                    with cap._latest_lock:
                        if cap.sdr_motion:
                            cap._latest = (sdr[int(seq * 30 / cap.req_fps) % len(sdr)], arrival)
                        else:
                            cap._latest = payload if cap.codec == 'p010' else green
                    cap.frames = seq + 1
                    cap.frame_ready.emit()
                time.sleep(.001)

        def wait(check, message, timeout=5):
            end = time.perf_counter() + timeout
            while time.perf_counter() < end:
                app.processEvents()
                if check():
                    return
                time.sleep(.001)
            self.fail(f"{message} (renderer={win._hdr.problem}, counters={win._hdr.pacer.count})")

        def progressed():
            previous = win._hdr.pacer.count['present']
            wait(lambda: win._hdr.pacer.count['present'] >= previous + 3, "DXGI presents stalled")

        def select(combo, value):
            self.assertTrue(win._set_combo_data(combo, value), str(value))

        def native_or_auto():
            wait(lambda: win._hdr.renderer or win._hdr.problem, "native mode did not negotiate")
            if win._hdr.renderer:
                self.assertIn('HDR10/PQ', win._hdr.renderer.output_state)
            else:
                self.assertIn('requires Windows HDR', win._hdr.problem)
                select(win._hdr_mode, 'auto')
                progressed()
                self.assertIn('SDR', win._hdr.renderer.output_state)

        def preset(target):
            index = win._preset.findData(target)
            self.assertGreaterEqual(index, 0)
            win._preset.setCurrentIndex(index)
            win._preset.activated.emit(index)

        with tempfile.TemporaryDirectory() as temp, ExitStack() as stack:
            def settings(*args):
                return QSettings(str(Path(temp) / 'settings.ini'), QSettings.IniFormat)
            seed = settings()
            for key, value in {'profile/device': device, 'profile/codec': 'nv12', 'profile/fps': 60,
                               'profile/width': 2560, 'profile/height': 1440}.items():
                seed.setValue(key, value)
            seed.sync()
            for obj, name, fn in ((preview, 'QSettings', settings),
                                  (preview, 'list_dshow_video_devices', lambda: [(device, 'virtual')]),
                                  (preview.sd, 'query_devices', lambda idx=None: devices if idx is None else devices[idx]),
                                  (preview.sd, 'query_hostapis', lambda idx=None: hostapis if idx is None else hostapis[idx]),
                                  (preview.AudioPassthrough, 'start', lambda *args: None),
                                  (preview.AudioPassthrough, 'stop', lambda *args: None),
                                  (preview.CaptureThread, 'run', stream)):
                stack.enter_context(patch.object(obj, name, fn))

            def open_player():
                window = preview.MainWindow()
                stack.callback(window.close)
                window.setAttribute(Qt.WA_ShowWithoutActivating)
                window.resize(1250, 540)
                window.show()
                return window

            win = open_player()
            wait(lambda: win._disp_count >= 3, "NV12 input stalled")
            image = win._gl.grabFramebuffer()
            self.assertFalse(image.isNull())
            rgb = image.pixelColor(image.width() // 2, image.height() // 2)
            self.assertGreater(rgb.green(), max(rgb.red(), rgb.blue()) + 80)
            if len(app.screens()) > 1:
                capture = win._capture
                win._mirror_btn.click()
                wait(lambda: win._mirror.gl.isVisible() and win._mirror.gl._tex_w, "SDR mirror has no image")
                mirror_image = win._mirror.gl.grabFramebuffer()
                rgb = mirror_image.pixelColor(mirror_image.width() // 2, mirror_image.height() // 2)
                self.assertGreater(rgb.green(), max(rgb.red(), rgb.blue()) + 80)
                self.assertNotEqual(hwnd_device(win.winId()), hwnd_device(win._mirror.winId()))
                self.assertIs(win._capture, capture)
                QTest.keyClick(win._mirror, Qt.Key_F11)
                self.assertTrue(win._mirror.isFullScreen())
                QTest.keyClick(win._mirror, Qt.Key_F9)
                QTest.qWait(100)
                self.assertIsNone(win._mirror)
            preset('off')
            native_or_auto()
            progressed()
            if len(app.screens()) > 1:
                win._mirror_btn.click()
                mirror = win._mirror
                mirror.raise_()
                wait(lambda: mirror.surface.isVisible(), "HDR mirror missing")
                user, gdi = ctypes.windll.user32, ctypes.windll.gdi32
                def center_brightness():
                    hwnd = wintypes.HWND(int(mirror.surface.winId()))
                    rect, point = wintypes.RECT(), wintypes.POINT()
                    user.GetClientRect(hwnd, ctypes.byref(rect))
                    point.x, point.y = rect.right // 2, rect.bottom // 2
                    user.ClientToScreen(hwnd, ctypes.byref(point))
                    user.GetDC.restype = wintypes.HDC
                    dc = user.GetDC(None)
                    try:
                        pixel = gdi.GetPixel(wintypes.HDC(dc), point.x, point.y)
                        return pixel & 255 if pixel != -1 else -1
                    finally:
                        user.ReleaseDC(None, wintypes.HDC(dc))
                # Change the source itself and verify successive values on the displayed mirror.
                patches = [f.owner[0][120:240,220:420] for f in hdr]
                original = [a.copy() for a in patches]
                try:
                    for code, bright in ((64, False), (740, True), (64, False)):
                        for region in patches:
                            region[:] = code << 6
                        wait(lambda: (center_brightness() > 90 if bright else 0 <= center_brightness() < 25),
                             f"mirror failed to display P010 code {code}")
                finally:
                    for region, saved in zip(patches, original):
                        region[:] = saved
                    mirror.close()
                    QTest.qWait(100)
            p010 = win._capture
            self.assertEqual(p010.codec, 'p010')
            self.assertEqual((p010.req_w, p010.req_h, p010.req_fps), (2560, 1440, 60))
            for target, key in [('60', Qt.Key_F6), ('120', Qt.Key_F7), ('off', Qt.Key_F5)]:
                QTest.keyClick(win, key)
                self.assertEqual(win._fg.currentData(), target)
                progressed()
                if target == '120':
                    card = win._capture
                    for quality, sdk_mode in (('low', 0), ('medium', 1), ('high', 2)):
                        select(win._quality, quality)
                        progressed()
                        self.assertEqual(win._hdr.renderer._quality, sdk_mode)
                        self.assertEqual(win._hdr.pacer.requested, '120')
                        self.assertIs(card, win._capture)
                    QTest.keyClick(win, Qt.Key_F6)
                    self.assertEqual(win._hdr.renderer._quality, 2)
                    QTest.keyClick(win, Qt.Key_F7)
                    self.assertEqual(win._quality.currentData(), 'high')
                    self.assertEqual(win._settings.value('vfg/quality'), 'high')
                    select(win._quality, 'recommended')
                    start = win._hdr.pacer.count['generated']
                    wait(lambda: win._hdr.pacer.count['generated'] > start, "FG did not present an intermediate")
            for target in ('60', '120', 'off'):
                preset(target)
                native_or_auto()
                progressed()
                self.assertEqual(win._hdr.pacer.requested, target)
            for mode in ('sdr', 'auto', 'native'):
                select(win._hdr_mode, mode)
                if mode == 'native':
                    native_or_auto()
                progressed()
                state = win._hdr.renderer.output_state
                if mode == 'sdr':
                    self.assertIn('selected', state)
                elif 'colorspace=12 ' in win._hdr.renderer.display_info:
                    self.assertIn('HDR10/PQ', state)
                else:
                    self.assertIn('SDR', state)
            seen = set()
            select(win._hdr_mode, 'auto')
            progressed()
            for screen in app.screens():
                win.setScreen(screen)
                win.move(screen.availableGeometry().center() - win.rect().center())
                wait(lambda: win.screen() == screen, "Qt screen move did not finish")
                expected = hwnd_device(win._hdr.winId()).casefold()
                wait(lambda: expected in win._hdr.renderer.display_info.casefold(), f"wrong output for {expected}")
                seen.add(win._hdr.renderer.display_info.split()[0])
                if 'colorspace=12 ' not in win._hdr.renderer.display_info:
                    self.assertIn('SDR', win._hdr.renderer.output_state)
                progressed()
            self.assertEqual(len(seen), len(app.screens()))
            size = win._hdr.dimensions
            win.resize(win.width(), win.height() + 90)
            wait(lambda: win._hdr.dimensions != size, "swap chain did not resize")
            QTest.keyClick(win, Qt.Key_F11)
            wait(lambda: win.isFullScreen() and not win._advanced.isVisible(), "fullscreen failed")
            progressed()
            if win._telemetry:
                QTest.keyClick(win, Qt.Key_F8)
            QTest.keyClick(win, Qt.Key_F8)
            wait(lambda: win._overlay.isVisible() and bool(win._overlay.text().strip()), "fullscreen HUD missing")
            self.assertFalse(win._status.isVisible())
            self.assertGreater(win._overlay.width(), 120)
            self.assertGreaterEqual(win._overlay.height(), 28)
            self.assertTrue(win._hdr.rect().contains(win._overlay.geometry()))
            self.assertEqual(win._overlay.text(), win._status.text())
            progressed()
            QTest.keyClick(win, Qt.Key_F8)
            wait(lambda: not win._overlay.isVisible() and not win._status.isVisible(), "fullscreen HUD stayed open")
            progressed()
            QTest.keyClick(win, Qt.Key_Escape)
            wait(lambda: not win.isFullScreen() and win._advanced.isVisible(), "fullscreen exit failed")
            progressed()
            initial_telem = win._telemetry
            QTest.keyClick(win, Qt.Key_F8)
            self.assertNotEqual(win._telemetry, initial_telem)
            self.assertEqual(win._status.isVisible(), win._telemetry)
            self.assertIs(p010, win._capture)
            self.assertEqual(len(cards), 2)

            select(win._hdr_input, 'limited')
            select(win._hdr_mode, 'sdr')
            preset('120')
            win._vol_slider.setValue(78)
            win._delay_slider.setValue(35)
            win._aout_combo.setCurrentIndex(1)
            wait(lambda: win._hdr.renderer or win._hdr.problem, "persisted native request did not negotiate")
            win.close()
            app.processEvents()
            win = open_player()
            self.assertEqual(win._hdr_input.currentData(), 'limited')
            self.assertEqual(win._hdr_mode.currentData(), 'native')
            self.assertEqual(win._fg.currentData(), '120')
            self.assertEqual(win._telemetry, not initial_telem)
            self.assertEqual((win._vol_slider.value(), win._delay_slider.value()), (78, 35))
            self.assertEqual(win._aout_combo.currentData(), 1)
            native_or_auto()
            progressed()
            select(win._fmt_combo, 'nv12')
            wait(lambda: win._gl.isVisible() and win._disp_count >= 3, "SDR GL did not resume")
            nv = win._capture
            for target in ('sdr60', 'sdr120'):
                preset(target)
                wait(lambda: win._hdr.pacer.count['generated'] >= 3, 'SDR intermediates missing')
                self.assertIs(win._capture, nv)
                self.assertIn('SDR', win._hdr.renderer.output_state)
            QTest.keyClick(win, Qt.Key_F5)
            self.assertTrue(win._gl.isVisible())
            self.assertIs(win._capture, nv)
            # Exercise the reported PS5/GC553 missing-PQ metadata case.
            for frame in hdr:
                frame.color_trc = 2
            select(win._hdr_input, 'auto')
            preset('120')
            wait(lambda: win._capture.codec == 'nv12' and win._confirm_hdr.isVisible(), 'HDR failure did not restore SDR')
            wait(lambda: win._hdr.pacer.count['generated'] >= 3, 'SDR fallback did not generate')
            self.assertEqual(win._preset.currentData(), 'sdr120')
            self.assertEqual(settings().value('profile/codec'), 'nv12')
            if 'colorspace=12 ' in win._hdr.renderer.display_info:
                win._confirm_hdr.click()
                wait(lambda: win._capture.codec == 'p010' and win._hdr.renderer and
                     'HDR10' in win._hdr.renderer.output_state and win._hdr.pacer.count['generated'] >= 3,
                     'Confirmed PS5 HDR override did not present')
                self.assertEqual(win._hdr_input.currentData(), 'ps5')


if __name__ == '__main__':
    unittest.main()
