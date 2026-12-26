import unittest
from unittest.mock import patch
import json
from pathlib import Path

import capture_modes as cm
from capture_modes import Mode
from measure_capture import assess


class ModeTests(unittest.TestCase):
    def test_actual_dshow_report(self):
        data = json.loads((Path(__file__).resolve().parents[1] /
                           "evidence/hardware_probe.json").read_text(encoding="utf-8"))
        modes = cm.parse_modes("\n".join(data["inventory"]["dshow_media_types"]))
        self.assertIn(Mode(2560, 1440, 120, "nv12"), modes)
        self.assertIn(Mode(3840, 2160, 60, "nv12"), modes)
        self.assertNotIn(Mode(3840, 2160, 120, "nv12"), modes)
        self.assertNotIn(Mode(2560, 1440, 120, "yuyv422"), modes)
        self.assertEqual(len(set(modes)), len(modes))

    def test_unusual_sizes_and_rates(self):
        rows = """
        pixel_format=yuyv422 min s=720x480 fps=29.97 max s=720x480 fps=59.94
        pixel_format=nv12 min s=3840x2160 fps=120 max s=3840x2160 fps=120
        pixel_format=uyvy422 min s=800x600 fps=25 max s=1360x768 fps=50
        vcodec=mjpeg min s=1920x1080 fps=60000/1001 max s=1920x1080 fps=60000/1001
        vcodec=h264 min s=3840x2160 fps=240 max s=3840x2160 fps=240
        """
        modes = cm.parse_modes(rows)
        self.assertEqual(modes[0], Mode(1920, 1080, 59.94, "mjpeg"))
        self.assertIn(Mode(3840, 2160, 120, "nv12"), modes)
        self.assertNotIn(Mode(720, 480, 60, "yuyv422"), modes)
        self.assertNotIn(Mode(800, 600, 50, "uyvy422"), modes)
        self.assertEqual(cm.dshow_options(modes[0])["framerate"], "60000/1001")
        self.assertEqual(cm.rate_string(cm.rate_value("119.88")), "120000/1001")
        self.assertEqual(cm.rate_string(50), "50")
        self.assertIn("vcodec", cm.dshow_options(modes[0]))
        self.assertTrue(all(m.codec != 'h264' for m in modes))

    def test_fallback_is_bounded_and_avoids_hdr(self):
        modes = cm.manual_modes() + [Mode(3840, 2160, 30, 'p010')]
        other = cm.alternatives(modes, modes[0])
        self.assertTrue(0 < len(other) <= 4)
        self.assertNotIn(modes[0], other)
        self.assertTrue(all(m.codec != 'p010' for m in other))

    def test_measurements_distinguish_transport_and_rate(self):
        request = Mode(3840, 2160, 120, "nv12")
        raw = dict(width=3840, height=2160, codec="rawvideo", pixel_format="nv12")
        self.assertEqual(assess(request, raw, 119.97), "matched")
        self.assertEqual(assess(request, raw, 60), "rate_mismatch")
        self.assertEqual(assess(request, dict(raw, codec='mjpeg'), 120), "format_mismatch")
        self.assertEqual(assess(request, dict(raw, width=1920), 120), "format_mismatch")

    def test_capture_request_is_not_clamped_for_other_cards(self):
        import preview
        generic = preview.CaptureThread('HDMI Capture', 3840, 2160, 119.88, 'yuyv422')
        self.assertEqual(generic.req_fps, 119.88)
        with patch.object(preview.av, 'open') as op:
            generic._open()
            opts = op.call_args.kwargs["options"]
            self.assertEqual(opts["pixel_format"], "yuyv422")
            self.assertEqual(opts["framerate"], "120000/1001")
        gc = preview.CaptureThread('GC553G2', 3840, 2160, 120, 'nv12')
        self.assertEqual(gc.req_fps, 60)
