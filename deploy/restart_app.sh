#!/bin/sh
# 开发用：从 SSH 重启首页上的药安心（launcher_daemon 读 /tmp/run_app.txt 决定下一个运行的应用）。
P=$(pgrep -f '^python3 /maixapp/apps/yaoanxin/main.py')
if [ -n "$P" ]; then kill $P; sleep 4; fi
printf '/maixapp/apps/yaoanxin/main.py\nyaoanxin\n\n' > /tmp/run_app.txt
L=$(pidof launcher)
[ -n "$L" ] && kill $L
sleep 5
pgrep -f '^python3 /maixapp/apps/yaoanxin/main.py' >/dev/null && echo "药安心已启动" || echo "没有启动，看 /maixapp/tmp/last_run.log"
