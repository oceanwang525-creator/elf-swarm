@echo off
chcp 65001 >nul
cd /d "%~dp0.."
python -X utf8 elf_swarm\ai_brain_agent.py --host http://127.0.0.1:18765 --interval 180
pause
