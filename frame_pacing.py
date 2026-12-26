"""Bounded, timestamp-driven presentation of one immutable pair of P010 frames."""
from collections import Counter, deque
from dataclasses import dataclass
import ctypes
import statistics
import time

import numpy as np


def sample_planes(frame):
    """Sparse samples on the incoming CPU buffer; never read back a GPU texture."""
    nv12 = getattr(getattr(frame, 'format', None), 'name', None) == 'nv12'
    item = 1 if nv12 else 2
    parts = []
    for plane, height, width, channels in (
        (frame.planes[0], frame.height, frame.width, 1),
        (frame.planes[1], frame.height // 2, frame.width // 2, 2),
    ):
        stride = plane.line_size
        if stride < width * channels * item or stride % item:
            raise ValueError('Invalid YUV plane stride')
        view = (ctypes.c_ubyte * (height * stride)).from_address(plane.buffer_ptr)
        a = np.ndarray((height, width, channels), dtype='u1' if nv12 else '<u2', buffer=view,
                       strides=(stride, channels * item, item))
        sy, sx = max(1, height // 36), max(1, width // 64)
        codes = a[sy//2::sy, sx//2::sx]
        parts.append((codes.astype(np.int16) << 2 if nv12 else (codes >> 6).astype(np.int16)).ravel())
    return parts


class Cadence:
    def __init__(self, hz):
        self.base = 1 / hz
        self.period = self.base
        self.previous = None
        self.last_unique = None
        self.intervals = deque(maxlen=7)
        self.state = 'warming'

    def observe(self, frame, ts):
        sample = sample_planes(frame)
        deltas = [] if self.previous is None else [np.abs(a-b) for a,b in zip(sample, self.previous)]
        duplicate = bool(deltas) and all(np.mean(d > 2) < .002 and d.mean() < .35 for d in deltas)
        cut = False
        for i, delta in enumerate(deltas):
            if np.mean(delta > 80) > .50 and delta.mean() > 80:
                # A camera pan can change almost every pixel while retaining the
                # scene palette. Require a distribution change before dropping a pair.
                old_hist = np.bincount(self.previous[i] >> 5, minlength=32)
                new_hist = np.bincount(sample[i] >> 5, minlength=32)
                if np.sum(np.abs(old_hist-new_hist)) / (2*delta.size) > .18:
                    cut = True
                    break
        if duplicate:
            if ts - self.last_unique > .25:
                self.state = 'static'
            return 'duplicate'
        self.previous = sample
        if self.last_unique is not None:
            dt = ts - self.last_unique
            if self.base * .55 <= dt <= .09:
                self.intervals.append(dt)
                if len(self.intervals) >= 3:
                    self.period = min(.067, max(self.base * .85, statistics.median(self.intervals)))
                    self.state = 'moving'
            else:
                self.intervals.clear()
                self.state = 'warming'
                cut = True
        self.last_unique = ts
        return 'cut' if cut else 'unique'


@dataclass
class Slot:
    due: float
    t: float
    capture_at: float
    kind: str


class FramePacer:
    """Renderer holds A/B. At most four future draws, invalidated on every new pair."""
    def __init__(self, hz, target='off'):
        self.hz = hz
        self.requested = target
        self.effective = self.target_rate(target)
        self.cadence = Cadence(hz)
        self.slots = deque()
        self.prev_stamp = None
        self.count = Counter()
        self.latency = deque(maxlen=600)
        self.frame_time = deque(maxlen=600)
        self.submit_cost = deque(maxlen=600)
        self.last_present = None
        self.last_frame_id = None
        self.lookahead = 0.
        self.reason = ''
        self.stress = deque(maxlen=60)
        self.last_change = time.perf_counter()
        self.max_queue = 0
        self.cached_batch = False
        self.monitor_native = False

    @staticmethod
    def target_rate(mode):
        return 120 if str(mode) == 'auto' else 0 if str(mode) == 'off' else int(mode)

    def set_target(self, mode):
        self.requested = mode
        self.effective = self.target_rate(mode)
        self.reset_pair()
        self.reason = ''
        self.stress.clear()
        self.last_change = time.perf_counter()

    def reset_pair(self):
        self.slots.clear()
        self.cached_batch = False
        self.prev_stamp = None
        self.last_frame_id = None
        self.lookahead = 0.
        self.cadence = Cadence(self.hz)

    def _generation_error(self, exc, now):
        self.effective = 0
        self.last_change = now
        self.reason = 'FG unavailable: ' + str(exc)
        self.count['fg_error'] += 1
        self.reset_pair()

    def _draw(self, renderer, slot, now, retryable=False):
        start = time.perf_counter()
        try:
            if getattr(renderer, 'lan_enabled', False):
                renderer.select_lan_slot(slot, self.effective, self.cadence.period)
            ok = renderer.draw(slot.t)
        except RuntimeError as exc:
            if slot.kind != 'generated':
                raise
            self._generation_error(exc, now)
            return
        elapsed = time.perf_counter() - start
        self.submit_cost.append(elapsed * 1000)
        if not ok:
            if not retryable:
                self.count['busy'] += 1
            return False
        repeated = slot.kind != 'generated' and self.last_frame_id == slot.capture_at
        self.count['repeat' if repeated else slot.kind] += 1
        self.count['present'] += 1
        self.last_frame_id = None if slot.kind == 'generated' else slot.capture_at
        # Timestamp the actual return from Present. Upload and cadence detection
        # can take milliseconds after push() first samples the scheduler clock.
        submitted = start + elapsed
        if self.last_present is not None:
            self.frame_time.append(1000 * (submitted - self.last_present))
        self.last_present = submitted
        self.latency.append(1000 * max(0., submitted - slot.capture_at))
        return True

    def _prepare_next(self, renderer):
        # Run inference before the presentation deadline, after the preceding draw.
        if not self.slots or self.slots[0].kind != 'generated':
            return
        prepare = getattr(renderer, 'prepare', None)
        if prepare is None:
            return
        try:
            prepare(self.slots[0].t)
        except RuntimeError as exc:
            self._generation_error(exc, time.perf_counter())

    def poll(self, renderer, now, prepare_next=True):
        latest = None
        while self.slots and self.slots[0].due <= now:
            if latest is not None:
                self.count['miss'] += 1
            latest = self.slots.popleft()
        if latest is not None:
            until = self.slots[0].due if self.slots else latest.due + self.cadence.period / 4
            retryable = self.cached_batch and prepare_next and until > now + .001
            accepted = self._draw(renderer, latest, now, retryable)
            if accepted is False and retryable:
                self.slots.appendleft(latest)
            elif prepare_next:
                self._prepare_next(renderer)

    def _adapt(self, misses, now):
        if self.requested != 'auto':
            return
        self.stress.append(bool(misses))
        if len(self.stress) < 60 or now - self.last_change < 3:
            return
        if self.effective and sum(self.stress) >= 12:
            self.effective = 60 if self.effective > 60 else 0
            self.reason = 'deadline / present busy'
        elif not any(self.stress) and now - self.last_change > 12 and self.effective < self.target_rate(self.requested):
            self.effective = min(120 if self.effective else 60, self.target_rate(self.requested))
            self.reason = 'recovery probe'
        else:
            return
        self.stress.clear()
        self.last_change = now

    def push(self, renderer, frame, capture_at, source_ts, full_range, now=None):
        now = time.perf_counter() if now is None else now
        self.count['capture'] += 1
        fg = self.requested != 'off'
        kind = 'native'
        if fg or self.monitor_native:
            kind = self.cadence.observe(frame, source_ts)
            if kind == 'duplicate':
                self.count['duplicate'] += 1
                if fg:
                    self.poll(renderer, now)
                    return
            else:
                self.count['unique'] += 1
        before = self.count['miss'] + self.count['busy']
        # The previous pair's endpoint is the new pair's A. Draw its final due
        # intermediate, but do not present the shared endpoint twice.
        while self.slots and self.slots[-1].t == 1.:
            self.slots.pop()
        self.poll(renderer, now, prepare_next=False)
        self.count['miss'] += len(self.slots)
        self.slots.clear()
        if fg:
            self._adapt(self.count['miss'] + self.count['busy'] > getattr(self, '_last_misses', before), now)
        self._last_misses = self.count['miss'] + self.count['busy']
        y, uv = frame.planes
        renderer.upload(y.buffer_ptr, y.line_size, uv.buffer_ptr, uv.line_size,
                        frame.width, frame.height, full_range)
        period = self.cadence.period
        n = min(4, max(1, round(period * self.effective)))
        previous = self.prev_stamp
        self.prev_stamp = capture_at
        self.cached_batch = False
        start_four = getattr(renderer, 'begin_four', None)
        if n == 4 and previous is not None and kind != 'cut' and start_four:
            batch = start_four()
            if batch is False:
                n = 1
            self.cached_batch = batch is True
            if self.cached_batch and getattr(renderer, 'lan_enabled', False) and period <= .038:
                renderer.start_lan_pair(previous, capture_at)
        if previous is None or kind == 'cut' or n <= 1:
            self.lookahead = 0.
            output_kind = 'repeat' if kind == 'duplicate' else 'original'
            self._draw(renderer, Slot(now, 1., capture_at, output_kind), now)
            if kind == 'cut':
                self.count['cut'] += 1
            return
        # A short phase offset gives the first High subframe time to finish.
        # All four slots retain equal spacing, and the source stays on the GUI thread.
        phase = period * .19 if self.cached_batch else 0.
        origin = capture_at + phase
        self.lookahead = period + phase
        if self.last_frame_id != previous:
            if self.cached_batch:
                self.slots.append(Slot(origin, 0., previous, 'original'))
            else:
                self._draw(renderer, Slot(now, 0., previous, 'original'), now)
        for i in range(1, n):
            t = i / n
            self.slots.append(Slot(origin + t * period, t,
                                   previous + (capture_at - previous) * t, 'generated'))
        if not self.cached_batch:
            self.slots.append(Slot(origin + period, 1., capture_at, 'endpoint'))
        self.max_queue = max(self.max_queue, len(self.slots))
        self._prepare_next(renderer)

    def percentiles(self, values):
        return [round(float(x), 2) for x in np.percentile(values, [50, 95, 99])] if values else []
