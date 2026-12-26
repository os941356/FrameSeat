# Build only the DirectML High backend from the pinned upstream checkout.
param([string]$Source, [string]$Output)
$ErrorActionPreference = 'Stop'
$cache = Join-Path $env:LOCALAPPDATA 'gc553_preview'
$commit = '792213e19ef9e107e1dd50df4bdd8339b5577739'
if (!$Source) {
    $Source = Join-Path $cache "build-tools/vfg-turbo-$commit"
    if (!(Test-Path -LiteralPath $Source)) {
        git clone https://github.com/Likely7/AMD-RTX-VFG-Turbo.git $Source
        if ($LASTEXITCODE) { throw 'VFG Turbo clone failed' }
        git -C $Source checkout --detach $commit
        if ($LASTEXITCODE) { throw 'VFG Turbo checkout failed' }
    }
}
if ((git -C $Source rev-parse HEAD) -ne $commit) { throw 'Unexpected VFG Turbo source revision' }
$compiler = Join-Path $cache 'build-tools/llvm-mingw-20261202-ucrt-x86_64/bin/clang++.exe'
if (!(Test-Path -LiteralPath $compiler)) { throw 'First run native/build_hdr.ps1 -FetchToolchain' }
if (!$Output) { $Output = Join-Path $cache 'vfg-high/gc553_dml.dll' }
New-Item -ItemType Directory -Force (Split-Path -Parent $Output) | Out-Null
& $compiler -Wno-macro-redefined -std=c++20 -O2 -static -shared -D_WIN32_WINNT=0x0A00 `
    -include (Join-Path $PSScriptRoot 'dml_mingw_uuid.h') (Join-Path $PSScriptRoot 'vfg_high_dml.cpp') `
    (Join-Path $Source 'src/vfg/vfg_amd_dml.cpp') (Join-Path $Source 'src/vfg/vfg_ema32_onnx_builder.cpp') `
    -I (Join-Path $Source 'include') -I (Join-Path $Source 'third_party/ort_dml_headers') `
    -ld3d12 -ld3d11 -ldxgi -ld3dcompiler -ldxguid -lbcrypt -o $Output
if ($LASTEXITCODE) { throw 'DirectML backend build failed' }
Write-Output $Output
