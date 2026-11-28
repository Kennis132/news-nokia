@echo off
rem ============================================================
rem  news-nokia 公网隧道（Cloudflare Quick Tunnel，免账号）
rem  前提：先双击 start.bat 把服务跑起来（默认端口 8300）
rem  使用本目录 tools\quick_tunnel.py（已内置副本，不依赖上级项目）
rem  注意：本文件必须 GBK(cp936) + CRLF 保存
rem ============================================================
setlocal
chcp 936 >nul
cd /d "%~dp0"

set "PORT=%~1"
if "%PORT%"=="" set "PORT=8300"

if not exist "tools\quick_tunnel.py" (
    echo [错误] 找不到 tools\quick_tunnel.py
    echo        请确认本目录结构完整。
    pause
    exit /b 1
)

echo ============================================================
echo   启动 Cloudflare 快速隧道（本地端口 %PORT%）
echo   注意：域名每次启动都会变，这是免费模式的固有限制
echo   结束请按 Ctrl+C
echo ============================================================
echo.

python tools\quick_tunnel.py --port %PORT%

echo.
echo   隧道已退出，之前拿到的域名已失效。
pause
