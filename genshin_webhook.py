#!/usr/bin/env python3
"""
Genshin Impact -> Discord webhook.

Posts NEW redeem codes and NEW official HoYoLAB announcements/events to a
Discord channel. Standard library only (Python 3.8+), no pip install needed.

Sources
  Codes : https://hoyo-codes.seria.moe  (community-maintained, only status "OK")
  News  : HoYoLAB official Genshin feed (notices + events)

Usage
  export DISCORD_WEBHOOK_URL="https://discord.com/api/webhooks/ID/TOKEN"
  python3 genshin_webhook.py --test        # send a test message
  python3 genshin_webhook.py --dry-run     # print what would be posted
  python3 genshin_webhook.py               # run forever, poll every 10 min
  python3 genshin_webhook.py --once        # check once and exit (cron / CI)

Optional environment variables
  DISCORD_ROLE_ID    role to @mention when something new is posted
  POLL_INTERVAL      seconds between checks in loop mode (default 600)
  NEWS_TYPES         HoYoLAB feed types, comma separated: 1=Notices,
                     2=Events, 3=Info (default "1,2")
  STATE_FILE         where seen items are remembered (default ./state.json)
  FACEBOOK_PAGE      Facebook page name to follow (default "GenshinImpact")
  FACEBOOK_RSS_URL   optional RSS/Atom feed of the page (e.g. from an RSS
                     bridge). Recommended: much more reliable than scraping.
                     If unset, the public page is scraped (best effort, and
                     Facebook may block it).
"""

import argparse
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone

CODES_URL = "https://hoyo-codes.seria.moe/codes?game=genshin"
NEWS_URL = (
    "https://bbs-api-os.hoyolab.com/community/post/wapi/getNewsList"
    "?gids=2&page_size={size}&type={type}"
)
REDEEM_URL = "https://genshin.hoyoverse.com/en/gift?code={code}"
ARTICLE_URL = "https://www.hoyolab.com/article/{post_id}"
FB_SCRAPE_URL = "https://mbasic.facebook.com/{page}?v=timeline"
FB_POST_URL = "https://www.facebook.com/{page}/posts/{post_id}"
FACEBOOK_BLUE = 0x1877F2

# Discord rejects the default Python user agent, so send a normal one.
USER_AGENT = "Mozilla/5.0 (compatible; GenshinDiscordWebhook/1.0)"
GENSHIN_BLUE = 0x5AA9E6
GENSHIN_GOLD = 0xF5C242
MAX_SEEN = 500  # how many news IDs to remember


# --------------------------------------------------------------------------
# HTTP helpers
# --------------------------------------------------------------------------
def http_json(url, payload=None, timeout=20):
    """GET (or POST when payload is given) and return (status, parsed_json)."""
    data = None
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8")
            return resp.status, (json.loads(body) if body.strip() else {})
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")
        try:
            return e.code, json.loads(body)
        except ValueError:
            return e.code, {"raw": body}


def post_to_discord(webhook_url, message, dry_run=False):
    """Send one webhook message. Retries on rate limit. Returns True on success."""
    if dry_run:
        print(json.dumps(message, indent=2, ensure_ascii=False))
        return True
    for _ in range(4):
        try:
            status, body = http_json(webhook_url, payload=message)
        except (urllib.error.URLError, TimeoutError) as e:
            print(f"[discord] network error: {e}", file=sys.stderr)
            time.sleep(3)
            continue
        if status in (200, 204):
            return True
        if status == 429:
            wait = float(body.get("retry_after", 2)) + 0.5
            print(f"[discord] rate limited, waiting {wait:.1f}s", file=sys.stderr)
            time.sleep(wait)
            continue
        print(f"[discord] HTTP {status}: {body}", file=sys.stderr)
        return False
    return False


# --------------------------------------------------------------------------
# State (what we've already posted)
# --------------------------------------------------------------------------
def load_state(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            s = json.load(f)
        return {
            "initialized": bool(s.get("initialized")),
            "codes": list(s.get("codes", [])),
            "posts": list(s.get("posts", [])),
            "fb": list(s.get("fb", [])),
        }
    except (FileNotFoundError, ValueError):
        return {"initialized": False, "codes": [], "posts": [], "fb": []}


def save_state(path, state):
    state["posts"] = state["posts"][-MAX_SEEN:]
    state["fb"] = state["fb"][-MAX_SEEN:]
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)
    os.replace(tmp, path)  # atomic, so a crash can't corrupt the file


# --------------------------------------------------------------------------
# Fetching
# --------------------------------------------------------------------------
def fetch_codes():
    """Return list of active codes: [{code, rewards:[str]}]"""
    status, data = http_json(CODES_URL)
    if status != 200:
        raise RuntimeError(f"codes API returned HTTP {status}")
    out = []
    for c in data.get("codes", []):
        if c.get("status", "OK") != "OK":
            continue
        code = (c.get("code") or "").strip().upper()
        if not code:
            continue
        rewards = []
        for part in (c.get("rewards") or "").split(";"):
            part = part.strip()
            if not part:
                continue
            name, _, qty = part.rpartition("*")
            rewards.append(f"{name.strip()} ×{qty.strip()}" if name else part)
        out.append({"code": code, "rewards": rewards})
    return out


def clean_html(raw, limit=300):
    text = re.sub(r"<(br|/p|/div|/li)\s*/?>", "\n", raw or "", flags=re.I)
    text = re.sub(r"<[^>]+>", "", text)
    text = html.unescape(text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n", text).strip()
    if len(text) > limit:
        text = text[:limit].rsplit(" ", 1)[0] + "…"
    return text


def fetch_news(types):
    """Return list of posts, newest first: [{id, title, summary, image, ts}]"""
    seen_ids, posts = set(), []
    for t in types:
        status, data = http_json(NEWS_URL.format(size=15, type=t))
        if status != 200 or data.get("retcode") != 0:
            raise RuntimeError(
                f"HoYoLAB type={t} failed: HTTP {status} retcode={data.get('retcode')}"
            )
        for item in (data.get("data") or {}).get("list", []):
            post = item.get("post", {})
            pid = str(post.get("post_id", ""))
            if not pid or pid in seen_ids:
                continue
            seen_ids.add(pid)
            image = post.get("cover") or (item.get("cover") or {}).get("url") or ""
            if not image and item.get("image_list"):
                image = item["image_list"][0].get("url", "")
            posts.append(
                {
                    "id": pid,
                    "title": post.get("subject", "(untitled)"),
                    "summary": clean_html(post.get("content", "")),
                    "image": image,
                    "ts": int(post.get("created_at", 0) or 0),
                }
            )
    posts.sort(key=lambda p: p["ts"], reverse=True)
    return posts


def http_text(url, timeout=20):
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36",
            "Accept-Language": "en-US,en;q=0.9",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", "replace")


def _fb_from_rss(feed_url, page):
    """Parse an RSS 2.0 or Atom feed into post dicts."""
    root = ET.fromstring(http_text(feed_url).encode("utf-8"))
    posts = []
    for el in root.iter():
        tag = el.tag.split("}")[-1]
        if tag not in ("item", "entry"):
            continue
        f = {c.tag.split("}")[-1]: c for c in el}
        link = (f["link"].text or f["link"].get("href") or "") if "link" in f else ""
        guid = (f["guid"].text if "guid" in f else None) or (
            f["id"].text if "id" in f else None
        )
        pid = (guid or link).strip()
        if not pid:
            continue
        body = ""
        for k in ("description", "summary", "content", "encoded"):
            if k in f and f[k].text:
                body = f[k].text
                break
        title = (f["title"].text if "title" in f else "") or ""
        ts = 0
        for k in ("pubDate", "published", "updated"):
            if k in f and f[k].text:
                try:
                    from email.utils import parsedate_to_datetime

                    ts = int(parsedate_to_datetime(f[k].text).timestamp())
                except (TypeError, ValueError):
                    try:
                        ts = int(
                            datetime.fromisoformat(
                                f[k].text.replace("Z", "+00:00")
                            ).timestamp()
                        )
                    except ValueError:
                        pass
                break
        img = re.search(r'<img[^>]+src="([^"]+)"', html.unescape(body))
        posts.append(
            {
                "id": pid,
                "title": clean_html(title, 200) or "New Facebook post",
                "summary": clean_html(body),
                "image": img.group(1) if img else "",
                "url": link.strip()
                or FB_POST_URL.format(page=page, post_id=pid),
                "ts": ts,
            }
        )
    posts.sort(key=lambda p: p["ts"], reverse=True)
    return posts


def _fb_from_scrape(page):
    """Best-effort scrape of the public page. Facebook may block this."""
    text = http_text(FB_SCRAPE_URL.format(page=page))
    if "login" in text[:3000].lower() and "story_fbid" not in text:
        raise RuntimeError("Facebook asked for a login (scraping blocked)")
    pat = re.compile(r"(?:story_fbid=|/posts/)(pfbid\w+|\d+)")
    hits = [(m.start(), m.group(1)) for m in pat.finditer(text)]
    posts, seen = [], set()
    for i, (pos, pid) in enumerate(hits):
        if pid in seen:
            continue
        seen.add(pid)
        end = hits[i + 1][0] if i + 1 < len(hits) else pos + 4000
        tag_start = text.rfind("<", 0, pos)
        chunk = text[max(0, pos - 3000) : max(tag_start, 0)]  # body precedes its link
        summary = clean_html(chunk[-3000:], 300)
        posts.append(
            {
                "id": pid,
                "title": "New post on the Genshin Impact Facebook page",
                "summary": summary,
                "image": "",
                "url": FB_POST_URL.format(page=page, post_id=pid),
                "ts": 0,
            }
        )
    if not posts:
        raise RuntimeError("no posts found on the Facebook page (layout changed?)")
    return posts


def fetch_facebook(page, rss_url):
    """Return Facebook posts, newest first: [{id,title,summary,image,url,ts}]"""
    return _fb_from_rss(rss_url, page) if rss_url else _fb_from_scrape(page)


# --------------------------------------------------------------------------
# Discord message builders
# --------------------------------------------------------------------------
def codes_message(new_codes, role_id):
    fields = []
    for c in new_codes[:25]:  # Discord limit: 25 fields per embed
        rewards = ", ".join(c["rewards"]) or "Rewards unknown"
        fields.append(
            {
                "name": f"`{c['code']}`",
                "value": f"{rewards}\n[Redeem]({REDEEM_URL.format(code=c['code'])})",
                "inline": False,
            }
        )
    embed = {
        "title": f"🎁 {len(new_codes)} new Genshin Impact code"
        + ("s" if len(new_codes) != 1 else ""),
        "description": "Redeem in-game (Paimon menu → Settings → Account → "
        "Redeem Code) or with the links below. Codes expire, so be quick!",
        "color": GENSHIN_GOLD,
        "fields": fields,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    return with_ping({"embeds": [embed]}, role_id)


def news_message(post, role_id):
    embed = {
        "title": post["title"][:256],
        "url": ARTICLE_URL.format(post_id=post["id"]),
        "description": post["summary"],
        "color": GENSHIN_BLUE,
        "footer": {"text": "Genshin Impact • HoYoLAB"},
    }
    if post["ts"]:
        embed["timestamp"] = datetime.fromtimestamp(
            post["ts"], timezone.utc
        ).isoformat()
    if post["image"]:
        embed["image"] = {"url": post["image"]}
    return with_ping({"embeds": [embed]}, role_id)


def facebook_message(post, role_id):
    embed = {
        "title": post["title"][:256],
        "url": post["url"],
        "description": post["summary"],
        "color": FACEBOOK_BLUE,
        "footer": {"text": "Genshin Impact • Facebook"},
    }
    if post["ts"]:
        embed["timestamp"] = datetime.fromtimestamp(
            post["ts"], timezone.utc
        ).isoformat()
    if post["image"]:
        embed["image"] = {"url": post["image"]}
    return with_ping({"embeds": [embed]}, role_id)


def with_ping(message, role_id):
    if role_id:
        message["content"] = f"<@&{role_id}>"
        message["allowed_mentions"] = {"roles": [role_id]}
    else:
        message["allowed_mentions"] = {"parse": []}
    return message


# --------------------------------------------------------------------------
# One check cycle
# --------------------------------------------------------------------------
def run_cycle(cfg, state):
    first_run = not state["initialized"]
    announce = cfg["announce_existing"] or not first_run

    # ---- codes ----
    if cfg["codes"]:
        try:
            active = fetch_codes()
            new = [c for c in active if c["code"] not in state["codes"]]
            if new and announce:
                if post_to_discord(
                    cfg["webhook"], codes_message(new, cfg["role"]), cfg["dry_run"]
                ):
                    state["codes"].extend(c["code"] for c in new)
                    print(f"[codes] posted {len(new)} new")
            elif new:
                state["codes"].extend(c["code"] for c in new)
                print(f"[codes] first run: remembered {len(new)} existing (not posted)")
            else:
                print("[codes] nothing new")
        except Exception as e:  # keep news working if codes fail
            print(f"[codes] error: {e}", file=sys.stderr)

    # ---- news ----
    if cfg["news"]:
        try:
            posts = fetch_news(cfg["news_types"])
            new = [p for p in posts if p["id"] not in state["posts"]]
            if new and announce:
                posted = 0
                for p in reversed(new):  # oldest first so channel reads in order
                    if post_to_discord(
                        cfg["webhook"], news_message(p, cfg["role"]), cfg["dry_run"]
                    ):
                        state["posts"].append(p["id"])
                        posted += 1
                        time.sleep(1.2)  # stay well under webhook rate limits
                print(f"[news] posted {posted} new")
            elif new:
                state["posts"].extend(p["id"] for p in reversed(new))
                print(f"[news] first run: remembered {len(new)} existing (not posted)")
            else:
                print("[news] nothing new")
        except Exception as e:
            print(f"[news] error: {e}", file=sys.stderr)

    # ---- facebook ----
    if cfg["facebook"]:
        try:
            posts = fetch_facebook(cfg["fb_page"], cfg["fb_rss"])
            new = [p for p in posts if p["id"] not in state["fb"]]
            if new and announce:
                posted = 0
                for p in reversed(new):
                    if post_to_discord(
                        cfg["webhook"], facebook_message(p, cfg["role"]), cfg["dry_run"]
                    ):
                        state["fb"].append(p["id"])
                        posted += 1
                        time.sleep(1.2)
                print(f"[facebook] posted {posted} new")
            elif new:
                state["fb"].extend(p["id"] for p in reversed(new))
                print(f"[facebook] first run: remembered {len(new)} existing (not posted)")
            else:
                print("[facebook] nothing new")
        except Exception as e:  # never let Facebook break codes/news
            print(f"[facebook] error: {e}", file=sys.stderr)

    if not cfg["dry_run"]:
        state["initialized"] = True
        save_state(cfg["state_file"], state)


# --------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser(description="Genshin codes & news -> Discord")
    ap.add_argument("--once", action="store_true", help="check once and exit")
    ap.add_argument("--dry-run", action="store_true", help="print, don't post or save")
    ap.add_argument("--test", action="store_true", help="send a test message and exit")
    ap.add_argument(
        "--announce-existing",
        action="store_true",
        help="on the very first run, post what's currently available "
        "(default: remember it silently so the channel isn't flooded)",
    )
    ap.add_argument("--no-codes", action="store_true")
    ap.add_argument("--no-news", action="store_true")
    ap.add_argument("--no-facebook", action="store_true")
    args = ap.parse_args()

    webhook = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
    if not webhook and not args.dry_run:
        sys.exit("Set DISCORD_WEBHOOK_URL first (see the top of this file).")

    cfg = {
        "webhook": webhook,
        "role": os.environ.get("DISCORD_ROLE_ID", "").strip(),
        "state_file": os.environ.get("STATE_FILE", "state.json"),
        "interval": int(os.environ.get("POLL_INTERVAL", "600")),
        "news_types": [
            t.strip() for t in os.environ.get("NEWS_TYPES", "1,2").split(",") if t.strip()
        ],
        "codes": not args.no_codes,
        "news": not args.no_news,
        "facebook": not args.no_facebook,
        "fb_page": os.environ.get("FACEBOOK_PAGE", "GenshinImpact").strip(),
        "fb_rss": os.environ.get("FACEBOOK_RSS_URL", "").strip(),
        "dry_run": args.dry_run,
        "announce_existing": args.announce_existing,
    }

    if args.test:
        msg = with_ping(
            {
                "embeds": [
                    {
                        "title": "✅ Genshin webhook is connected",
                        "description": "New codes and official news will show up here.",
                        "color": GENSHIN_BLUE,
                    }
                ]
            },
            cfg["role"],
        )
        ok = post_to_discord(webhook, msg, args.dry_run)
        sys.exit(0 if ok else 1)

    state = load_state(cfg["state_file"])
    if args.once or args.dry_run:
        run_cycle(cfg, state)
        return

    print(f"Running. Checking every {cfg['interval']}s. Ctrl+C to stop.")
    while True:
        run_cycle(cfg, state)
        time.sleep(cfg["interval"])


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
