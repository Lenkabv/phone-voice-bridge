@echo off
chcp 65001 >nul
net session >nul 2>nul
if %errorlevel% neq 0 (
    echo 请右键此脚本，选择「以管理员身份运行」以添加防火墙放行规则。
    pause
    exit /b 1
)

netsh advfirewall firewall add rule name="Phone Voice Bridge (TCP 8765)" dir=in action=allow protocol=TCP localport=8765 profile=private
if %errorlevel%==0 (
    echo 已成功放行专用网络 TCP 8765 端口。
) else (
    echo 添加防火墙规则失败，请检查系统权限或手动放行端口 8765。
)
pause
