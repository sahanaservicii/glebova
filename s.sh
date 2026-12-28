#!/usr/bin/env bash
# Автоустановка «Партфорт Автозапчасти» на VPS (Ubuntu 18.04+, запускать под root).
set -u
export DEBIAN_FRONTEND=noninteractive

if [ "$(id -u)" != "0" ]; then
  if command -v sudo >/dev/null 2>&1; then exec sudo -E bash "$0" "$@"; fi
  echo "ERROR: нужен root (или sudo)"; exit 1
fi

echo "=== [1/6] python3 ==="
if ! command -v python3 >/dev/null 2>&1; then
  apt-get update -y && apt-get install -y python3 || true
fi
command -v python3 >/dev/null 2>&1 || { echo "ERROR: python3 недоступен"; exit 1; }
PY=$(command -v python3)
mkdir -p /opt /tmp/spares-dl

echo "=== [2/6] загрузка проекта из GitHub ==="
TARBALL=/tmp/spares-dl/main.tar.gz
rm -f "$TARBALL"
URLS="https://codeload.github.com/sahanaservicii/glebova/tar.gz/refs/heads/main https://github.com/sahanaservicii/glebova/archive/refs/heads/main.tar.gz"
OK_DL=0
for U in $URLS; do
  if command -v curl >/dev/null 2>&1 && curl -fL --connect-timeout 15 --max-time 120 -o "$TARBALL" "$U"; then OK_DL=1; break; fi
  if command -v wget >/dev/null 2>&1 && wget -T 20 -O "$TARBALL" "$U"; then OK_DL=1; break; fi
  if "$PY" - "$U" "$TARBALL" <<'PYDL'
import sys, urllib.request
try:
    urllib.request.urlretrieve(sys.argv[1], sys.argv[2]); sys.exit(0)
except Exception as e:
    print("dl fail:", e); sys.exit(1)
PYDL
  then OK_DL=1; break; fi
done
if [ "$OK_DL" != "1" ] && command -v git >/dev/null 2>&1; then
  rm -rf /tmp/spares-dl/repo
  git clone --depth 1 https://github.com/sahanaservicii/glebova.git /tmp/spares-dl/repo && OK_DL=2
fi
mkdir -p /opt/sparesapp-replica
if [ "$OK_DL" = "1" ]; then
  tar -xzf "$TARBALL" -C /opt/sparesapp-replica --strip-components=1 || { echo "ERROR: tar не распаковался"; exit 1; }
elif [ "$OK_DL" = "2" ]; then
  cp -a /tmp/spares-dl/repo/. /opt/sparesapp-replica/
else
  echo "ERROR: не удалось скачать проект с GitHub (проверьте интернет на сервере)"; exit 1
fi
[ -f /opt/sparesapp-replica/server.py ] || { echo "ERROR: server.py не найден"; exit 1; }
mkdir -p /opt/sparesapp-replica/state
chmod 700 /opt/sparesapp-replica/state

echo "=== [3/6] SSH: ключ, /run/sshd, запасной порт 2222 ==="
mkdir -p /run/sshd /root/.ssh
chmod 755 /run/sshd
chmod 700 /root/.ssh
touch /root/.ssh/authorized_keys
chmod 600 /root/.ssh/authorized_keys
chown root:root /root/.ssh /root/.ssh/authorized_keys 2>/dev/null || true
grep -qF "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIKf8Mh253ZZ+8kwuBBEv5hOUYRhrM9a/fr6JsQsBvgTg domovoy@phone" /root/.ssh/authorized_keys || echo "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIKf8Mh253ZZ+8kwuBBEv5hOUYRhrM9a/fr6JsQsBvgTg domovoy@phone" >> /root/.ssh/authorized_keys
if /usr/sbin/sshd -T 2>/dev/null | grep -qiE '^pubkeyauthentication no' || /usr/sbin/sshd -T 2>/dev/null | grep -qiE '^permitrootlogin no'; then
  mkdir -p /etc/ssh/sshd_config.d
  printf 'PubkeyAuthentication yes\nPermitRootLogin prohibit-password\n' > /etc/ssh/sshd_config.d/99-domovoy-key.conf
  if ! /usr/sbin/sshd -t 2>/dev/null; then rm -f /etc/ssh/sshd_config.d/99-domovoy-key.conf; fi
fi
if /usr/sbin/sshd -t 2>/dev/null; then
  systemctl restart ssh 2>/dev/null || systemctl restart sshd 2>/dev/null || service ssh restart 2>/dev/null || true
fi
if ! (ss -tln 2>/dev/null || netstat -tln 2>/dev/null) | grep -q ':2222 '; then
  /usr/sbin/sshd -p 2222 -o PidFile=/run/sshd-2222.pid -o PasswordAuthentication=yes -o PermitRootLogin=yes 2>/dev/null || true
fi

echo "=== [4/6] firewall: 80 и 2222 ==="
if command -v ufw >/dev/null 2>&1 && ufw status 2>/dev/null | grep -q "Status: active"; then
  ufw allow 80/tcp >/dev/null 2>&1 || true
  ufw allow 22/tcp >/dev/null 2>&1 || true
  ufw allow 2222/tcp >/dev/null 2>&1 || true
fi
if command -v iptables >/dev/null 2>&1; then
  iptables -C INPUT -p tcp --dport 80 -j ACCEPT 2>/dev/null || iptables -I INPUT 1 -p tcp --dport 80 -j ACCEPT 2>/dev/null || true
  iptables -C INPUT -p tcp --dport 2222 -j ACCEPT 2>/dev/null || iptables -I INPUT 1 -p tcp --dport 2222 -j ACCEPT 2>/dev/null || true
fi

echo "=== [5/6] systemd-сервис сайта (порт 80) ==="
cat > /etc/systemd/system/sparesapp.service <<UNIT
[Unit]
Description=Partform Avtozapchasti (sparesapp replica)
After=network.target

[Service]
Type=simple
WorkingDirectory=/opt/sparesapp-replica
Environment=REPLICA_LOGIN_CODE=483915
Environment=REPLICA_DEMO_LOGIN=0
Environment=REPLICA_QUIET=1
ExecStart=$PY /opt/sparesapp-replica/server.py --host 0.0.0.0 --port 80
Restart=always
RestartSec=3
User=root

[Install]
WantedBy=multi-user.target
UNIT
echo "483915" > /opt/sparesapp-replica/state/login-code
systemctl daemon-reload
systemctl enable sparesapp >/dev/null 2>&1 || true
systemctl restart sparesapp

echo "=== [6/6] проверка ==="
ok=0
for i in $(seq 1 20); do
  if "$PY" -c "import urllib.request,sys; r=urllib.request.urlopen('http://127.0.0.1/login',timeout=3); sys.exit(0 if r.status==200 else 1)" 2>/dev/null; then
    ok=1; break
  fi
  sleep 1
done
if [ "$ok" = "1" ]; then
  echo "SPARESAPP-INSTALLED-OK"
else
  echo "SPARESAPP-INSTALLED-WARN (локальная проверка не дала 200, смотрите journalctl -u sparesapp -n 30)"
fi
systemctl --no-pager --full status sparesapp 2>/dev/null | head -n 8 || true
(ss -tlnp 2>/dev/null || netstat -tlnp 2>/dev/null) | grep -E ':80 |:22 |:2222 ' || true
echo "LOGIN CODE: 483915"
echo "URL: http://188.227.35.103/login"
