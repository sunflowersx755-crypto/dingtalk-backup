@echo off
setlocal
set "DDB_ROOT=%~dp0"
chcp 65001 >nul
cd /d "%~dp0" || goto fail
if not exist "%~dp0.venv\Scripts\ddb-gui.exe" uv sync || goto fail
if not exist "%~dp0.venv\Scripts\ddb-gui.exe" goto fail
start "" "%~dp0.venv\Scripts\ddb-gui.exe" || goto fail
exit /b 0
:fail
echo 启动失败，请检查 uv 和项目运行环境。
pause
exit /b 1
