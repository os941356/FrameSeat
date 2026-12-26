# Build with a local C++17 Windows toolchain. -FetchToolchain obtains a pinned portable
# LLVM-MinGW build in the current user's cache. No administrator privileges needed.
param([switch]$FetchToolchain)
$ErrorActionPreference = 'Stop'
$version = '20261202'
$toolName = "llvm-mingw-$version-ucrt-x86_64"
$toolRoot = Join-Path $env:LOCALAPPDATA 'gc553_preview\build-tools'
$compiler = Join-Path $toolRoot "$toolName\bin\clang++.exe"
$root = $PSScriptRoot
if (-not (Test-Path -LiteralPath $compiler) -and $FetchToolchain) {
    New-Item -Type Directory -Force $toolRoot | Out-Null
    $zip = Join-Path $toolRoot "$toolName.zip"
    $url = "https://github.com/mstorsjo/llvm-mingw/releases/download/$version/$toolName.zip"
    curl.exe -L --fail --show-error --silent $url -o $zip
    if ($LASTEXITCODE -ne 0) { throw 'LLVM-MinGW download failed' }
    if ((Get-FileHash -LiteralPath $zip).Hash -ne '89853ceeae5863c9e69b13576d0da910b586aff5b250a3a4c2951cd71b497158') {
        throw 'LLVM-MinGW archive SHA256 mismatch'
    }
    tar -xf $zip -C $toolRoot
    if ($LASTEXITCODE -ne 0) { throw 'LLVM-MinGW extraction failed' }
}
$out = Join-Path $root 'gc553_hdr.dll'
python (Join-Path $root 'bake_motion.py') --check
if ($LASTEXITCODE -ne 0) { throw 'Motion shader cache is stale. Run python native/bake_motion.py and rebuild.' }
if (Test-Path -LiteralPath $compiler) {
    & $compiler -O2 -std=c++17 -shared -static -municode -o $out (Join-Path $root 'hdr_renderer.cpp') -ld3d11 -ldxgi -ld3dcompiler -ldxguid -luser32
} elseif (Get-Command cl.exe -ErrorAction SilentlyContinue) {
    Push-Location $root
    try {
        cl.exe /nologo /O2 /std:c++17 /EHsc /MT /LD hdr_renderer.cpp /link /out:gc553_hdr.dll d3d11.lib dxgi.lib d3dcompiler.lib dxguid.lib user32.lib
    } finally { Pop-Location }
} else {
    throw 'Use an x64 Visual Studio Developer Shell, or rerun this script with -FetchToolchain.'
}
if ($LASTEXITCODE -ne 0) { throw 'gc553_hdr.dll build failed' }
Write-Output $out
