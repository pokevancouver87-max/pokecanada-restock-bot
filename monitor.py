#!/usr/bin/env python3
"""PokeCanada restock bot: watches Shopify shop feeds and posts restocks to Discord.

  python monitor.py              check every shop once
  python monitor.py --loop       keep checking (interval_minutes in config.json)
  python monitor.py --dry-run    print alerts; send nothing, save nothing
  python monitor.py --test       send one test message to Discord

Needs Python 3.9+ and nothing else. The webhook URL is read from the
DISCORD_WEBHOOK_URL environment variable or a local .env file.
"""
import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

HERE = Path(__file__).resolve().parent
USER_AGENT = "PokeCanadaRestockBot/1.0"
PAGE_SIZE, MAX_PAGES = 250, 12
EMBEDS_PER_MESSAGE = 10


def log(msg):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, flush=True)


def load_json(path, default=None):
    if not path.exists():
        if default is None:
            sys.exit(f"Missing file: {path}")
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def save_json(path, data):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(path)


def webhook_url():
    url = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
    env = HERE / ".env"
    if not url and env.exists():
        for line in env.read_text(encoding="utf-8").splitlines():
            if line.startswith("DISCORD_WEBHOOK_URL="):
                url = line.split("=", 1)[1].strip().strip("\"'")
    return url


def fetch_products(shop):
    """Return every product in a shop collection. Raises if any page fails."""
    products = []
    for page in range(1, MAX_PAGES + 1):
        url = f"{shop['collection_url'].rstrip('/')}/products.json?limit={PAGE_SIZE}&page={page}"
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=30) as r:
            batch = json.load(r)["products"]
        products += batch
        if len(batch) < PAGE_SIZE:
            break
        time.sleep(1)
    return products


def has_word(title, words):
    """Whole-word match, so "tin" does not match "Destined". Allows a plural s."""
    return any(re.search(rf"(?<!\w){re.escape(w)}s?(?!\w)", title, re.I) for w in words)


def wanted(product, filters, required_tag=""):
    if required_tag and required_tag.lower() not in [t.lower() for t in product.get("tags", [])]:
        return False
    title, include = product["title"], filters.get("include", [])
    if include and not has_word(title, include):
        return False
    return not has_word(title, filters.get("exclude", []))


def find_alerts(shop, products, filters, seen, now, cooldown, max_price=0):
    """Compare a shop with its saved state. Returns (alerts, quiet_updates)."""
    first_run = not seen
    alerts, updates = [], {}
    for p in products:
        if not wanted(p, filters, shop.get("required_tag", "")):
            continue
        pid = str(p["id"])
        old = seen.get(pid)
        prices = [float(v["price"]) for v in p["variants"] if v.get("available")]
        entry = {"in_stock": bool(prices), "alerted": (old or {}).get("alerted", 0)}
        # Too expensive to alert on, but still remembered as in stock.
        affordable = [x for x in prices if not max_price or x <= max_price]
        if affordable and not first_run and not (old and old["in_stock"]):
            if now - entry["alerted"] >= cooldown:
                entry["alerted"] = int(now)
                alerts.append({"pid": pid, "entry": entry, "embed": embed(shop, p, affordable, old is None)})
                continue
        if entry != old:
            updates[pid] = entry
    return alerts, updates


def embed(shop, p, prices, is_new):
    parts = urlsplit(shop["collection_url"])
    low, high = min(prices), max(prices)
    price = f"${low:,.2f} CAD" if low == high else f"From ${low:,.2f} CAD"
    out = {
        "title": p["title"][:250],
        "url": f"{parts.scheme}://{parts.netloc}/products/{p['handle']}",
        "color": 0x3498DB if is_new else 0x2ECC71,
        "author": {"name": f"{shop['name']} - {'New listing' if is_new else 'Back in stock'}"},
        "fields": [{"name": "Price", "value": price, "inline": True}],
        "footer": {"text": "Check price and stock before you buy"},
    }
    images = p.get("images") or []
    if images and images[0].get("src"):
        out["thumbnail"] = {"url": images[0]["src"]}
    return out


def send(url, payload):
    """Post to Discord, waiting out rate limits. Never logs the webhook URL."""
    body = json.dumps(payload).encode()
    headers = {"Content-Type": "application/json", "User-Agent": USER_AGENT}
    for _ in range(4):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, body, headers), timeout=30):
                return True
        except urllib.error.HTTPError as e:
            if e.code != 429:
                log(f"Discord refused the message (HTTP {e.code})")
                return False
            time.sleep(min(float(e.headers.get("Retry-After") or 2), 60))
        except OSError as e:
            log(f"Could not reach Discord ({type(e).__name__})")
            return False
    return False


def message(embeds, role_id):
    msg = {"embeds": embeds, "allowed_mentions": {"parse": []}}
    if role_id:
        msg["content"] = f"<@&{role_id}>"
        msg["allowed_mentions"] = {"roles": [role_id]}
    return msg


def check_all(config, state, url, dry_run):
    """Check each shop once. Returns False if nothing could be read or a send failed."""
    now, role = time.time(), str(config.get("ping_role_id", "")).strip()
    cooldown = config.get("cooldown_minutes", 60) * 60
    budget = config.get("max_alerts_per_run", 20)
    read_ok = send_ok = 0
    send_failed = False
    for shop in config["shops"]:
        try:
            products = fetch_products(shop)
        except Exception as e:  # one broken shop must not stop the others
            log(f"{shop['name']}: skipped, could not read the feed ({type(e).__name__}: {e})")
            continue
        read_ok += 1
        seen = state.setdefault(shop["collection_url"], {})
        first = not seen
        alerts, updates = find_alerts(shop, products, config.get("filters", {}), seen, now, cooldown,
                                      config.get("max_price", 0))
        seen.update(updates)
        log(f"{shop['name']}: {len(products)} products, {len(alerts)} alerts"
            + (" (first check: learning current stock)" if first else ""))
        batch_all, budget = alerts[:max(budget, 0)], budget - len(alerts)
        for i in range(0, len(batch_all), EMBEDS_PER_MESSAGE):
            batch = batch_all[i:i + EMBEDS_PER_MESSAGE]
            if dry_run:
                for a in batch:
                    log(f"  would alert: {a['embed']['author']['name']}: {a['embed']['title']}")
            elif send(url, message([a["embed"] for a in batch], role)):
                send_ok += 1
            else:
                send_failed = True
                continue  # state stays unchanged, so these are retried next time
            for a in batch:
                seen[a["pid"]] = a["entry"]
    return read_ok > 0 and not send_failed


def main():
    ap = argparse.ArgumentParser(description="Shopify restock alerts for Discord")
    for flag in ("--loop", "--dry-run", "--test"):
        ap.add_argument(flag, action="store_true")
    ap.add_argument("--config", type=Path, default=HERE / "config.json")
    ap.add_argument("--state", type=Path, default=HERE / "state.json")
    args = ap.parse_args()
    config, url = load_json(args.config), webhook_url()
    role = str(config.get("ping_role_id", "")).strip()
    if role and not re.fullmatch(r"\d+", role):
        sys.exit("ping_role_id must be a numeric Discord role ID, in quotes.")
    if not url and not args.dry_run:
        sys.exit("DISCORD_WEBHOOK_URL is not set. See README.md.")
    if args.test:
        ok = send(url, {"content": "Restock bot connected. This is a test.", "allowed_mentions": {"parse": []}})
        sys.exit(0 if ok else 1)
    state = load_json(args.state, {})
    while True:
        ok = check_all(config, state, url, args.dry_run)
        if not args.dry_run:
            save_json(args.state, state)
        if not args.loop:
            sys.exit(0 if ok else 1)
        time.sleep(max(config.get("interval_minutes", 5), 2) * 60)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
