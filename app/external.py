"""Public news and social feeds: RSS/Atom, YouTube, Reddit, Threads and X.
No paid API keys. Optional cookies or RSS bridges live in Settings or the environment."""
import asyncio
import hashlib
import ipaddress
import json
import logging
import re
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import quote, urljoin, urlparse
from xml.etree import ElementTree as ET

from bs4 import BeautifulSoup

from . import config, db, security
from .parser import mentions_in

log = logging.getLogger("external")

PLATFORMS = ("telegram", "rss", "youtube", "reddit", "x", "threads")
EXTERNAL = ("rss", "youtube", "reddit", "x", "threads")
CHANNEL_ID = re.compile(r"^UC[A-Za-z0-9_-]{20,30}$")
YT_HANDLE = re.compile(r"^[A-Za-z0-9._-]{2,30}$")
X_HANDLE = re.compile(r"^[A-Za-z0-9_]{1,15}$")
THREADS_HANDLE = re.compile(r"^[A-Za-z0-9._]{1,30}$")
SUBREDDIT = re.compile(r"^[A-Za-z0-9_]{2,21}$")
X_BEARER = "AAAAAAAAAAAAAAAAAAAAANRILgAAAAAAnNwIzUejRCOuH5E6I8xnZz4puTs%3D1Zv7ttfk8LF81IUq16cHjhLTvJu4FA33AGWWjCpTnA"
# Query ids change; a failed GraphQL call falls through to the RSS bridge or syndication.
X_USER_QUERIES = ("qW5u-DAuXpMEG0zA1F7UGQ", "sLVLhk0bGj3MVFEKTdax1w", "G3KGOASz96M-Qu0nwmGXNg")
X_TWEET_QUERIES = ("V7H0Ap3_Hh2FyS75OCDO3Q", "E3opETHurmVJflFsUBVuUQ", "CdG2Vuc1v6F5JyEngGpxVw")
UA_FEED = "TGRadar/2.4 (external source reader)"
UA_BROWSER = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"


class FetchError(RuntimeError):
    """One source failed. Collection continues with the others."""


def local(tag):
    return tag.rsplit("}", 1)[-1] if tag else ""


def child(el, *names):
    want = set(names)
    for c in list(el):
        if local(c.tag) in want:
            return c
    return None


def children(el, *names):
    want = set(names)
    return [c for c in list(el) if local(c.tag) in want]


def text_of(el):
    if el is None:
        return ""
    return "".join(el.itertext()).strip()


def strip_html(raw):
    if not raw:
        return ""
    soup = BeautifulSoup(raw, "html.parser")
    for br in soup.find_all("br"):
        br.replace_with("\n")
    for p in soup.find_all("p"):
        p.append("\n")
    return re.sub(r"[ \t]+\n", "\n", soup.get_text()).strip()


def parse_ts(raw):
    raw = (raw or "").strip()
    if not raw:
        return int(time.time())
    try:
        if re.fullmatch(r"\d{10,13}", raw):
            n = int(raw)
            return n // 1000 if n > 10**12 else n
        try:
            return int(parsedate_to_datetime(raw).timestamp())
        except (TypeError, ValueError, IndexError):
            pass
        return int(datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp())
    except (TypeError, ValueError, OSError):
        return int(time.time())


def stable_msg_id(ext_id):
    s = str(ext_id or "").strip()
    if s.isdigit():
        n = int(s)
        if 0 < n < 2**63:
            return n
    h = int.from_bytes(hashlib.sha256(s.encode()).digest()[:8], "big") & 0x7FFFFFFFFFFFFFFF
    return h or 1


def item(ext_id, ts, text, url, **kw):
    text = (text or "").strip()
    return {"msg_id": stable_msg_id(ext_id), "ext_id": str(ext_id), "ts": ts or int(time.time()), "text": text,
            "url": url or "", "media": kw.get("media", ""), "views": int(kw.get("views") or 0),
            "reactions": int(kw.get("reactions") or 0), "replies": int(kw.get("replies") or 0),
            "fwd_from": "", "mentions": mentions_in(text)}


def check_url(url):
    p = urlparse(url)
    if p.scheme not in ("http", "https") or not p.hostname:
        raise FetchError("Only http and https addresses can be read")
    host = p.hostname.lower().rstrip(".")
    if host in ("localhost", "127.0.0.1", "::1") or host.endswith(".localhost") or host.endswith(".local"):
        raise FetchError("That address is not allowed")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return url
    if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
        raise FetchError("That address is not allowed")
    return url


def secret_get(key, env=""):
    stored = db.kv_get(key)
    if stored:
        try:
            return security.decrypt(stored)
        except RuntimeError:
            return ""
    return env


def secret_set(key, value):
    value = (value or "").strip()
    if value:
        db.kv_set(key, security.encrypt(value))
    else:
        db.run("DELETE FROM kv WHERE k=?", (key,))


def setting(name, env=""):
    v = db.kv_get(name)
    return (v if isinstance(v, str) else "") or env


def x_cookies():
    raw = secret_get("x_cookie", config.X_COOKIE)
    token = secret_get("x_auth_token", config.X_AUTH_TOKEN)
    ct0 = secret_get("x_ct0", config.X_CT0)
    jar = {}
    if raw:
        raw = raw.strip()
        if raw.startswith("{") or raw.startswith("["):
            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                data = None
            rows = data if isinstance(data, list) else (data.get("cookies") if isinstance(data, dict) else None)
            if isinstance(rows, list):
                for c in rows:
                    if isinstance(c, dict) and c.get("name") and c.get("value"):
                        jar[str(c["name"])] = str(c["value"])
            elif isinstance(data, dict):
                jar.update({str(k): str(v) for k, v in data.items() if v})
        else:
            for part in raw.replace("Cookie:", "").split(";"):
                if "=" in part:
                    k, v = part.split("=", 1)
                    jar[k.strip()] = v.strip().strip('"')
    if token:
        jar["auth_token"] = token
    if ct0:
        jar["ct0"] = ct0
    return jar


def cookie_header(jar):
    return "; ".join(f"{k}={v}" for k, v in jar.items() if v)


def x_bridge():
    return setting("x_rss_bridge", config.X_RSS_BRIDGE).rstrip("/")


def threads_bridge():
    return setting("threads_rss_bridge", config.THREADS_RSS_BRIDGE).rstrip("/")


def public_settings():
    jar = x_cookies()
    return {"x_cookies": bool(jar.get("auth_token") and jar.get("ct0") or jar.get("auth_token")),
            "x_rss_bridge": x_bridge(), "threads_rss_bridge": threads_bridge(),
            "from_env": {"x_cookies": bool(config.X_AUTH_TOKEN or config.X_COOKIE),
                         "x_rss_bridge": bool(config.X_RSS_BRIDGE), "threads_rss_bridge": bool(config.THREADS_RSS_BRIDGE)}}


def save_settings(x_auth_token=None, x_ct0=None, x_cookie=None, x_rss_bridge=None, threads_rss_bridge=None, clear_x=False):
    if clear_x:
        for k in ("x_auth_token", "x_ct0", "x_cookie"):
            db.run("DELETE FROM kv WHERE k=?", (k,))
    if x_auth_token:
        secret_set("x_auth_token", x_auth_token)
    if x_ct0:
        secret_set("x_ct0", x_ct0)
    if x_cookie:
        secret_set("x_cookie", x_cookie)
    if x_rss_bridge is not None:
        db.kv_set("x_rss_bridge", x_rss_bridge.strip().rstrip("/"))
    if threads_rss_bridge is not None:
        db.kv_set("threads_rss_bridge", threads_rss_bridge.strip().rstrip("/"))
    return public_settings()


# ---------------------------------------------------------------- normalise what the user typed

def clean_rss(raw):
    url = (raw or "").strip()
    if not re.match(r"https?://", url, re.I):
        raise ValueError(f"Not an RSS or Atom address: {raw!r}")
    check_url(url)
    return url


def youtube_channel_id(raw):
    raw = (raw or "").strip()
    if CHANNEL_ID.match(raw):
        return raw
    m = re.search(r"youtube\.com/channel/(UC[A-Za-z0-9_-]{20,30})", raw, re.I)
    if m:
        return m.group(1)
    m = re.search(r"[?&]channel_id=(UC[A-Za-z0-9_-]{20,30})", raw, re.I)
    return m.group(1) if m else None


def clean_youtube(raw):
    raw = (raw or "").strip()
    cid = youtube_channel_id(raw)
    if cid:
        return cid
    m = re.search(r"youtube\.com/(?:@|c/|user/)([^/?#]+)", raw, re.I)
    h = (m.group(1) if m else raw).lstrip("@")
    if not YT_HANDLE.match(h):
        raise ValueError(f"Not a YouTube channel: {raw!r}")
    return "@" + h


def clean_reddit(raw):
    raw = (raw or "").strip()
    m = re.search(r"reddit\.com/r/([^/?#]+)", raw, re.I)
    h = m.group(1) if m else raw.lstrip("/")
    h = re.sub(r"^r/", "", h, flags=re.I)
    if not SUBREDDIT.match(h):
        raise ValueError(f"Not a subreddit: {raw!r}")
    return h.lower()


def clean_x(raw):
    raw = (raw or "").strip()
    m = re.search(r"(?:x|twitter)\.com/([^/?#]+)", raw, re.I)
    h = (m.group(1) if m else raw).lstrip("@")
    if h.lower() in ("home", "explore", "search", "i", "intent", "share"):
        raise ValueError(f"Not an X account: {raw!r}")
    if not X_HANDLE.match(h):
        raise ValueError(f"Not an X account: {raw!r}")
    return h.lower()


def clean_threads(raw):
    raw = (raw or "").strip()
    m = re.search(r"threads\.(?:net|com)/@?([^/?#]+)", raw, re.I)
    h = (m.group(1) if m else raw).lstrip("@")
    if not THREADS_HANDLE.match(h):
        raise ValueError(f"Not a Threads profile: {raw!r}")
    return h.lower()


CLEANERS = {"rss": clean_rss, "youtube": clean_youtube, "reddit": clean_reddit, "x": clean_x, "threads": clean_threads}


def clean_input(platform, raw):
    if platform not in CLEANERS:
        raise ValueError(f"Unknown source type: {platform}")
    return CLEANERS[platform](raw)


def split_inputs(platform, raw):
    raw = (raw or "").strip()
    if platform == "rss":
        return [x for x in re.split(r"[\s,]+", raw) if x]
    return [x for x in re.split(r"[\s,]+", raw) if x]


# ---------------------------------------------------------------- RSS / Atom

def _link(el):
    if el is None:
        return ""
    href = el.get("href") or el.get("url") or ""
    if href:
        rel = (el.get("rel") or "alternate").lower()
        return href if rel in ("alternate", "") else ""
    return (el.text or "").strip()


def parse_feed(xml, fallback=""):
    """RSS 2.0 and Atom. Returns title, members (unknown) and normalised items."""
    try:
        root = ET.fromstring(xml)
    except ET.ParseError as e:
        raise FetchError(f"The feed is not valid XML ({e})") from e
    kind = local(root.tag).lower()
    items, title = [], fallback
    if kind == "rss" or child(root, "channel") is not None:
        channel = child(root, "channel")
        if channel is None:
            channel = root
        title = text_of(child(channel, "title")) or fallback
        for it in children(channel, "item"):
            guid = text_of(child(it, "guid")) or text_of(child(it, "link")) or text_of(child(it, "title"))
            link = text_of(child(it, "link"))
            if not link:
                for c in children(it, "link"):
                    link = _link(c) or link
            title_i = strip_html(text_of(child(it, "title")))
            body = strip_html(text_of(child(it, "description")) or text_of(child(it, "encoded")))
            text = f"{title_i}\n\n{body}".strip() if body and body != title_i else (title_i or body)
            if not guid:
                continue
            enc = child(it, "enclosure")
            media = ""
            if enc is not None:
                mime = (enc.get("type") or "")
                media = "video" if mime.startswith("video/") else "photo" if mime.startswith("image/") else ""
            items.append(item(guid, parse_ts(text_of(child(it, "pubDate")) or text_of(child(it, "date"))), text, link, media=media))
    elif kind == "feed":
        title = text_of(child(root, "title")) or fallback
        for it in children(root, "entry"):
            vid = text_of(child(it, "videoId"))
            eid = vid or text_of(child(it, "id"))
            link = ""
            for c in children(it, "link"):
                href = _link(c)
                if href:
                    link = href
                    if (c.get("rel") or "alternate") == "alternate":
                        break
            if not link and vid:
                link = f"https://www.youtube.com/watch?v={vid}"
            title_i = strip_html(text_of(child(it, "title")))
            group = child(it, "group")
            desc = ""
            views = 0
            media = ""
            if group is not None:
                desc = strip_html(text_of(child(group, "description")))
                stats = child(group, "community")
                st = child(stats, "statistics") if stats is not None else child(group, "statistics")
                if st is not None and st.get("views"):
                    views = int(re.sub(r"\D", "", st.get("views")) or 0)
                if child(group, "thumbnail") is not None:
                    media = "video"
            body = desc or strip_html(text_of(child(it, "content")) or text_of(child(it, "summary")))
            text = f"{title_i}\n\n{body}".strip() if body and body != title_i else (title_i or body)
            if not eid:
                eid = link or title_i
            if not eid:
                continue
            items.append(item(eid, parse_ts(text_of(child(it, "published")) or text_of(child(it, "updated"))),
                              text, link, media=media or ("video" if vid else ""), views=views))
    else:
        raise FetchError("This address is not an RSS or Atom feed")
    items.sort(key=lambda p: p["ts"])
    return {"title": title or fallback, "members": None, "items": items}


# ---------------------------------------------------------------- HTTP

async def get(client, url, headers=None, timeout=25):
    check_url(url)
    last = None
    for attempt in range(3):
        try:
            r = await client.get(url, headers=headers, timeout=timeout)
        except Exception as e:
            last = e
            await asyncio.sleep(1.5 * (attempt + 1))
            continue
        if r.status_code == 429 or r.status_code >= 500:
            wait = r.headers.get("retry-after", "")
            await asyncio.sleep(min(20, int(wait) if wait.isdigit() else 2 * (attempt + 1)))
            last = FetchError(f"HTTP {r.status_code} from {urlparse(url).hostname}")
            continue
        try:
            check_url(str(r.url))
        except FetchError:
            raise FetchError("The address redirected to a blocked host")
        return r
    if isinstance(last, FetchError):
        raise last
    raise FetchError(str(last) or "The request failed")


def feed_headers():
    return {"User-Agent": UA_FEED, "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml, */*"}


def browser_headers():
    return {"User-Agent": UA_BROWSER, "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9"}


async def fetch_feed(client, url, fallback=""):
    r = await get(client, url, feed_headers())
    if r.status_code == 429:
        raise FetchError("The feed asked to slow down (HTTP 429). It will be tried again later.")
    if r.status_code >= 400:
        raise FetchError(f"The feed returned HTTP {r.status_code}")
    return parse_feed(r.text, fallback)


# ---------------------------------------------------------------- YouTube

async def resolve_youtube(client, raw):
    cid = youtube_channel_id(raw)
    if cid:
        return cid
    handle = clean_youtube(raw)
    url = handle if handle.startswith("http") else f"https://www.youtube.com/{handle if handle.startswith('@') else '@' + handle}"
    r = await get(client, url, browser_headers())
    if r.status_code >= 400:
        raise FetchError(f"YouTube returned HTTP {r.status_code} for {handle}. Paste the UC... channel id if the handle page is blocked.")
    html = r.text
    m = (re.search(r'"externalId"\s*:\s*"(UC[A-Za-z0-9_-]{20,30})"', html)
         or re.search(r'"channelId"\s*:\s*"(UC[A-Za-z0-9_-]{20,30})"', html)
         or re.search(r"channel_id=(UC[A-Za-z0-9_-]{20,30})", html)
         or re.search(r"youtube\.com/channel/(UC[A-Za-z0-9_-]{20,30})", html))
    if not m:
        raise FetchError(f"Could not find the YouTube channel id for {handle}. Paste a /channel/UC... URL or the UC... id.")
    return m.group(1)


async def fetch_youtube(client, src):
    cid = youtube_channel_id(src.get("feed_url") or "") or youtube_channel_id(src["handle"])
    if not cid:
        cid = await resolve_youtube(client, src["handle"])
        db.run("UPDATE sources SET feed_url=? WHERE id=?", (cid, src["id"]))
    feed = f"https://www.youtube.com/feeds/videos.xml?channel_id={quote(cid)}"
    page = await fetch_feed(client, feed, src.get("title") or src["handle"])
    page["feed_url"] = cid
    return page


# ---------------------------------------------------------------- Reddit

def parse_reddit_json(data, sub):
    listing = data.get("data", data) if isinstance(data, dict) else {}
    children = listing.get("children") if isinstance(listing, dict) else None
    if not isinstance(children, list):
        raise FetchError("Reddit returned an unexpected listing")
    items, members = [], None
    for ch in children:
        d = ch.get("data") if isinstance(ch, dict) else None
        if not isinstance(d, dict) or d.get("stickied"):
            continue
        eid = d.get("id") or d.get("name")
        if not eid:
            continue
        permalink = d.get("permalink") or ""
        url = urljoin("https://www.reddit.com", permalink) if permalink else (d.get("url") or "")
        title = (d.get("title") or "").strip()
        body = (d.get("selftext") or "").strip()
        text = f"{title}\n\n{body}".strip() if body else title
        media = "video" if d.get("is_video") else "photo" if d.get("post_hint") == "image" else ""
        items.append(item(eid, int(d.get("created_utc") or time.time()), text, url, media=media,
                          views=d.get("score") or 0, reactions=d.get("ups") or 0, replies=d.get("num_comments") or 0))
        if members is None and d.get("subreddit_subscribers"):
            members = d["subreddit_subscribers"]
    items.sort(key=lambda p: p["ts"])
    return {"title": f"r/{sub}", "members": members, "items": items}


async def fetch_reddit(client, src):
    sub = clean_reddit(src["handle"])
    headers = {**feed_headers(), "User-Agent": UA_FEED}
    errors = []
    for url, kind in ((f"https://www.reddit.com/r/{sub}/.json?limit=50&raw_json=1", "json"),
                      (f"https://www.reddit.com/r/{sub}/.rss", "rss"),
                      (f"https://old.reddit.com/r/{sub}/.rss", "rss")):
        try:
            r = await get(client, url, headers if kind == "rss" else {**headers, "Accept": "application/json"})
        except FetchError as e:
            errors.append(str(e))
            continue
        if r.status_code == 429:
            raise FetchError("Reddit asked to slow down (HTTP 429). This subreddit will be tried again later.")
        if r.status_code in (401, 403):
            errors.append(f"Reddit blocked the public {kind} feed (HTTP {r.status_code})")
            continue
        if r.status_code >= 400:
            errors.append(f"Reddit {kind} returned HTTP {r.status_code}")
            continue
        try:
            if kind == "json":
                return parse_reddit_json(r.json(), sub)
            page = parse_feed(r.text, f"r/{sub}")
            page["title"] = page["title"] or f"r/{sub}"
            return page
        except (FetchError, json.JSONDecodeError, ValueError) as e:
            errors.append(str(e))
    raise FetchError(errors[-1] if errors else f"Could not read r/{sub}")


# ---------------------------------------------------------------- Threads

def _walk_threads(node, out):
    if isinstance(node, list):
        for x in node:
            _walk_threads(x, out)
        return
    if not isinstance(node, dict):
        return
    items = node.get("thread_items")
    if isinstance(items, list):
        for it in items:
            post = it.get("post") if isinstance(it, dict) else None
            if isinstance(post, dict) and (post.get("pk") or post.get("id") or post.get("code")):
                out.append(post)
    for v in node.values():
        _walk_threads(v, out)


def parse_threads_html(html, username):
    posts, seen = [], set()
    for m in re.finditer(r'<script[^>]+type="application/json"[^>]*>(.*?)</script>', html, re.I | re.S):
        blob = m.group(1)
        if "thread_items" not in blob:
            continue
        try:
            data = json.loads(blob)
        except json.JSONDecodeError:
            continue
        found = []
        _walk_threads(data, found)
        for post in found:
            eid = str(post.get("pk") or post.get("code") or post.get("id") or "")
            if not eid or eid in seen:
                continue
            seen.add(eid)
            user = post.get("user") or {}
            handle = user.get("username") or username
            caption = post.get("caption") or {}
            text = (caption.get("text") if isinstance(caption, dict) else "") or ""
            media = "video" if post.get("video_versions") else "photo" if post.get("image_versions2") or post.get("carousel_media") else ""
            if not text and not media:
                continue
            code = post.get("code")
            url = f"https://www.threads.com/@{handle}/post/{code}" if code else f"https://www.threads.com/@{handle}"
            posts.append(item(eid, post.get("taken_at") or int(time.time()), text or f"Post from @{handle}", url, media=media))
    posts.sort(key=lambda p: p["ts"])
    return posts


def threads_feed_url(username, src=None):
    custom = (src or {}).get("feed_url") or ""
    if custom.startswith("http"):
        return custom
    base = threads_bridge()
    if not base:
        return ""
    if "{handle}" in base:
        return base.replace("{handle}", username)
    return f"{base}/{quote(username)}"


async def fetch_threads(client, src):
    username = clean_threads(src["handle"])
    errors = []
    custom = threads_feed_url(username, src)
    if custom and (src.get("feed_url") or "").startswith("http"):
        return await fetch_feed(client, custom, f"@{username}")
    for host in ("https://www.threads.com/@", "https://www.threads.net/@"):
        try:
            r = await get(client, host + quote(username), browser_headers())
        except FetchError as e:
            errors.append(str(e))
            continue
        if r.status_code in (401, 403, 429):
            errors.append(f"Threads returned HTTP {r.status_code} for @{username}")
            continue
        if r.status_code >= 400:
            errors.append(f"Threads returned HTTP {r.status_code}")
            continue
        posts = parse_threads_html(r.text, username)
        if posts:
            title = username
            m = re.search(r"<title>([^<]+)</title>", r.text, re.I)
            if m:
                title = strip_html(m.group(1)).split("•")[0].split("|")[0].strip() or username
            return {"title": title, "members": None, "items": posts}
        errors.append(f"The public Threads page for @{username} had no posts")
    if custom:
        try:
            return await fetch_feed(client, custom, f"@{username}")
        except FetchError as e:
            errors.append(f"Threads RSS bridge: {e}")
    hint = " Set a Threads RSS bridge URL in Settings if the public page stays blocked."
    raise FetchError((errors[-1] if errors else f"Could not read Threads @{username}") + hint)


# ---------------------------------------------------------------- X / Twitter

def parse_x_syndication(html, username):
    items, seen = [], set()
    for m in re.finditer(r'<script[^>]*>(.*?)</script>', html, re.I | re.S):
        blob = m.group(1).strip()
        if "tweet" not in blob.lower() and "full_text" not in blob and "id_str" not in blob:
            continue
        data = None
        if blob.startswith("{") or blob.startswith("["):
            try:
                data = json.loads(blob)
            except json.JSONDecodeError:
                data = None
        if data is None:
            jm = re.search(r"(\{.*\}|\[.*\])", blob, re.S)
            if jm:
                try:
                    data = json.loads(jm.group(1))
                except json.JSONDecodeError:
                    data = None
        if data is not None:
            _walk_tweets(data, username, items, seen)
    if not items:
        soup = BeautifulSoup(html, "html.parser")
        for tw in soup.select("[data-tweet-id], article"):
            tid = tw.get("data-tweet-id") or ""
            text = tw.get_text(" ", strip=True)
            if tid and tid not in seen and text:
                seen.add(tid)
                items.append(item(tid, int(time.time()), text, f"https://x.com/{username}/status/{tid}"))
    items.sort(key=lambda p: p["ts"])
    return items


def _walk_tweets(node, username, items, seen):
    if isinstance(node, list):
        for x in node:
            _walk_tweets(x, username, items, seen)
        return
    if not isinstance(node, dict):
        return
    tid = str(node.get("id_str") or node.get("tweet_id") or "")
    text = node.get("full_text") or node.get("text") or ""
    if tid and text and tid not in seen and (node.get("created_at") or node.get("user") or node.get("full_text")):
        seen.add(tid)
        user = node.get("user") or {}
        handle = (user.get("screen_name") if isinstance(user, dict) else None) or username
        items.append(item(tid, parse_ts(str(node.get("created_at") or "")), text,
                          f"https://x.com/{handle}/status/{tid}",
                          views=node.get("views") or (node.get("ext_views") or {}).get("count") or 0,
                          reactions=node.get("favorite_count") or 0, replies=node.get("reply_count") or 0,
                          media="video" if node.get("video") else "photo" if node.get("photos") or node.get("mediaDetails") else ""))
    for v in node.values():
        _walk_tweets(v, username, items, seen)


def parse_x_graphql(data, username):
    items, seen = [], set()
    _walk_graphql(data, username, items, seen)
    items.sort(key=lambda p: p["ts"])
    return items


def _walk_graphql(node, username, items, seen):
    if isinstance(node, list):
        for x in node:
            _walk_graphql(x, username, items, seen)
        return
    if not isinstance(node, dict):
        return
    legacy = node.get("legacy") if isinstance(node.get("legacy"), dict) else None
    rest = node.get("rest_id") or (legacy or {}).get("id_str")
    if rest and legacy and (legacy.get("full_text") or legacy.get("text")):
        tid = str(rest)
        if tid not in seen:
            seen.add(tid)
            user = (((node.get("core") or {}).get("user_results") or {}).get("result") or {}).get("legacy") or {}
            handle = user.get("screen_name") or username
            views = 0
            vc = node.get("views") or {}
            if isinstance(vc, dict) and str(vc.get("count") or "").isdigit():
                views = int(vc["count"])
            items.append(item(tid, parse_ts(legacy.get("created_at") or ""), legacy.get("full_text") or legacy.get("text"),
                              f"https://x.com/{handle}/status/{tid}", views=views,
                              reactions=legacy.get("favorite_count") or 0, replies=legacy.get("reply_count") or 0))
    for v in node.values():
        _walk_graphql(v, username, items, seen)


def x_feed_url(username, src=None):
    custom = (src or {}).get("feed_url") or ""
    if custom.startswith("http"):
        return custom
    base = x_bridge()
    if not base:
        return ""
    if "{handle}" in base:
        return base.replace("{handle}", username)
    if base.endswith("/rss") or "rss" in urlparse(base).path:
        return base
    return f"{base}/{quote(username)}/rss"


async def fetch_x_graphql(client, username, jar):
    headers = {**browser_headers(), "authorization": f"Bearer {X_BEARER}", "cookie": cookie_header(jar),
               "x-csrf-token": jar.get("ct0", ""), "x-twitter-auth-type": "OAuth2Session",
               "x-twitter-active-user": "yes", "content-type": "application/json"}
    user_id = None
    last = "X GraphQL did not return the account"
    for qid in X_USER_QUERIES:
        variables = quote(json.dumps({"screen_name": username, "withSafetyModeUserFields": True}))
        url = f"https://x.com/i/api/graphql/{qid}/UserByScreenName?variables={variables}"
        r = await get(client, url, headers)
        if r.status_code in (401, 403):
            raise FetchError("X rejected the saved cookies. Paste a fresh auth_token and ct0 in Settings.")
        if r.status_code >= 400:
            last = f"X account lookup returned HTTP {r.status_code}"
            continue
        try:
            data = r.json()
        except json.JSONDecodeError:
            continue
        user_id = (((data.get("data") or {}).get("user") or {}).get("result") or {}).get("rest_id")
        if user_id:
            break
    if not user_id:
        raise FetchError(last)
    for qid in X_TWEET_QUERIES:
        variables = quote(json.dumps({"userId": user_id, "count": 20, "includePromotedContent": False,
                                      "withQuickPromoteEligibilityTweetFields": False, "withVoice": False, "withV2Timeline": True}))
        url = f"https://x.com/i/api/graphql/{qid}/UserTweets?variables={variables}"
        r = await get(client, url, headers)
        if r.status_code >= 400:
            last = f"X timeline returned HTTP {r.status_code}"
            continue
        try:
            items = parse_x_graphql(r.json(), username)
        except json.JSONDecodeError:
            continue
        if items:
            return items
    raise FetchError(last)


async def fetch_x(client, src):
    username = clean_x(src["handle"])
    errors = []
    jar = x_cookies()
    if jar.get("auth_token"):
        try:
            items = await fetch_x_graphql(client, username, jar)
            if items:
                return {"title": f"@{username}", "members": None, "items": items}
        except FetchError as e:
            errors.append(str(e))
    feed = x_feed_url(username, src)
    if feed:
        try:
            page = await fetch_feed(client, feed, f"@{username}")
            if page["items"]:
                return page
            errors.append("The X RSS bridge returned no posts")
        except FetchError as e:
            errors.append(f"X RSS bridge: {e}")
    try:
        r = await get(client, f"https://syndication.twitter.com/srv/timeline-profile/screen-name/{quote(username)}", browser_headers())
        if r.status_code < 400:
            items = parse_x_syndication(r.text, username)
            if items:
                return {"title": f"@{username}", "members": None, "items": items}
            errors.append("The public X timeline had no posts")
        else:
            errors.append(f"Public X timeline returned HTTP {r.status_code}")
    except FetchError as e:
        errors.append(str(e))
    hint = " Add X cookies (auth_token and ct0) or an RSS/Nitter bridge URL in Settings."
    raise FetchError((errors[-1] if errors else f"Could not read X @{username}") + hint)


# ---------------------------------------------------------------- one source

async def fetch(client, src):
    platform = src.get("platform") or "telegram"
    if platform == "rss":
        url = src.get("feed_url") or src["handle"]
        return await fetch_feed(client, url, src.get("title") or url)
    if platform == "youtube":
        return await fetch_youtube(client, src)
    if platform == "reddit":
        return await fetch_reddit(client, src)
    if platform == "threads":
        return await fetch_threads(client, src)
    if platform == "x":
        return await fetch_x(client, src)
    raise FetchError(f"Unknown platform {platform}")


def source_url(src):
    p, h = src.get("platform") or "telegram", src.get("handle") or ""
    if p == "rss":
        return src.get("feed_url") or h
    if p == "youtube":
        cid = youtube_channel_id(src.get("feed_url") or "") or youtube_channel_id(h)
        return f"https://www.youtube.com/channel/{cid}" if cid else f"https://www.youtube.com/{h if h.startswith('@') else '@' + h}"
    if p == "reddit":
        return f"https://www.reddit.com/r/{h}/"
    if p == "x":
        return f"https://x.com/{h}"
    if p == "threads":
        return f"https://www.threads.com/@{h}"
    return f"https://t.me/{h}" if h else ""
