"""Small helper for talking to Discord as the bot."""
import json
import os
import time
import urllib.error
import urllib.request

from monitor import DISCORD_AGENT, DISCORD_API


def log(text):
    print(text, flush=True)


class DiscordError(Exception):
    def __init__(self, code, text):
        super().__init__(f"HTTP {code}: {text}")
        self.code = code


def api(method, path, body=None):
    headers = {"Authorization": f"Bot {os.environ['DISCORD_BOT_TOKEN'].strip()}",
               "User-Agent": DISCORD_AGENT, "Content-Type": "application/json"}
    data = json.dumps(body).encode() if body is not None else None
    for attempt in range(5):
        try:
            req = urllib.request.Request(DISCORD_API + path, data, headers, method=method)
            with urllib.request.urlopen(req, timeout=20) as r:
                return json.loads(r.read() or b"null")
        except urllib.error.HTTPError as e:
            if e.code != 429 and e.code < 500:
                raise DiscordError(e.code, e.read().decode(errors="replace")[:300])
            wait = min(float(e.headers.get("Retry-After") or 2 ** attempt), 60)
        except (urllib.error.URLError, TimeoutError):
            wait = 2 ** attempt
        time.sleep(wait)
    raise DiscordError(0, "Discord did not answer")
