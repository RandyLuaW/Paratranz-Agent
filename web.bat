@echo off
chcp 65001 >nul
cd /d "%~dp0"
set PYTHONIOENCODING=utf-8
set PYTHONPATH=%~dp0src

rem Machine-local hook (git-ignored). Anything specific to one machine --
rem trust-store shims, extra PYTHONPATH entries, proxy variables -- belongs in
rem local-env.bat next to this file, not in the repository.
if exist "%~dp0local-env.bat" call "%~dp0local-env.bat"

rem WebUI console. Opens http://127.0.0.1:8787 in your browser.
rem First time: fill ParaTranz Token + project id in the Settings tab.
rem Demo without a token:  web.bat --mock
rem   --mock fakes the ParaTranz platform ONLY, not the model. Translation and
rem   review still need a configured model API; without one the task fails.
rem Keep this window open; close it (or Ctrl+C) to stop.

if not exist ".venv\Scripts\python.exe" (
    echo [error] venv missing. Run first:
    echo     uv venv .venv --python 3.13
    echo     uv pip install --python .venv\Scripts\python.exe -e ".[dev]"
    pause
    exit /b 1
)

".venv\Scripts\python.exe" -m paratranz_agent.cli serve %*
echo.
echo [webui stopped] press any key to close.
pause >nul
