"""D3D11/D3D12 bridge for VFG High, retaining pair features between output times."""
import ctypes as ct
from functools import lru_cache
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path

from nvidia_vfg import runtime_dir


_loader = ThreadPoolExecutor(max_workers=1, thread_name_prefix='VFG-High-loader')


@lru_cache(maxsize=1)
def library():
    path = Path(os.environ["LOCALAPPDATA"]) / "gc553_preview/vfg-high/gc553_dml.dll"
    dll = ct.CDLL(str(path))
    p, u, s = ct.c_void_p, ct.c_uint, ct.c_wchar_p
    for name, result, args in [
        ("gc_dml_error", ct.c_char_p, []),
        ("gc_dml_pin", None, [ct.POINTER(p), ct.c_int]),
        ("gc_dml_create", p, [ct.POINTER(p), u, u, s, s]),
        ("gc_dml_generate", ct.c_int, [p, ct.c_float, ct.c_int]),
        ("gc_dml_begin_four", ct.c_int, [p]),
        ("gc_dml_select", ct.c_int, [p, u]),
        ("gc_dml_close", None, [p]),
    ]:
        fn = getattr(dll, name)
        fn.restype, fn.argtypes = result, args
    return dll


class PendingHigh:
    """Build the model off the GUI thread. COM pins survive capture or window teardown."""
    def __init__(self, buffers, width, height):
        dll = library()
        dll.gc_dml_pin(buffers, 1)
        def build():
            return CachedHigh(buffers, width, height)
        try:
            self.future = _loader.submit(build)
        except BaseException:
            dll.gc_dml_pin(buffers, 0)
            raise
        self.future.add_done_callback(lambda _: dll.gc_dml_pin(buffers, 0))

    def take(self, wait):
        if not wait and not self.future.done():
            return None
        return self.future.result()

    def close(self):
        if not self.future.cancel():
            def release(future):
                if not future.cancelled() and future.exception() is None:
                    future.result().close()
            self.future.add_done_callback(release)


class CachedHigh:
    def __init__(self, buffers, width, height):
        runtime = runtime_dir()
        if not runtime:
            raise RuntimeError("VFG runtime not found")
        self.dll = library()
        self.handle = self.dll.gc_dml_create(buffers, width, height,
            str(runtime / "nvVFXVideoFrameGeneration.dll"), str(runtime.parent / "vfg-dml"))
        if not self.handle:
            self._raise()

    def _raise(self):
        raise RuntimeError(self.dll.gc_dml_error().decode("utf-8", errors="replace"))

    def begin_four(self):
        rc = self.dll.gc_dml_begin_four(self.handle)
        if rc < 0:
            self._raise()
        return bool(rc)

    def select(self, t):
        rc = self.dll.gc_dml_select(self.handle, round(t * 4))
        if rc < 0:
            self._raise()
        return bool(rc)

    def generate(self, t, first):
        if not self.dll.gc_dml_generate(self.handle, t, first):
            self._raise()

    def close(self):
        if self.handle:
            self.dll.gc_dml_close(self.handle)
            self.handle = None
