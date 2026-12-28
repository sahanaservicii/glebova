#!/usr/bin/env bash
# Резервная копия проекта «Партфорт Автозапчасти» вместе с рабочим состоянием сервера
# (база данных аккаунтов/заказов, ключи, пароли, systemd-юнит).
# Запуск на локальной машине, где лежит проект: ./backup.sh
# Результат: backups/partform-backup-ГГГГММДД-ЧЧММСС.tar.gz (+ копия на VPS в /opt/partform-backups)
set -euo pipefail
cd "$(dirname "$0")"

VPS="${VPS_HOST:-root@188.227.35.103}"
KEEP="${KEEP:-10}"
TS="$(date +%Y%m%d-%H%M%S)"
NAME="partform-backup-$TS"
OUT_DIR="$PWD/backups"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

mkdir -p "$OUT_DIR" "$TMP/project" "$TMP/server"

echo "== 1/5 Копия проекта =="
# Исходники и сайт (без .git, кэшей, старых архивов и временных сборок)
tar -C "$PWD" -cf - \
  --exclude='./.git' --exclude='./backups' --exclude='./__pycache__' \
  --exclude='./android-app/build' --exclude='./state/server.log' \
  --exclude='./*.pyc' --exclude='./.gitignore' \
  . | tar -C "$TMP/project" -xf -
cp -a .gitignore "$TMP/project/" 2>/dev/null || true

echo "== 2/5 Снимок рабочего состояния с VPS =="
HAS_VPS=0
if command -v ssh >/dev/null 2>&1 && timeout 20 ssh -o BatchMode=yes -o ConnectTimeout=8 "$VPS" 'test -d /opt/sparesapp-replica/state' 2>/dev/null; then
  HAS_VPS=1
  timeout 60 ssh -o BatchMode=yes -o ConnectTimeout=8 "$VPS" '
    set -e
    TMPR=$(mktemp -d)
    python3 - "$TMPR/data.db" <<'"'"'PY'"'"'
import sqlite3, sys
src = sqlite3.connect("/opt/sparesapp-replica/state/data.db")
dst = sqlite3.connect(sys.argv[1])
src.backup(dst)
dst.close(); src.close()
PY
    mkdir -p "$TMPR/state"
    mv "$TMPR/data.db" "$TMPR/state/data.db"
    for f in admin-credentials.txt login-code secret.key mutations.jsonl auth.log brand-logo-preview.png; do
      [ -f "/opt/sparesapp-replica/state/$f" ] && cp -a "/opt/sparesapp-replica/state/$f" "$TMPR/state/$f" || true
    done
    cp -a /etc/systemd/system/sparesapp.service "$TMPR/sparesapp.service" 2>/dev/null || true
    tar -C "$TMPR" -cf - . 
    rm -rf "$TMPR"
  ' > "$TMP/server-snapshot.tar"
  tar -C "$TMP/server" -xf "$TMP/server-snapshot.tar"
  rm -f "$TMP/server-snapshot.tar"
else
  echo "WARN: VPS недоступен — сохраняю только локальную копию и локальное state/"
  mkdir -p "$TMP/server/state"
  if [ -d state ]; then
    python3 - "$PWD/state/data.db" "$TMP/server/state/data.db" <<'PY' 2>/dev/null || true
import sqlite3, sys
src = sqlite3.connect(sys.argv[1]); dst = sqlite3.connect(sys.argv[2])
src.backup(dst); dst.close(); src.close()
PY
    for f in admin-credentials.txt login-code secret.key mutations.jsonl auth.log brand-logo-preview.png; do
      [ -f "state/$f" ] && cp -a "state/$f" "$TMP/server/state/$f" || true
    done
  fi
fi
[ -d "$TMP/server/state" ] || mkdir -p "$TMP/server/state"
chmod 700 "$TMP/server/state"
chmod 600 "$TMP/server/state"/* 2>/dev/null || true

echo "== 3/5 Инструкции и метаданные =="
cp -a restore.sh "$TMP/restore.sh"
chmod +x "$TMP/restore.sh"
if [ -f BACKUP.md ]; then
  cp -a BACKUP.md "$TMP/BACKUP.md"
else
  curl -fsSL --max-time 30 https://raw.githubusercontent.com/sahanaservicii/glebova/main/BACKUP.md -o "$TMP/BACKUP.md" 2>/dev/null || true
fi
{
  echo "Партфорт Автозапчасти — резервная копия"
  echo "Дата: $(date -u '+%Y-%m-%d %H:%M:%S UTC')"
  echo "Проект: /opt/sparesapp-replica"
  echo "Сервис: sparesapp (systemd), порт 80"
  echo "Код входа клиентов/сотрудников: 483915"
  echo "Файл состояния: state/data.db (аккаунты, заказы, переписка, настройки)"
  echo "Учётные записи: state/admin-credentials.txt"
  echo "Снимок с VPS: $([ "$HAS_VPS" = "1" ] && echo да || echo нет)"
  echo
  echo "Состав архива:"
  echo "  project/  — файлы проекта (server.py, www, android-app, verify.py, s.sh ...)"
  echo "  server/state/ — база data.db, пароли, ключ, журналы изменений"
  echo "  server/sparesapp.service — systemd-юнит"
  echo "  restore.sh — восстановление на новом сервере"
} > "$TMP/META.txt"

echo "== 4/5 Упаковка =="
ARCHIVE="$OUT_DIR/$NAME.tar.gz"
tar -C "$TMP" -czf "$ARCHIVE" .
chmod 600 "$ARCHIVE"
( cd "$OUT_DIR" && sha256sum "$NAME.tar.gz" > "$NAME.tar.gz.sha256" )
chmod 600 "$OUT_DIR/$NAME.tar.gz.sha256"
ls -lh "$ARCHIVE"
echo "SHA256: $(cut -d' ' -f1 "$OUT_DIR/$NAME.tar.gz.sha256")"

echo "== 5/5 Копия на VPS и ротация =="
if [ "$HAS_VPS" = "1" ]; then
  timeout 90 ssh -o BatchMode=yes -o ConnectTimeout=8 "$VPS" 'mkdir -p /opt/partform-backups && chmod 700 /opt/partform-backups' 2>/dev/null || true
  timeout 120 scp -o BatchMode=yes -o ConnectTimeout=8 -q "$ARCHIVE" "$OUT_DIR/$NAME.tar.gz.sha256" "$VPS:/opt/partform-backups/" 2>/dev/null && \
  timeout 30 ssh -o BatchMode=yes -o ConnectTimeout=8 "$VPS" "chmod 600 /opt/partform-backups/$NAME.tar.gz*; ls -t /opt/partform-backups/partform-backup-*.tar.gz 2>/dev/null | tail -n +$((KEEP+1)) | xargs -r rm -f; rm -f /opt/partform-backups/partform-backup-*.tar.gz.sha256 2>/dev/null || true" 2>/dev/null || true
  # прибрать осиротевшие .sha256 от удалённых архивов
  timeout 30 ssh -o BatchMode=yes -o ConnectTimeout=8 "$VPS" 'for f in /opt/partform-backups/*.tar.gz.sha256; do [ -e "$f" ] || continue; a="${f%.sha256}"; [ -e "$a" ] || rm -f "$f"; done' 2>/dev/null || true
fi
# локальная ротация
ls -t "$OUT_DIR"/partform-backup-*.tar.gz 2>/dev/null | tail -n +$((KEEP+1)) | while read -r old; do rm -f "$old" "$old.sha256"; done
echo "BACKUP-OK: $ARCHIVE"
