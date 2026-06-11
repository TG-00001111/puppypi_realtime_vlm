@echo off
setlocal
cd /d "%~dp0.."
echo [PuppyPi Realtime VLM] starting PC camera validation server...
python pc\pc_local_av_validation_server.py --host 127.0.0.1 --port 8787
pause
