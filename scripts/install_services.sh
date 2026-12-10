#!/usr/bin/env bash
# Ставит и запускает user-сервисы systemd. sudo не нужен.
set -euo pipefail
cd "$(dirname "$0")/.."
UNITS=~/.config/systemd/user
mkdir -p "$UNITS"
cp "$PWD/systemd/inbox-collector.service" "$UNITS/"
cp "$PWD/systemd/inbox-notifier.service" "$UNITS/"
cp "$PWD/systemd/inbox-mail.service" "$UNITS/"
cp "$PWD/systemd/inbox-whatsapp.service" "$UNITS/"
cp "$PWD/systemd/inbox-wa-update.service" "$PWD/systemd/inbox-wa-update.timer" "$UNITS/"
cp "$PWD/systemd/inbox-line-chrome.service" "$PWD/systemd/inbox-line.service" "$UNITS/"
cp "$PWD/systemd/inbox-cleanup.service" "$PWD/systemd/inbox-cleanup.timer" "$UNITS/"

# WhatsApp: зависимости моста и PATH с node для systemd (node из nvm он сам не видит)
NODE="$(command -v node || true)"
if [ -n "$NODE" ]; then
  (cd wa && npm ci --no-audit --no-fund --silent)
  for u in inbox-whatsapp.service inbox-wa-update.service; do
    mkdir -p "$UNITS/$u.d"
    printf '[Service]\nEnvironment=PATH=%s:/usr/local/bin:/usr/bin:/bin\n' "$(dirname "$NODE")" > "$UNITS/$u.d/node.conf"
  done
else
  echo "ВНИМАНИЕ: node не найден — WhatsApp-сборщик не заработает (нужен Node.js 20+)."
fi

systemctl --user daemon-reload
systemctl --user enable --now inbox-collector.service inbox-notifier.service inbox-mail.service inbox-cleanup.timer inbox-wa-update.timer
systemctl --user restart inbox-collector.service inbox-notifier.service inbox-mail.service

# WhatsApp не перезапускаем без нужды (каждый перезапуск — новое подключение устройства)
# и не запускаем, пока не выполнен вход по QR.
systemctl --user enable inbox-whatsapp.service
if [ -f secrets/whatsapp/creds.json ]; then
  systemctl --user start inbox-whatsapp.service
  echo "inbox-whatsapp: запущен (если уже работал — не трогали; после обновления кода: systemctl --user restart inbox-whatsapp)"
else
  echo "inbox-whatsapp: вход не выполнен. Сначала: node wa/bridge.mjs --login, затем systemctl --user start inbox-whatsapp"
fi

# LINE: окно Chrome на рабочем столе; не запускаем, пока не выполнен --setup.
# Как и WhatsApp, без нужды не перезапускаем.
# Chrome с LINE (inbox-line-chrome) не перезапускаем никогда: это выход из LINE.
systemctl --user enable inbox-line-chrome.service inbox-line.service
if compgen -G "secrets/line-profile/*/Extensions/ophjlpahpchlmihnnnihgmmeilfjmjjc" > /dev/null; then
  systemctl --user start inbox-line-chrome.service inbox-line.service
  echo "inbox-line: запущен (после обновления кода: systemctl --user restart inbox-line — Chrome и вход LINE не затрагиваются)"
else
  echo "inbox-line: расширение не установлено. Сначала: .venv/bin/python -m inbox.line_collector --setup"
fi

systemctl --user --no-pager status inbox-collector.service inbox-notifier.service inbox-mail.service inbox-whatsapp.service inbox-line-chrome.service inbox-line.service | grep -E '●|Active:' || true
systemctl --user --no-pager list-timers inbox-cleanup.timer inbox-wa-update.timer || true
if [ "$(loginctl show-user "$USER" -p Linger --value)" != "yes" ]; then
  echo
  echo "ВНИМАНИЕ: lingering выключен — сервисы остановятся, когда вы выйдете из системы."
  echo "Чтобы работали без входа в систему: loginctl enable-linger $USER"
fi
