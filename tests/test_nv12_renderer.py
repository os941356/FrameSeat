"""8-bit NV12 range, matrix and SDR swap-chain checks on the production renderer."""
from pathlib import Path
import sys
import unittest
import time
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from hdr_renderer import Renderer
from frame_pacing import Slot
from native.validate_renderer import window


class SDRRendererTests(unittest.TestCase):
    def test_actual_sdr_codes_and_generated_midpoint(self):
        user, hwnd = window()
        self.addCleanup(user.DestroyWindow, hwnd)
        sink = Renderer(hwnd, 64, 32, 'nv12')
        self.addCleanup(sink.close)
        for mode, kr, kb in [('nv12', .2126, .0722), ('nv12_601', .299, .114)]:
            sink.set_mode(mode)
            self.assertIn('SDR', sink.output_state)
            for full in (False, True):
                for y, u, v in [(16,128,128),(235,128,128),(105,91,164)]:
                    lum = np.full((32,64),y,np.uint8)
                    uv = np.tile(np.array([u,v],np.uint8),(16,32))
                    sink.upload(lum.ctypes.data,64,uv.ctypes.data,64,64,32,full)
                    ly = y/255 if full else (y-16)/219
                    cb, cr = (np.array([u,v])-128)/(255 if full else 224)
                    red, blue = ly+2*(1-kr)*cr, ly+2*(1-kb)*cb
                    green = (ly-kr*red-kb*blue)/(1-kr-kb)
                    expected = np.rint(1023*np.clip([red,green,blue],0,1))
                    np.testing.assert_allclose(sink.read_test_pixel(1.,32,16),expected,atol=1)
        # Equal luma keeps motion at zero; a chroma change must yield an actual new RGB pixel.
        lum = np.full((32,64), 112, np.uint8)
        for v in (96,160):
            uv = np.tile(np.array([128,v],np.uint8),(16,32))
            sink.upload(lum.ctypes.data,64,uv.ctypes.data,64,64,32,False)
        a, b = [np.array(sink.read_test_pixel(t,32,16)) for t in (0.,1.)]
        mid = np.array(sink.read_test_pixel(.5,32,16))
        reference = 1023*((((a/1023)**2.2+(b/1023)**2.2)*.5)**(1/2.2))
        np.testing.assert_allclose(mid, reference, atol=2)
        self.assertGreater(np.linalg.norm(mid-a), 10)
        self.assertGreater(np.linalg.norm(mid-b), 10)
        # Read the actual browser surface and compare against the local shader's
        # independently sampled A, midpoint, B codes, including BGRA order.
        sink.set_lan(True)
        for i, (t, expected) in enumerate(((0., a), (.5, mid), (1., b))):
            stamp = 1 + i / 60
            sink.select_lan_slot(Slot(stamp, t, stamp, ''), 120, 1/30)
            deadline = time.perf_counter() + 2
            frame = None
            while frame is None and time.perf_counter() < deadline:
                sink.draw(t)
                frame = sink.read_lan()
                time.sleep(.002)
            self.assertIsNotNone(frame)
            image, actual, generated = frame
            self.assertEqual(actual, stamp)
            self.assertEqual(generated, t == .5)
            np.testing.assert_allclose(image[540,960,2::-1], expected * 255 / 1023, atol=2)
        sink.set_lan(False)
