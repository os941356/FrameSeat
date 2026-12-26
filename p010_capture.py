"""Windows Media Foundation asynchronous native P010 camera source (no converters).

Open/read/close on one capture thread. A frame owns pooled host P010 memory
that stays valid across device shutdown. No SDR conversion or GPU readback.
"""

import ctypes as C
from collections import deque
import queue
import threading
import time
from dataclasses import dataclass
from functools import lru_cache
from uuid import UUID

P, U, Q, H = C.c_void_p, C.c_uint32, C.c_uint64, C.c_int32
ref, ptr = C.byref, C.POINTER
STREAM = 0xFFFFFFFC
ole, mf, platform, rw = map(C.WinDLL, ("ole32", "mf", "mfplat", "mfreadwrite"))


def guid(s):
    return (C.c_ubyte * 16).from_buffer_copy(UUID(s).bytes_le)


TYPE = guid("c60ac5fe-252a-478f-a0ef-bc8fa5f7cad3")
CAMERA = guid("8ac3587a-4ae7-42d8-99e0-0a6013eef90f")
FRIENDLY = guid("60d0e559-52f8-4fa2-bbce-acdb34a8ec01")
SOURCE = guid("279a808d-aec7-40c8-9c6b-a6b492c78a66")
ASYNC = guid("1e3dbeac-bb43-4c35-b507-cd644464c965")
DISABLE_CONVERT = guid("98d5b065-1374-4847-8d5d-31520fee7156")
SUBTYPE = guid("f7e34c9a-42e8-4714-b74b-cb29d72c35e5")
SIZE = guid("1652c33d-d6b2-4012-b834-72030849a37d")
RATE = guid("c459a2e8-3d2c-4e44-b132-fee5156c7bb0")
STRIDE = guid("644b4e48-1e02-4516-b0eb-c01ca9d49ac6")
P010 = bytes(guid("30313050-0000-0010-8000-00aa00389b71"))
ATTRS = {
    k: guid(v)
    for k, v in {
        "primaries": "dbfbe4d7-0740-4ee0-8192-850ab0e21935",
        "transfer": "5fb0fce9-be5c-4935-a811-ec838f8eed93",
        "matrix": "3e23d450-2c75-4d25-a00e-b91670d12327",
        "range": "c21b8ee5-b956-4071-8daf-325edf5cab11",
        "chroma": "65df2370-c773-4c33-aa64-843e068efb0c",
    }.items()
}


def check(result, op):
    if result < 0:
        raise OSError(f"{op}: HRESULT 0x{result & 0xFFFFFFFF:08X}")
    return result


@lru_cache(maxsize=128)
def prototype(types):
    return C.WINFUNCTYPE(H, P, *types)


def call(obj, slot, types=(), *args):
    table = C.cast(obj, ptr(ptr(P))).contents
    return prototype(types)(table[slot])(obj, *args)


def release(obj):
    if obj:
        call(obj, 2)


def get_value(obj, key, wide=False, default=0):
    value = Q() if wide else U()
    status = call(obj, 8 if wide else 7, (P, P), ref(key), ref(value))
    return value.value if status >= 0 else default


def get_attr_guid(obj, key):
    value = (C.c_ubyte * 16)()
    check(call(obj, 10, (P, P), ref(key), ref(value)), "GetGUID")
    return bytes(value)


def attributes():
    obj = P()
    check(platform.MFCreateAttributes(ref(obj), 4), "MFCreateAttributes")
    return obj


def activate_camera(name):
    attrs = attributes()
    devices, count = ptr(P)(), U()
    try:
        check(call(attrs, 24, (P, P), ref(TYPE), ref(CAMERA)), "SetGUID")
        check(
            mf.MFEnumDeviceSources(attrs, ref(devices), ref(count)),
            "MFEnumDeviceSources",
        )
        for i in range(count.value):
            dev = devices[i]
            buf = C.create_unicode_buffer(512)
            check(
                call(dev, 12, (P, P, U, P), ref(FRIENDLY), buf, len(buf), None),
                "camera name",
            )
            if buf.value.casefold() == name.casefold():
                source = P()
                check(
                    call(dev, 33, (P, P), ref(SOURCE), ref(source)), "activate camera"
                )
                return source
        raise OSError(f"Media Foundation camera unavailable: {name}")
    finally:
        for i in range(count.value):
            release(devices[i])
        ole.CoTaskMemFree(devices)
        release(attrs)


# Keep callback object and vtable alive until the source reader releases COM's last ref.
_live_callbacks = {}
IIDS = {
    bytes(guid(x))
    for x in (
        "00000000-0000-0000-c000-000000000046",
        "deec8d99-fa1d-4d82-84c2-2c8969944867",
    )
}


class Callback:
    def __init__(self):
        self.samples = queue.SimpleQueue()
        self.guard = threading.Lock()
        self.closed = False
        self.references = 1

        def addref(this):
            self.references += 1
            return self.references

        def drop(this):
            self.references -= 1
            if not self.references:
                _live_callbacks.pop(this, None)
            return self.references

        def query(this, iid, out):
            if C.string_at(iid, 16) in IIDS:
                out[0] = this
                addref(this)
                return 0
            out[0] = None
            return -2147467262

        def sample(this, status, stream, flags, stamp, obj):
            arrival = time.perf_counter()
            with self.guard:
                if not self.closed:
                    if obj:
                        call(obj, 1)
                    self.samples.put((status, flags, stamp, obj, arrival))
            return 0

        W = C.WINFUNCTYPE
        self.funcs = (
            W(H, P, P, ptr(P))(query),
            W(U, P)(addref),
            W(U, P)(drop),
            W(H, P, H, U, U, C.c_longlong, P)(sample),
            W(H, P, U)(lambda *_: 0),
            W(H, P, U, P)(lambda *_: 0),
        )
        self.table = (P * 6)(*(C.cast(f, P) for f in self.funcs))
        self.instance = P(C.addressof(self.table))
        self.address = P(C.addressof(self.instance))
        _live_callbacks[self.address.value] = self

    def close(self):
        self.stop_accepting()
        while not self.samples.empty():
            release(self.samples.get()[3])
        release(self.address)

    def stop_accepting(self):
        with self.guard:
            self.closed = True


@dataclass(frozen=True)
class Plane:
    buffer_ptr: int
    line_size: int


class Frame:
    def __init__(self, sample, capture, stamp, arrival):
        self.buffer = None
        self.pool = capture.buffer_pool
        self.width, self.height = capture.width, capture.height
        self.timestamp_seconds = stamp / 10_000_000
        self.arrival_seconds = arrival
        self.format = "p010le"
        raw = capture.metadata
        self.color_range = {1: 2, 2: 1}.get(raw["range"], 0)
        self.color_trc = {5: 1, 7: 13, 13: 14, 15: 16, 16: 18}.get(raw["transfer"], 2)
        self.colorspace = {1: 1, 2: 6, 4: 9, 5: 9}.get(raw["matrix"], 2)
        self.color_primaries = {2: 1, 5: 6, 9: 9}.get(raw["primaries"], 2)
        self.chroma_siting = raw["chroma"]
        buf, data, length = P(), P(), U()
        check(call(sample, 41, (P,), ref(buf)), "ConvertToContiguousBuffer")
        try:
            check(
                call(buf, 3, (P, P, P), ref(data), None, ref(length)),
                "Lock media buffer",
            )
            try:
                pitch = capture.stride
                rows = self.height * 3 // 2
                if length.value != pitch * rows:
                    if length.value % rows or length.value // rows < self.width * 2:
                        raise OSError(
                            f"Unexpected P010 buffer: {length.value} bytes, stride {pitch}"
                        )
                    pitch = length.value // rows

                # Camera-owned pool samples can become invalid when MF shuts
                # down, even if a queued UI frame still holds a COM reference.
                # Keep all MF unlock/release on this capture thread. Only owned
                # host bytes (already 10-bit P010) cross the thread boundary.
                try:
                    storage = self.pool.pop()
                except IndexError:
                    storage = None
                if storage is None or C.sizeof(storage) != length.value:
                    storage = C.create_string_buffer(length.value)
                address = C.addressof(storage)
                C.memmove(address, data, length.value)
                self.buffer = storage
                self.planes = (
                    Plane(address, pitch),
                    Plane(address + self.height * pitch, pitch),
                )
            finally:
                call(buf, 4)
        finally:
            release(buf)

    def close(self):
        storage, self.buffer = self.buffer, None
        if storage is not None:
            self.planes = ()
            self.pool.append(storage)

    def __del__(self):
        self.close()


class P010Capture:
    def __init__(self, device_name, width, height, fps):
        self.name, self.width, self.height, self.fps = device_name, width, height, fps
        self.reader = self.source = self.callback = None
        self.com = self.started = self.pending = False
        self.modes = []
        self.buffer_pool = deque(maxlen=2)

    def __enter__(self):
        self.pending = False
        self.modes.clear()
        try:
            check(ole.CoInitializeEx(None, 0), "CoInitializeEx MTA")
            self.com = True
            check(platform.MFStartup(0x20070, 0), "MFStartup")
            self.started = True
            self.source = activate_camera(self.name)
            self.callback = Callback()
            attrs = attributes()
            try:
                check(
                    call(attrs, 21, (P, U), ref(DISABLE_CONVERT), 1),
                    "disable converters",
                )
                check(
                    call(attrs, 27, (P, P), ref(ASYNC), self.callback.address),
                    "configure async reader",
                )
                reader = P()
                check(
                    rw.MFCreateSourceReaderFromMediaSource(
                        self.source, attrs, ref(reader)
                    ),
                    "create reader",
                )
                self.reader = reader
            finally:
                release(attrs)
            self._configure()
            return self
        except BaseException:
            self.close()
            raise

    def _configure(self):
        selected = None
        best_error = float("inf")
        try:
            for i in range(1024):
                mt = P()
                hr = call(self.reader, 5, (U, U, P), STREAM, i, ref(mt))
                if (hr & 0xFFFFFFFF) == 0xC00D36B9:
                    break
                check(hr, "enumerate native capture modes")
                try:
                    subtype = get_attr_guid(mt, SUBTYPE)
                    size = get_value(mt, SIZE, True)
                    rate = get_value(mt, RATE, True)
                    w, h = size >> 32, size & 0xFFFFFFFF
                    n, d = rate >> 32, rate & 0xFFFFFFFF
                    nominal = n / d if d else 0
                    self.modes.append(
                        dict(
                            subtype=str(UUID(bytes_le=subtype)),
                            width=w,
                            height=h,
                            rate_n=n,
                            rate_d=d,
                        )
                    )
                    delta = abs(nominal - self.fps)
                    if (
                        subtype == P010
                        and (w, h) == (self.width, self.height)
                        and delta < 0.15
                        and delta < best_error
                    ):
                        release(selected)
                        selected = mt
                        mt = None
                        best_error = delta
                finally:
                    release(mt)
            if not selected:
                raise OSError(
                    f"No native P010 {self.width}x{self.height}@{self.fps} type"
                )
            check(
                call(self.reader, 7, (U, P, P), STREAM, None, selected),
                "SetCurrentMediaType P010",
            )
            self._read_media_type()
        finally:
            release(selected)

    def _read_media_type(self):
        mt = P()
        check(call(self.reader, 6, (U, P), STREAM, ref(mt)), "GetCurrentMediaType")
        try:
            expected_size = (self.width << 32) | self.height
            if (
                get_attr_guid(mt, SUBTYPE) != P010
                or get_value(mt, SIZE, True) != expected_size
            ):
                raise OSError("Source changed the negotiated P010 format or dimensions")
            self.metadata = {k: get_value(mt, g) for k, g in ATTRS.items()}
            self.stride = get_value(mt, STRIDE, default=self.width * 2)
            if self.stride < self.width * 2 or self.stride > self.width * 2 + 65536:
                raise OSError(f"Invalid native P010 stride: {self.stride}")
        finally:
            release(mt)

    def read(self, timeout=0.15):
        if not self.pending:
            check(
                call(
                    self.reader,
                    9,
                    (U, U, P, P, P, P),
                    STREAM,
                    0,
                    None,
                    None,
                    None,
                    None,
                ),
                "ReadSample",
            )
            self.pending = True
        try:
            status, flags, stamp, sample, arrival = self.callback.samples.get(
                timeout=timeout
            )
        except queue.Empty:
            return None
        self.pending = False
        try:
            check(status, "capture callback")
            if flags & 3:
                raise OSError(f"Capture device ended (flags={flags:#x})")
            if flags & 0x30:
                self._read_media_type()
            return Frame(sample, self, stamp, arrival) if sample else None
        finally:
            release(sample)

    def close(self):
        if self.callback:
            self.callback.stop_accepting()
        if self.reader:
            call(self.reader, 10, (U,), STREAM)
            release(self.reader)
            self.reader = None
        if self.source:
            call(self.source, 12)
            release(self.source)
            self.source = None
        if self.callback:
            self.callback.close()
            self.callback = None
        if self.started:
            platform.MFShutdown()
            self.started = False
        if self.com:
            ole.CoUninitialize()
            self.com = False

    def __exit__(self, *args):
        self.close()
