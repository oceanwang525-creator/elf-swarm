@echo off
chcp 65001 >nul
title Elf Swarm 局域网集群一键控制台
cd /d "%~dp0.."

echo ====================================================================
echo   🎄 The Elf Calculator - 局域网集群 + AI 大脑 一键启动
echo ====================================================================
echo.
echo [1/4] 正在启动局域网 Host 主机 (端口 18765, UDP 自动发现 18766)...
start "Elf Swarm Host 主机" cmd /k "chcp 65001 >nul && cd /d ""%~dp0.."" && python -X utf8 elf_swarm\host_server.py --port 18765"

timeout /t 2 /nobreak >nul

echo [2/4] 正在启动 AI 大脑自动调优守护 (UCB1 自适应策略调度)...
start "Elf Swarm AI 大脑" cmd /k "chcp 65001 >nul && cd /d ""%~dp0.."" && python -X utf8 elf_swarm\ai_brain_agent.py --host http://127.0.0.1:18765 --interval 180"

echo [3/4] 正在将本机 C++20 高速求解节点加入集群...
start "Elf Swarm 本机节点" cmd /k "chcp 65001 >nul && cd /d ""%~dp0dist"" && ElfSwarmWorker.exe --host 127.0.0.1 --port 18765 --threads 24 --name Host-9950X3D"

echo [4/4] 正在打开局域网实时监控与客户端下载大屏...
start "" "http://127.0.0.1:18765/"

echo.
echo ✅ 全部启动完成！
echo    - 局域网其他 Windows / Mac 电脑打开浏览器访问主机大屏即可一键下载客户端！
echo    - 若其他电脑连不上，请右键管理员运行 elf_swarm\4_放行局域网防火墙.cmd
echo    - 本窗口可安全关闭（关闭对应服务窗口或按 Ctrl+C 即可优雅停止）
echo.
pause
