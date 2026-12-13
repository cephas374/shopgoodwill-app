@echo off
setlocal
cd /d "%~dp0"

if not exist "data" mkdir data

echo.
echo  ShopGoodwill UI
echo  - Bidding times shown in Eastern Time (ET)
echo  - Credentials: Shopgoodwill\.env  OR  shopgoodwill-scripts-main\config.json
echo.
echo  Local:   http://127.0.0.1:5056
echo  Network: http://0.0.0.0:5056
echo.

py -3.12 -m pip install -q -r requirements.txt 2>nul
py -3.12 app.py
pause
