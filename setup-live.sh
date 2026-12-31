#!/usr/bin/env bash
# Adds automatic Whatnot live alerts to the installed bot.
# Usage: sudo bash /opt/restock-bot/setup-live.sh   (safe to run again)
set -euo pipefail

APP=/opt/restock-bot
ENV_FILE=/etc/restock-bot.env
STATE=/var/lib/restock-bot

[ "$(id -u)" -eq 0 ] || { echo "Please run with sudo."; exit 1; }
grep -q '^DISCORD_BOT_TOKEN=.' "$ENV_FILE" 2>/dev/null || { echo "Run setup-provinces.sh first."; exit 1; }
DISCORD_BOT_TOKEN=$(sed -n 's/^DISCORD_BOT_TOKEN=//p' "$ENV_FILE")
export DISCORD_BOT_TOKEN

echo "Checking the Discord channel and roles..."
python3 -B "$APP/live.py" --settings "$STATE/live-settings.json" --find
chown restockbot:restockbot "$STATE/live-settings.json"

echo "Installing the secure web address..."
apt-get update -qq
apt-get install -y -qq caddy curl python3-cryptography >/dev/null
IP=$(curl -fsS -m 10 -H 'Metadata-Flavor: Google' \
  http://metadata.google.internal/computeMetadata/v1/instance/network-interfaces/0/access-configs/0/external-ip)
HOST="${IP//./-}.sslip.io"
cat > /etc/caddy/Caddyfile <<CADDY
{
	# Request addresses hold each streamer's secret, so they are kept out of the logs.
	log {
		exclude http.log.error http.log.access
	}
}
$HOST {
	@bot path /discord /w/* /health
	handle @bot {
		request_body {
			max_size 64KB
		}
		reverse_proxy 127.0.0.1:8080
	}
	handle {
		respond 404
	}
}
CADDY
caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile >/dev/null 2>&1 || { echo "The web server settings are not valid."; exit 1; }

cat > /etc/systemd/system/restock-live.service <<UNIT
[Unit]
Description=PokeCanada live alerts
Wants=network-online.target
After=network-online.target

[Service]
User=restockbot
EnvironmentFile=$ENV_FILE
Environment=LIVE_BASE_URL=https://$HOST
ExecStart=/usr/bin/python3 -B $APP/live.py --state $STATE/live.json --settings $STATE/live-settings.json
Restart=always
RestartSec=15
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=true
PrivateTmp=true
ReadWritePaths=$STATE

[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable -q restock-live caddy
systemctl restart restock-live caddy

echo "Waiting for https://$HOST (this can take a minute)..."
for _ in $(seq 40); do
  if curl -fsS -m 5 "https://$HOST/health" >/dev/null 2>&1; then
    python3 -B "$APP/live.py" --register "https://$HOST"
    echo "Done. Streamers can now use /connect in Discord."
    exit 0
  fi
  sleep 3
done
echo "The address is not answering yet. Check that the server allows HTTPS traffic, then run this again."
exit 1
