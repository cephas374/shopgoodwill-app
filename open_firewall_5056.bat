@echo off
:: Run this ONCE as Administrator to allow other devices on the LAN
:: Right-click -> Run as administrator

net session >nul 2>&1
if %errorlevel% neq 0 (
  echo.
  echo  *** Run this file as Administrator ***
  echo  Right-click open_firewall_5056.bat -^> Run as administrator
  echo.
  pause
  exit /b 1
)

set RULE=Shopgoodwill Review App TCP 5056

netsh advfirewall firewall delete rule name="%RULE%" >nul 2>&1
netsh advfirewall firewall add rule name="%RULE%" dir=in action=allow protocol=TCP localport=5056 profile=any enable=yes description="Allow LAN access to ShopGoodwill Flask app"

if %errorlevel% neq 0 (
  echo Failed to add firewall rule.
  pause
  exit /b 1
)

echo.
echo  Firewall rule added: %RULE%
echo  Port 5056 TCP is open for inbound connections.
echo.
echo  On another device, open:
echo    http://<this-pc-lan-ip>:5056
echo  (use this PC's current Wi-Fi IP if it changed)
echo.
pause
