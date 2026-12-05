@echo off
setlocal
set "HMHUB_PYTHON=%LOCALAPPDATA%\Programs\Python\Python311\python.exe"
if exist "%HMHUB_PYTHON%" (
    "%HMHUB_PYTHON%" "%~dp0usb_prompt.py" %*
) else (
    python "%~dp0usb_prompt.py" %*
)
