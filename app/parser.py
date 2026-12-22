"""Parses the public web preview at t.me/s/<channel>. No Telegram account involved."""
import re
from datetime import datetime

from bs4 import BeautifulSoup

HANDLE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{3,31}$")
MENTION = re.compile(r"(?<![\w@./])@([A-Za-z][A-Za-z0-9_]{4,31})\b")
TME = re.compile(r"(?:https?://)?(?:www\.)?t(?:elegram)?\.me/(?:s/)?([A-Za-z][A-Za-z0-9_]{3,31})(?=[/?#\s]|$)", re.I)
RESERVED = {"joinchat", "addstickers", "share", "proxy", "iv", "addlist", "boost", "addemoji"}


class NoPreview(Exception):
    pass


def clean_handle(raw):
    """'@name', 't.me/name', 't.me/s/name/12' -> 'name'. Numeric ids (-100...) pass through."""
    raw = (raw or "").strip()
    if re.fullmatch(r"-?\d{6,}", raw):
        return raw
    m = TME.match(raw)
    h = m.group(1) if m else raw.lstrip("@")
    if not HANDLE.match(h) or h.lower() in RESERVED:
        raise ValueError(f"Not a Telegram channel address: {raw!r}")
    return h


def num(text):
    t = (text or "").strip().replace("\u00a0", "").replace(" ", "").replace(",", "")
    m = re.match(r"([\d.]+)([KMkm]?)", t)
    if not m or not m.group(1).strip("."):
        return 0
    return round(float(m.group(1)) * {"": 1, "k": 1_000, "m": 1_000_000}[m.group(2).lower()])


def mentions_in(text, hrefs=(), own=""):
    found = MENTION.findall(text or "") + TME.findall(text or "")
    for h in hrefs:
        m = TME.match(h or "")
        if m:
            found.append(m.group(1))
    out = []
    for f in found:
        f = f.lower()
        if f != own.lower() and f not in RESERVED and not f.endswith("bot") and f not in out:
            out.append(f)
    return out


def parse_page(html, handle):
    soup = BeautifulSoup(html, "html.parser")
    info = soup.select_one(".tgme_channel_info")
    if not info:
        raise NoPreview("No public preview: a group, a private channel, or preview is switched off")
    title = info.select_one(".tgme_channel_info_header_title")
    subs = None
    for c in info.select(".tgme_channel_info_counter"):
        kind = c.select_one(".counter_type")
        val = c.select_one(".counter_value")
        if kind and val and kind.get_text(strip=True).startswith(("subscriber", "member")):
            subs = num(val.get_text())
    posts = [p for p in (_post(d, handle) for d in soup.select(".tgme_widget_message[data-post]")) if p]
    return {"title": title.get_text(strip=True) if title else handle, "subs": subs, "posts": posts}


def _post(div, handle):
    if "service_message" in div.get("class", []):
        return None
    try:
        msg_id = int(div["data-post"].rsplit("/", 1)[1])
    except (ValueError, IndexError):
        return None
    t = div.select_one(".tgme_widget_message_date time[datetime]")
    if not t:
        return None
    ts = int(datetime.fromisoformat(t["datetime"]).timestamp())
    # A quoted reply has its own text block, so skip anything inside the reply box.
    body = next((x for x in div.select(".tgme_widget_message_text")
                 if not x.find_parent(class_="tgme_widget_message_reply")), None)
    text, hrefs = "", []
    if body:
        hrefs = [a.get("href", "") for a in body.select("a[href]")]
        for br in body.find_all("br"):
            br.replace_with("\n")
        text = body.get_text().strip()
    v = div.select_one(".tgme_widget_message_views")
    reactions = 0
    for r in div.select(".tgme_reaction"):
        for tag in r.select("i, tg-emoji, .emoji"):
            tag.decompose()
        reactions += num(re.sub(r"[^\d.KMkm]", "", r.get_text()))
    media = ("video" if div.select_one(".tgme_widget_message_video_player") else
             "photo" if div.select_one(".tgme_widget_message_photo_wrap") else
             "poll" if div.select_one(".tgme_widget_message_poll") else "")
    fwd = div.select_one(".tgme_widget_message_forwarded_from_name")
    fwd_from = ""
    if fwd is not None:
        m = TME.match(fwd.get("href", ""))
        fwd_from = m.group(1).lower() if m else ""
    return {"msg_id": msg_id, "ts": ts, "text": text, "media": media,
            "views": num(v.get_text()) if v else 0, "reactions": reactions,
            "fwd_from": fwd_from, "mentions": mentions_in(text, hrefs, handle)}
