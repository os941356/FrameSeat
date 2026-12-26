# Windows HDR renderer

FrameSeat loads the bundled x64 `gc553_hdr.dll` for P010, SDR frame generation and selected LAN conversions. It uses the Windows D3D11, DXGI and D3DCompiler 47 system components. The built-in shaders do not need a model download. NVIDIA VFG and the optional DirectML backend have separate runtime requirements. Keep this DLL with the Python wrapper of the same revision.

## Build

The checked-in DLL was built with [LLVM-MinGW 20261202, UCRT x64](https://github.com/mstorsjo/llvm-mingw/releases/tag/20261202). Its release license is included in `LLVM-MINGW-LICENSE.txt`. To build from source on Windows, run from the project directory:

```powershell
./native/build_hdr.ps1 -FetchToolchain
```

The script checks the pinned archive SHA-256 and extracts the compiler in the current user's application cache. An x64 MSVC Developer Shell with the Windows 10/11 SDK can also run `./native/build_hdr.ps1` without downloading LLVM. Close running HDR previews before rebuilding. If editing `motion_kernels.hlsl`, first regenerate its embedded bytecode with `python native/bake_motion.py`; the build checks for stale bytecode. The shaders, tone mapper and motion algorithm are part of this project.

## Signal and output

The renderer reads little-endian P010 from two independently pitched planes and decodes SMPTE ST 2084 with BT.2020 non-constant luminance. Full range uses Y 0–1023. Limited range uses Y 64–940 and UV 64–960. Both use chroma center 512. Each 16-bit word stores the 10-bit code in its most significant bits.

Before uploading, call `set_chroma_siting(flags)` with the source's Media Foundation chroma-siting attribute. The renderer tracks each input frame's horizontal and vertical 4:2:0 position and its U/V vertical alignment. A missing or unknown attribute uses MPEG-2 left placement. The GC553 G2 driver reported flags 6 for this input. [Media Foundation chroma flags](https://learn.microsoft.com/en-us/windows/win32/api/mfobjects/ne-mfobjects-mfvideochromasubsampling)

The HDR branch samples R16/RG16 UNORM textures and submits PQ RGB to a flip-discard RGB10A2 swap chain explicitly tagged with the HDR10 DXGI color space. Absolute PQ luminance from the PS5 is retained; the application does not invent missing mastering metadata. This follows [Microsoft's HDR10 swap-chain](https://learn.microsoft.com/windows/win32/direct3darticles/high-dynamic-range) and [metadata guidance](https://learn.microsoft.com/windows/win32/api/dxgi1_5/nf-dxgi1_5-idxgiswapchain4-sethdrmetadata). If supported output and Windows HDR are unavailable, Auto formats the picture for SDR. Explicit Native reports the missing requirement. HDR-to-SDR uses a luminance-preserving Reinhard shoulder at 100-nit reference, converts linear BT.2020 to BT.709 and applies the sRGB transfer function. Its gamut clipping can change very bright saturated colors.

GPU timestamps are non-blocking and exclude host upload, compositor time and physical scanout. The reported motion timing includes motion-field calculation and the first warp. Subsequent subframes reuse the field and sample the original HDR frame pair. Native mode can release the previous frame and motion resources via `set_history(False)`. A waitable swap chain limits the present queue to one frame and declines submissions when busy.

## Numerical / hardware validation

```powershell
python native/validate_renderer.py --displays --json native/renderer_displays.json
python native/validate_renderer.py --seconds 120 --json native/renderer_validation.json
python native/validate_renderer.py --pattern native/reference-1024x128-pq-limited.p010
```

The raw 1024×128 P010 pattern contains a grayscale ramp, PQ luminance patches from 0 through 10,000 nits and BT.2020 colors. The test uploads padded planes, uses the real production GPU shader, and compares selected RGB10 output codes with an independent numeric reference. Static HUD patches must retain luminance during an adjacent pan at each interpolation step. Synchronous readback is available only through this explicit test hook. The Qt output check reports the actual monitor matched to each child window, bit depth and peak luminance advertised to Windows. This evidence does not measure the panel's emitted light, controller latency, or PS5 HDR metadata.

The numerical test also checks a two-dimensional color edge against an independent interpolation calculation. It changes siting between consecutive frames, reads both endpoints, and covers flags 1, 5, 3, 7, 6 and the unknown fallback. The 550 HDR/SDR edge samples are summarized in `renderer_displays.json`.
