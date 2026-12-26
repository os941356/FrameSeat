"""Windows MF regression: a queued P010 frame remains valid after device teardown."""
import ctypes as C
from collections import deque
from concurrent.futures import ThreadPoolExecutor
import sys
import unittest
from types import SimpleNamespace


@unittest.skipUnless(sys.platform == "win32", "Windows Media Foundation")
class CaptureLifetimeTests(unittest.TestCase):
    def test_p010_frame_outlives_media_foundation(self):
        # Match production: MF owns an MTA thread separate from Qt/PortAudio's STA.
        with ThreadPoolExecutor(max_workers=1) as worker:
            worker.submit(self.check_buffer_lifetime).result()

    def check_buffer_lifetime(self):
        from p010_capture import Frame, P, U, call, check, ole, platform, ref, release

        payload = (C.c_ushort * 6)(64, 128, 192, 256, 512, 1024)
        capture = SimpleNamespace(
            width=2, height=2, stride=4, buffer_pool=deque(maxlen=2),
            metadata=dict(primaries=9, transfer=15, matrix=4, range=2, chroma=6),
        )
        check(ole.CoInitializeEx(None, 0), "CoInitializeEx")
        try:
            check(platform.MFStartup(0x20070, 0), "MFStartup")
            sample, buf = P(), P()
            try:
                size = C.sizeof(payload)
                check(platform.MFCreateSample(ref(sample)), "MFCreateSample")
                check(platform.MFCreateMemoryBuffer(size, ref(buf)), "MFCreateMemoryBuffer")
                data = P()
                check(call(buf, 3, (P, P, P), ref(data), None, None), "Lock")
                try:
                    C.memmove(data, payload, size)
                finally:
                    check(call(buf, 4), "Unlock")
                check(call(buf, 6, (U,), size), "SetCurrentLength")
                check(call(sample, 42, (P,), buf), "AddBuffer")
                frame = Frame(sample, capture, 250000, 1.0)
            finally:
                release(sample)
                release(buf)
                platform.MFShutdown()
        finally:
            ole.CoUninitialize()

        self.assertEqual(frame.timestamp_seconds, 0.025)
        self.assertEqual(frame.planes[1].buffer_ptr - frame.planes[0].buffer_ptr, 8)
        self.assertEqual(C.string_at(frame.planes[0].buffer_ptr, size), bytes(payload))
        self.assertEqual((frame.color_trc, frame.color_primaries, frame.colorspace, frame.color_range),
                         (16, 9, 9, 1))
        frame.close()
        frame.close()
        self.assertEqual(len(capture.buffer_pool), 1)
