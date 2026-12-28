@echo off
setlocal
set "TOOL_PYTHON=%~dp0..\.tools\windows-x64\python\python.exe"
if exist "%TOOL_PYTHON%" goto :run_tool
if defined DROPBOX_BROWSER_PYTHON goto :run_env
python "%~dp0fake_rclone.py" %*
exit /b %ERRORLEVEL%
:run_tool
"%TOOL_PYTHON%" "%~dp0fake_rclone.py" %*
exit /b %ERRORLEVEL%
:run_env
"%DROPBOX_BROWSER_PYTHON%" "%~dp0fake_rclone.py" %*
exit /b %ERRORLEVEL%
