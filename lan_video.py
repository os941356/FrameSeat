"""Convert the latest capture frame to a browser-sized SDR JPEG off the GUI thread."""
import ctypes
from functools import lru_cache
from pathlib import Path

import av
import cv2
import numpy as np


def output_size(w, h, height):
    scale = min(round(height * 16 / 9) / w, height / h, 1)
    return max(2, round(w * scale / 2) * 2), max(2, round(h * scale / 2) * 2)


@lru_cache(maxsize=2)
def pq_table(full):
    # Quantize only at the streaming boundary. Use the player's PQ -> SDR shoulder.
    cb, cr = np.meshgrid(np.arange(128, dtype=np.float32) * 8 + 3.5,
                         np.arange(128, dtype=np.float32) * 8 + 3.5, indexing='ij')
    cb, cr = (cb - 512) / (1023 if full else 896), (cr - 512) / (1023 if full else 896)
    chroma = np.stack((1.4746 * cr, -.1645531 * cb - .5713531 * cr, 1.8814 * cb), axis=-1)
    matrix = np.array([[1.660491, -.587641, -.072850], [-.124550, 1.132900, -.008349],
                       [-.018151, -.100579, 1.118730]], dtype=np.float32)
    table = np.empty((256, 128, 128, 3), np.uint8)
    for y in range(256):
        luma = (y * 4 + 1.5 - (0 if full else 64)) / (1023 if full else 876)
        p = np.clip(luma + chroma, 0, 1) ** (1 / 78.84375)
        rgb = 100 * (np.maximum(p - .8359375, 0) / (18.8515625 - 18.6875 * p)) ** (1 / .1593017578125)
        lum = .2627 * rgb[:, :, 0] + .678 * rgb[:, :, 1] + .0593 * rgb[:, :, 2]
        rgb = np.clip(cv2.transform(rgb, matrix) / (1 + lum[:, :, None]), 0, 1)
        srgb = np.where(rgb <= .0031308, 12.92 * rgb, 1.055 * rgb ** (1 / 2.4) - .055)
        table[y] = np.rint(srgb[:, :, ::-1] * 255).astype(np.uint8)
    return table


@lru_cache(maxsize=1)
def native_converter():
    try:
        dll = ctypes.CDLL(str(Path(__file__).parent / 'native' / 'gc553_hdr.dll'))
        convert = dll.lan_p010_bgr
    except (AttributeError, OSError):
        return None
    ptr, u = ctypes.c_void_p, ctypes.c_uint
    convert.argtypes = (ptr, u, ptr, u, u, u, ptr, ptr)
    convert.restype = ctypes.c_int
    return convert


def p010_bgr(frame, full, height):
    w, h = frame.width, frame.height
    size = output_size(w, h, height)
    if size == (w, h) and (convert := native_converter()):
        image = np.empty((size[1], size[0], 3), np.uint8)
        y, uv = frame.planes
        if convert(y.buffer_ptr, y.line_size, uv.buffer_ptr, uv.line_size, w, h,
                   pq_table(full).ctypes.data, image.ctypes.data):
            return image
    planes = []
    for plane, rows in zip(frame.planes, (h, h // 2)):
        pitch = plane.line_size // 2
        array = np.ctypeslib.as_array((ctypes.c_uint16 * (rows * pitch)).from_address(plane.buffer_ptr))
        planes.append(array.reshape(rows, pitch)[:, :w])
    if size == (w // 2, h // 2) and (convert := native_converter()):
        ow, oh = size
        y = cv2.resize(planes[0], size, interpolation=cv2.INTER_AREA)
        uv = cv2.resize(planes[1].reshape(h // 2, w // 2, 2), (ow // 2, oh // 2),
                        interpolation=cv2.INTER_AREA)
        image = np.empty((oh, ow, 3), np.uint8)
        if convert(y.ctypes.data, y.strides[0], uv.ctypes.data, uv.strides[0], ow, oh,
                   pq_table(full).ctypes.data, image.ctypes.data):
            return image
    y = cv2.resize(planes[0], size, interpolation=cv2.INTER_LINEAR) >> 8
    uv = cv2.resize(planes[1].reshape(h // 2, w // 2, 2), size, interpolation=cv2.INTER_LINEAR) >> 9
    # OpenCV parallelizes nearest lookup into the quantized 3D colour table.
    # Pack the three indices into two coordinates within remap's SHRT_MAX limit.
    maps = np.empty((size[1], size[0], 2), np.int16)
    maps[:, :, 0] = ((uv[:, :, 0] & 7) << 7) | uv[:, :, 1]
    maps[:, :, 1] = (y << 4) | (uv[:, :, 0] >> 3)
    return cv2.remap(pq_table(full).reshape(4096, 1024, 3), maps, None, cv2.INTER_NEAREST)


def stream_image(frame, mode, full, height):
    if mode == 'p010':
        image = p010_bgr(frame, full, height)
    elif isinstance(frame, av.VideoFrame):
        w, h = output_size(frame.width, frame.height, height)
        image = frame.reformat(width=w, height=h, format='bgr24').to_ndarray()
    elif mode == 'jpeg':
        image = cv2.imdecode(frame, cv2.IMREAD_COLOR)
    elif isinstance(frame, tuple):
        fmt, *planes, w, h = frame
        packed = np.concatenate([p.reshape(-1) for p in planes]).reshape(h * 3 // 2, w)
        image = cv2.cvtColor(packed, cv2.COLOR_YUV2BGR_NV12 if fmt == 'nv12' else cv2.COLOR_YUV2BGR_I420)
    else:
        image = frame
    if image is None:
        raise ValueError('無法解碼擷取影格')
    h, w = image.shape[:2]
    size = output_size(w, h, height)
    if size != (w, h):
        image = cv2.resize(image, size, interpolation=cv2.INTER_AREA)
    return image


def encode_frame(frame, mode, full, height, quality=78):
    image = stream_image(frame, mode, full, height)
    ok, jpeg = cv2.imencode('.jpg', image, [cv2.IMWRITE_JPEG_QUALITY, quality])
    if not ok:
        raise RuntimeError('JPEG 編碼失敗')
    return jpeg.tobytes()
