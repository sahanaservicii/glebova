#!/usr/bin/env bash
# Ставит SSH-ключ Домового на VPS и проверяет настройки sshd для входа по ключу.
set -u
KEY='ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIKf8Mh253ZZ+8kwuBBEv5hOUYRhrM9a/fr6JsQsBvgTg domovoy@phone'

mkdir -p /run/sshd /root/.ssh
chmod 755 /run/sshd
chmod 700 /root/.ssh
touch /root/.ssh/authorized_keys
chmod 600 /root/.ssh/authorized_keys
chown root:root /root/.ssh /root/.ssh/authorized_keys 2>/dev/null || true
grep -qF "$KEY" /root/.ssh/authorized_keys || echo "$KEY" >> /root/.ssh/authorized_keys

# Если вход по ключу/для root отключён конфигом — включаем аккуратным drop-in
CONF=/etc/ssh/sshd_config.d/99-domovoy-key.conf
if sshd -T 2>/dev/null | grep -qiE '^pubkeyauthentication no' || sshd -T 2>/dev/null | grep -qiE '^permitrootlogin no'; then
  mkdir -p /etc/ssh/sshd_config.d
  printf 'PubkeyAuthentication yes\nPermitRootLogin prohibit-password\n' > "$CONF"
  if ! /usr/sbin/sshd -t 2>/dev/null; then rm -f "$CONF"; fi
fi

if /usr/sbin/sshd -t 2>/dev/null; then
  systemctl restart ssh 2>/dev/null || systemctl restart sshd 2>/dev/null || service ssh restart 2>/dev/null || true
fi

echo "=== KEY-SETUP ==="
echo "строк с ключом domovoy: $(grep -c 'domovoy@phone' /root/.ssh/authorized_keys 2>/dev/null)"
/usr/sbin/sshd -T 2>/dev/null | grep -Ei '^(pubkeyauthentication|permitrootlogin|authorizedkeysfile|passwordauthentication|allowusers|authenticationmethods) ' || true
ls -ld /root /root/.ssh /root/.ssh/authorized_keys 2>/dev/null
echo "KEY-SETUP-DONE"
