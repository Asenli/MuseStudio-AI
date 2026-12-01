@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo 正在启动【固定人设小绿书自动化工作台】...
python start_studio.py
pause
