"""Telegram user accounts. Strictly read-only: no joining, writing, reacting or marking as read.
Private conversations are skipped and never listed."""
import asyncio
import re
import secrets
import time

from telethon import TelegramClient, errors
from telethon.sessions import StringSession
from telethon.tl.functions.channels import GetFullChannelRequest
from telethon.utils import get_peer_id

from . import config, db, security
from .parser import mentions_in

_pending = {}   # login token -> {client, phone, hash, name, at}


class TgError(Exception):
    pass


def client(session=""):
    if not (config.TG_API_ID and config.TG_API_HASH):
        raise TgError("Set TELEGRAM_API_ID and TELEGRAM_API_HASH first (free, from my.telegram.org)")
    return TelegramClient(StringSession(session), config.TG_API_ID, config.TG_API_HASH, receive_updates=False,
                          flood_sleep_threshold=30, device_model="TG Radar", app_version="2.0")


async def _drop(token):
    p = _pending.pop(token, None)
    if p:
        await p["client"].disconnect()


async def login_start(name, phone):
    for t in [t for t, p in _pending.items() if p["at"] < time.time() - 600]:
        await _drop(t)
    if not re.fullmatch(r"\+\d{8,15}", phone):
        raise TgError("Enter the phone number in international format, for example +37060000000")
    if db.one("SELECT 1 FROM tg_accounts WHERE name=?", (name,)):
        raise TgError("An account with this name is already connected")
    c = client()
    try:
        await c.connect()
        sent = await c.send_code_request(phone)
    except errors.RPCError as e:
        await c.disconnect()
        raise TgError(human(e))
    token = secrets.token_urlsafe(16)
    _pending[token] = {"client": c, "phone": phone, "hash": sent.phone_code_hash, "name": name, "at": time.time()}
    return token


async def login_finish(token, code="", password=""):
    """Returns 'password' when two-step verification is on, or the new account id."""
    p = _pending.get(token)
    if not p:
        raise TgError("This sign-in has expired. Start again.")
    c = p["client"]
    try:
        if password:
            await c.sign_in(password=password)
        else:
            await c.sign_in(p["phone"], re.sub(r"\D", "", code), phone_code_hash=p["hash"])
    except errors.SessionPasswordNeededError:
        return "password"
    except errors.RPCError as e:
        raise TgError(human(e))
    me = await c.get_me()
    who = " ".join(filter(None, [me.first_name, me.last_name])) + (f" (@{me.username})" if me.username else "")
    aid = db.run("INSERT INTO tg_accounts(name,who,session,last_ok,created) VALUES(?,?,?,?,?)",
                 (p["name"], who, security.encrypt(c.session.save()), db.now(), db.now()))
    await _drop(token)
    return aid


def human(e):
    if isinstance(e, errors.FloodWaitError):
        return f"Telegram asks to wait {max(1, e.seconds // 60)} min before trying again"
    known = {"PhoneCodeInvalidError": "Wrong code", "PhoneCodeExpiredError": "The code has expired. Start again.",
             "PasswordHashInvalidError": "Wrong two-step password", "PhoneNumberInvalidError": "Telegram doesn't recognise this number",
             "ChannelPrivateError": "This chat is private and the account is not a member"}
    return known.get(type(e).__name__, f"Telegram: {type(e).__name__}")


async def connect(acc):
    c = client(security.decrypt(acc["session"]))
    await c.connect()
    if not await c.is_user_authorized():
        await c.disconnect()
        raise TgError("Telegram ended this session. Connect the account again.")
    return c


async def dialogs(acc):
    c = await connect(acc)
    try:
        have = {r["tg_id"]: r["project"] for r in db.rows("SELECT tg_id,project FROM sources WHERE tg_id IS NOT NULL")}
        names = {r["handle"].lower(): r["project"] for r in db.rows("SELECT handle,project FROM sources WHERE handle IS NOT NULL")}
        out = []
        async for d in c.iter_dialogs():
            if d.is_user:
                continue
            h = getattr(d.entity, "username", None)
            out.append({"tg_id": d.id, "handle": h, "title": d.name, "members": getattr(d.entity, "participants_count", None),
                        "kind": "channel" if d.is_channel and not d.is_group else "group",
                        "project": have.get(d.id) or names.get((h or "").lower())})
        return out
    except errors.RPCError as e:
        raise TgError(human(e))
    finally:
        await c.disconnect()


def to_item(m, own=""):
    return {"msg_id": m.id, "ts": int(m.date.timestamp()), "text": (m.message or "")[:6000],
            "media": "video" if m.video else "photo" if m.photo else "poll" if m.poll else "",
            "views": m.views or 0, "reactions": sum(r.count for r in m.reactions.results) if m.reactions else 0,
            "replies": m.replies.replies if m.replies else 0,
            "fwd_from": (getattr(getattr(m.forward, "chat", None), "username", None) or "").lower() if m.forward else "",
            "mentions": mentions_in(m.message, own=own)}


async def read(c, src, known_max, first_days=14, cap=3000):
    """New messages plus a refresh of the latest 60, whose counters are still moving."""
    ent = await c.get_entity(src["tg_id"] or src["handle"])
    members = None
    try:
        members = (await c(GetFullChannelRequest(ent))).full_chat.participants_count
    except (errors.RPCError, TypeError, ValueError):
        members = getattr(ent, "participants_count", None)   # small legacy groups
    items, n, oldest = [], 0, time.time() - first_days * 86400
    async for m in c.iter_messages(ent, limit=cap):
        n += 1
        if (known_max and m.id <= known_max and n > 60) or (not known_max and m.date.timestamp() < oldest):
            break
        if not m.action and (m.message or m.media):
            items.append(to_item(m, src["handle"] or ""))
    return {"title": getattr(ent, "title", "") or src["title"], "members": members, "items": items,
            "tg_id": get_peer_id(ent), "handle": getattr(ent, "username", None)}


async def comments(c, src, days=3, posts=12):
    """Comments under recent posts. Who wrote them is deliberately not stored."""
    total = 0
    for p in db.rows("SELECT id,msg_id FROM messages WHERE source_id=? AND is_comment=0 AND ts>? ORDER BY ts DESC LIMIT ?",
                     (src["id"], db.now() - days * 86400, posts)):
        got = []
        try:
            async for m in c.iter_messages(src["tg_id"] or src["handle"], reply_to=p["msg_id"], limit=config.COMMENTS_PER_POST):
                if m.message:
                    got.append(to_item(m))
        except errors.MsgIdInvalidError:
            continue                       # comments are off for this post
        if got:
            total += db.save_messages(src["id"], got, p["id"], 1)
            db.run("UPDATE messages SET replies=MAX(replies,?) WHERE id=?", (len(got), p["id"]))
        await asyncio.sleep(1)
    return total
