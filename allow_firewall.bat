@echo off
setlocal
net session >nul 2>nul
if %errorlevel% neq 0 (
    echo [ERROR] Please right-click allow_firewall.bat and choose "Run as administrator".
    echo.
    pause
    exit /b 1
)

netsh advfirewall firewall delete rule name="Phone Voice Bridge (TCP 8765)" >nul 2>nul
netsh advfirewall firewall add rule name="Phone Voice Bridge (TCP 8765)" dir=in action=allow protocol=TCP localport=8765 profile=private
if %errorlevel%==0 (
    echo.
    echo [OK] Allowed inbound TCP port 8765 on Private network.
) else (
    echo.
    echo [ERROR] Failed to add firewall rule. Please allow TCP port 8765 manually.
)
echo.
pause
