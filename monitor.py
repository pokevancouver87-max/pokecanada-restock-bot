#!/usr/bin/env python3
"""PokeCanada restock bot: posts restocks and new products from Shopify shops to Discord.

  python monitor.py              check every shop once
  python monitor.py --loop       keep checking (interval_minutes in config.json)
  python monitor.py --dry-run    print alerts; send nothing, save nothing
  python monitor.py --test       send one test message to Discord

Needs Python 3.9+ and nothing else. The webhook URL is read from the
DISCORD_WEBHOOK_URL environment variable or a local .env file. Set
NEW_PRODUCT_WEBHOOK_URL too to post new products in a channel of their own.

With DISCORD_BOT_TOKEN set and a channels.json next to the state file (made by
provinces.py), alerts go to each province's private channels instead.
"""
import argparse
import datetime
import gzip
import hashlib
import json
import os
import random
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

import manitobatcg

HERE = Path(__file__).resolve().parent
USER_AGENT = "PokeCanadaRestockBot/1.0"
DISCORD_API = os.environ.get("DISCORD_API", "https://discord.com/api/v10")
DISCORD_AGENT = "DiscordBot (https://github.com/pokevancouver87-max/pokecanada-restock-bot, 1.0)"
PAGE_SIZE, MAX_PAGES = 250, 16
MATCH_VERSION = 2  # raise this when the matching rules below change
EMBEDS_PER_MESSAGE = 10
OTHER_GAMES = re.compile(r"one piece|magic|mtg|lorcana|yu-?gi-?oh|gundam|digimon|dragon ?ball|riftbound|star wars"
                         r"|flesh (and|&) blood|weiss|union arena|naruto|vanguard|shadowverse|topps|panini|upper deck"
                         r"|hockey|baseball|basketball|football|soccer|hololive|sorcery|altered", re.I)
NEW_FOR_DAYS = 30  # an unseen product published longer ago than this is not called new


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


class RateLimited(Exception):
    """A shop answered "too many requests". Shopify counts these across shops, so stop the pass."""


_last_request = 0.0


def wait_turn(gap):
    """Leave at least `gap` seconds between shop requests."""
    global _last_request
    time.sleep(max(0.0, _last_request + gap - time.monotonic()))
    _last_request = time.monotonic()


def webhook_url(name="DISCORD_WEBHOOK_URL"):
    url = os.environ.get(name, "").strip()
    env = HERE / ".env"
    if not url and env.exists():
        for line in env.read_text(encoding="utf-8").splitlines():
            if line.startswith(name + "="):
                url = line.split("=", 1)[1].strip().strip("\"'")
    return url


def fetch_products(shop, gap=1):
    """Return (products, complete) for a shop collection. Raises if any page fails."""
    products = []
    for page in range(1, MAX_PAGES + 1):
        url = f"{shop['collection_url'].rstrip('/')}/products.json?limit={PAGE_SIZE}&page={page}"
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept-Encoding": "gzip"})
        wait_turn(gap)
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                body = r.read()
                if r.headers.get("Content-Encoding") == "gzip":
                    body = gzip.decompress(body)
        except urllib.error.HTTPError as e:
            if e.code in (429, 430):
                raise RateLimited from e
            raise
        batch = json.loads(body)["products"]
        products += batch
        if len(batch) < PAGE_SIZE:
            return products, True
    return products, False


def read_shop(shop, gap, cache_dir, dry_run):
    if shop.get("reader") != "manitobatcg":
        return fetch_products(shop, gap)
    path = Path(cache_dir) / "manitobatcg.json"
    cache = load_json(path, {})
    try:
        return manitobatcg.fetch(shop["collection_url"], USER_AGENT, cache, wait_turn, log)
    finally:
        if cache and not dry_run:
            save_json(path, cache)


def has_word(title, words):
    """Whole-word match, so "tin" does not match "Destined". Allows a plural s.

    A word after a slash is ignored, so "Booster Box/Case" still counts as a box.
    """
    return any(re.search(rf"(?<![\w/]){re.escape(w)}s?(?!\w)", title, re.I) for w in words)


def wanted(product, filters, shop):
    tag, kind = shop.get("required_tag", "").lower(), (product.get("product_type") or "")
    if tag and tag not in [t.lower() for t in product.get("tags", [])]:
        return False
    if shop.get("required_type") and shop["required_type"].lower() != kind.lower():
        return False
    title, include = product["title"], filters.get("include", [])
    if shop.get("mixed_games") and OTHER_GAMES.search(f"{title} | {kind} | {product.get('vendor') or ''}"):
        return False
    text = f"{title} | {kind}" if shop.get("match_type") else title
    if include and not has_word(text, include):
        return False
    return not has_word(title, filters.get("exclude", []))


def is_recent(product, now):
    """False for an old product that only just appeared in the collection we watch."""
    try:
        published = datetime.datetime.fromisoformat(product["published_at"].replace("Z", "+00:00"))
        return now - published.timestamp() < NEW_FOR_DAYS * 86400
    except (KeyError, AttributeError, TypeError, ValueError):
        return True


def stock_prices(product, in_stock_only=True):
    """Prices of in-stock options, ignoring single packs sold in the same listing as a box."""
    variants = product["variants"]
    if len(variants) > 1:
        variants = [v for v in variants
                    if not re.search(r"(?<!\d[ -])\bpacks?\b", v.get("title") or "", re.I)]
    return [float(v["price"]) for v in variants if v.get("available") or not in_stock_only]


def mark_missing(products, seen):
    """Some shops remove sold-out items. Missing from two checks in a row means sold out."""
    present = {str(p["id"]) for p in products}
    for pid, old in seen.items():
        if old["in_stock"] and pid not in present:
            old["missed"] = old.get("missed", 0) + 1
            if old["missed"] >= 2:
                old["in_stock"] = False
                del old["missed"]


def find_alerts(shop, products, filters, seen, now, cooldown, max_price=0, learn=False):
    """Compare a shop with its saved state. Returns (alerts, quiet_updates)."""
    alerts, updates = [], {}
    for p in products:
        if not wanted(p, filters, shop):
            continue
        pid = str(p["id"])
        old = seen.get(pid)
        prices = stock_prices(p)
        entry = {"in_stock": bool(prices), "alerted": (old or {}).get("alerted", 0)}
        # Too expensive to alert on, but still remembered.
        under_limit = lambda xs: [x for x in xs if not max_price or x <= max_price]
        affordable = under_limit(prices)
        if old is None and not learn and is_recent(p, now):
            shown = affordable if prices else under_limit(stock_prices(p, in_stock_only=False))
            if shown:
                # "alerted" stays 0 while sold out, so the first restock is never held back.
                entry["alerted"] = int(now) if prices else 0
                alerts.append({"pid": pid, "entry": entry, "new": True,
                               "embed": embed(shop, p, shown, True, bool(prices))})
                continue
        elif affordable and not (old is None and learn) and not (old and old["in_stock"]):
            if now - entry["alerted"] >= cooldown:
                entry["alerted"] = int(now)
                alerts.append({"pid": pid, "entry": entry, "new": False,
                               "embed": embed(shop, p, affordable, False, True)})
                continue
        if entry != old:
            updates[pid] = entry
    return alerts, updates


def stock_status(p, in_stock):
    if not in_stock:
        return "Not in stock yet"
    text = " | ".join([p["title"], *p.get("tags", [])])
    return "Open for pre-order" if re.search(r"\bpre-?\s?orders?\b", text, re.I) else "In stock"


def embed(shop, p, prices, is_new, in_stock):
    parts = urlsplit(shop["collection_url"])
    low, high = min(prices), max(prices)
    price = f"${low:,.2f} CAD" if low == high else f"From ${low:,.2f} CAD"
    out = {
        "title": p["title"][:250],
        "url": p.get("url") or f"{parts.scheme}://{parts.netloc}/products/{p['handle']}",
        "color": 0x3498DB if is_new else 0x2ECC71,
        "author": {"name": f"{shop['name']} - {'New product' if is_new else 'Back in stock'}"},
        "fields": [{"name": "Price", "value": price, "inline": True}],
        "footer": {"text": "Check price and stock before you buy"},
    }
    if high <= 0:
        out["fields"][0]["value"] = "Not shown yet"
    if is_new:
        out["fields"].append({"name": "Status", "value": stock_status(p, in_stock), "inline": True})
    images = p.get("images") or []
    if images and images[0].get("src"):
        out["thumbnail"] = {"url": images[0]["src"]}
    return out


def send(url, payload, token=""):
    """Post to Discord, waiting out rate limits. Never logs the webhook URL or token."""
    body = json.dumps(payload).encode()
    headers = {"Content-Type": "application/json", "User-Agent": USER_AGENT}
    if token:
        headers.update({"Authorization": f"Bot {token}", "User-Agent": DISCORD_AGENT})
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


def provinces_of(shop):
    value = shop.get("province", "BC")
    return [value] if isinstance(value, str) else value


def targets(shop, is_new, url, new_url, channels, token):
    """Where an alert goes: a list of (url, token)."""
    if channels:
        kind = "new" if is_new else "restock"
        return [(f"{DISCORD_API}/channels/{channels[p][kind]}/messages", token)
                for p in provinces_of(shop) if p in channels]
    return [(new_url or url, "")] if is_new else [(url, "")]


def check_all(config, state, url, dry_run, new_url="", channels=None, token="", save=lambda: None, cache_dir=HERE):
    """Check each shop once. Returns False if nothing could be read or a send failed."""
    now, role = time.time(), str(config.get("ping_role_id", "")).strip()
    new_role = str(config.get("new_product_role_id", "")).strip() or role
    gap = config.get("seconds_between_requests", 1)
    cooldown = config.get("cooldown_minutes", 60) * 60
    budget = config.get("max_alerts_per_run", 20)
    read_ok = 0
    send_failed = False
    urls = {shop["collection_url"] for shop in config["shops"]}
    for key in [k for k in state if k != "_rules" and k not in urls]:
        del state[key]  # shop was removed from config.json
        state.get("_rules", {}).pop(key, None)
    # Without province channels, only BC shops may post in the shared channels.
    shops = [s for s in config["shops"] if channels or "BC" in provinces_of(s)]
    random.shuffle(shops)  # so an early stop does not always miss the same shops
    for shop in shops:
        try:
            products, complete = read_shop(shop, gap, cache_dir, dry_run)
        except manitobatcg.Learning as e:
            log(f"{shop['name']}: {e}")
            read_ok += 1
            continue
        except RateLimited:
            log(f"{shop['name']}: too many requests, stopping this pass early")
            return False
        except Exception as e:  # one broken shop must not stop the others
            log(f"{shop['name']}: skipped, could not read the feed ({type(e).__name__}: {e})")
            continue
        read_ok += 1
        key, filters = shop["collection_url"], config.get("filters", {})
        seen = state.setdefault(key, {})
        # New shop or changed filters: record what is there now without alerting on it.
        matching = {k: v for k, v in shop.items() if k != "province"}
        rules = json.dumps([MATCH_VERSION, filters, matching], sort_keys=True)
        rules = hashlib.sha256(rules.encode()).hexdigest()[:12]
        learn = state.setdefault("_rules", {}).get(key) != rules
        if complete and products:
            mark_missing(products, seen)
        alerts, updates = find_alerts(shop, products, filters, seen, now, cooldown,
                                      config.get("max_price", 0), learn)
        seen.update(updates)
        state["_rules"][key] = rules
        log(f"{shop['name']}: {len(products)} products, {len(alerts)} alerts"
            + (" (new shop or settings: learning current stock)" if learn else ""))
        batch_all, budget = alerts[:max(budget, 0)], budget - len(alerts)
        for is_new, ping in ((False, role), (True, new_role)):
            group = [a for a in batch_all if a["new"] == is_new]
            for i in range(0, len(group), EMBEDS_PER_MESSAGE):
                batch = group[i:i + EMBEDS_PER_MESSAGE]
                if dry_run:
                    for a in batch:
                        log(f"  would alert: {a['embed']['author']['name']}: {a['embed']['title']}")
                else:
                    payload = message([a["embed"] for a in batch], ping)
                    where = targets(shop, is_new, url, new_url, channels, token)
                    sent = [send(hook, payload, tok) for hook, tok in where]
                    if not all(sent):
                        log(f"{shop['name']}: {sent.count(False)} of {len(sent)} posts failed")
                    if not any(sent):
                        send_failed = True
                        continue  # state stays unchanged, so these are retried next time
                for a in batch:
                    seen[a["pid"]] = a["entry"]
        if not dry_run:
            save()  # a long pass can be interrupted; never alert twice because of it
    return read_ok > 0 and not send_failed


def main():
    ap = argparse.ArgumentParser(description="Shopify restock alerts for Discord")
    for flag in ("--loop", "--dry-run", "--test"):
        ap.add_argument(flag, action="store_true")
    ap.add_argument("--config", type=Path, default=HERE / "config.json")
    ap.add_argument("--state", type=Path, default=HERE / "state.json")
    args = ap.parse_args()
    config, url = load_json(args.config), webhook_url()
    new_url = webhook_url("NEW_PRODUCT_WEBHOOK_URL")
    for name in ("ping_role_id", "new_product_role_id"):
        role = str(config.get(name, "")).strip()
        if role and not re.fullmatch(r"\d+", role):
            sys.exit(f"{name} must be a numeric Discord role ID, in quotes.")
    token = os.environ.get("DISCORD_BOT_TOKEN", "").strip()
    channels = load_json(args.state.with_name("channels.json"), {}) if token else {}
    if not url and not channels and not args.dry_run:
        sys.exit("DISCORD_WEBHOOK_URL is not set. See README.md.")
    if args.test:
        ok = send(url, {"content": "Restock bot connected. This is a test.", "allowed_mentions": {"parse": []}})
        sys.exit(0 if ok else 1)
    state = load_json(args.state, {})
    log(f"Posting to {len(channels)} provinces" if channels else "Posting to the shared BC channels")
    while True:
        started = time.monotonic()
        save = lambda: save_json(args.state, state)
        ok = check_all(config, state, url, args.dry_run, new_url, channels, token, save, args.state.parent)
        if not args.dry_run:
            save()
        if not args.loop:
            sys.exit(0 if ok else 1)
        # Count from the start of the pass, but always rest at least a minute.
        time.sleep(max(max(config.get("interval_minutes", 5), 2) * 60 - (time.monotonic() - started), 60))


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
