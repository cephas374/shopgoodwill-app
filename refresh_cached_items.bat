@echo off
setlocal EnableExtensions EnableDelayedExpansion
cd /d "%~dp0"

title ShopGoodwill - Refresh cached items
echo.
echo  ============================================================
echo   ShopGoodwill - Refresh cached items
echo   (price, end time, seller, shipping estimate, pictures)
echo  ============================================================
echo.
echo   Working folder: %CD%
echo.

:menu
echo.
echo  What do you want to refresh?
echo.
echo    1^) All open + closed items          (default)
echo    2^) Open items only
echo    3^) Closed items only
echo    4^) Test run - first 20 items
echo    5^) All items, no picture download   (faster)
echo    6^) Include bidded items too
echo    7^) Include won/purchased items too
echo    8^) Custom options (advanced)
echo    9^) Show help for Python script
echo    0^) Exit
echo.
set "CHOICE="
set /p CHOICE="  Enter choice [0-9]: "
if "%CHOICE%"=="" set "CHOICE=1"

if "%CHOICE%"=="0" goto end
if "%CHOICE%"=="1" goto run_all
if "%CHOICE%"=="2" goto run_open
if "%CHOICE%"=="3" goto run_closed
if "%CHOICE%"=="4" goto run_test
if "%CHOICE%"=="5" goto run_no_images
if "%CHOICE%"=="6" goto run_include_bidded
if "%CHOICE%"=="7" goto run_include_won
if "%CHOICE%"=="8" goto run_custom
if "%CHOICE%"=="9" goto show_help

echo  Invalid choice.
goto menu

:run_all
echo.
echo  Running: all open + closed (unbidded, not won)...
echo.
py -3.12 refresh_cached_items.py
goto after

:run_open
echo.
echo  Running: open items only...
echo.
py -3.12 refresh_cached_items.py --status open
goto after

:run_closed
echo.
echo  Running: closed items only...
echo.
py -3.12 refresh_cached_items.py --status closed
goto after

:run_test
echo.
echo  Running: test - first 20 items...
echo.
py -3.12 refresh_cached_items.py --limit 20
goto after

:run_no_images
echo.
echo  Running: all items, no picture download...
echo.
py -3.12 refresh_cached_items.py --no-images
goto after

:run_include_bidded
echo.
echo  Running: all items INCLUDING bidded (max bid/total)...
echo.
py -3.12 refresh_cached_items.py --include-bidded
goto after

:run_include_won
echo.
echo  Running: all items INCLUDING won/purchased order lines...
echo.
py -3.12 refresh_cached_items.py --include-won
goto after

:run_custom
echo.
echo  Custom options (leave blank for default)
echo.
set "STATUS=all"
set /p STATUS="  Status [all/open/closed] (default all): "
if "!STATUS!"=="" set "STATUS=all"

set "LIMIT="
set /p LIMIT="  Limit (0 or blank = all): "
if "!LIMIT!"=="" set "LIMIT=0"

set "NOIMG="
set /p NOIMG="  Skip pictures? [y/N]: "
set "BID="
set /p BID="  Include bidded? [y/N]: "
set "WON="
set /p WON="  Include won/purchased? [y/N]: "
set "NOEST="
set /p NOEST="  Skip shipping estimate? [y/N]: "
set "DELAY="
set /p DELAY="  Extra delay seconds between items (default 0): "
if "!DELAY!"=="" set "DELAY=0"

set "ARGS=--status !STATUS! --limit !LIMIT! --extra-delay !DELAY!"
if /i "!NOIMG!"=="y" set "ARGS=!ARGS! --no-images"
if /i "!BID!"=="y" set "ARGS=!ARGS! --include-bidded"
if /i "!WON!"=="y" set "ARGS=!ARGS! --include-won"
if /i "!NOEST!"=="y" set "ARGS=!ARGS! --no-estimate"

echo.
echo  Running: py -3.12 refresh_cached_items.py !ARGS!
echo.
py -3.12 refresh_cached_items.py !ARGS!
goto after

:show_help
echo.
py -3.12 refresh_cached_items.py --help
echo.
pause
goto menu

:after
echo.
echo  ------------------------------------------------------------
echo   Finished. Logs:
echo     data\refresh_cached_items_log.jsonl
echo     data\refresh_cached_items_summary.json
echo  ------------------------------------------------------------
echo.
set "AGAIN="
set /p AGAIN="  Run another? [Y/n]: "
if /i "!AGAIN!"=="n" goto end
goto menu

:end
echo.
echo  Bye.
endlocal
pause
