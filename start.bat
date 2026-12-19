@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

echo ============================================================
echo   商家经营诊断与广告投放优化多 Agent 平台
echo   首次启动会自动安装依赖、下载公开数据并入库
echo ============================================================

if not exist ".venv\Scripts\python.exe" (
  echo [1/4] 创建虚拟环境...
  python -m venv .venv
  if errorlevel 1 (
    echo [错误] 未找到 python，请先安装 Python 3.10+ 并加入 PATH
    pause
    exit /b 1
  )
) else (
  echo [1/4] 虚拟环境已存在
)

echo [2/4] 检查依赖...
".venv\Scripts\python.exe" -m pip install -q -r requirements.txt

echo [3/4] 准备数据...
".venv\Scripts\python.exe" -m app.pipeline.bootstrap
if errorlevel 1 (
  echo [错误] 数据初始化失败，请检查网络或 data\raw 下的公开数据文件
  pause
  exit /b 1
)

echo [4/4] 启动服务： http://127.0.0.1:8088
start "" cmd /c "timeout /t 3 >nul & start http://127.0.0.1:8088"
".venv\Scripts\python.exe" -m uvicorn app.main:app --host 127.0.0.1 --port 8088

pause
