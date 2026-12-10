#!/usr/bin/env bash
# Installs and starts the systemd user services. No sudo needed.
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

# WhatsApp: bridge dependencies and a PATH with node for systemd (it does not see node from nvm by itself)
NODE="$(command -v node || true)"
if [ -n "$NODE" ]; then
  (cd wa && npm ci --no-audit --no-fund --silent)
  for u in inbox-whatsapp.service inbox-wa-update.service; do
    mkdir -p "$UNITS/$u.d"
    printf '[Service]\nEnvironment=PATH=%s:/usr/local/bin:/usr/bin:/bin\n' "$(dirname "$NODE")" > "$UNITS/$u.d/node.conf"
  done
else
  echo "WARNING: node not found — the WhatsApp collector will not work (Node.js 20+ needed)."
fi

systemctl --user daemon-reload
systemctl --user enable --now inbox-collector.service inbox-notifier.service inbox-mail.service inbox-cleanup.timer inbox-wa-update.timer
systemctl --user restart inbox-collector.service inbox-notifier.service inbox-mail.service

# Do not restart WhatsApp without need (each restart is a new device connection)
# and do not start it until the QR login is done.
systemctl --user enable inbox-whatsapp.service
if [ -f secrets/whatsapp/creds.json ]; then
  systemctl --user start inbox-whatsapp.service
  echo "inbox-whatsapp: started (if it was already running, left as is; after a code update: systemctl --user restart inbox-whatsapp)"
else
  echo "inbox-whatsapp: not logged in. First: node wa/bridge.mjs --login, then systemctl --user start inbox-whatsapp"
fi

# LINE: Chrome window on the desktop; do not start it until --setup is done.
# Like WhatsApp, do not restart without need.
# Never restart Chrome with LINE (inbox-line-chrome): that logs out of LINE.
systemctl --user enable inbox-line-chrome.service inbox-line.service
if compgen -G "secrets/line-profile/*/Extensions/ophjlpahpchlmihnnnihgmmeilfjmjjc" > /dev/null; then
  systemctl --user start inbox-line-chrome.service inbox-line.service
  echo "inbox-line: started (after a code update: systemctl --user restart inbox-line — Chrome and the LINE login are not affected)"
else
  echo "inbox-line: extension not installed. First: .venv/bin/python -m inbox.line_collector --setup"
fi

systemctl --user --no-pager status inbox-collector.service inbox-notifier.service inbox-mail.service inbox-whatsapp.service inbox-line-chrome.service inbox-line.service | grep -E '●|Active:' || true
systemctl --user --no-pager list-timers inbox-cleanup.timer inbox-wa-update.timer || true
if [ "$(loginctl show-user "$USER" -p Linger --value)" != "yes" ]; then
  echo
  echo "WARNING: lingering is off — the services will stop when you log out."
  echo "To keep them running without a login: loginctl enable-linger $USER"
fi
