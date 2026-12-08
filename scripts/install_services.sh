#!/usr/bin/env bash
# Ставит и запускает user-сервисы systemd. sudo не нужен.
set -euo pipefail
cd "$(dirname "$0")/.."
mkdir -p ~/.config/systemd/user
cp "$PWD/systemd/inbox-collector.service" ~/.config/systemd/user/
cp "$PWD/systemd/inbox-notifier.service" ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now inbox-collector.service inbox-notifier.service
systemctl --user --no-pager status inbox-collector.service inbox-notifier.service | head -30
if [ "$(loginctl show-user "$USER" -p Linger --value)" != "yes" ]; then
  echo
  echo "ВНИМАНИЕ: lingering выключен — сервисы остановятся, когда вы выйдете из системы."
  echo "Чтобы работали без входа в систему: loginctl enable-linger $USER"
fi
