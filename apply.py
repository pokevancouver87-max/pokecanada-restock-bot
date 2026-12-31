"""Verified Streamer applications: a button, a short form, and Approve or Decline for admins.

live.py passes Discord's button presses and form replies here. Answers are only posted to the
admin channel; the state file keeps just who applied, when, and the outcome.
"""
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from discord_api import DiscordError, api, log
from monitor import load_json, save_json

EPHEMERAL = 64
ADMINISTRATOR = 1 << 3
WAIT = 30 * 86400          # after a decline
PENDING = 14 * 86400       # an unanswered application stops blocking a new one after this
QUESTIONS = [  # id, label (45 characters at most), hint, longest answer, required, paragraph
    ("whatnot", "What's your Whatnot username?", "pokevancouver", 100, True, False),
    ("province", "Which province or territory are you in?", "British Columbia", 60, True, False),
    ("stream", "What do you stream?", "Breaks, singles, slabs, sealed...", 300, True, True),
    ("often", "How often do you go live?", "Twice a week", 100, True, False),
    ("more", "Anything else?", "Other links, or a bit about you", 600, False, True),
]
WHATNOT_NAME = re.compile(r"(?:https?://)?(?:www\.)?(?:whatnot\.com/user/)?@?([A-Za-z0-9_.-]{2,40})/?")


def whisper(text):
    return {"type": 4, "data": {"content": text, "flags": EPHEMERAL, "allowed_mentions": {"parse": []}}}


def plain(text):
    """Shows an answer exactly as typed, so nobody can hide a link behind other words."""
    return re.sub(r"([\\\[\]*_`~|>#])", r"\\\1", text)[:1024]


def form():
    return {"type": 9, "data": {"custom_id": "apply-form", "title": "Verified Streamer application", "components": [
        {"type": 1, "components": [{"type": 4, "custom_id": key, "label": label, "placeholder": hint, "max_length": longest,
                                    "required": required, "style": 2 if paragraph else 1}]}
        for key, label, hint, longest, required, paragraph in QUESTIONS]}}


class Applications:
    def __init__(self, settings, guild, app_id, state_file):
        self.s, self.guild, self.app, self.file = settings, guild, app_id, Path(state_file)
        self.lock = threading.RLock()  # held only briefly, so web replies stay fast
        self.state = load_json(self.file) if self.file.exists() else {}
        self.state.setdefault("people", {})

    def mark(self, user, status):
        with self.lock:
            if status:
                self.state["people"][user] = {"status": status, "at": int(time.time())}
            else:
                self.state["people"].pop(user, None)
            save_json(self.file, self.state)

    def blocked(self, member, user):
        """Why this member can't apply right now, or None."""
        if self.s["streamer_role_id"] in member.get("roles", []):
            return f"You're already a streamer here. Head to <#{self.s['lounge_channel_id']}> to set up your live alerts."
        with self.lock:
            last = self.state["people"].get(user)
        age = time.time() - last["at"] if last else 0
        if last and last["status"] in ("pending", "deciding") and age < PENDING:
            return "We already have your application. An admin will get back to you soon."
        if last and last["status"] == "declined" and age < WAIT:
            return f"You can apply again <t:{last['at'] + WAIT}:D>."

    def handle(self, body):
        """Returns Discord's answer straight away, plus the slower work to do afterwards (or None)."""
        member, data = body.get("member") or {}, body.get("data") or {}
        user, action = (member.get("user") or {}).get("id"), data.get("custom_id", "")
        if body.get("guild_id") != self.guild or not user:
            return whisper("Please use this in the PokeCanada server."), None
        if action in ("apply", "apply-form"):
            with self.lock:
                reason = self.blocked(member, user)
                if reason:
                    return whisper(reason), None
                if action == "apply":
                    return form(), None
                self.mark(user, "pending")
            answers = {c["custom_id"]: (c.get("value") or "").strip()
                       for row in data.get("components", []) for c in row.get("components", [])}
            return {"type": 5, "data": {"flags": EPHEMERAL}}, lambda: self.submit(user, answers, body["token"])
        choice = re.fullmatch(r"(approve|decline):(\d+)", action)
        if not choice:
            return whisper("This button is no longer in use."), None
        admin = self.s["admin_role_id"] in member.get("roles", []) or int(member.get("permissions") or 0) & ADMINISTRATOR
        if not admin or body.get("channel_id") != self.s["admin_channel_id"]:
            return whisper("Only admins can do this."), None
        with self.lock:
            last = self.state["people"].get(choice[2]) or {}
            interrupted = last.get("status") == "deciding" and time.time() - last["at"] > 300  # the bot restarted midway
            if last.get("status") != "pending" and not interrupted:
                return whisper("This application has already been handled."), None
            self.mark(choice[2], "deciding")
        return {"type": 6}, lambda: self.decide(choice[1], choice[2], user, body)

    def hook(self, token):
        return f"/webhooks/{self.app}/{token}"

    def submit(self, user, answers, token):
        fields = [{"name": label, "value": plain(answers[key])} for key, label, *_ in QUESTIONS if answers.get(key)]
        admins = self.s["admin_role_id"]
        name = WHATNOT_NAME.fullmatch(answers.get("whatnot", ""))
        if name:
            fields.insert(1, {"name": "Whatnot profile", "value": f"https://www.whatnot.com/user/{name[1]}"})
        try:
            api("POST", f"/channels/{self.s['admin_channel_id']}/messages", {
                "content": f"<@&{admins}> 🎥 **New streamer application** from <@{user}>\nCheck their past shows and reviews before approving.",
                "embeds": [{"color": 0xE03131, "fields": fields, "timestamp": datetime.now(timezone.utc).isoformat()}],
                "allowed_mentions": {"parse": [], "roles": [admins]},
                "components": [{"type": 1, "components": [
                    {"type": 2, "style": 3, "label": "Approve", "custom_id": f"approve:{user}"},
                    {"type": 2, "style": 4, "label": "Decline", "custom_id": f"decline:{user}"}]}]})
            text = "Thanks! Your application is in, and we aim to reply within 3 days. Keep your direct messages open so we can reach you."
            log("Streamer application received")
        except DiscordError as e:
            self.mark(user, None)
            log(f"Could not post a streamer application: {e}")
            text = "Sorry, your application didn't go through. Please try again in a few minutes, or message an admin."
        api("PATCH", f"{self.hook(token)}/messages/@original", {"content": text})

    def decide(self, choice, user, admin, body):
        hook, left = self.hook(body["token"]), False
        if choice == "approve":
            try:
                api("PUT", f"/guilds/{self.guild}/members/{user}/roles/{self.s['streamer_role_id']}")
            except DiscordError as e:
                left = e.code == 404
                if not left:
                    self.mark(user, "pending")
                    log(f"Could not give the Streamer role: {e}")
                    why = "My role needs to be above Streamer in Server Settings > Roles." if e.code == 403 else "Please try again."
                    api("POST", hook, {"content": f"I couldn't give <@{user}> the Streamer role. {why}",
                                       "flags": EPHEMERAL, "allowed_mentions": {"parse": []}})
                    return
            text = (f"You're in! 🎉 Head to <#{self.s['lounge_channel_id']}> in PokeCanada Community and follow the pinned guide "
                    "to turn on your live alerts.")
        else:
            text = ("Thanks for applying to stream with PokeCanada Community! We can't add you as a streamer right now, "
                    "but you're welcome to apply again in 30 days.")
        self.mark(user, None if left else "approved" if choice == "approve" else "declined")
        note = "They have left the server." if left else self.tell(user, text)
        done = "✅ Approved" if choice == "approve" else "❌ Declined"
        api("PATCH", f"{hook}/messages/@original", {
            "content": f"{'⚠️ Not approved' if left else done} by <@{admin}>: streamer application from <@{user}>\n{note}",
            "components": [], "allowed_mentions": {"parse": []}})
        log(f"Streamer application {choice}d")

    def tell(self, user, text):
        try:
            chat = api("POST", "/users/@me/channels", {"recipient_id": user})["id"]
            api("POST", f"/channels/{chat}/messages", {"content": text})
            return "I sent them a message."
        except DiscordError:
            return "⚠️ Their direct messages are off, so please let them know."

    def panel(self):
        """Posts the Apply message once, and keeps its wording current after an update."""
        path = f"/channels/{self.s['apply_channel_id']}/messages"
        message = {"content": (
            "# 🎥 Become a Verified Streamer\n"
            "Do you stream Pokémon TCG in Canada? Apply to join our streamer team.\n\n"
            "**What you get**\n"
            f"• Automatic alerts in <#{self.s['channel_id']}> when you go live on Whatnot\n"
            "• The Streamer role\n"
            "• A private area to chat, plan collabs and share tips\n\n"
            "**What we ask**\n"
            "• You're based in Canada\n"
            "• You stream Pokémon TCG on Whatnot\n"
            "• You ship what you sell and treat buyers fairly\n"
            "• You follow our server rules\n\n"
            "Press **Apply** below. Only our admins see your answers, and we aim to reply within 3 days."),
            "allowed_mentions": {"parse": []},
            "components": [{"type": 1, "components": [{"type": 2, "style": 1, "label": "Apply", "custom_id": "apply"}]}]}
        if self.state.get("panel"):
            try:
                return api("PATCH", f"{path}/{self.state['panel']}", message)
            except DiscordError as e:
                if e.code != 404:
                    raise
        posted = api("POST", path, message)["id"]
        with self.lock:
            self.state["panel"] = posted
            save_json(self.file, self.state)
