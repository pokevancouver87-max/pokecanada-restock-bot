#!/usr/bin/env python3
"""Creates the private restock and new product channels for each province.

  python provinces.py --out channels.json

Needs DISCORD_BOT_TOKEN. Safe to run again: it reuses channels that exist, and never deletes any.
"""
import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

from monitor import DISCORD_AGENT, DISCORD_API, HERE, load_json, provinces_of, save_json

WAIT = float(os.environ.get("JOIN_POLL_SECONDS", "5"))
CATEGORY = "🚨 Province Alerts"
PROVINCES = {  # code: (words in the role name, channel prefix)
    "BC": ("British Columbia", "bc"), "AB": ("Alberta", "alberta"),
    "SK": ("Saskatchewan", "saskatchewan"), "MB": ("Manitoba", "manitoba"),
    "ON": ("Ontario", "ontario"), "QC": ("Quebec", "quebec"),
    "NB": ("New Brunswick", "new-brunswick"), "NS": ("Nova Scotia", "nova-scotia"),
    "PE": ("Prince Edward Island", "pei"), "NL": ("Newfoundland", "newfoundland"),
    "YT": ("Yukon", "yukon"), "NT": ("Northwest Territories", "nwt"), "NU": ("Nunavut", "nunavut"),
}
KINDS = {"restock": ("restocks", "Back-in-stock"), "new": ("new-products", "New product")}
VIEW, HISTORY = 1 << 10, 1 << 16
POST = 1 << 11 | 1 << 14 | 1 << 17  # send, embed links, ping roles
THREADS = 1 << 35 | 1 << 36 | 1 << 38
INVITE = VIEW | HISTORY | POST | THREADS | 1 << 4 | 1 << 28  # plus manage channels and roles


def api(method, path, body=None, missing_ok=False):
    headers = {"Authorization": f"Bot {os.environ['DISCORD_BOT_TOKEN'].strip()}",
               "User-Agent": DISCORD_AGENT, "Content-Type": "application/json"}
    data = json.dumps(body).encode() if body is not None else None
    for _ in range(8):
        try:
            req = urllib.request.Request(DISCORD_API + path, data, headers, method=method)
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read() or b"null")
        except urllib.error.HTTPError as e:
            if missing_ok and e.code in (403, 404):
                return None
            if e.code == 401:
                sys.exit("Discord did not accept that bot token. Copy it again and rerun the script.")
            if e.code != 429:
                sys.exit(f"Discord refused {method} {path} (HTTP {e.code}): {e.read().decode()[:300]}")
            time.sleep(min(float(e.headers.get("Retry-After") or 2), 60) + 0.5)
    sys.exit("Discord kept asking to slow down. Run this again in a few minutes.")


def overwrites(guild, province_role, staff_roles, bot):
    rule = lambda i, kind, allow, deny=0: {"id": i, "type": kind, "allow": str(allow), "deny": str(deny)}
    return [rule(guild, 0, 0, VIEW | 1 << 11 | THREADS), rule(province_role, 0, VIEW | HISTORY),
            *[rule(r, 0, VIEW | HISTORY | 1 << 11) for r in staff_roles],
            rule(bot, 1, VIEW | HISTORY | POST)]


def main():
    ap = argparse.ArgumentParser(description="Create province alert channels")
    ap.add_argument("--config", type=Path, default=HERE / "config.json")
    ap.add_argument("--out", type=Path, required=True)
    args = ap.parse_args()
    config = load_json(args.config)
    guild = config["discord_server_id"]
    bot = api("GET", "/users/@me")["id"]
    if not api("GET", f"/guilds/{guild}", missing_ok=True):
        print("\nOpen this link, check the server is right, and click Authorize:\n\n"
              f"https://discord.com/oauth2/authorize?client_id={bot}&scope=bot&permissions={INVITE}"
              f"&guild_id={guild}&disable_guild_select=true\n\nWaiting for the bot to join...", flush=True)
        for _ in range(180):
            time.sleep(WAIT)
            if api("GET", f"/guilds/{guild}", missing_ok=True):
                break
        else:
            sys.exit("The bot has not joined yet. Run the script again when it has.")
        print("The bot has joined.", flush=True)
    roles = api("GET", f"/guilds/{guild}/roles")
    staff = [r["id"] for r in roles if r["name"] in ("Owner", "Admin")]
    role_ids = {}
    for code, (words, _) in PROVINCES.items():
        found = [r["id"] for r in roles if words in r["name"]]
        if len(found) != 1:
            sys.exit(f"Expected one role for {words}, found {len(found)}. Nothing was changed.")
        role_ids[code] = found[0]
    existing = api("GET", f"/guilds/{guild}/channels")
    category = next((c for c in existing if c["type"] == 4 and c["name"] == CATEGORY), None)
    if not category:
        category = api("POST", f"/guilds/{guild}/channels", {"name": CATEGORY, "type": 4})
    result, made = {}, 0
    for code, (words, prefix) in PROVINCES.items():
        shops = list(dict.fromkeys(s["name"].split(" (")[0] if code != "AB" else s["name"].split(" (")[0].replace(
            " elite trainer boxes", "").replace(" booster boxes", "").replace(" collection boxes", "")
            for s in config["shops"] if code in provinces_of(s)))
        result[code] = {}
        for kind, (suffix, label) in KINDS.items():
            name = f"{prefix}-{suffix}"
            body = {"name": name, "parent_id": category["id"],
                    "topic": f"{label} alerts for {words}. Shops: {', '.join(shops)}"[:1000],
                    "permission_overwrites": overwrites(guild, role_ids[code], staff, bot)}
            old = next((c for c in existing if c.get("parent_id") == category["id"] and c["name"] == name), None)
            if not old and code == "BC":  # the original shared channels become BC's
                old = next((c for c in existing if c["id"] == config["bc_channels"][kind]), None)
            if old:
                channel = api("PATCH", f"/channels/{old['id']}", body)
            else:
                channel = api("POST", f"/guilds/{guild}/channels", {**body, "type": 0})
                api("POST", f"/channels/{channel['id']}/messages", {
                    "content": f"**{label} alerts for {words} will post here.**\nShops: {', '.join(shops)}",
                    "allowed_mentions": {"parse": []}})
                made += 1
            result[code][kind] = channel["id"]
            print(f"  #{name}: {'updated' if old else 'created'}", flush=True)
    save_json(args.out, result)
    print(f"{made} channels created, {26 - made} updated.")


if __name__ == "__main__":
    if not os.environ.get("DISCORD_BOT_TOKEN", "").strip():
        sys.exit("DISCORD_BOT_TOKEN is not set.")
    main()
