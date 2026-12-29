@echo off
chcp 65001 >nul
echo 正在添加 Windows 防火墙规则，放行局域网 TCP 18765 与 UDP 18766...
netsh advfirewall firewall add rule name="ElfSwarm Host TCP 18765" dir=in action=allow protocol=TCP localport=18765 profile=private,domain
netsh advfirewall firewall add rule name="ElfSwarm Discovery UDP 18766" dir=in action=allow protocol=UDP localport=18766 profile=private,domain
echo 完成！如果提示权限不足，请右键本文件选择「以管理员身份运行」。
pause
