import argparse
import calendar
import os
import re
import html
import time
import json
import hashlib
import requests
import feedparser
from urllib.parse import urlparse

# --- CONFIGURATION & SECRETS ---
BOT_TOKEN = os.environ.get("BOT_TOKEN")
CHANNEL_ID = os.environ.get("CHANNEL_ID")
EARNKARO_TOKEN = os.environ.get("EARNKARO_TOKEN")
FIREBASE_URL = os.environ.get("FIREBASE_URL")
FIREBASE_SECRET = os.environ.get("FIREBASE_SECRET")
REDDIT_CLIENT_ID = os.environ.get("REDDIT_CLIENT_ID")
REDDIT_CLIENT_SECRET = os.environ.get("REDDIT_CLIENT_SECRET")
REDDIT_REFRESH_TOKEN = os.environ.get("REDDIT_REFRESH_TOKEN")
REDDIT_USER_AGENT = os.environ.get("REDDIT_USER_AGENT")
_reddit_token = None

SUBREDDITS = ["dealsforindia"]
MAX_POST_AGE = 7200
MAX_POSTS_PER_SUBREDDIT = 5
REDDIT_TIMEOUT = 10
TELEGRAM_TIMEOUT = 10

HEADERS = {
    "User-Agent": "Python:DealsForIndiaTracker:v2.1 (by Deals For India)"
}

# --- FIREBASE GLOBAL MEMORY ---
class SourceError(Exception):
    pass


class RedditRateLimited(SourceError):
    pass


def _get_url_hash(url):
    return hashlib.md5(url.encode("utf-8")).hexdigest()


def _firebase(method, path, payload=None):
    if not FIREBASE_URL or not FIREBASE_SECRET:
        raise SourceError("Firebase settings are missing")
    endpoint = f"{FIREBASE_URL.rstrip('/')}/{path}.json"
    options = {"params": {"auth": FIREBASE_SECRET}, "timeout": 5}
    try:
        if method == "get":
            response = requests.get(endpoint, **options)
        else:
            response = requests.put(endpoint, json=payload, **options)
        if not 200 <= response.status_code < 300:
            raise SourceError(f"Firebase {method} HTTP {response.status_code}")
        return response.json() if method == "get" else None
    except (requests.RequestException, ValueError) as error:
        raise SourceError(f"Firebase {method} {type(error).__name__}") from None


def is_duplicate_url(url):
    data = _firebase("get", f"seen_deals/{_get_url_hash(url)}")
    if data is None:
        return False
    if not isinstance(data, dict) or not isinstance(data.get("timestamp"), (int, float)):
        raise SourceError("Firebase returned an invalid deal timestamp")
    return time.time() - data["timestamp"] < 48 * 60 * 60


def save_seen_deal(url):
    _firebase("put", f"seen_deals/{_get_url_hash(url)}", {"url": url, "timestamp": time.time()})


def get_last_post(subreddit):
    data = _firebase("get", f"last_posts/{subreddit}")
    if data is None:
        return None
    if not isinstance(data, dict) or not isinstance(data.get("last_id"), str):
        raise SourceError("Firebase returned an invalid checkpoint")
    return data["last_id"]


def set_last_post(subreddit, post_id):
    _firebase("put", f"last_posts/{subreddit}", {"last_id": post_id})

# --- PARSING HELPERS ---
def extract_product_links(content):
    if not content: return []
    urls = re.findall(r'(https?://[^\s"<\]\)]+)', content)
    valid_links = []
    skip_domains = ["reddit.com", "preview.redd.it", "redd.it"]
    for url in urls:
        if any(skip in url for skip in skip_domains): continue
        if re.search(r'\.(jpg|jpeg|png|gif|webp)(\?|$)', url, re.IGNORECASE): continue
        valid_links.append(url)
    return list(dict.fromkeys(valid_links))

def clean_html_text(raw_html):
    if not raw_html: return ""
    cleanr = re.compile('<.*?>')
    cleantext = re.sub(cleanr, '', raw_html)
    return html.unescape(cleantext).strip().split("submitted by")[0].strip()

# --- APPROVED REDDIT DATA API ---
def _reddit_json(response, operation):
    print(f"[REDDIT] {operation}: HTTP {response.status_code}")
    if response.status_code != 200:
        if response.status_code == 429:
            raise RedditRateLimited("Reddit rate limited requests; stopped until the next run")
        raise SourceError(f"Reddit {operation} HTTP {response.status_code}")
    try:
        return response.json()
    except ValueError:
        raise SourceError(f"Reddit {operation}: invalid JSON") from None


def _reddit_get(path, params):
    global _reddit_token
    if not all([REDDIT_CLIENT_ID, REDDIT_CLIENT_SECRET, REDDIT_USER_AGENT]):
        raise SourceError("Approved Reddit app credentials and user agent are required; RSS is retired")
    headers = {"User-Agent": REDDIT_USER_AGENT}
    try:
        if _reddit_token is None:
            data = {"grant_type": "client_credentials"}
            if REDDIT_REFRESH_TOKEN:
                data = {"grant_type": "refresh_token", "refresh_token": REDDIT_REFRESH_TOKEN}
            token_response = requests.post(
                "https://www.reddit.com/api/v1/access_token", auth=(REDDIT_CLIENT_ID, REDDIT_CLIENT_SECRET),
                data=data, headers=headers, timeout=REDDIT_TIMEOUT, allow_redirects=False
            )
            token_body = _reddit_json(token_response, "OAuth token")
            if not isinstance(token_body, dict) or not token_body.get("access_token"):
                raise SourceError("Reddit did not grant an access token; check approved app settings")
            _reddit_token = token_body["access_token"]
        response = requests.get(
            f"https://oauth.reddit.com{path}", headers=dict(headers, Authorization=f"Bearer {_reddit_token}"),
            params=params, timeout=REDDIT_TIMEOUT, allow_redirects=False
        )
        return _reddit_json(response, path)
    except requests.RequestException as error:
        raise SourceError(f"Reddit {type(error).__name__}") from None


def get_link_from_comments(subreddit, post_id):
    data = _reddit_get(f"/r/{subreddit.lower()}/comments/{post_id}", {"limit": 10, "sort": "top"})
    try:
        for child in data[1]["data"]["children"]:
            body = child.get("data", {}).get("body", "")
            if isinstance(body, str):
                links = extract_product_links(body)
                if links:
                    return links
    except (IndexError, KeyError, TypeError, AttributeError):
        raise SourceError("Reddit returned an invalid comments listing") from None
    return []

# --- RESOLVE SHORT URLS ---
def resolve_url(url):
    """Follow redirects to get the final URL so we can detect the real domain."""
    try:
        r = requests.head(url, headers=HEADERS, allow_redirects=True, timeout=6)
        final = r.url
        print(f"[RESOLVE] {url[:60]} -> {final[:80]}")
        return final
    except Exception as e:
        print(f"[RESOLVE ERROR] {type(e).__name__}")
        return url

# --- EARNKARO ---
def get_earnkaro_link(deal_url):
    if not EARNKARO_TOKEN or not deal_url:
        print(f"[EARNKARO SKIP] No token or URL")
        return deal_url

    # All known short link domains + full domains
    supported = [
        # Amazon
        "amazon", "amzn.to", "amzn.in", "amzn.eu",
        # Flipkart
        "flipkart", "fkrt.it", "fkrt.to",
        # Myntra — including short link domain myntr.in
        "myntra", "myntr.in",
        # Others
        "ajio", "meesho", "nykaa", "snapdeal",
        "croma", "tatacliq", "vijaysales",
        "jiomart", "bigbasket", "reliancedigital",
        "boat-lifestyle", "oneplus"
    ]

    # Check original URL first
    url_to_use = deal_url
    if not any(s in deal_url.lower() for s in supported):
        # Try resolving short URL to real domain
        resolved = resolve_url(deal_url)
        if any(s in resolved.lower() for s in supported):
            url_to_use = resolved
            print(f"[EARNKARO] Using resolved URL: {url_to_use[:80]}")
        else:
            print(f"[EARNKARO SKIP] Unsupported domain: {deal_url[:80]}")
            return deal_url

    try:
        api_url = "https://ekaro-api.affiliaters.in/api/converter/public"
        headers = {"Authorization": f"Bearer {EARNKARO_TOKEN}", "Content-Type": "application/json"}
        payload = json.dumps({"deal": url_to_use, "convert_option": "convert_only"})
        r = requests.post(api_url, headers=headers, data=payload, timeout=8)

        print(f"[EARNKARO] HTTP {r.status_code}")

        if r.status_code == 200:
            resp = r.json()
            if resp.get("success") == 1:
                converted_text = resp.get("data", "")
                urls = re.findall(r'(https?://[^\s"<\]\)]+)', str(converted_text))
                if urls:
                    print(f"[EARNKARO] Converted successfully: {urls[0]}")
                    return urls[0]
                else:
                    print("[EARNKARO] No URL found in response")
            else:
                print("[EARNKARO REJECTED] Conversion rejected")
        elif r.status_code == 429:
            print("[EARNKARO] Rate limited — skipping conversion")
        else:
            print(f"[EARNKARO API DOWN] HTTP {r.status_code}")
    except Exception as e:
        print(f"[EARNKARO ERROR] {type(e).__name__}")
    return deal_url

def _telegram_request(method, data):
    """Return (accepted, explicit_bad_request); never retry an ambiguous send inline."""
    try:
        response = requests.post(
            f"https://api.telegram.org/bot{BOT_TOKEN}/{method}", data=data, timeout=TELEGRAM_TIMEOUT
        )
        payload = response.json()
        ok = isinstance(payload, dict) and payload.get("ok") is True
        if response.status_code == 200 and ok:
            return True, False
        print(f"[TELEGRAM ERROR] {method}: HTTP {response.status_code}, not accepted")
        return False, response.status_code == 400 and isinstance(payload, dict) and payload.get("ok") is False
    except (requests.RequestException, ValueError) as error:
        print(f"[TELEGRAM ERROR] {method}: {type(error).__name__}")
        return False, False


def send_telegram(caption, buy_url=None, image_url=None):
    if not caption:
        return False
    data = {"chat_id": CHANNEL_ID, "parse_mode": "HTML"}
    if buy_url and buy_url.startswith(("https://", "http://")):
        data["reply_markup"] = json.dumps({"inline_keyboard": [[{"text": "🛒 Buy Now", "url": buy_url}]]})

    plain = html.unescape(re.sub(r"<[^>]+>", "", caption))
    if image_url:
        photo = dict(data, photo=image_url, caption=html.escape(plain[:1000], quote=False))
        accepted, fallback = _telegram_request("sendPhoto", photo)
        if accepted or not fallback:
            return accepted

    accepted, fallback = _telegram_request("sendMessage", dict(data, text=caption[:4000]))
    if accepted or not fallback:
        return accepted
    return _telegram_request("sendMessage", dict(
        {key: value for key, value in data.items() if key != "parse_mode"}, text=plain[:4000]
    ))[0]


# --- MAIN LOOP ---
def fetch_feed(subreddit):
    data = _reddit_get(f"/r/{subreddit.lower()}/new", {"limit": 50, "raw_json": 1})
    try:
        if data["kind"] != "Listing" or not isinstance(data["data"]["children"], list):
            raise TypeError("expected Reddit listing")
        entries = []
        for child in data["data"]["children"]:
            if child.get("kind") != "t3":
                continue
            post = child["data"]
            entry = feedparser.FeedParserDict(
                id=post["name"], title=post["title"], summary=post.get("selftext") or "",
                link=post.get("url_overridden_by_dest") or post.get("url") or "",
            )
            created = post.get("created_utc")
            if isinstance(created, (int, float)):
                entry["published_parsed"] = time.gmtime(created)
            thumbnail = post.get("thumbnail")
            if isinstance(thumbnail, str) and thumbnail.startswith("https://"):
                entry["media_thumbnail"] = [{"url": thumbnail}]
            entries.append(entry)
        return entries
    except (KeyError, TypeError, AttributeError, ValueError, OverflowError):
        raise SourceError("Reddit returned an invalid post listing") from None


def process_subreddit(subreddit, dry_run=False):
    entries = fetch_feed(subreddit)
    print(f"[FEED] r/{subreddit}: {len(entries)} entries")
    if dry_run:
        print(f"[DRY RUN] r/{subreddit}: feed checked; publishing and writes disabled")
        return
    last_id = get_last_post(subreddit)

    new_posts = []
    for entry in entries:
        if not entry.get('id'):
            raise SourceError('Reddit feed entry has no ID')
        if entry.id == last_id:
            break
        new_posts.append(entry)
    print(f'[QUEUE] r/{subreddit}: {len(new_posts)} new entries; checkpoint={bool(last_id)}')
    if last_id and entries and len(new_posts) == len(entries):
        print(f'[QUEUE] r/{subreddit}: checkpoint outside current feed window')

    posts_sent = 0
    for entry in reversed(new_posts):
        entry_id = entry.id
        short_id = entry_id.split("_")[-1] if "_" in entry_id else entry_id

        if posts_sent >= MAX_POSTS_PER_SUBREDDIT:
            print(f'[QUEUE] r/{subreddit}: cap reached; remaining entries kept for next run')
            break

        posted_at = entry.get('published_parsed') or entry.get('updated_parsed')
        if posted_at and time.time() - calendar.timegm(posted_at) > MAX_POST_AGE:
            print(f'[SKIP] r/{subreddit} {short_id}: older than {MAX_POST_AGE // 60} minutes')
            set_last_post(subreddit, entry_id)
            continue

        title = getattr(entry, 'title', '').strip()
        parts = entry.get('content') or []
        content = parts[0].get('value', '') if parts else entry.get('summary', '')

        # --- IMAGE EXTRACTION ---
        image_url = None
        try:
            if hasattr(entry, 'media_thumbnail') and entry.media_thumbnail:
                image_url = entry.media_thumbnail[0].get('url')
            elif hasattr(entry, 'media_content') and entry.media_content:
                image_url = entry.media_content[0].get('url')

            if not image_url and content:
                match = re.search(r'<img[^>]+src="([^">]+)"', content)
                if match:
                    image_url = match.group(1)

            if image_url:
                image_url = html.unescape(image_url)
                if not image_url.startswith("http"):
                    image_url = None
        except: pass

        # 1. Look for links in the main post
        product_links = extract_product_links(content)
        if entry.get('link'):
            direct_links = extract_product_links(entry.link)
            if direct_links and direct_links[0] not in product_links:
                product_links.insert(0, direct_links[0])

        # 2. If no links, scrape the comments
        if not product_links:
            product_links = get_link_from_comments(subreddit, short_id)

        if not product_links:
            print(f'[SKIP] r/{subreddit} {short_id}: no merchant link')
            set_last_post(subreddit, entry_id)
            continue

        # 3. Check Firebase memory
        if is_duplicate_url(product_links[0]):
            print(f"[GLOBAL DUPLICATE] Skipped: {title[:40]}")
            set_last_post(subreddit, entry_id)
            continue

        # Use the source title; do not invent prices or forward Reddit content to an AI service.
        lines = [f"🔥 <b>{html.escape(title, quote=False)}</b>", f"#Deal #Loot #{subreddit}"]

        buy_url = get_earnkaro_link(product_links[0])

        # 6. Send and Save to Firebase
        if not send_telegram("\n\n".join(lines), buy_url=buy_url, image_url=image_url):
            raise SourceError(f"Telegram delivery not confirmed for {short_id}; checkpoint unchanged")
        save_seen_deal(product_links[0])
        set_last_post(subreddit, entry_id)

        posts_sent += 1
        print(f"[POSTED] {title[:40]}")
        time.sleep(3)

def main(dry_run=False):
    if not dry_run and not all([BOT_TOKEN, CHANNEL_ID, FIREBASE_URL, FIREBASE_SECRET]):
        print("[FATAL] Missing Telegram or Firebase settings for live delivery")
        return 1
    succeeded = 0
    for subreddit in SUBREDDITS:
        print(f"\n[PROCESSING] r/{subreddit}")
        try:
            process_subreddit(subreddit, dry_run=dry_run)
            succeeded += 1
        except SourceError as error:
            print(f"[SOURCE ERROR] r/{subreddit}: {error}")
            if isinstance(error, RedditRateLimited):
                break
    print(f"\n[DONE] {succeeded}/{len(SUBREDDITS)} sources OK")
    return int(succeeded != len(SUBREDDITS))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument('--dry-run', action='store_true', help='Check the approved Reddit API without Firebase writes or Telegram posts')
    raise SystemExit(main(dry_run=parser.parse_args().dry_run))
