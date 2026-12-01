@echo off
setlocal
cd /d "%~dp0"
if exist .env (
  for /f "usebackq eol=# tokens=1,* delims==" %%A in (".env") do set "%%A=%%B"
)
if not defined ENERGOPOCHTA_PYTHON set "ENERGOPOCHTA_PYTHON=python"
if "%ENERGOPOCHTA_SKIP_INSTALL%"=="1" goto prepared
if not exist .venv\Scripts\python.exe (
  "%ENERGOPOCHTA_PYTHON%" -m venv .venv
  if errorlevel 1 py -3 -m venv .venv
  if errorlevel 1 exit /b 1
)
.venv\Scripts\python.exe -m pip install --disable-pip-version-check -r requirements.txt
if errorlevel 1 exit /b 1
.venv\Scripts\python.exe app.py
exit /b %errorlevel%

:prepared
"%ENERGOPOCHTA_PYTHON%" app.py
exit /b %errorlevel%
