"""On-demand, asynchronous NVIDIA adapter telemetry for the statistics overlay."""
import atexit
import ctypes as ct
import os
from pathlib import Path
from threading import Event, Lock, Thread


class _Util(ct.Structure):
    _fields_ = [("gpu", ct.c_uint), ("memory", ct.c_uint)]


class _Memory(ct.Structure):
    _fields_ = [(name, ct.c_ulonglong) for name in ("total", "free", "used")]


_unavailable = "GPU / VRAM —"
_last = _unavailable
_request = Event()
_stop = Event()
_lock = Lock()
_worker = None


def _open_nvml():
    # Restrict loading to driver installation directories.
    candidates = (
        Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32/nvml.dll",
        Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "NVIDIA Corporation/NVSMI/nvml.dll",
    )
    for path in candidates:
        if path.is_file():
            lib = ct.CDLL(str(path))
            if lib.nvmlInit_v2() == 0:
                return lib
    return None


def _sample(lib):
    count = ct.c_uint()
    if lib.nvmlDeviceGetCount_v2(ct.byref(count)) != 0:
        return _unavailable
    adapters = []
    for index in range(count.value):
        handle = ct.c_void_p()
        if lib.nvmlDeviceGetHandleByIndex_v2(index, ct.byref(handle)) != 0:
            continue
        name = ct.create_string_buffer(96)
        ok = lib.nvmlDeviceGetName(handle, name, len(name)) == 0
        label = name.value.decode("utf-8", errors="replace") if ok else f"NVIDIA #{index}"
        label = label.removeprefix("NVIDIA GeForce ")
        util, memory = _Util(), _Memory()
        load = ram = "—"
        if lib.nvmlDeviceGetUtilizationRates(handle, ct.byref(util)) == 0:
            load = f"{util.gpu}%"
        if lib.nvmlDeviceGetMemoryInfo(handle, ct.byref(memory)) == 0 and memory.total:
            ram = f"{memory.used / 2**30:.1f}/{memory.total / 2**30:.1f} GiB"
        adapters.append(f"{label} GPU {load} · VRAM {ram}")
    return " | ".join(adapters) or _unavailable


def _run():
    global _last
    lib = None
    try:
        lib = _open_nvml()
        if lib is None:
            return
        while True:
            _request.wait()
            _request.clear()
            if _stop.is_set():
                break
            _last = _sample(lib)
    except (OSError, AttributeError):
        _last = _unavailable
    finally:
        if lib is not None:
            lib.nvmlShutdown()


def get_usage() -> str:
    """Queue one sample and return the most recent result without waiting on NVML."""
    global _worker
    with _lock:
        if _worker is None:
            _worker = Thread(target=_run, name="NVML telemetry", daemon=True)
            _worker.start()
        _request.set()
    return _last


@atexit.register
def _close():
    _stop.set()
    _request.set()
    if _worker is not None:
        _worker.join(timeout=.25)
