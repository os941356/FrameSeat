import sys
from pathlib import Path
from types import SimpleNamespace
import unittest
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from frame_pacing import FramePacer, Cadence
from hdr_player import hdr_input


class Frame:
    def __init__(self, y, uv):
        self.y, self.uv = y, uv
        self.height, self.width = y.shape
        self.planes = [SimpleNamespace(buffer_ptr=a.ctypes.data, line_size=a.strides[0]) for a in (y,uv)]
        self.color_trc, self.colorspace, self.color_primaries, self.color_range = 16, 9, 9, 1


class Sink:
    def __init__(self):
        self.draws = []
        self.uploads = 0
    def upload(self, *args):
        self.uploads += 1
    def draw(self, t):
        self.draws.append(t)
        return True


class PacingTests(unittest.TestCase):
    def setUp(self):
        rs = np.random.default_rng(123)
        self.y = rs.integers(90, 175, (72,128), dtype='uint16') << 6
        self.uv = np.full((36,128), 512 << 6, np.uint16)
    def frame(self, i):
        return Frame(np.roll(self.y,i,axis=1), self.uv)

    def test_double_capture_keeps_motion_rate(self):
        sink = Sink()
        p = FramePacer(60,'120')
        for i in range(120):
            at = i / 60
            p.push(sink,self.frame(i//2),at,at,False,at)
            for j in range(1,16):
                p.poll(sink, at + j/1000)
        self.assertEqual(p.count['duplicate'],60)
        self.assertEqual(sink.uploads,60)
        self.assertAlmostEqual(p.cadence.period,1/30)
        self.assertLessEqual(p.max_queue,4)
        self.assertGreater(p.count['generated'],160)
        self.assertIn(.25,sink.draws)
        self.assertIn(.75,sink.draws)
        self.assertEqual(p.count['generated'],sum(0<t<1 for t in sink.draws))
    def test_cached_high_warmup_and_four_slots(self):
        class BatchSink(Sink):
            ready = False
            def begin_four(self):
                return self.ready
        p, sink = FramePacer(30, '120'), BatchSink()
        for i in range(5):
            start = i / 30
            sink.ready = i >= 3
            p.push(sink, self.frame(i), start, start, False, start)
            for k in range(1, 33):
                p.poll(sink, start + k / 1000)
        self.assertEqual(p.count['generated'], 6)
        self.assertEqual(sink.draws[-3:], [.25, .5, .75])
        self.assertLessEqual(p.max_queue, 4)
        p.set_target('off')
        self.assertFalse(p.cached_batch)

    def test_native_and_hot_switch(self):
        p,s = FramePacer(30,'off'),Sink()
        for i in range(20):
            p.push(s,self.frame(i),i/30,i/30,False,i/30)
        self.assertEqual(s.draws,[1.]*20)
        self.assertFalse(p.slots)
        p.set_target('120')
        p.push(s,self.frame(19),1.,1.,False,1.)
        p.push(s,self.frame(20),1.033,1.033,False,1.033)
        self.assertTrue(p.slots)
        p.set_target('off')
        self.assertFalse(p.slots)
        self.assertEqual(p.lookahead,0.)
    def test_cut_static_and_chroma(self):
        c=Cadence(60)
        a=self.frame(0)
        c.observe(a,0)
        self.assertEqual(c.observe(a,1),'duplicate')
        self.assertEqual(c.state,'static')
        b=Frame(a.y, a.uv+np.uint16(64*10))
        self.assertEqual(c.observe(b,1.01),'cut')  # discontinuity
        self.assertEqual(c.observe(Frame(np.full_like(self.y,800<<6),self.uv),1.03),'cut')
    def test_unknown_metadata_requires_explicit_override(self):
        f=self.frame(0)
        self.assertFalse(hdr_input(f,'auto')[0])
        f.colorspace=1
        with self.assertRaises(ValueError):
            hdr_input(f,'auto')
        self.assertTrue(hdr_input(f,'full')[0])
    def test_native_telemetry_keeps_every_capture(self):
        p, s = FramePacer(60), Sink()
        p.monitor_native = True
        for i in range(4):
            p.push(s, self.frame(i//2), i/60, i/60, False, i/60)
        self.assertEqual(p.count['unique'], 2)
        self.assertEqual(p.count['duplicate'], 2)
        self.assertEqual(p.count['repeat'], 2)
        self.assertEqual(s.draws, [1.]*4)

    def test_shader_failure_and_missed_deadlines(self):
        class BrokenMotion(Sink):
            def draw(self, t):
                if 0 < t < 1:
                    raise RuntimeError('shader unavailable')
                return super().draw(t)
        s, p = BrokenMotion(), FramePacer(30, '120')
        p.push(s, self.frame(0), 0., 0., False, 0.)
        p.push(s, self.frame(1), .033, .033, False, .033)
        p.poll(s, .059)
        self.assertGreaterEqual(p.count['miss'], 2)
        self.assertEqual(p.effective, 0)
        self.assertEqual(p.count['fg_error'], 1)
        self.assertFalse(p.slots)
        p.push(s, self.frame(2), .067, .067, False, .067)
        self.assertEqual(s.draws[-1], 1.)
        self.assertEqual(p.lookahead, 0.)

    def test_latency_includes_pre_draw_upload(self):
        import time
        from unittest.mock import patch
        s, p = Sink(), FramePacer(30)
        arrival = time.perf_counter()
        with patch('frame_pacing.time.perf_counter', side_effect=[arrival+.003, arrival+.007, arrival+.008]):
            p.push(s, self.frame(0), arrival, arrival, False)
        self.assertAlmostEqual(p.latency[-1], 8., places=4)

    def test_backpressure_hysteresis(self):
        fixed=FramePacer(30,'120')
        for _ in range(180):
            fixed._adapt(True, fixed.last_change + 4)
        self.assertEqual(fixed.effective,120)
        p=FramePacer(30,'auto')
        for i in range(300):
            p._adapt(i < 240,p.last_change + .04 if i%60 else p.last_change+3.5)
        self.assertLess(p.effective,120)

if __name__=='__main__':
    unittest.main()
