@echo off
chcp 65001 >nul
title VKM03 副屏镜像 - 常驻模式
echo ============================================================
echo  VKM03 副屏 - 桌面镜像（常驻模式）
echo ============================================================
echo.
echo  【原理】本脚本启动后会一直持有副屏的 USB 接口并持续推流。
echo          只要本窗口不关闭，Myth.cool 守护进程就抢不回设备，
echo          镜像就会一直显示。按 Ctrl+C 或关闭窗口才会停止，
echo          停止后官方画面会在数秒内自动恢复（属正常现象）。
echo.
echo  【步骤 1】先完全退出官方软件 Myth.cool：
echo          - 右下角托盘图标 - 右键退出；
echo          - 若退出后接口仍被占，打开任务管理器 - 详细信息，
echo            结束所有 MythCool.exe 进程（含后台守护进程）。
echo.
echo  【步骤 2】退出后按任意键开始常驻镜像...
pause >nul
echo.

tasklist | findstr /i "MythCool.exe" >nul
if %errorlevel%==0 (
  echo  [提示] 检测到 Myth.cool 仍在运行。若下一步报"接口占用"，
  echo         请回任务管理器结束全部 MythCool.exe 后重试。
  echo.
)

echo  启动常驻镜像（fit 模式，10fps，Ctrl+C 停止）...
echo.
python "%~dp0..\examples\mirror.py" --mode fit --fps 10
if %errorlevel% neq 0 (
  echo.
  echo  [失败] 启动出错。请运行 python tools\doctor.py 自检。
)
echo.
echo  镜像已停止，官方画面即将恢复。
pause
