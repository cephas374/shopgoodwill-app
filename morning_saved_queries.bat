@echo off
setlocal EnableExtensions
cd /d "%~dp0"

title ShopGoodwill - Morning saved queries
echo.
echo  ============================================================
echo   Morning saved-queries runner
echo   Runs CHECKED queries from the Saved queries tab
echo   (data/morning_query_checklist.json)
echo   Caches NEW items + pictures for later review
echo  ============================================================
echo.

if not exist "data" mkdir data
set "LOG=data\morning_saved_queries_run.log"

echo [%date% %time%] Starting morning_saved_queries.py %*>> "%LOG%"
echo Running checked morning queries...
echo  (edit checklist in the UI: Saved queries → Morning column)
echo.
py -3.12 morning_saved_queries.py %*
set "RC=%ERRORLEVEL%"
echo [%date% %time%] Exit %RC% >> "%LOG%"

echo.
echo  Done. Exit code: %RC%
echo  Log append: %CD%\%LOG%
echo  Summary JSON: %CD%\data\morning_saved_queries_summary.json
echo  Checklist: %CD%\data\morning_query_checklist.json
echo.
echo  Schedule daily (Task Scheduler as your user):
echo    schtasks /Create /TN "ShopGoodwill Morning Queries" /SC DAILY /ST 07:00 /TR "\"%~f0\""
echo.

endlocal
exit /b %RC%
