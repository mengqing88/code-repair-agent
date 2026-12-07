@echo off
setlocal
pushd "%~dp0" || exit /b 1

if not exist ".venv\Scripts\python.exe" (
    echo Python environment not found. Run uv sync --frozen in the project folder first.
    pause
    popd
    exit /b 1
)

".venv\Scripts\python.exe" -B "deploy\start_workbench.py"
set "launcher_exit=%errorlevel%"
if not "%launcher_exit%"=="0" pause
popd
exit /b %launcher_exit%
