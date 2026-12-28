#!/usr/bin/env bash
# Восстановление «Партфорт Автозапчасти» из архива резервной копии на новом сервере.
# Запускать под root в распакованном архиве: bash restore.sh
# Переносит сайт в /opt/sparesapp-replica, возвращает базу и учётные записи,
# включает systemd-сервис sparesapp на порту 80.
set -euo pipefail

SRC="$(cd "$(dirname "$0")" && pwd)"
DEST="${DEST:-/opt/sparesapp-replica}"

if [ "$(id -u)" != "0" ]; then
  if command -v sudo >/dev/null 2>&1; then exec sudo -E bash "$0" "$@"; fi
  echo "ERROR: нужен root (или sudo)"; exit 1
fi

[ -f "$SRC/project/server.py" ] || { echo "ERROR: в архиве нет project/server.py — распакуйте архив полностью"; exit 1; }

echo "=== [1/5] python3 ==="
if ! command -v python3 >/dev/null 2>&1; then
  if command -v apt-get >/dev/null 2>&1; then
    DEBIAN_FRONTEND=noninteractive apt-get update -y && DEBIAN_FRONTEND=noninteractive apt-get install -y python3 || true
  fi
fi
command -v python3 >/dev/null 2>&1 || { echo "ERROR: python3 недоступен"; exit 1; }
PY="$(command -v python3)"

echo "=== [2/5] файлы проекта ==="
mkdir -p "$DEST"
cp -a "$SRC/project/." "$DEST/"

echo "=== [3/5] состояние (база, пароли, ключи) ==="
if [ -d "$SRC/server/state" ]; then
  mkdir -p "$DEST/state"
  cp -a "$SRC/server/state/." "$DEST/state/"
fi
mkdir -p "$DEST/state"
chmod 700 "$DEST/state"
chmod 600 "$DEST/state"/* 2>/dev/null || true
chmod 600 "$DEST/state/secret.key" "$DEST/state/admin-credentials.txt" 2>/dev/null || true

echo "=== [4/5] systemd-сервис на порту 80 ==="
UNIT="/etc/systemd/system/sparesapp.service"
if [ -f "$SRC/server/sparesapp.service" ]; then
  cp -a "$SRC/server/sparesapp.service" "$UNIT"
  # путь к python и к каталогу могут отличаться на новом сервере
  sed -i "s|^ExecStart=.*|ExecStart=$PY $DEST/server.py --host 0.0.0.0 --port 80|" "$UNIT"
  sed -i "s|^WorkingDirectory=.*|WorkingDirectory=$DEST|" "$UNIT"
else
  cat > "$UNIT" <<EOF
[Unit]
Description=Partform Avtozapchasti
After=network.target

[Service]
Type=simple
WorkingDirectory=$DEST
Environment=REPLICA_LOGIN_CODE=483915
Environment=REPLICA_DEMO_LOGIN=0
Environment=REPLICA_QUIET=1
ExecStart=$PY $DEST/server.py --host 0.0.0.0 --port 80
Restart=always
RestartSec=3
User=root

[Install]
WantedBy=multi-user.target
EOF
fi
command -v systemctl >/dev/null 2>&1 || { echo "WARN: systemd недоступен — запустите вручную: $PY $DEST/server.py --host 0.0.0.0 --port 80"; exit 0; }
systemctl daemon-reload
systemctl enable sparesapp >/dev/null 2>&1 || true
systemctl restart sparesapp

# открыть 80 порт, если включён ufw
if command -v ufw >/dev/null 2>&1 && ufw status 2>/dev/null | grep -q "Status: active"; then
  ufw allow 80/tcp >/dev/null 2>&1 || true
fi

echo "=== [5/5] проверка ==="
ok=0
for i in $(seq 1 25); do
  if "$PY" -c "import urllib.request,sys; r=urllib.request.urlopen('http://127.0.0.1/login',timeout=3); sys.exit(0 if r.status==200 else 1)" 2>/dev/null; then
    ok=1; break
  fi
  sleep 1
done
IP="$(hostname -I 2>/dev/null | awk '{print $1}')"
if [ "$ok" = "1" ]; then
  echo "RESTORE-OK"
  echo "Сайт: http://${IP:-<IP-сервера>}/"
  echo "Вход покупателя: http://${IP:-<IP-сервера>}/login (код 483915)"
  echo "Вход сотрудников: http://${IP:-<IP-сервера>}/staff/login (код 483915)"
  echo "Админ-консоль: http://${IP:-<IP-сервера>}/admin-console/"
  echo "Учётные записи и пароли: $DEST/state/admin-credentials.txt"
else
  echo "RESTORE-WARN: сервис не ответил 200 — смотрите: journalctl -u sparesapp -n 40"
  exit 1
fi
