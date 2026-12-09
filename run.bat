@echo off
chcp 65001 >nul
cd /d "%~dp0"
set PYTHONIOENCODING=utf-8
set PYTHONPATH=%~dp0src

rem Machine-local hook (git-ignored). Anything specific to one machine --
rem trust-store shims, extra PYTHONPATH entries, proxy variables -- belongs in
rem local-env.bat next to this file, not in the repository.
if exist "%~dp0local-env.bat" call "%~dp0local-env.bat"

if not exist ".venv\Scripts\python.exe" (
    echo [error] venv missing. Run first:
    echo     uv venv .venv --python 3.13
    echo     uv pip install --python .venv\Scripts\python.exe -e ".[dev]"
    exit /b 1
)

".venv\Scripts\python.exe" -m paratranz_agent.cli %*
exit /b %errorlevel%
