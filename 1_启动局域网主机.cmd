@echo off
chcp 65001 >nul
cd /d "%~dp0.."
echo ====================================================================
echo   The Elf Calculator - 局域网集群主机 (Host) + AI 大脑控制面
echo ====================================================================
echo 提示：若局域网其他电脑连不上，请以管理员身份运行一次 4_放行局域网防火墙.cmd
echo.
python -X utf8 elf_swarm\host_server.py --port 18765
pause
