@echo off
setlocal EnableExtensions EnableDelayedExpansion
cd /d "%~dp0"

title ShopGoodwill - Delete items not won
echo.
echo  ============================================================
echo   Delete catalog items you did NOT win
echo   (keeps only item_ids that appear on purchase order lines)
echo  ============================================================
echo.

echo  Preview (dry run):
echo.
py -3.12 delete_unwon_items.py --dry-run
echo.
set "OK="
set /p OK="  Delete these items now? [y/N]: "
if /i not "%OK%"=="y" (
  echo  Cancelled.
  pause
  exit /b 0
)

echo.
py -3.12 delete_unwon_items.py
echo.
pause
endlocal
