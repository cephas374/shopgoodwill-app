@echo off
setlocal
cd /d "%~dp0"

echo.
echo  ShopGoodwill UI
echo  - Bidding times shown in Eastern Time (ET)
echo  - Settings and login are stored in the local .env file
echo.

py -3.12 -m pip install -q -r requirements.txt 2>nul

if not exist ".env" (
  echo  First run: starting initial setup...
  echo.
  py -3.12 configure.py
  echo.
)

py -3.12 app.py
pause
