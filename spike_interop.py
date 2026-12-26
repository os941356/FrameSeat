"""
Spike 2: 端到端驗證 CUDA→GL 零拷貝。
  NVDEC 解出的 GPU 影格(device 指標) --cuMemcpy2D(device→device)--> GL 貼圖，全程不經 CPU。
驗證點：
  (1) CUDA 能與 Qt/Windows(WGL) 的 GL context 互通、能 register GL 貼圖。
  (2) device→device 拷貝後，GL 貼圖內容正確（讀回與 NVDEC 原始 Y 平面逐位元組比對）。
成功 = interop 路線在這台機器上可行，可整合進 preview.py。
"""
import os
import sys
import importlib.util
import numpy as np
import nvidia

# ── GL context（離屏，不開視窗）──
from PySide6.QtWidgets import QApplication
from PySide6.QtGui import QOffscreenSurface, QOpenGLContext, QSurfaceFormat
import OpenGL.GL as gl

# ── CUDA driver API ──
from cuda.bindings import driver as cu


def ck(ret, what=''):
    """cuda-bindings 回傳 (CUresult, *vals)；檢查並回傳單值/tuple。"""
    err = ret[0]
    if err != cu.CUresult.CUDA_SUCCESS:
        name = cu.cuGetErrorName(err)[1].decode() if err else ''
        raise RuntimeError(f'CUDA 失敗 @ {what}: {err} {name}')
    rest = ret[1:]
    return rest[0] if len(rest) == 1 else rest


def load_nvc():
    cudart_bin = next(os.path.join(b, 'cuda_runtime', 'bin') for b in nvidia.__path__
                      if os.path.exists(os.path.join(b, 'cuda_runtime', 'bin')))
    pkg = os.path.dirname(importlib.util.find_spec('PyNvVideoCodec').origin)
    os.add_dll_directory(cudart_bin)
    os.add_dll_directory(pkg)
    py = f'{sys.version_info.major}{sys.version_info.minor}'
    spec = importlib.util.spec_from_file_location(
        '_PyNvVideoCodec', os.path.join(pkg, f'PyNvVideoCodec_121.cp{py}-win_amd64.pyd'))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


FILE = 'spike_4k.mjpg'
W, H = 3840, 2160
GL_TEXTURE_2D = 0x0DE1


def main():
    if not os.path.exists(FILE):
        print(f'缺 {FILE}，請先跑 spike_nvc.py 產生測試檔'); return

    # 1) 離屏 GL context
    app = QApplication.instance() or QApplication(sys.argv)
    fmt = QSurfaceFormat(); fmt.setVersion(3, 3)
    fmt.setProfile(QSurfaceFormat.OpenGLContextProfile.CoreProfile)
    surf = QOffscreenSurface(); surf.setFormat(fmt); surf.create()
    glctx = QOpenGLContext(); glctx.setFormat(fmt)
    assert glctx.create(), 'GL context 建立失敗'
    assert glctx.makeCurrent(surf), 'makeCurrent 失敗'
    print(f'[GL] context OK  vendor={gl.glGetString(gl.GL_VENDOR).decode()} '
          f'renderer={gl.glGetString(gl.GL_RENDERER).decode()}')

    # 2) 建一張空的 R8 GL 貼圖（模擬 NV12 的 Y 平面）
    tex = int(gl.glGenTextures(1))
    gl.glBindTexture(GL_TEXTURE_2D, tex)
    gl.glTexParameteri(GL_TEXTURE_2D, gl.GL_TEXTURE_MIN_FILTER, gl.GL_LINEAR)
    gl.glTexParameteri(GL_TEXTURE_2D, gl.GL_TEXTURE_MAG_FILTER, gl.GL_LINEAR)
    gl.glTexImage2D(GL_TEXTURE_2D, 0, gl.GL_R8, W, H, 0, gl.GL_RED, gl.GL_UNSIGNED_BYTE, None)
    gl.glFinish()
    print(f'[GL] 建立 R8 貼圖 id={tex} {W}x{H}')

    # 3) CUDA init + context（與 GL 同一張卡；建在 GL context 之後）
    ck(cu.cuInit(0), 'cuInit')
    dev = ck(cu.cuDeviceGet(0), 'cuDeviceGet')
    ctx = ck(cu.cuDevicePrimaryCtxRetain(dev), 'PrimaryCtxRetain')  # 共享 primary context
    ck(cu.cuCtxSetCurrent(ctx), 'cuCtxSetCurrent')
    print(f'[CUDA] primary context OK  ctx_handle={int(ctx)}')

    # 4) NVDEC 解一幀（GPU 常駐），用同一個 CUDA context
    nvc = load_nvc()
    dem = nvc.CreateDemuxer(FILE)
    codec = dem.GetNvCodecId()
    try:
        dec = nvc.CreateDecoder(gpuid=0, codec=codec, cudacontext=int(ctx),
                                usedevicememory=True, outputColorType=nvc.OutputColorType.NATIVE)
        shared = True
    except Exception as e:
        print(f'[NVDEC] 傳入共用 context 失敗({e})，改用自有 context（靠 UVA 共享指標）')
        dec = nvc.CreateDecoder(gpuid=0, codec=codec, usedevicememory=True,
                                outputColorType=nvc.OutputColorType.NATIVE)
        shared = False
    frame = None
    for _ in range(20):
        pkt = dem.Demux()
        frs = dec.Decode(pkt)
        if frs:
            frame = frs[0]; break
    assert frame is not None, '解不出影格'
    cai = frame.cuda()[0].__cuda_array_interface__
    y_ptr = int(frame.GetPtrToPlane(0))
    y_pitch = cai['strides'][0] if cai.get('strides') else W
    print(f'[NVDEC] 解出一幀 shape={frame.shape} Y_ptr={hex(y_ptr)} '
          f'pitch={y_pitch} (shared_ctx={shared})')

    # 5) 取得「真值」：把 Y 平面用一般 DtoH 拷回 CPU（之後與貼圖讀回比對）
    truth = np.empty((H, W), dtype=np.uint8)
    cp = cu.CUDA_MEMCPY2D()
    cp.srcMemoryType = cu.CUmemorytype.CU_MEMORYTYPE_DEVICE
    cp.srcDevice = cu.CUdeviceptr(y_ptr); cp.srcPitch = y_pitch
    cp.dstMemoryType = cu.CUmemorytype.CU_MEMORYTYPE_HOST
    cp.dstHost = truth.ctypes.data; cp.dstPitch = W
    cp.WidthInBytes = W; cp.Height = H
    ck(cu.cuMemcpy2D(cp), 'DtoH 真值')

    # 6) 核心：把 GL 貼圖註冊給 CUDA → map → device→device 拷貝 → unmap
    res = ck(cu.cuGraphicsGLRegisterImage(
        tex, GL_TEXTURE_2D,
        cu.CUgraphicsRegisterFlags.CU_GRAPHICS_REGISTER_FLAGS_WRITE_DISCARD),
        'GLRegisterImage')
    ck(cu.cuGraphicsMapResources(1, res, 0), 'MapResources')
    arr = ck(cu.cuGraphicsSubResourceGetMappedArray(res, 0, 0), 'GetMappedArray')

    cp2 = cu.CUDA_MEMCPY2D()
    cp2.srcMemoryType = cu.CUmemorytype.CU_MEMORYTYPE_DEVICE
    cp2.srcDevice = cu.CUdeviceptr(y_ptr); cp2.srcPitch = y_pitch
    cp2.dstMemoryType = cu.CUmemorytype.CU_MEMORYTYPE_ARRAY
    cp2.dstArray = arr
    cp2.WidthInBytes = W; cp2.Height = H
    ck(cu.cuMemcpy2D(cp2), 'device→GL array 拷貝')

    ck(cu.cuGraphicsUnmapResources(1, res, 0), 'UnmapResources')
    ck(cu.cuGraphicsUnregisterResource(res), 'UnregisterResource')
    ck(cu.cuCtxSynchronize(), 'sync')
    print('[interop] device→device 拷貝完成（全程未經 CPU）')

    # 7) 讀回 GL 貼圖，與真值逐位元組比對
    gl.glBindTexture(GL_TEXTURE_2D, tex)
    readback = np.empty((H, W), dtype=np.uint8)
    gl.glGetTexImage(GL_TEXTURE_2D, 0, gl.GL_RED, gl.GL_UNSIGNED_BYTE, readback)
    gl.glFinish()

    match = np.array_equal(readback, truth)
    diff = int(np.abs(readback.astype(int) - truth.astype(int)).max())
    print('\n=== 結果 ===')
    print(f'  真值 Y 平面: mean={truth.mean():.1f} std={truth.std():.1f}')
    print(f'  貼圖讀回   : mean={readback.mean():.1f} std={readback.std():.1f}')
    print(f'  逐位元組相同: {match}   最大差異: {diff}')
    if match:
        print('  [OK] CUDA->GL 零拷貝逐位元組正確 —— interop 路線在這台機器上可行！')
    elif diff <= 2:
        print('  [OK] 內容相符（僅 +-%d 邊界誤差，可接受）—— interop 可行。' % diff)
    else:
        print('  [NG] 內容不符，interop 拷貝有問題，需再查 pitch/格式。')

    glctx.doneCurrent()


if __name__ == '__main__':
    main()
