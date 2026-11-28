@echo off
rem ============================================================
rem  news-nokia 一键启动器
rem  作用：先清掉占用端口的旧进程，再启动多源新闻浏览服务
rem  用法：双击运行；或  start.bat [端口] [监听地址]
rem  注意：本文件必须 GBK(cp936) + CRLF 保存，存 UTF-8 会让中文提示乱码
rem ============================================================
setlocal enabledelayedexpansion
cd /d "%~dp0"

set "PORT=%~1"
if "%PORT%"=="" set "PORT=8300"
set "HOST=%~2"
if "%HOST%"=="" set "HOST=127.0.0.1"

echo ============================================================
echo   news-nokia 多源新闻浏览页
echo   端口 %PORT%    监听 %HOST%
echo ============================================================
echo.

where python >nul 2>&1
if errorlevel 1 (
    echo [错误] 在 PATH 中找不到 python。
    echo        请先安装 Python 3，或在 PATH 中加入 python.exe 所在目录。
    echo.
    pause
    exit /b 1
)

echo [0/4] 检查 Python 版本 ...
rem 本项目用到 3.10 的类型注解语法；低于 3.10 时导入阶段就失败，
rem 而屏幕上只会是一屏 SyntaxError，看不出是版本问题，所以先在这里拦住。
set "PYOK=0"
for /f "delims=" %%V in ('python -c "import sys;print(1 if sys.version_info>=(3,10) else 0)" 2^>nul') do set "PYOK=%%V"
if "!PYOK!"=="1" goto PYVEROK
echo.
echo [错误] 需要 Python 3.10 或更高版本。当前检测到：
python -c "import sys;print('        ' + '.'.join(map(str,sys.version_info[:3])))" 2>nul
echo.
echo        处理办法（任选其一）：
echo          1^) 装 Python 3.12+，安装时勾选 Add to PATH，然后重开本窗口
echo          2^) 已装新版但 PATH 没指向它时，用 py 启动器：
echo             py -3.12 src\app.py --port %PORT%
echo.
pause
exit /b 1
:PYVEROK
echo       版本检查通过
echo.

echo [1/4] 清理占用 %PORT% 端口的旧进程 ...
set "KILLED=0"
for /f "tokens=5" %%P in ('netstat -ano ^| findstr "LISTENING" ^| findstr ":%PORT% "') do (
    echo       发现进程 PID %%P，正在终止 ...
    taskkill /F /PID %%P >nul 2>&1
    set "KILLED=1"
)
if "!KILLED!"=="0" echo       端口空闲，无需处理

echo.
echo [2/4] 清理其它遗留的 news-nokia 实例（不限端口）...
powershell -NoProfile -Command "Get-CimInstance Win32_Process | Where-Object { $_.Name -eq 'python.exe' -and $_.CommandLine -like '*news-nokia*' -and $_.CommandLine -like '*app.py*' } | ForEach-Object { Write-Host ('      kill leftover PID ' + $_.ProcessId); Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }" 2>nul
echo       清理完成。

echo.
echo [3/4] 等待端口释放 ...
set /a WAIT=0
:WAITLOOP
netstat -ano | findstr "LISTENING" | findstr ":%PORT% " >nul 2>&1
if errorlevel 1 goto PORTOK
set /a WAIT+=1
if !WAIT! GEQ 10 (
    echo       [警告] 端口 %PORT% 等待 10 次仍被占用，仍尝试启动。
    goto PORTOK
)
ping -n 2 127.0.0.1 >nul
goto WAITLOOP
:PORTOK
echo       端口已就绪

echo.
echo [4/4] 启动服务 ...
echo.
echo       访问地址： http://%HOST%:%PORT%/
echo       停止服务：在本窗口按 Ctrl+C
echo       首次启动会同步抓一次新闻源，约需 10 秒
echo ============================================================
echo.

python src\app.py --host %HOST% --port %PORT%

echo.
echo ============================================================
echo   服务已退出。若上方有报错信息，请截图保留。
echo ============================================================
pause
