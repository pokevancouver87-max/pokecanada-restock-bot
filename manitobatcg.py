"""Reads Manitoba TCG (manitobatcg.com), which is not a Shopify store.

Uses only what their robots.txt allows: the sitemap and single product pages. The sitemap says when
each page last changed, so a normal check opens just a few pages. Products come back in the same
shape as a Shopify feed, so the alert rules in monitor.py apply unchanged.
"""
import datetime
import gzip
import json
import re
import time
import urllib.error
import urllib.request
from pathlib import Path

GAP = 2             # seconds between pages
PAGES_PER_PASS = 40
RECHECK = 8         # pages to reopen each pass even if the sitemap shows no change
START_LIST = Path(__file__).resolve().parent / "manitobatcg-pages.txt"
OLD = "2000-01-01T00:00:00+00:00"  # products from the start list are never called new


class Learning(Exception):
    """Still reading the starting list, so nothing may be alerted yet."""


def get(url, agent):
    req = urllib.request.Request(url, headers={"User-Agent": agent, "Accept-Encoding": "gzip"})
    with urllib.request.urlopen(req, timeout=30) as r:
        body = r.read()
        return (gzip.decompress(body) if r.headers.get("Content-Encoding") == "gzip" else body).decode("utf-8")


def parse(html):
    """Returns the product, or None if the page is not a sealed Pokemon product."""
    found = None
    for block in re.findall(r"<script[^>]*ld\+json[^>]*>(.*?)</script>", html, re.S):
        data = json.loads(block)
        for item in data if isinstance(data, list) else [data]:
            if item.get("@type") in ("Product", "ProductGroup"):
                found = item
    if not found:
        raise ValueError("no product details on the page")
    text = re.sub(r"<(script|style)\b.*?</\1>", "", html, flags=re.S)
    brand = found.get("brand") or {}
    brand = brand.get("name", "") if isinstance(brand, dict) else str(brand)
    if not re.search(r"pok[eé]mon", brand, re.I) or not re.search(r">\s*Sealed\s*<", text):
        return None
    offers = []
    for holder in [found, *found.get("hasVariant", [])]:
        offer = holder.get("offers") or []
        offers += offer if isinstance(offer, list) else offer.get("offers") or [offer]
    variants = [{"available": str(o.get("availability", "")).endswith(("/InStock", "/LimitedAvailability")),
                 "price": str(o["price"])} for o in offers if o.get("price") is not None]
    if not variants:
        raise ValueError("no price on the page")
    image = found.get("image") or []
    image = image[0] if isinstance(image, list) and image else image
    return {"title": found["name"], "variants": variants, "images": [{"src": image}] if isinstance(image, str) else []}


def fetch(site, agent, cache, wait, log, now=None):
    """Returns (products, complete). `cache` is a dict the caller keeps between checks."""
    now = now or time.time()
    wait(GAP)
    pages = dict(re.findall(r"/product/([A-Z0-9]{8,40})</loc>\s*<lastmod>([^<]+)", get(f"{site}/sitemap.xml", agent)))
    if len(pages) < 100:
        raise ValueError(f"the sitemap only lists {len(pages)} products")
    if "other" not in cache:
        start = {w for line in START_LIST.read_text().splitlines() if line[:1] != "#" for w in line.split()}
        cache["sealed"] = {i: {"changed": "", "read": 0, "product": None, "first": OLD} for i in pages if i[:5] in start}
        cache["other"] = sorted(i for i in pages if i[:5] not in start)
        cache["learning"] = True
    sealed, other = cache["sealed"], set(cache["other"])
    today = datetime.datetime.fromtimestamp(now, datetime.timezone.utc).isoformat()
    for i in pages:
        if i not in other and i not in sealed:
            sealed[i] = {"changed": "", "read": 0, "product": None, "first": today}
    listed = [i for i in sealed if i in pages]
    todo = [i for i in listed if sealed[i]["changed"] != pages[i]]
    todo.sort(key=lambda i: sealed[i]["product"] is None)  # known products first: restocks matter most
    if not cache["learning"]:
        todo += sorted(set(listed) - set(todo), key=lambda i: sealed[i]["read"])[:RECHECK]
    failed = 0
    try:
        for i in todo[:PAGES_PER_PASS]:
            wait(GAP)
            try:
                product = parse(get(f"{site}/product/{i}", agent))
            except urllib.error.HTTPError as e:
                if e.code in (404, 410):
                    product = None
                else:
                    raise
            except ValueError as e:
                failed += 1
                log(f"Manitoba TCG: could not read page {i} ({e})")
                sealed[i].update(read=int(now), changed=pages[i])  # try again in a later recheck
                continue
            if product is None:
                del sealed[i]
                other.add(i)
            else:
                sealed[i].update(read=int(now), changed=pages[i], product=product)
    finally:
        cache["other"] = sorted(other)
    if todo and failed > len(todo[:PAGES_PER_PASS]) / 2:
        raise ValueError("most pages could not be read, so their website may have changed")
    if cache["learning"]:
        left = sum(1 for e in sealed.values() if not e["read"])
        if left:
            raise Learning(f"reading the starting list, {left} pages to go")
        cache["learning"] = False
    return [{"id": i, "handle": i, "url": f"{site}/product/{i}", "published_at": sealed[i]["first"], **sealed[i]["product"]}
            for i in sealed if i in pages and sealed[i]["product"]], True
