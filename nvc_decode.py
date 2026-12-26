"""
GPU 常駐 MJPEG 解碼 + CUDA→GL 零拷貝（供 preview.py 的「MJPEG 4K 零拷貝(GPU)」格式使用）。

與 NV12 無損路徑完全無關；本模組 import 失敗（缺依賴 / 非 N 卡）時 AVAILABLE=False，
preview.py 仍可正常啟動並使用既有的 NV12 / 軟解 MJPEG 路徑。

管線：PyAV 開 dshow 只 demux MJPEG 封包 → bytes 餵 NVDEC（PyNvVideoCodec，影格留顯存）
      → cuMemcpy2D 把 Y/UV device→device 拷進已註冊的 GL 貼圖 → 沿用既有 NV12 shader。
全程不經 CPU。已於 spike_nvc.py / spike_interop.py 實測：解碼 ~270fps、interop 逐位元組正確。
"""
import os
import sys
import importlib.util
import threading

import numpy as np

AVAILABLE = False
IMPORT_ERROR = None

_nvc = None          # PyNvVideoCodec 原生模組（_121 build）
_cu = None           # cuda.bindings.driver
_ctx = None          # CUDA primary context
_dev = None
_ctx_lock = threading.Lock()

GL_TEXTURE_2D = 0x0DE1


def _load():
    """設定 DLL 搜尋路徑並直接載入 _121(CUDA12.1) build；再載 cuda-python driver API。"""
    global _nvc, _cu, AVAILABLE, IMPORT_ERROR
    try:
        import nvidia  # nvidia-cuda-runtime-cu12 提供 cudart64_12.dll
        cudart_bin = next(os.path.join(b, 'cuda_runtime', 'bin') for b in nvidia.__path__
                          if os.path.exists(os.path.join(b, 'cuda_runtime', 'bin')))
        pkg = os.path.dirname(importlib.util.find_spec('PyNvVideoCodec').origin)
        os.add_dll_directory(cudart_bin)
        os.add_dll_directory(pkg)
        # __init__ 會依驅動挑 _130（需 CUDA13 runtime，pip 無 Windows wheel）→ 直接載 _121
        py = f'{sys.version_info.major}{sys.version_info.minor}'
        pyd = os.path.join(pkg, f'PyNvVideoCodec_121.cp{py}-win_amd64.pyd')
        spec = importlib.util.spec_from_file_location('_PyNvVideoCodec', pyd)
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        _nvc = m

        from cuda.bindings import driver as cu
        _cu = cu
        AVAILABLE = True
    except Exception as e:
        IMPORT_ERROR = e
        AVAILABLE = False


_load()


def _ck(ret, what=''):
    """cuda-bindings 回傳 (CUresult, *vals)；檢查錯誤並回傳單值/tuple。"""
    err = ret[0]
    if err != _cu.CUresult.CUDA_SUCCESS:
        try:
            name = _cu.cuGetErrorName(err)[1].decode()
        except Exception:
            name = ''
        raise RuntimeError(f'CUDA 失敗 @ {what}: {err} {name}')
    rest = ret[1:]
    return rest[0] if len(rest) == 1 else rest


def init_context() -> int:
    """擷取 primary context（只做一次）；回傳 int handle 供 CreateDecoder 共用。"""
    global _ctx, _dev
    with _ctx_lock:
        if _ctx is None:
            _ck(_cu.cuInit(0), 'cuInit')
            _dev = _ck(_cu.cuDeviceGet(0), 'cuDeviceGet')
            _ctx = _ck(_cu.cuDevicePrimaryCtxRetain(_dev), 'PrimaryCtxRetain')
    return int(_ctx)


def make_current():
    """把 primary context 設為「呼叫端執行緒」的目前 context（解碼緒與 GUI 緒各呼叫一次即可）。"""
    _ck(_cu.cuCtxSetCurrent(_ctx), 'cuCtxSetCurrent')


def release_context():
    global _ctx
    with _ctx_lock:
        if _ctx is not None and _dev is not None:
            try:
                _cu.cuDevicePrimaryCtxRelease(_dev)
            except Exception:
                pass
            _ctx = None


class GpuMjpegDecoder:
    """餵單張 MJPEG bytes → GPU NV12 DecodedFrame。需先 init_context() 並在本執行緒 make_current()。"""

    def __init__(self):
        # latency=ZERO：解完立即吐出、不過內部 display queue。
        # 實測(5080)比 NATIVE 更快(246 vs 226fps)且輸出逐位元組一致；失敗則退回預設。
        kw = dict(gpuid=0, codec=_nvc.cudaVideoCodec.JPEG, cudacontext=init_context(),
                  usedevicememory=True, outputColorType=_nvc.OutputColorType.NATIVE)
        try:
            self.dec = _nvc.CreateDecoder(latency=_nvc.DisplayDecodeLatencyType.ZERO, **kw)
        except Exception as e:
            print(f'[nvc] latency=ZERO 不可用({e})，改用預設 NATIVE')
            self.dec = _nvc.CreateDecoder(**kw)
        self._keep = []   # 保活近期輸入緩衝（避免 NVDEC 尚未讀完就被回收）

    def decode_bytes(self, buf):
        """buf: bytes 或 uint8 ndarray（零拷貝）。回傳 GPU NV12 DecodedFrame list。"""
        arr = buf if isinstance(buf, np.ndarray) else np.frombuffer(buf, dtype=np.uint8)
        self._keep.append(arr)
        if len(self._keep) > 8:
            self._keep.pop(0)
        pd = _nvc.PacketData()
        pd.bsl = arr.size
        pd.bsl_data = arr.ctypes.data
        return self.dec.Decode(pd)


def frame_planes(frame):
    """從 DecodedFrame 取出 (y_ptr, y_pitch, uv_ptr, uv_pitch, w, h)。frame 須保活到拷貝完成。"""
    cai = frame.cuda()
    y_i = cai[0].__cuda_array_interface__
    uv_i = cai[1].__cuda_array_interface__
    h = int(y_i['shape'][0])
    w = int(y_i['shape'][1])

    def _pitch(info, default):
        s = info.get('strides')
        return int(s[0]) if s else int(default)

    return (int(frame.GetPtrToPlane(0)), _pitch(y_i, w),
            int(frame.GetPtrToPlane(1)), _pitch(uv_i, w), w, h)


# ── CUDA↔GL interop ──────────────────────────────────────────────────────────

def register_texture(tex_id: int):
    """把已配置儲存空間的 GL 貼圖註冊給 CUDA（回傳 resource，每張貼圖每尺寸註冊一次）。"""
    return _ck(_cu.cuGraphicsGLRegisterImage(
        int(tex_id), GL_TEXTURE_2D,
        _cu.CUgraphicsRegisterFlags.CU_GRAPHICS_REGISTER_FLAGS_WRITE_DISCARD),
        'GLRegisterImage')


def unregister(res):
    _ck(_cu.cuGraphicsUnregisterResource(res), 'UnregisterResource')


def copy_plane_to_texture(res, src_ptr: int, src_pitch: int, width_bytes: int, height: int):
    """device→device：把一個平面（src_ptr/src_pitch）拷進已註冊貼圖。unmap 同時完成 CUDA→GL 同步。"""
    _ck(_cu.cuGraphicsMapResources(1, res, 0), 'MapResources')
    arr = _ck(_cu.cuGraphicsSubResourceGetMappedArray(res, 0, 0), 'GetMappedArray')
    cp = _cu.CUDA_MEMCPY2D()
    cp.srcMemoryType = _cu.CUmemorytype.CU_MEMORYTYPE_DEVICE
    cp.srcDevice = _cu.CUdeviceptr(src_ptr)
    cp.srcPitch = src_pitch
    cp.dstMemoryType = _cu.CUmemorytype.CU_MEMORYTYPE_ARRAY
    cp.dstArray = arr
    cp.WidthInBytes = width_bytes
    cp.Height = height
    _ck(_cu.cuMemcpy2D(cp), 'cuMemcpy2D')
    _ck(_cu.cuGraphicsUnmapResources(1, res, 0), 'UnmapResources')
