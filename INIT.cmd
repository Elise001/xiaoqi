@echo off
chcp 65001 >nul
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo 正在创建 Python 3.11 虚拟环境并安装依赖...
  py -3.11 -m venv .venv
  if errorlevel 1 (
    echo 未检测到 Python 3.11 x64，请先安装 Python 3.11 后重试。
    pause
    exit /b 1
  )
  ".venv\Scripts\python.exe" -m pip install -r requirements.txt
  if errorlevel 1 (
    echo 依赖安装失败，请检查网络或 pip 配置。
    pause
    exit /b 1
  )
)
".venv\Scripts\python.exe" xiaoqi_launcher.py --init
pause
