"""Pokemon Center drop alerts, reported by members. Nothing here opens Pokemon Center's website.

A member presses "Queue is up". A streamer's or admin's report posts straight away; anyone else's
waits for a second member. live.py passes the button presses and form replies here.
"""
import re
import threading
import time
from pathlib import Path

from apply import ADMINISTRATOR, EPHEMERAL, plain, whisper
from discord_api import DiscordError, api, log
from monitor import load_json, save_json

CONFIRM = 10 * 60       # how long a first report waits for a second member
HOLD = 2 * 3600         # no second ping within this time
MAX_ITEMS, PER_PERSON = 10, 3
STORE = "https://www.pokemoncenter.com/en-ca"
UP = {"type": 2, "style": 4, "label": "Queue is up", "custom_id": "pc-up"}


def row(*buttons):
    return [{"type": 1, "components": list(buttons)}]


class Drops:
    def __init__(self, settings, guild, app_id, state_file):
        self.s, self.guild, self.app, self.file = settings, guild, app_id, Path(state_file)
        self.lock = threading.RLock()  # held only briefly, so button replies stay fast
        self.work = threading.RLock()  # held while changing messages, so they stay in order
        self.state = load_json(self.file) if self.file.exists() else {}
        self.path = f"/channels/{settings['drops_channel_id']}/messages"

    def put(self, **changes):
        with self.lock:
            self.state.update(changes)
            save_json(self.file, self.state)

    def remove(self, message):
        try:
            if message:
                api("DELETE", f"{self.path}/{message}")
        except DiscordError as e:
            if e.code != 404:
                log(f"Could not remove a message: {e}")

    # Buttons
    def handle(self, body):
        """Returns Discord's answer straight away, plus the slower work to do afterwards (or None)."""
        member, data = body.get("member") or {}, body.get("data") or {}
        user, action = (member.get("user") or {}).get("id"), data.get("custom_id", "")
        if body.get("guild_id") != self.guild or not user:
            return whisper("Please use this in the PokeCanada server."), None
        roles = member.get("roles", [])
        admin = self.s["admin_role_id"] in roles or bool(int(member.get("permissions") or 0) & ADMINISTRATOR)
        if action == "pc-up":
            return self.report(user, admin, admin or self.s["streamer_role_id"] in roles, body["token"])
        message = (body.get("message") or {}).get("id")
        with self.lock:
            alert = self.state.get("alert") or {}
            if not alert.get("message") or alert.get("closed") or (message and message != alert["message"]):
                return whisper("This drop is already over."), None
            if action == "pc-over":
                if not admin:
                    return whisper("Only admins can mark a drop as over."), None
                alert["closed"] = True
                self.put(alert=alert)
                return {"type": 6}, self.close
            if len(alert["items"]) >= MAX_ITEMS:
                return whisper("The list is full. Thanks for helping!"), None
            if sum(i["user"] == user for i in alert["items"]) >= PER_PERSON:
                return whisper(f"You can add up to {PER_PERSON} items for each drop."), None
            if action == "pc-item":
                return {"type": 9, "data": {"custom_id": "pc-item-form", "title": "What's dropping?", "components": [
                    {"type": 1, "components": [{"type": 4, "custom_id": "item", "label": "Product name", "style": 1,
                                                "placeholder": "Elite Trainer Box, $69.99", "max_length": 80, "required": True}]}]}}, None
            if action == "pc-item-form":
                text = " ".join(data["components"][0]["components"][0].get("value", "").split())
                if not text or re.search(r"https?:|www\.|discord\.gg|\.\w{2,}/", text, re.I):
                    return whisper("Please add just the product name, without links."), None
                alert["items"].append({"user": user, "text": text})
                self.put(alert=alert)
                return whisper("Added. Thank you!"), self.refresh
        return whisper("This button is no longer in use."), None

    def report(self, user, admin, trusted, token, now=None):
        now = int(now or time.time())
        with self.lock:
            alert, first = self.state.get("alert") or {}, self.state.get("pending") or {}
            recent = alert and now - alert["at"] < HOLD
            if recent and not (admin and alert.get("closed")):
                if alert.get("closed"):
                    return whisper(f"There was an alert recently, so the next one can go out <t:{alert['at'] + HOLD}:R>. "
                                   "If a new queue is up, please tell an admin."), None
                return whisper("The alert is already out. Thanks for checking!"), None
            waiting = first and now - first["at"] < CONFIRM
            if not trusted:
                if waiting and first["user"] == user:
                    return whisper("Thanks, your report is in. It needs one more member to confirm it."), None
                if not waiting:
                    first = {"user": user, "at": now, "message": None}
                    self.put(pending=first)
                    return self.later(), lambda: self.ask(first, token)
            before = self.state.get("alert")
            people = [user] if trusted or not waiting else [first["user"], user]
            new = {"at": now, "message": None, "items": [], "people": people, "closed": False}
            self.put(alert=new, pending=None)
        return self.later(), lambda: self.post(new, before, first if waiting else None, token)

    def later(self):
        return {"type": 5, "data": {"flags": EPHEMERAL}}

    def tell(self, token, text):
        api("PATCH", f"/webhooks/{self.app}/{token}/messages/@original", {"content": text})

    # Messages
    def ask(self, first, token):
        with self.work:
            try:
                posted = api("POST", self.path, {
                    "content": f"👀 **Possible Pokémon Center queue.** One member reported it <t:{first['at']}:R>.\n"
                               f"Can you see it too? Check <{STORE}>, then press the button to confirm.",
                    "components": row(UP), "allowed_mentions": {"parse": []}})["id"]
            except DiscordError as e:
                log(f"Could not post a drop report: {e}")
                with self.lock:
                    if self.state.get("pending") == first:
                        self.put(pending=None)
                return self.tell(token, "Sorry, that didn't go through. Please try again in a minute.")
            with self.lock:
                still = (self.state.get("pending") or {}).get("at") == first["at"]
                if still:
                    first["message"] = posted
                    self.put(pending=first)
            if not still:  # confirmed while this was being posted
                self.remove(posted)
        log("Drop report waiting for a second member")
        threading.Timer(CONFIRM + 5, self.tidy).start()
        self.tell(token, "Thanks! I've asked other members to confirm it. Once one more does, everyone who signed up gets pinged.")

    def text(self, alert):
        lines = ["🚨 **Pokémon Center Canada queue is up!**", f"➡️ {STORE}", ""]
        if alert["items"]:
            lines += ["**What members are seeing**", *[f"• {plain(i['text'])}" for i in alert["items"]], ""]
        lines += ["Keep the queue page open and don't refresh it. A queue doesn't guarantee stock, so check what's live once you're in.",
                  f"-# Spotted by {' and '.join(f'<@{p}>' for p in alert['people'])} <t:{alert['at']}:R>"]
        return "\n".join(lines)

    def buttons(self):
        return row({"type": 2, "style": 5, "label": "Open Pokémon Center", "url": STORE},
                   {"type": 2, "style": 2, "label": "Add what's dropping", "custom_id": "pc-item"},
                   {"type": 2, "style": 2, "label": "Mark as over (admins)", "custom_id": "pc-over"})

    def post(self, alert, before, first, token):
        role = self.s["drops_role_id"]
        with self.work:
            try:
                posted = api("POST", self.path, {
                    "content": f"<@&{role}>\n{self.text(alert)}", "flags": 4, "components": self.buttons(),
                    "allowed_mentions": {"parse": [], "roles": [role]}})["id"]
            except DiscordError as e:
                log(f"Could not post a drop alert: {e}")
                self.put(alert=before)  # so it can be reported again right away
                return self.tell(token, "Sorry, the alert didn't go out. Please try again in a minute.")
            with self.lock:
                alert["message"] = posted
                self.put(alert=alert)
            if first:
                self.remove(first.get("message"))
        log("Drop alert posted")
        threading.Timer(HOLD + 5, self.tidy).start()
        self.tell(token, "The alert is out. Nice catch!")

    def refresh(self):
        with self.work:
            alert = self.state["alert"]
            if not alert["closed"]:
                api("PATCH", f"{self.path}/{alert['message']}", {
                    "content": f"<@&{self.s['drops_role_id']}>\n{self.text(alert)}", "allowed_mentions": {"parse": []}})

    def close(self):
        """Marks the alert as over and moves the report button back to the bottom."""
        with self.work:
            alert = self.state["alert"]
            items = "".join(f"\n• {plain(i['text'])}" for i in alert["items"])
            try:
                api("PATCH", f"{self.path}/{alert['message']}", {
                    "content": f"⚫ **Pokémon Center queue from <t:{alert['at']}:f> is over.**"
                               + (f"\n**What members saw**{items}" if items else ""),
                    "components": [], "flags": 4, "allowed_mentions": {"parse": []}})
            except DiscordError as e:
                if e.code != 404:  # an admin deleted it
                    raise
            self.panel(move=True)

    def tidy(self, now=None):
        now = now or time.time()
        with self.lock:
            first, alert = self.state.get("pending"), self.state.get("alert")
            expired = first if first and now - first["at"] >= CONFIRM else None
            if expired:
                self.put(pending=None)
            done = bool(alert and alert.get("message") and not alert["closed"] and now - alert["at"] >= HOLD)
            if done:
                alert["closed"] = True
                self.put(alert=alert)
        if expired:
            self.remove(expired.get("message"))
        if done:
            self.close()

    def panel(self, move=False):
        """Posts the report button once, and keeps its wording current after an update."""
        message = {"content": (
            "# 🎯 Pokémon Center drops\n"
            "See a queue on Pokémon Center Canada? Press the button and we'll ping everyone who signed up.\n\n"
            "**How it works**\n"
            "• Reports from streamers and admins go out right away\n"
            "• Other reports need a second member to confirm within 10 minutes\n"
            "• Once an alert is out, anyone can add what's dropping\n\n"
            "**When to watch:** most queues start Monday to Thursday, about 10 AM to 2 PM Eastern (7 AM to 11 AM Pacific). "
            "There's no official schedule, and Canada sometimes opens after the US.\n\n"
            "**Want the ping?** Pick **Pokémon Center drops** in **Channels & Roles**.\n"
            f"-# Please check {STORE} yourself before pressing. False reports can lose access."),
            "flags": 4, "components": row(UP), "allowed_mentions": {"parse": []}}
        old = self.state.get("panel")
        if old and not move:
            try:
                return api("PATCH", f"{self.path}/{old}", message)
            except DiscordError as e:
                if e.code != 404:
                    raise
        posted = api("POST", self.path, message)["id"]
        self.put(panel=posted)
        if old and move:
            self.remove(old)
