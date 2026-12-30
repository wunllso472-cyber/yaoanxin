#!/bin/sh
# 在板上运行：安装药安心（常驻服务 + 首页应用）。重复运行是安全的；OTA 升级后重跑一次以同步官方共享代码。
# 用法: sh /root/yaoanxin/deploy/install.sh
set -e
DIR=/root/yaoanxin
APP=/maixapp/apps/yaoanxin
SHARED=/maixapp/modelbest/current/apps/map_vision_cam2      # 官方共享代码 device/ map_demos/（只读取）

mkdir -p "$DIR/data"

# 1) 常驻服务
cp "$DIR/deploy/yaoanxin.service" /etc/systemd/system/yaoanxin.service
systemctl daemon-reload
systemctl enable yaoanxin.service >/dev/null 2>&1
systemctl restart yaoanxin.service
OK=0
for i in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15; do       # 板上 Python 冷启动要几秒
  sleep 1
  if python3 -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8100/health',timeout=2)" 2>/dev/null; then
    OK=1; break
  fi
done
if [ "$OK" = 1 ]; then
  echo "[1/3] 服务已启动：$(for ip in $(hostname -I | tr ' ' '\n' | grep -E '^[0-9.]+$'); do printf 'http://%s:8100/  ' "$ip"; done)（家人手机用和板子同一 Wi-Fi 的那个地址）"
else
  echo "[1/3] 服务没有响应，查看: journalctl -u yaoanxin -n 50" >&2
  exit 1
fi

# 2) 首页应用
[ -d "$SHARED/device" ] && [ -d "$SHARED/map_demos" ] || { echo "找不到官方共享代码 $SHARED" >&2; exit 1; }
mkdir -p "$APP"
rm -rf "$APP/device" "$APP/map_demos"
cp -r "$SHARED/device" "$SHARED/map_demos" "$APP/"
find "$APP" -name __pycache__ -type d -prune -exec rm -rf {} +
cp "$DIR/app/"*.py "$DIR/app/app.yaml" "$DIR/app/icon.png" "$APP/"
cp "$DIR/common/mapclient.py" "$DIR/common/pipeline.py" "$APP/"
python3 /maixapp/apps/gen_app_info.py >/dev/null
echo "[2/3] 首页应用已安装到 $APP（共享代码来自 $(readlink -f /maixapp/modelbest/current)）"

# 3) 网络：家里路由下发了 IPv6 但出口不通时，Python 会逐个等 IPv6 超时，等连上时设备签名（60 秒有效）已过期
grep -q '^precedence ::ffff:0:0/96  *100' /etc/gai.conf 2>/dev/null || {
  [ -f /etc/gai.conf ] && cp -n /etc/gai.conf /etc/gai.conf.bak
  echo 'precedence ::ffff:0:0/96  100   # yaoanxin: 优先 IPv4' >> /etc/gai.conf
}
echo "[3/3] 完成。在板子首页打开「药安心」；家人手机连同一 Wi-Fi 打开上面的地址。"
