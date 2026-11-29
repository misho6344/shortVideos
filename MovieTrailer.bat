@echo off
setlocal
cd /d "%~dp0"

REM ---- 1. Find Python ------------------------------------------------
set "PY="
where py >nul 2>nul && set "PY=py -3"
if not defined PY (
    where python >nul 2>nul && set "PY=python"
)
if not defined PY (
    echo.
    echo Python 3.11+ is required.
    echo Download: https://www.python.org/downloads/
    echo During install, tick "Add Python to PATH".
    echo.
    pause
    exit /b 1
)

REM ---- 2. Install dependencies once --------------------------------
%PY% -c "import PySide6, requests" >nul 2>nul
if errorlevel 1 (
    echo.
    echo First run - installing dependencies...
    echo This happens only once.
    echo.
    %PY% -m pip install --quiet --disable-pip-version-check PySide6 requests
    if errorlevel 1 (
        echo.
        echo Install failed. Trying without --quiet...
        %PY% -m pip install PySide6 requests
        if errorlevel 1 (
            echo.
            echo Could not install PySide6/requests. Check your internet.
            pause
            exit /b 1
        )
    )
)

REM ---- 3. Launch GUI silently --------------------------------------
where pyw >nul 2>nul
if not errorlevel 1 (
    start "" pyw -3 "%~dp0movie_trailer_fast.py"
) else (
    start "" %PY% "%~dp0movie_trailer_fast.py"
)
exit /b 0