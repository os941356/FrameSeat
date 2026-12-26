"""NVIDIA Video Effects 1.3 VFG, using D3D11/CUDA interop on the render thread."""
import ctypes as ct
from functools import lru_cache
import os
from pathlib import Path

P = ct.c_void_p
U = ct.c_uint
S = ct.c_char_p
PP = ct.POINTER(P)


MODELS = {"low": (0, "效能"), "medium": (1, "均衡"), "high": (2, "高品質")}


def selected_model(target, preference="recommended"):
    if target == "off":
        return None, "原畫"
    default = "high" if target == "60" else "medium"
    return MODELS.get(preference, MODELS[default])


def runtime_dir():
    explicit = os.environ.get("GC553_VFG_RUNTIME")
    if explicit:
        return Path(explicit).expanduser().resolve()
    portable = Path.home() / "Desktop/Game/Veyra/app"
    candidates = sorted(portable.glob("*/app/runtime/nvidia-vfg"), key=lambda p: p.stat().st_mtime, reverse=True)
    candidates.append(Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "NVIDIA Corporation/NVIDIA Video Effects")
    return next((p for p in candidates if (p / "nvVFXVideoFrameGeneration.dll").is_file()), None)


@lru_cache(maxsize=1)
def libraries():
    directory = runtime_dir()
    if not directory or not (directory / "nvVFXVideoFrameGeneration.dll").is_file():
        raise RuntimeError("找不到 NVIDIA VFG，請設定 GC553_VFG_RUNTIME 到 NVIDIA VFG 執行庫資料夾")
    # Keep DLL search scope alive for SDK modules that resolve dependencies at first use.
    scope = os.add_dll_directory(str(directory))
    def dll(name):
        return ct.CDLL(str(directory / (name + ".dll")))
    cuda = dll("cudart64_12")
    cv = dll("NVCVImage")
    plugin = dll("nvVFXVideoFrameGeneration")
    fx = dll("NVVideoEffects")
    def bind(lib, name, args, result=ct.c_int):
        fn = getattr(lib, name)
        fn.argtypes, fn.restype = args, result
    bind(cuda, "cudaGraphicsD3D11RegisterResource", [PP, P, U])
    bind(cuda, "cudaGraphicsUnregisterResource", [P])
    for name in ("cudaGraphicsMapResources", "cudaGraphicsUnmapResources"):
        bind(cuda, name, [ct.c_int, PP, P])
    bind(cuda, "cudaGraphicsResourceGetMappedPointer", [PP, ct.POINTER(ct.c_size_t), P])
    bind(cuda, "cudaStreamCreateWithFlags", [PP, U])
    bind(cuda, "cudaStreamSynchronize", [P])
    bind(cuda, "cudaStreamDestroy", [P])
    bind(cv, "NvCVImage_Init", [P, U, U, ct.c_int, P, ct.c_int, ct.c_int, U, U])
    bind(fx, "NvVFX_CreateEffect", [S, PP])
    bind(fx, "NvVFX_DestroyEffect", [P], None)
    bind(fx, "NvVFX_SetCudaStream", [P, S, P])
    bind(fx, "NvVFX_SetImage", [P, S, P])
    bind(fx, "NvVFX_SetU32", [P, S, U])
    bind(fx, "NvVFX_SetF32", [P, S, ct.c_float])
    bind(fx, "NvVFX_Load", [P])
    bind(fx, "NvVFX_Run", [P, ct.c_int])
    return cuda, cv, fx, plugin, scope


def checked(fn, *args):
    rc = fn(*args)
    if rc:
        raise RuntimeError(f"NVIDIA VFG {fn.__name__} ({rc})")


class VideoFrameGeneration:
    def __init__(self, buffers, width, height, quality):
        self.cuda, self.cv, self.fx, *_ = libraries()
        self.size = width, height
        self.quality = quality
        self.resources = (P * 3)()
        self.images = [ct.create_string_buffer(128) for _ in range(3)]
        self.stream, self.effect = P(), P()
        self.loaded = False
        try:
            checked(self.cuda.cudaStreamCreateWithFlags, ct.byref(self.stream), 1)
            for i, buf in enumerate(buffers):
                handle = P()
                checked(self.cuda.cudaGraphicsD3D11RegisterResource, ct.byref(handle), buf, 0)
                self.resources[i] = handle.value
            checked(self.fx.NvVFX_CreateEffect, b"VideoFrameGeneration", ct.byref(self.effect))
            checked(self.fx.NvVFX_SetCudaStream, self.effect, b"CudaStream", self.stream)
            for key, value in [(b"InputWidth", width), (b"InputHeight", height), (b"Mode", quality)]:
                checked(self.fx.NvVFX_SetU32, self.effect, key, value)
        except BaseException:
            self.close()
            raise

    def generate(self, t):
        cuda, fx = self.cuda, self.fx
        width, height = self.size
        checked(cuda.cudaGraphicsMapResources, 3, self.resources, self.stream)
        try:
            for handle, image, key in zip(self.resources, self.images, (b"SrcImage0", b"SrcImage1", b"DstImage0")):
                ptr, size = P(), ct.c_size_t()
                checked(cuda.cudaGraphicsResourceGetMappedPointer, ct.byref(ptr), ct.byref(size), handle)
                if size.value < width * height * 4:
                    raise RuntimeError("VFG mapped buffer smaller than image")
                # NVIDIA VFX 1.3 ABI: RGB10A2=13, P32=11, interleaved=0, CUDA=1.
                checked(self.cv.NvCVImage_Init, image, width, height, width * 4, ptr, 13, 11, 0, 1)
                checked(fx.NvVFX_SetImage, self.effect, key, image)
            if not self.loaded:
                checked(fx.NvVFX_Load, self.effect)
                checked(fx.NvVFX_SetImage, self.effect, b"DstImage0", self.images[2])
                checked(fx.NvVFX_SetU32, self.effect, b"FrameMultiplier", 0)
                self.loaded = True
            checked(fx.NvVFX_SetF32, self.effect, b"Timestep", t)
            checked(fx.NvVFX_Run, self.effect, 0)
        finally:
            # CUDA unmap orders subsequent D3D11 reads after the inference on this stream.
            checked(cuda.cudaGraphicsUnmapResources, 3, self.resources, self.stream)

    def close(self):
        if self.stream:
            self.cuda.cudaStreamSynchronize(self.stream)
        if self.effect:
            self.fx.NvVFX_DestroyEffect(self.effect)
            self.effect = P()
        for i, resource in enumerate(self.resources):
            if resource:
                self.cuda.cudaGraphicsUnregisterResource(resource)
                self.resources[i] = None
        if self.stream:
            self.cuda.cudaStreamDestroy(self.stream)
            self.stream = P()
