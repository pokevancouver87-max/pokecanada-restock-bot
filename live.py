#!/usr/bin/env python3
"""Posts in #live-now when a member with the Streamer role goes live on Whatnot.

Runs a small web service on localhost (Caddy puts HTTPS in front of it):
  POST /discord      Discord slash commands (/connect, /disconnect) the streamer application form and drop reports
  POST /w/<secret>   Whatnot "show started" and "show ended" events for one streamer

Each streamer's address holds a long random secret, so nobody shares a Whatnot key or password.
  python live.py --register https://host   sets up the commands, then exits
  python live.py                           runs the service
"""
import argparse
import hashlib
import json
import os
import queue
import re
import secrets
import sys
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from apply import Applications
from discord_api import DiscordError, api, log
from drops import Drops
from monitor import HERE, load_json, save_json

MAX_BODY = 64 * 1024
STALE = 30 * 60         # a start event delayed longer than this is old news
RESUME = 60 * 60        # a show that restarts within this time does not ping again
FORGET = 24 * 3600      # clears a show if its end event never arrives
EPHEMERAL = 64
SHOW_ID = re.compile(r"[A-Za-z0-9-]{8,64}")
COMMANDS = [
    {"name": "connect", "type": 1, "description": "Streamers: post in #live-now automatically when you go live on Whatnot"},
    {"name": "disconnect", "type": 1, "description": "Streamers: turn off your automatic Whatnot live alerts"},
]


def find_settings(guild, lounge):
    """Looks up the channel and roles by name, so nobody has to copy IDs."""
    def one(kind, items, name):
        found = [i["id"] for i in items if i["name"] == name or i["name"].endswith(name) and not i["name"][0].isalnum()]
        if len(found) != 1:
            sys.exit(f"Expected one {kind} called {name}, found {len(found)}. Nothing was changed.")
        return found[0]
    roles, channels = api("GET", f"/guilds/{guild}/roles"), api("GET", f"/guilds/{guild}/channels")
    found = {"channel_id": one("channel", channels, "live-now"), "streamer_role_id": one("role", roles, "Streamer"),
             "live_role_id": one("role", roles, "Live Now"), "alerts_role_id": one("role", roles, "Stream Alerts"),
             "admin_role_id": one("role", roles, "Admin"), "apply_channel_id": one("channel", channels, "become-a-streamer"),
             "admin_channel_id": one("channel", channels, "admin-chat"), "lounge_channel_id": lounge,  # private, so the bot can't look it up
             "drops_channel_id": one("channel", channels, "pokemon-center-drops"),
             "drops_role_id": one("role", roles, "Pokémon Center Drops")}
    mine = api("GET", f"/guilds/{guild}/members/{api('GET', '/users/@me')['id']}")["roles"]
    height = {i["id"]: i.get("position", 0) for i in roles}
    if max((height[i] for i in mine), default=0) <= height[found["streamer_role_id"]]:
        sys.exit("The bot's role must be above Streamer in Server Settings > Roles. Nothing was changed.")
    return found


def digest(secret):
    return hashlib.sha256(secret.encode()).hexdigest()


def event_time(text):
    return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()


class Live:
    """Links, live shows and what to do about them. State only holds hashes of the secrets."""

    def __init__(self, settings, guild, state_file, base_url):
        self.s, self.guild, self.file, self.base = settings, guild, Path(state_file), base_url.rstrip("/")
        self.lock = threading.RLock()  # held only briefly, so web replies stay fast
        self.work = threading.RLock()  # held while talking to Discord about a show
        self.state = load_json(self.file) if self.file.exists() else {}
        for key in ("links", "shows", "seen"):
            self.state.setdefault(key, {})

    def save(self):
        with self.lock:
            save_json(self.file, self.state)

    def put(self, key, show):
        with self.lock:
            self.state["shows"][key] = show
            self.save()

    # Slash commands
    def command(self, body):
        member = body.get("member") or {}
        user = (member.get("user") or {}).get("id")
        if body.get("guild_id") != self.guild or not user:
            return "Please use this in the PokeCanada server."
        if body["data"]["name"] == "disconnect":
            with self.lock:
                had = self.unlink(user)
                self.save()
            return ("Your live alerts are off, and your old link no longer works. You can remove the webhook in Whatnot too."
                    if had else "You don't have live alerts set up.")
        if self.s["streamer_role_id"] not in member.get("roles", []):
            return "This is for members with the **Streamer** role. Ask an admin if you stream Pokémon TCG and don't have it yet."
        secret = secrets.token_urlsafe(32)
        with self.lock:
            again = self.unlink(user)
            self.state["links"][digest(secret)] = {"user": user, "made": int(time.time())}
            self.save()
        return ("**Get automatic live alerts for your Whatnot shows**\n"
                "1. On a computer, open <https://www.whatnot.com/dashboard/developer> and choose **Webhooks**.\n"
                "2. Click **Add webhook** and paste this link:\n"
                f"```\n{self.base}/w/{secret}\n```\n"
                "3. Tick only **Show started** and **Show ended**, click **Done**, then **Save Changes**.\n\n"
                "That's it. Keep the link private: anyone who has it could post fake live alerts as you."
                + ("\nThis replaces your old link, which has stopped working." if again else ""))

    def unlink(self, user):
        old = [k for k, v in self.state["links"].items() if v["user"] == user]
        for k in old:
            del self.state["links"][k]
        return bool(old)

    def owner(self, secret):
        with self.lock:
            link = self.state["links"].get(digest(secret))
        return link and link["user"]

    # Whatnot events
    def event(self, user, event_id, body, now=None):
        now = now or time.time()
        kind, show = body.get("type"), str((body.get("data") or {}).get("show_id") or (body.get("data") or {}).get("id") or "")
        if kind not in ("shows.started", "shows.ended") or not SHOW_ID.fullmatch(show):
            return "ignored"
        at = event_time(body["timestamp"])
        key = f"{user}:{show}"
        with self.work:
            if event_id and event_id in self.state["seen"]:
                return "duplicate"
            old = self.state["shows"].get(key)
            if old and at < old["at"]:
                return "out of order"
            result = self.started(user, show, key, old, at, now) if kind == "shows.started" else self.ended(user, key, old, at, now)
            with self.lock:
                if event_id:
                    self.state["seen"][event_id] = int(now)
                self.save()
        return result

    def started(self, user, show, key, old, at, now):
        if now - at > STALE:
            return "too old"
        if old and old["live"]:
            return "already live"
        try:
            roles = api("GET", f"/guilds/{self.guild}/members/{user}")["roles"]
        except DiscordError as e:
            if e.code == 404:
                return "left the server"
            raise
        if self.s["streamer_role_id"] not in roles:
            return "not a streamer"
        text = f"🔴 <@{user}> is live on Whatnot now!\nhttps://www.whatnot.com/live/{show}"
        path, message = f"/channels/{self.s['channel_id']}/messages", None
        if old and old.get("message") and now - old["at"] < RESUME:
            try:
                api("PATCH", f"{path}/{old['message']}", {"content": text, "flags": 0, "allowed_mentions": {"parse": []}})
                message = old["message"]
            except DiscordError as e:
                if e.code != 404:
                    raise
        if not message:
            ping = self.s["alerts_role_id"]
            message = api("POST", path, {"content": f"{text}\n<@&{ping}>",
                                         "allowed_mentions": {"parse": [], "roles": [ping]}})["id"]
        self.put(key, {"user": user, "live": True, "at": at, "message": message})  # a retry won't post twice
        self.set_role("PUT", user)
        return "posted"

    def ended(self, user, key, old, at, now):
        message = old and old.get("message")
        if old and old["live"]:
            self.finish(user, message, key)
        self.put(key, {"user": user, "live": False, "at": at, "message": message})
        if not old or not old["live"]:
            return "was not live"
        return "ended"

    def finish(self, user, message, key):
        if message:
            try:
                api("PATCH", f"/channels/{self.s['channel_id']}/messages/{message}", {
                    "content": f"⚫ <@{user}>'s Whatnot show has ended. Thanks for watching!",
                    "embeds": [], "flags": 4, "allowed_mentions": {"parse": []}})
            except DiscordError as e:
                if e.code != 404:  # an admin deleted the message
                    raise
        if not any(s["live"] and s["user"] == user for k, s in self.state["shows"].items() if k != key):
            self.set_role("DELETE", user)

    def set_role(self, method, user):
        try:
            api(method, f"/guilds/{self.guild}/members/{user}/roles/{self.s['live_role_id']}")
        except DiscordError as e:
            log(f"Could not change the Live Now role: {e}")

    def tidy(self, now=None):
        now = now or time.time()
        with self.work:
            for key, show in list(self.state["shows"].items()):
                if now - show["at"] > FORGET:
                    if show["live"]:
                        try:
                            self.finish(show["user"], show.get("message"), key)
                        except DiscordError as e:
                            log(f"Could not clear an old show: {e}")
                    with self.lock:
                        del self.state["shows"][key]
        with self.lock:
            self.state["seen"] = {k: v for k, v in self.state["seen"].items() if now - v < 4 * 86400}
            self.save()


def make_handler(live, applications, drops, verify, jobs):
    class Handler(BaseHTTPRequestHandler):
        server_version, sys_version = "live", ""
        timeout = 10

        def log_message(self, *args):  # the address holds a secret, so requests are never logged
            pass

        def reply(self, code, body=None):
            data = json.dumps(body).encode() if body is not None else b""
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            self.reply(200, {"ok": True}) if self.path == "/health" else self.reply(404)

        def do_POST(self):
            try:
                size = int(self.headers.get("Content-Length", ""))
            except ValueError:
                return self.reply(411)
            if not 0 < size <= MAX_BODY:
                return self.reply(413)
            raw = self.rfile.read(size)
            if self.path == "/discord":
                if not verify(self.headers.get("X-Signature-Ed25519", ""), self.headers.get("X-Signature-Timestamp", ""), raw):
                    return self.reply(401)
                body = json.loads(raw)
                if body.get("type") == 1:
                    return self.reply(200, {"type": 1})
                if body.get("type") in (3, 5):  # a button press or a submitted form
                    part = drops if str((body.get("data") or {}).get("custom_id")).startswith("pc-") else applications
                    answer, work = part.handle(body)
                    self.reply(200, answer)
                    if work:
                        threading.Thread(target=attempt, args=(work,), daemon=True).start()
                    return
                if body.get("type") != 2:
                    return self.reply(400)
                return self.reply(200, {"type": 4, "data": {"content": live.command(body), "flags": EPHEMERAL}})
            user = live.owner(self.path[3:]) if self.path.startswith("/w/") else None
            if not user:
                return self.reply(404)
            try:
                body = json.loads(raw)
                event_time(body["timestamp"])
            except (ValueError, KeyError, TypeError, AttributeError):
                return self.reply(400)
            jobs.put((user, self.headers.get("webhook-id", "")[:200], body, 0))
            self.reply(204)  # Whatnot waits 5 seconds at most, so the work happens after this

    return Handler


def attempt(work):
    try:
        work()
    except Exception as e:  # one bad button press must not stop the service
        log(f"Button step failed: {e}")


def worker(live, jobs):
    while True:
        user, event_id, body, tries = jobs.get()
        try:
            log(f"{body.get('type')} for {user}: {live.event(user, event_id, body)}")
        except Exception as e:  # one bad event must not stop the service
            log(f"{body.get('type')} for {user} failed: {e}")
            if tries < 3:
                threading.Timer(15 * 2 ** tries, jobs.put, [(user, event_id, body, tries + 1)]).start()


def discord_verifier(public_key):
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    key = Ed25519PublicKey.from_public_bytes(bytes.fromhex(public_key))

    def verify(signature, timestamp, raw):
        try:
            key.verify(bytes.fromhex(signature), timestamp.encode() + raw)
            return abs(time.time() - int(timestamp)) < 300
        except (InvalidSignature, ValueError):
            return False
    return verify


def main():
    ap = argparse.ArgumentParser(description="Whatnot live alerts")
    ap.add_argument("--config", type=Path, default=HERE / "config.json")
    ap.add_argument("--state", type=Path, default=Path("live.json"))
    ap.add_argument("--settings", type=Path, default=Path("live-settings.json"))
    ap.add_argument("--find", action="store_true", help="look up the channel and roles, then exit")
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--register", metavar="URL")
    args = ap.parse_args()
    if not os.environ.get("DISCORD_BOT_TOKEN", "").strip():
        sys.exit("DISCORD_BOT_TOKEN is not set.")
    config = load_json(args.config)
    guild = config["discord_server_id"]
    if args.find:
        save_json(args.settings, find_settings(guild, config["streamer_lounge_id"]))
        log("Found the channels and roles.")
        return
    app = api("GET", "/applications/@me")
    if args.register:
        api("PATCH", "/applications/@me", {"interactions_endpoint_url": args.register.rstrip("/") + "/discord"})
        api("PUT", f"/applications/{app['id']}/guilds/{guild}/commands", COMMANDS)
        log("Discord commands are ready: /connect and /disconnect")
        return
    live = Live(load_json(args.settings), guild, args.state, os.environ["LIVE_BASE_URL"])
    applications = Applications(live.s, guild, app["id"], args.state.with_name("applications.json"))
    attempt(applications.panel)
    drops = Drops(live.s, guild, app["id"], args.state.with_name("drops.json"))
    attempt(drops.panel)
    jobs = queue.Queue()
    threading.Thread(target=worker, args=(live, jobs), daemon=True).start()
    server = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(live, applications, drops, discord_verifier(app["verify_key"]), jobs))
    server.daemon_threads = True

    def tidy_forever():
        while True:
            live.tidy()
            attempt(drops.tidy)
            time.sleep(900)
    threading.Thread(target=tidy_forever, daemon=True).start()
    log("Live alerts are running.")
    server.serve_forever()


if __name__ == "__main__":
    main()
