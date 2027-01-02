# PokeCanada restock bot

Checks Canadian card shops and posts to Discord when a sealed Pokémon product comes back in stock or is newly listed. It only posts alerts. It never adds to cart or buys.

## 1. Make the Discord webhook

In Discord: **#restock-alerts > Edit Channel > Integrations > Webhooks > New Webhook > Copy Webhook URL**.

Treat that URL like a password: anyone who has it can post in the channel. Never put it in a file you upload. If it leaks, delete the webhook and make a new one.

### New products

A product the bot has not seen before is posted as **New product**, even when it is not in stock yet. When it later comes into stock, it is posted as **Back in stock**. To give new products their own channel, make a second webhook there and save it as `NEW_PRODUCT_WEBHOOK_URL` (`setup.sh` asks for it). Without one, new products go to the restock channel.

## 2A. Try it on GitHub

1. Create a **public** repository and upload everything here, including the `.github` folder. (Public repositories get free Actions minutes. The webhook stays hidden because it is stored as a secret.)
2. Go to **Settings > Secrets and variables > Actions > New repository secret**. Name it `DISCORD_WEBHOOK_URL` and paste the webhook URL.
3. Go to **Actions > Restock check > Run workflow**, tick **Only send a test message**, and run it. A test message should appear in Discord.
4. Run it again without the tick. This first check learns what is in stock now and posts nothing.

It is then scheduled for every 10 minutes, but GitHub can run scheduled jobs late, sometimes by hours. GitHub's terms also limit Actions to work related to the repository's software, so use this to try the bot, not to run it long term.

## 2B. Run it on an always-on computer (recommended)

Works on a spare PC, Raspberry Pi or small server with Python 3.9 or newer.

1. Create a file named `.env` in this folder containing `DISCORD_WEBHOOK_URL=` followed by your webhook URL.
2. Test: `python monitor.py --test`
3. Run: `python monitor.py --loop`

It checks every 10 minutes (`interval_minutes` in `config.json`) for as long as it is running. Turn off the GitHub schedule first (**Actions > Restock check > ... > Disable workflow**) or you will get double alerts.

## 2C. Run it on a Google Cloud server

On a Debian server, open the browser SSH window and run:

```
curl -fsSL https://raw.githubusercontent.com/pokevancouver87-max/pokecanada-restock-bot/main/setup.sh -o setup.sh && sudo bash setup.sh
```

It asks for the webhook URLs (hidden while you paste), sends a test message and starts the bot. The bot restarts itself after a crash or reboot, and picks up changes from this repository every 6 hours. Turn off the GitHub schedule afterwards.

- See what it is doing: `sudo journalctl -u restock-bot -n 40`
- Pick up changes now: `sudo systemctl restart restock-bot`
- Stop it: `sudo systemctl disable --now restock-bot`

## Province channels

`sudo bash /opt/restock-bot/setup-provinces.sh` asks for a Discord bot token, creates two private channels per province and switches the bot over. It is safe to run again, for example after adding shops, and it never deletes channels. The bot needs these server permissions: View Channels, Manage Channels, Manage Roles, Send Messages, Embed Links, Read Message History, Mention Everyone, Create Public and Private Threads, Send Messages in Threads.

## Settings (`config.json`)

| Setting | What it does |
|---|---|
| `shops` | Shops to watch. Works with Shopify shops: open a collection, add `/products.json` to the address, and if you see data, it works. |
| `filters` | A title must contain one `include` word and no `exclude` words. |
| `required_tag` | Optional, per shop. Only watch products with this shop tag. Useful for shops that sell several games. |
| `required_type` | Optional, per shop. Only watch products of this shop product type, such as `Pokemon Sealed`. |
| `match_type` | Optional, per shop. Set to `true` to also look for `include` words in the product type, for shops with short titles. |
| `ping_role_id` | Role to ping, such as `"123456789"`. Leave empty for no pings. |
| `new_product_role_id` | Role to ping for new products. Leave empty to use `ping_role_id`. |
| `province` | Per shop, such as `"ON"` or a list. Decides which province channels its alerts go to. Leave out for BC. |
| `mixed_games` | Optional, per shop. Set to `true` to skip other card games in a shared "sealed" collection. |
| `seconds_between_requests` | Pause between shop requests. Shopify blocks the server for a while if this is too fast. |
| `max_price` | No alerts for products above this price in CAD. Use `0` for no limit. |
| `cooldown_minutes` | Minimum time between alerts for the same product. |
| `max_alerts_per_run` | Limit per check. Extra alerts wait for the next one. |

Preview without posting: `python monitor.py --dry-run`

Check each shop's terms, or ask them first, and keep the interval at 5 minutes or more.

## Whatnot live alerts
`live.py` posts in #live-now when a member with the Streamer role goes live on Whatnot, and gives them the Live Now role until the show ends. Set it up with `sudo bash /opt/restock-bot/setup-live.sh`. Streamers run `/connect` once and add their private link in Whatnot under Seller Hub > Seller API > Webhooks. No keys or passwords are shared. Status: `sudo journalctl -u restock-live -n 40`.

## Streamer applications
`apply.py` adds an Apply button in #become-a-streamer with a short form. Answers go to #admin-chat, where admins press Approve or Decline. Only who applied, when, and the outcome is stored. It runs inside the live alerts service, and the bot role must sit above Streamer.

## Manitoba TCG
`manitobatcg.py` reads manitobatcg.com, which is not a Shopify store. It uses only the sitemap and product pages that their robots.txt allows, opens changed pages only, and keeps its notes in `manitobatcg.json` next to the state file. The first 10 or so passes are silent while it learns the starting list in `manitobatcg-pages.txt`.

## Pokemon Center drops
`drops.py` lets members report a queue with a button in #pokemon-center-drops. Streamer and admin reports go out straight away, and others need a second member within 10 minutes. It never opens the Pokemon Center website, because their terms do not allow bots. It runs inside the live alerts service.
