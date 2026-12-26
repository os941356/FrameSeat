"""D3D11 presentation on an existing native window. Owned by its GUI thread.

Input planes are P010 little-endian (MSB aligned), Rec.2020 non-constant luminance,
ST 2084 PQ, 4:2:0. The caller supplies the source color contract and MF chroma siting.
"""
import ctypes as ct
import math
from pathlib import Path
import numpy as np

_DLL = None
_MODES = {"auto": 0, "native": 1, "sdr": 2, "nv12": 3, "nv12_601": 4}


def _load():
    global _DLL
    if _DLL is not None:
        return _DLL
    path = Path(__file__).resolve().parent / "native" / "gc553_hdr.dll"
    try:
        dll = ct.CDLL(str(path))
    except OSError as exc:
        raise RuntimeError(f"Cannot load {path.name}. Run native/build_hdr.ps1: {exc}") from exc
    ptr, i, u, fp = ct.c_void_p, ct.c_int, ct.c_uint, ct.c_float
    signatures = {
        "hdr_error": (ct.c_char_p, []),
        "hdr_lan_enable": (i, [ptr,i]), "hdr_lan_slot": (None, [ptr,ct.c_double]),
        "hdr_lan_map": (i, [ptr,ct.POINTER(ptr),ct.POINTER(u),ct.POINTER(ct.c_double),ct.POINTER(i)]),
        "hdr_lan_consume": (None, [ptr]),
        "hdr_lan_draw": (i, [ptr,fp,i,ct.c_double]),
        "hdr_create": (ptr, [ptr, i, i, i]), "hdr_free": (None, [ptr]),
        "hdr_upload": (i, [ptr, ptr, u, ptr, u, u, u, i]),
        "hdr_mirror": (i, [ptr, ptr, u, u]),
        "hdr_resize": (i, [ptr, u, u]), "hdr_draw": (i, [ptr, fp]),
        "hdr_vfg_pack": (i, [ptr, ct.POINTER(ptr)]), "hdr_vfg_draw": (i, [ptr, fp]),
        "hdr_vfg_pixel": (i, [ptr, fp, u, u, ct.POINTER(u)]),
        "hdr_output": (ct.c_char_p, [ptr]), "hdr_description": (ct.c_char_p, [ptr]),
        "hdr_mode": (i, [ptr, i]),
        "hdr_chroma_siting": (None, [ptr, u]),
        "hdr_history": (None, [ptr, i]), "hdr_timing": (None, [ptr, i]),
        "hdr_gpu_ms": (ct.c_double, [ptr]), "hdr_motion_draw_ms": (ct.c_double, [ptr]),
        "hdr_gpu_serial": (u, [ptr]), "hdr_motion_serial": (u, [ptr]),
        "hdr_present_stats": (i, [ptr, ct.POINTER(u), ct.POINTER(u), ct.POINTER(ct.c_longlong)]),
        "hdr_pixel": (i, [ptr, fp, u, u, ct.POINTER(u)]),
    }
    for name, (result, args) in signatures.items():
        func = getattr(dll, name)
        func.restype = result
        func.argtypes = args
    _DLL = dll
    return dll


class Renderer:
    def __init__(self, hwnd, w, h, hdr_mode="auto"):
        self._dll = _load()
        self._vfg = self._quality = None
        self._cached_high = False
        self._batch = False
        self.lan_enabled = False
        self._lan_midpoint = None
        self._lan_owns_pair = False
        self.dml_fallback = ''
        self._size = (0, 0)
        self._generated_t = None
        self._vfg_error = None
        self._handle = self._dll.hdr_create(int(hwnd), max(1,int(w)), max(1,int(h)), _MODES[hdr_mode])
        if not self._handle:
            self._raise()

    def _raise(self):
        raise RuntimeError(self._dll.hdr_error().decode("utf-8", errors="replace"))

    @property
    def _p(self):
        if not self._handle:
            raise RuntimeError("Renderer is closed")
        return self._handle

    def _check(self, result):
        if result < 0:
            self._raise()
        return result

    def set_mirror(self, hwnd, width, height):
        self._check(self._dll.hdr_mirror(self._p, hwnd, width, height))

    def upload(self, y_addr, y_stride, uv_addr, uv_stride, w, h, full_range=False):
        """Pointers must stay valid until this synchronous host-to-device upload returns."""
        self.pump_lan_midpoint()
        self._lan_midpoint = None
        self._lan_owns_pair = False
        self._generated_t = None
        self._batch = False
        if self._size != (w, h):
            self._release_vfg()
            self._size = (w, h)
        self._check(self._dll.hdr_upload(self._p, y_addr, y_stride, uv_addr, uv_stride,
                                         w, h, int(full_range)))

    def set_lan(self, enabled):
        if enabled != self.lan_enabled:
            self._check(self._dll.hdr_lan_enable(self._p, int(enabled)))
            self.lan_enabled = enabled
            self._lan_midpoint = None
            self._lan_owns_pair = False

    def start_lan_pair(self, previous, current):
        # A cached 4x batch produces three reusable subframes. Export its true
        # midpoint as soon as it is ready even if local DXGI misses that slot.
        self._lan_owns_pair = True
        self._check(self._dll.hdr_lan_draw(self._p, 0., 0, previous))
        self._lan_midpoint = (previous + current) / 2

    def pump_lan_midpoint(self):
        if self._lan_midpoint is not None and self._batch and self._generate(.5):
            if self._check(self._dll.hdr_lan_draw(self._p, .5, 1, self._lan_midpoint)):
                self._lan_midpoint = None

    def read_lan(self):
        pixels, pitch, stamp, generated = ct.c_void_p(), ct.c_uint(), ct.c_double(), ct.c_int()
        if not self._check(self._dll.hdr_lan_map(self._p, ct.byref(pixels), ct.byref(pitch),
                                                 ct.byref(stamp), ct.byref(generated))):
            return None
        try:
            data = (ct.c_uint8 * (1080 * pitch.value)).from_address(pixels.value)
            image = np.ndarray((1080, 1920, 4), dtype=np.uint8, buffer=data,
                               strides=(pitch.value, 4, 1)).copy()
            return image, stamp.value, bool(generated.value)
        finally:
            self._dll.hdr_lan_consume(self._p)

    def select_lan_slot(self, slot, target, period):
        # At 30 -> 120 take A and the actual 1/2 interpolation, in phase with
        # the local scheduler. At 60 -> 120 the original frames already fill 60.
        divisions = min(4, max(1, round(period * target)))
        wanted = max(1, min(divisions, round(period * 60)))
        indices = {round(i * divisions / wanted) for i in range(wanted)}
        keep = not self._lan_owns_pair and (slot.t == 1 or round(slot.t * divisions) in indices)
        self._dll.hdr_lan_slot(self._p, slot.capture_at if keep else 0)

    def draw(self, t=1.0):
        """0 = A, 1 = B, intermediate fractions use GPU flow; result = DXGI accepted Present."""
        if not math.isfinite(t) or not 0 <= t <= 1:
            raise ValueError("Frame time fraction must be in [0, 1]")
        if self._quality is not None and 0 < t < 1:
            if not self._generate(t):
                return False
            return bool(self._check(self._dll.hdr_vfg_draw(self._p, t)))
        return bool(self._check(self._dll.hdr_draw(self._p, t)))

    def _release_vfg(self):
        if self._vfg:
            self._vfg.close()
            self._vfg = None
        self._vfg_error = None
        self._generated_t = None
        self._batch = False

    def set_vfg_quality(self, quality, cached_high=False):
        if (quality, cached_high) != (self._quality, self._cached_high) or self._vfg_error:
            self._release_vfg()
            self.dml_fallback = ''
        self._quality, self._cached_high = quality, cached_high

    def prepare(self, t):
        # High can take most of a 60 Hz slot. Medium is fast enough to dispatch
        # on demand, avoiding contention with input capture at 120 Hz.
        if self._quality == 2 and not self._batch:
            self._generate(t)

    def _pack(self):
        buffers = (ct.c_void_p * 3)()
        self._check(self._dll.hdr_vfg_pack(self._p, buffers))
        return buffers

    def _open_cached(self, buffers, wait=False):
        from vfg_high_dml import PendingHigh
        if self._vfg is None:
            self._vfg = PendingHigh(buffers, *self._size)
        if isinstance(self._vfg, PendingHigh):
            ready = self._vfg.take(wait)
            if ready is None:
                return False
            self._vfg = ready
        return True

    def begin_four(self):
        # None selects the ordinary per-slot backend. False skips this batch,
        # including model warm-up, without ever selecting an earlier pair.
        if not self._cached_high or self.dml_fallback:
            return None
        try:
            if not self._open_cached(self._pack()):
                return False
            self._batch = self._vfg.begin_four()
            return self._batch
        except (RuntimeError, OSError, AttributeError) as exc:
            self._release_vfg()
            self.dml_fallback = str(exc)
            return None

    def _generate(self, t, wait=False):
        if self._generated_t == t:
            return True
        from nvidia_vfg import VideoFrameGeneration
        if self._vfg_error:
            raise RuntimeError(self._vfg_error)
        try:
            if self._batch:
                if not self._vfg.select(t):
                    return False
                self._generated_t = t
                return True
            buffers = self._pack()
            if self._cached_high and not self.dml_fallback:
                try:
                    if not self._open_cached(buffers, wait):
                        return False
                    self._vfg.generate(t, self._generated_t is None)
                    self._generated_t = t
                    return True
                except (OSError, RuntimeError) as exc:
                    self._release_vfg()
                    self.dml_fallback = str(exc)
            if self._vfg is None:
                self._vfg = VideoFrameGeneration(buffers, *self._size, self._quality)
            self._vfg.generate(t)
            self._generated_t = t
            return True
        except (OSError, RuntimeError, AttributeError) as exc:
            self._release_vfg()
            self._vfg_error = str(exc)
            raise RuntimeError(self._vfg_error) from exc

    def resize(self, w, h):
        self._check(self._dll.hdr_resize(self._p, max(0,int(w)), max(0,int(h))))

    def set_mode(self, mode):
        self._check(self._dll.hdr_mode(self._p, _MODES[mode]))

    def set_chroma_siting(self, mf_flags):
        """Set source siting for subsequent uploads. Missing/unknown uses MPEG-2 left."""
        self._dll.hdr_chroma_siting(self._p, int(mf_flags or 0))

    def set_history(self, enabled):
        """Call on FG mode changes. Native-only rendering then retains one plane pair."""
        self._dll.hdr_history(self._p, bool(enabled))

    def set_telemetry(self, enabled):
        self._dll.hdr_timing(self._p, bool(enabled))

    @property
    def output_state(self):
        return self._dll.hdr_output(self._p).decode("utf-8")

    @property
    def display_info(self):
        return self._dll.hdr_description(self._p).decode("utf-8")

    @property
    def gpu_timing(self):
        """(serial, GPU render ms, motion serial, motion preparation + first warp ms).

        Asynchronous GPU timestamp queries. Samples exclude CPU upload, DWM, and scanout.
        """
        p = self._p
        return (self._dll.hdr_gpu_serial(p), self._dll.hdr_gpu_ms(p),
                self._dll.hdr_motion_serial(p), self._dll.hdr_motion_draw_ms(p))

    def read_test_pixel(self, t, x, y):
        """Synchronous GPU readback for offline numerical validation only."""
        value = ct.c_uint()
        if self._quality is not None and 0 < t < 1:
            if not self._generate(t, wait=True):
                raise RuntimeError('Requested VFG subframe is not ready for readback')
            self._check(self._dll.hdr_vfg_pixel(self._p, t, x, y, ct.byref(value)))
        else:
            self._check(self._dll.hdr_pixel(self._p, t, x, y, ct.byref(value)))
        return tuple((value.value >> shift) & 1023 for shift in (0, 10, 20))

    @property
    def present_stats(self):
        """Last DXGI frame-present count/refresh and sync-QPC, or None if compositor lacks data."""
        count, refresh, timestamp = ct.c_uint(), ct.c_uint(), ct.c_longlong()
        if not self._dll.hdr_present_stats(self._p, ct.byref(count), ct.byref(refresh), ct.byref(timestamp)):
            return None
        return (count.value, refresh.value, timestamp.value)

    def close(self):
        self._release_vfg()
        if self._handle:
            self._dll.hdr_free(self._handle)
            self._handle = None
