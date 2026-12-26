@echo off
setlocal
pushd "%~dp0" || exit /b 1
set "deps=requirements.txt"
if /i "%~1"=="--nvidia" set "deps=requirements-nvidia.txt"
python -m pip install -r "%deps%"
if errorlevel 1 goto failed
if not exist "native\gc553_hdr.dll" (
  powershell -NoProfile -File "native\build_hdr.ps1" -FetchToolchain
  if errorlevel 1 goto failed
)
python -c "import hdr_renderer; hdr_renderer._load()"
if errorlevel 1 goto failed
echo Ready: run.bat
popd
exit /b 0
:failed
echo Installation failed. See the error above.
popd
pause
exit /b 1
