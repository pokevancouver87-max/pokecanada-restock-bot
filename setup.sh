#!/usr/bin/env bash
# Installs the PokeCanada restock bot as a service on Debian or Ubuntu.
# Usage: sudo bash setup.sh   (safe to run again, for example to change the webhook)
set -euo pipefail

REPO=https://github.com/pokevancouver87-max/pokecanada-restock-bot.git
APP=/opt/restock-bot
ENV_FILE=/etc/restock-bot.env
STATE=/var/lib/restock-bot

[ "$(id -u)" -eq 0 ] || { echo "Please run: sudo bash setup.sh"; exit 1; }

echo "Installing..."
apt-get update -qq
apt-get install -y -qq git python3 ca-certificates >/dev/null
id restockbot >/dev/null 2>&1 || useradd --system --home-dir "$STATE" --shell /usr/sbin/nologin restockbot
if [ -d "$APP/.git" ]; then git -C "$APP" pull -q --ff-only; else git clone -q "$REPO" "$APP"; fi

read -rsp "Paste your Discord webhook URL, then press Enter (it stays hidden): " HOOK </dev/tty
echo
HOOK=$(printf '%s' "$HOOK" | tr -d '[:space:]')
if ! [[ "$HOOK" =~ ^https://([a-z]+\.)?(discord|discordapp)\.com/api/webhooks/[0-9]+/[A-Za-z0-9_-]+$ ]]; then
  echo "That does not look like a Discord webhook URL. Nothing was saved. Run the script again."
  exit 1
fi
( umask 077; printf 'DISCORD_WEBHOOK_URL=%s\n' "$HOOK" > "$ENV_FILE" )
chmod 600 "$ENV_FILE"

install -d -o restockbot -g restockbot "$STATE"
if [ ! -f "$STATE/state.json" ] && [ -f "$APP/state.json" ]; then
  install -o restockbot -g restockbot -m 600 "$APP/state.json" "$STATE/state.json"
fi

cat > /etc/systemd/system/restock-bot.service <<UNIT
[Unit]
Description=PokeCanada restock bot
Wants=network-online.target
After=network-online.target

[Service]
User=restockbot
EnvironmentFile=$ENV_FILE
ExecStartPre=-+/usr/bin/git -C $APP pull -q --ff-only
ExecStart=/usr/bin/python3 -B $APP/monitor.py --loop --state $STATE/state.json
Restart=always
RestartSec=60
RuntimeMaxSec=6h
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=true
PrivateTmp=true
ReadWritePaths=$STATE

[Install]
WantedBy=multi-user.target
UNIT

echo "Sending a test message to Discord..."
if ! DISCORD_WEBHOOK_URL="$HOOK" python3 -B "$APP/monitor.py" --test; then
  echo "The test message failed. Check the webhook URL and run the script again."
  exit 1
fi

systemctl daemon-reload
systemctl enable -q restock-bot
systemctl restart restock-bot
echo "Done. The bot is running and will start again by itself after a reboot."
echo "To see what it is doing: sudo journalctl -u restock-bot -n 40"
