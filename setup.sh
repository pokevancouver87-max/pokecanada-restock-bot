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

# Sets HOOK to a pasted webhook, or to the saved one when you just press Enter.
ask_hook() {
  local saved=""
  [ -f "$ENV_FILE" ] && saved=$(sed -n "s/^$1=//p" "$ENV_FILE")
  read -rsp "$2 webhook URL: paste it and press Enter (it stays hidden)${3:-}: " HOOK </dev/tty
  echo
  HOOK=$(printf '%s' "$HOOK" | tr -d '[:space:]')
  if [ -z "$HOOK" ]; then HOOK=$saved; return; fi
  if ! [[ "$HOOK" =~ ^https://([a-z]+\.)?(discord|discordapp)\.com/api/webhooks/[0-9]+/[A-Za-z0-9_-]+$ ]]; then
    echo "That does not look like a Discord webhook URL. Nothing was saved. Run the script again."
    exit 1
  fi
  echo "Sending a test message to Discord..."
  if ! DISCORD_WEBHOOK_URL="$HOOK" python3 -B "$APP/monitor.py" --test; then
    echo "The test message failed. Nothing was saved. Check the webhook URL and run the script again."
    exit 1
  fi
}

KEEP=""
[ -f "$ENV_FILE" ] && KEEP=", or just press Enter to keep the current one"
ask_hook DISCORD_WEBHOOK_URL "Restock alerts" "$KEEP"
MAIN_HOOK=$HOOK
[ -n "$MAIN_HOOK" ] || { echo "A restock webhook is needed. Run the script again."; exit 1; }
ask_hook NEW_PRODUCT_WEBHOOK_URL "New products" ", or just press Enter to skip or keep"
NEW_HOOK=$HOOK
TOKEN=""
[ -f "$ENV_FILE" ] && TOKEN=$(sed -n 's/^DISCORD_BOT_TOKEN=//p' "$ENV_FILE")
( umask 077; printf 'DISCORD_WEBHOOK_URL=%s\nNEW_PRODUCT_WEBHOOK_URL=%s\nDISCORD_BOT_TOKEN=%s\n' "$MAIN_HOOK" "$NEW_HOOK" "$TOKEN" > "$ENV_FILE" )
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

systemctl daemon-reload
systemctl enable -q restock-bot
systemctl restart restock-bot
echo "Done. The bot is running and will start again by itself after a reboot."
echo "To see what it is doing: sudo journalctl -u restock-bot -n 40"
