#!/usr/bin/env bash
# Switches the installed bot to private channels for each province.
# Usage: sudo bash /opt/restock-bot/setup-provinces.sh
set -euo pipefail

APP=/opt/restock-bot
ENV_FILE=/etc/restock-bot.env
STATE=/var/lib/restock-bot

[ "$(id -u)" -eq 0 ] || { echo "Please run with sudo."; exit 1; }
[ -f "$ENV_FILE" ] || { echo "Run setup.sh first."; exit 1; }

TOKEN=$(sed -n 's/^DISCORD_BOT_TOKEN=//p' "$ENV_FILE")
if [ -z "$TOKEN" ]; then
  read -rsp "Paste your Discord bot token, then press Enter (it stays hidden): " TOKEN </dev/tty
  echo
  TOKEN=$(printf '%s' "$TOKEN" | tr -d '[:space:]')
  if ! [[ "$TOKEN" =~ ^[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+$ ]]; then
    echo "That does not look like a bot token. Nothing was saved. Run the script again."
    exit 1
  fi
fi

echo "Setting up the province channels..."
DISCORD_BOT_TOKEN="$TOKEN" python3 -B "$APP/provinces.py" --out "$STATE/channels.json"
chown restockbot:restockbot "$STATE/channels.json"
grep -q '^DISCORD_BOT_TOKEN=' "$ENV_FILE" || ( umask 077; printf 'DISCORD_BOT_TOKEN=%s\n' "$TOKEN" >> "$ENV_FILE" )
chmod 600 "$ENV_FILE"
systemctl restart restock-bot
echo "Done. The bot is now posting to the province channels."
