import asyncio
import json
import logging
import os
import re
import tempfile
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal, Optional

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.background import BackgroundTask

from . import __version__, analyze, config, db, external, jobs, repost, security, signals, stats, telegram, vet
from .parser import clean_handle

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
for noisy in ("httpx", "httpcore", "telethon"):      # httpx logs full URLs, and the bot URL contains the token
    logging.getLogger(noisy).setLevel(logging.WARNING)
HERE = Path(__file__).parent
Project = Literal["market", "betting"]
Mode = Literal["approve", "auto"]


@asynccontextmanager
async def lifespan(app):
    if len(config.SECRET_KEY) < 32:
        raise SystemExit("Set SECRET_KEY: 32+ random characters, for example from `openssl rand -hex 32`")
    db.init()
    security.bootstrap()
    analyze.tidy_old()
    if not db.kv_get("seeded"):
        for x in json.loads((HERE / "seed_sources.json").read_text()):
            db.run("INSERT OR IGNORE INTO sources(handle,title,project,kind,created) VALUES(?,?,?,?,?)",
                   (x["handle"], x["title"], x["project"], x["kind"], db.now()))
        db.kv_set("seeded", True)
    if not db.kv_get("candidates_seeded"):
        for p, handles in json.loads((HERE / "seed_candidates.json").read_text()).items():
            vet.add(handles, p, "catalogue")
        db.kv_set("candidates_seeded", True)
    t = asyncio.create_task(jobs.scheduler()) if config.SCHEDULER else None
    yield
    if t:
        t.cancel()


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


@app.middleware("http")
async def headers(req: Request, call_next):
    r = await call_next(req)
    r.headers.update({"X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY", "Referrer-Policy": "same-origin",
                      "Content-Security-Policy": "default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'"})
    if config.COOKIE_SECURE:
        r.headers["Strict-Transport-Security"] = "max-age=31536000"
    if req.url.path.startswith("/api"):
        r.headers["Cache-Control"] = "no-store"
    return r


@app.exception_handler(analyze.AIError)
@app.exception_handler(repost.PublishError)
@app.exception_handler(telegram.TgError)
async def known(_, e):
    return JSONResponse({"detail": str(e)}, 422)


def viewer(req: Request):
    u = security.user_for(req.cookies.get("radar"))
    if not u:
        raise HTTPException(401, "Sign in")
    # A custom header can't be sent from another site without permission, so this stops CSRF.
    if req.method != "GET" and req.headers.get("x-radar") != "1":
        raise HTTPException(403, "Missing X-Radar header")
    return u


def editor(u=Depends(viewer)):
    if u["role"] not in ("editor", "admin"):
        raise HTTPException(403, "Your role can only view")
    return u


def admin(u=Depends(viewer)):
    if u["role"] != "admin":
        raise HTTPException(403, "Only an admin can do this")
    return u


V, E, A = [Depends(viewer)], [Depends(editor)], [Depends(admin)]


# ---------------------------------------------------------------- pages and sign-in

@app.get("/health")
def health():
    db.val("SELECT 1")
    st = db.storage_status()
    return {"ok": True, "version": __version__, "storage_persistent": st["storage_persistent"], "volume_warning": st["volume_warning"]}


@app.get("/")
def home():
    return FileResponse(HERE / "static" / "index.html", headers={"Cache-Control": "no-cache"})


class Login(BaseModel):
    login: str = Field(max_length=80)
    password: str = Field(max_length=200)


@app.post("/api/login")
def login(b: Login, req: Request, res: Response):
    if req.headers.get("x-radar") != "1":
        raise HTTPException(403, "Missing X-Radar header")
    # The proxy in front appends the real address last; earlier entries can be forged by the client.
    ip = req.headers.get("x-forwarded-for", "").split(",")[-1].strip() or (req.client.host if req.client else "")
    try:
        token = security.login(b.login.strip(), b.password, ip)
    except PermissionError:
        raise HTTPException(429, "Too many attempts. Try again in 15 minutes.")
    if not token:
        raise HTTPException(401, "Wrong login or password")
    res.set_cookie("radar", token, max_age=security.SESSION_DAYS * 86400, httponly=True, secure=config.COOKIE_SECURE, samesite="lax")
    return {"ok": True}


@app.post("/api/logout", dependencies=V)
def logout(req: Request, res: Response):
    db.run("DELETE FROM sessions WHERE token=?", (security.digest(req.cookies["radar"]),))
    res.delete_cookie("radar")
    return {"ok": True}


@app.get("/api/me")
def me(u=Depends(viewer)):
    return {**u, "content_lang": analyze.language(), "categories": analyze.CATEGORIES, "ad_kinds": analyze.AD_KINDS, "pending": db.val("SELECT COUNT(*) FROM drafts WHERE status='pending'"),
            "last_collect": db.val("SELECT MAX(finished) FROM jobs WHERE name='collect' AND ok=1"), "running": list(jobs.running),
            "ai": bool(config.ANTHROPIC_API_KEY), "auto_publish": config.AUTO_PUBLISH, "tz": config.TZ,
            "problem": db.val("SELECT detail FROM jobs j WHERE ok=0 AND name IN('collect','analyze','drafts') AND id=(SELECT MAX(id) FROM jobs WHERE name=j.name "
                              "AND finished IS NOT NULL) ORDER BY id DESC LIMIT 1"),
            **{k: db.storage_status()[k] for k in ("storage_persistent", "volume_warning")}}


class Password(BaseModel):
    old: str = Field(max_length=200)
    new: str = Field(min_length=10, max_length=200)


@app.post("/api/password")
def password(b: Password, req: Request, u=Depends(viewer)):
    key = f"pw:{u['id']}"
    if security.blocked(key):
        raise HTTPException(429, "Too many attempts. Try again in 15 minutes.")
    if not security.check_pw(b.old, db.val("SELECT pw FROM users WHERE id=?", (u["id"],))):
        security._fails[key].append(db.now())
        raise HTTPException(422, "The current password is wrong")
    db.run("UPDATE users SET pw=? WHERE id=?", (security.hash_pw(b.new), u["id"]))
    db.run("DELETE FROM sessions WHERE user_id=? AND token<>?", (u["id"], security.digest(req.cookies["radar"])))
    return {"ok": True}


# ---------------------------------------------------------------- reading

def clamp(d, hi=90):
    return max(1, min(d, hi))


def digest_row(r):
    return r and {**r, "body": json.loads(r["body"])}


@app.get("/api/today", dependencies=V)
def today(project: Project):
    return {"stats": stats.today(project), "top": stats.insights(project, 1, min_use=3, sort="use", limit=8),
            "topics": [t for t in stats.trends(project) if t["week"]][:12], "weeks": stats.history_weeks(project),
            "signals": signals.aggregate(project, "24h")["signals"][:5],
            "days": db.rows("SELECT id,day FROM digests WHERE project=? AND kind='daily' ORDER BY day DESC LIMIT 60", (project,)),
            "digest": digest_row(db.one("SELECT * FROM digests WHERE project=? AND kind='daily' ORDER BY day DESC LIMIT 1", (project,)))}


@app.get("/api/digests/{did}", dependencies=V)
def digest(did: int):
    return digest_row(db.one("SELECT * FROM digests WHERE id=?", (did,))) or JSONResponse({"detail": "Not found"}, 404)


@app.get("/api/weekly", dependencies=V)
def weekly(project: Project):
    return [digest_row(r) for r in db.rows("SELECT * FROM digests WHERE project=? AND kind='weekly' ORDER BY day DESC LIMIT 12", (project,))]


class DigestIn(BaseModel):
    project: Project
    kind: Literal["daily", "weekly"]


@app.post("/api/digests", dependencies=E)
async def make_digest(b: DigestIn):
    r = await analyze.build_digest(b.project, b.kind)
    if not r:
        raise HTTPException(422, "Not enough insights for this period yet")
    return {"ok": True}


@app.get("/api/insights", dependencies=V)
def insights(project: Project, days: int = 7, category: str = "", tag: str = "", geo: str = "", min_use: int = 0, fav: bool = False,
             source: Optional[int] = None, q: str = "", sort: str = "date", page: int = 0):
    f = dict(days=clamp(days), tag=tag, geo=geo.upper(), min_use=min_use, fav=fav, source_id=source, q=q[:100])
    items = stats.insights(project, category=category, sort=sort, limit=31, offset=max(0, page) * 30, **f)
    return {"items": items[:30], "more": len(items) > 30, "counts": stats.insights(project, count=True, **f)}


@app.post("/api/insights/{iid}/fav", dependencies=E)
def fav(iid: int):
    db.run("UPDATE insights SET fav=1-fav WHERE id=?", (iid,))
    return {"fav": db.val("SELECT fav FROM insights WHERE id=?", (iid,))}


@app.get("/api/trends", dependencies=V)
def trends(project: Project, mode: Literal["active", "history"] = "active", weeks: int = 8):
    span = 0 if weeks <= 0 else min(max(weeks, 1), 26)
    return {"tags": stats.trends(project, weeks=span, mode=mode), "geos": stats.trends(project, "geo", limit=30, weeks=span, mode=mode),
            "weeks": stats.history_weeks(project), "mode": mode, "span": span or "all"}


@app.get("/api/signals", dependencies=V)
def signal_map(project: Project, period: Literal["24h", "7d", "30d", "all"] = "7d", topic: str = "",
               offset: int = 0, start: Optional[int] = None, end: Optional[int] = None):
    try:
        return signals.aggregate(project, period, topic, offset, start, end)
    except ValueError as e:
        raise HTTPException(422, str(e))


@app.get("/api/posts", dependencies=V)
def posts(project: Project, days: int = 7, ads: bool = False):
    out = stats.top_posts(project, clamp(days), 50, ads)
    ready = analyze.translated([r["id"] for r in out]) if out else {}
    for r in out:
        r["tr"] = ready.get(r["id"])
    return out


@app.get("/api/ads", dependencies=V)
def ads(project: Project, days: int = 7, kind: str = ""):
    return stats.ads(project, clamp(days), kind)[:150]


@app.get("/api/sources", dependencies=V)
def sources(project: Project, days: int = 30):
    return stats.sources(project, clamp(days))


@app.get("/api/sources/{sid}", dependencies=V)
def source(sid: int, days: int = 30):
    return stats.source_detail(sid, clamp(days)) or JSONResponse({"detail": "Not found"}, 404)


@app.get("/api/discover", dependencies=V)
def discover(project: Project):
    known = [r["handle"] for r in db.rows("SELECT handle FROM candidates")]
    return [o for o in stats.discover(project, limit=200, known=known) if o["forwards"]][:30]     # a bare @mention is usually a person


@app.get("/api/search", dependencies=V)
async def search(project: Project, q: str, days: int = 60, source: Optional[int] = None, ru: bool = False):
    also, note = [], ""
    if ru and not re.search("[а-яё]", q, re.I):
        try:
            also = await analyze.russian_queries(q)
        except analyze.AIError as e:
            note = str(e)                 # the plain search still works
    return {"items": stats.search(project, q[:200], max(1, min(days, 3650)), source, also=also), "also": also, "note": note}


class TranslateIn(BaseModel):
    ids: list[int] = Field(min_length=1, max_length=50)


@app.post("/api/translate", dependencies=V)
async def translate(b: TranslateIn):
    return await analyze.translate(b.ids)


# ---------------------------------------------------------------- sources and accounts

class SourcesIn(BaseModel):
    handles: str = Field(max_length=5000)
    project: Project
    kind: Literal["channel", "group"] = "channel"
    platform: Literal["telegram", "rss", "youtube", "reddit", "x", "threads"] = "telegram"
    feed_url: str = Field("", max_length=500)


@app.post("/api/sources")
async def add_sources(b: SourcesIn, u=Depends(editor)):
    added, known, bad = [], [], []
    feed = (b.feed_url or "").strip()
    if feed:
        try:
            external.check_url(feed)
        except external.FetchError:
            raise HTTPException(422, "The bridge URL must be a public http or https address")
    parts = external.split_inputs(b.platform, b.handles) if b.platform != "telegram" else b.handles.replace(",", " ").split()
    for raw in parts:
        try:
            if b.platform == "telegram":
                h = clean_handle(raw)
                if h.lstrip("-").isdigit():
                    raise ValueError
                kind, title = b.kind, h
            else:
                h = external.clean_input(b.platform, raw)
                kind, title = "channel", h
        except (ValueError, external.FetchError):
            bad.append(raw)
            continue
        i = db.run("INSERT OR IGNORE INTO sources(handle,title,project,kind,platform,feed_url,created) VALUES(?,?,?,?,?,?,?)",
                   (h, title, b.project, kind, b.platform, feed if b.platform != "telegram" else "", db.now()))
        (added if i else known).append(i or h)
    if added:
        db.audit(u["login"], "add sources", f"{b.platform}: {b.handles}")
        jobs.start(jobs.job("first read", lambda: jobs.do_collect(set(added))))
    return {"added": len(added), "known": known, "bad": bad}


class SourcePatch(BaseModel):
    active: Optional[bool] = None
    project: Optional[Project] = None


@app.patch("/api/sources/{sid}")
def patch_source(sid: int, b: SourcePatch, u=Depends(editor)):
    if b.active is not None:
        db.run("UPDATE sources SET active=?, fails=0 WHERE id=?", (int(b.active), sid))
    if b.project:
        db.run("UPDATE sources SET project=? WHERE id=?", (b.project, sid))
        db.run("UPDATE insights SET project=? WHERE source_id=?", (b.project, sid))
        db.run("UPDATE ads SET project=? WHERE source_id=?", (b.project, sid))
    db.audit(u["login"], "change source", f"{sid} {b.model_dump(exclude_none=True)}")
    return {"ok": True}


@app.delete("/api/sources/{sid}")
def del_source(sid: int, u=Depends(editor)):
    db.audit(u["login"], "delete source", db.val("SELECT title FROM sources WHERE id=?", (sid,)))
    return {"ok": db.run("DELETE FROM sources WHERE id=?", (sid,))}


@app.get("/api/candidates", dependencies=V)
def candidates(project: Project, status: Literal["new", "review", "added", "rejected"] = "review"):
    return {"counts": {r["status"]: r["n"] for r in db.rows("SELECT status,COUNT(*) n FROM candidates WHERE project=? GROUP BY status", (project,))},
            "items": db.rows("SELECT handle,origin,status,title,members,last_post,per_week,fit,reason FROM candidates WHERE project=? AND status=? "
                             "ORDER BY fit DESC,members DESC LIMIT 400", (project, status))}


class ListIn(BaseModel):
    handles: str = Field(max_length=60000)
    project: Project


@app.post("/api/candidates")
async def add_candidates(b: ListIn, u=Depends(editor)):
    new, known, bad = vet.add(b.handles.replace(",", " ").replace(";", " ").split(), b.project, "list")
    if new:
        db.audit(u["login"], "queue channels for checking", new)
        jobs.start(jobs.job("check new channels", jobs.do_vet))
    return {"queued": new, "known": known, "bad": bad[:20]}


class Decide(BaseModel):
    handles: list[str] = Field(max_length=400)
    add: bool


@app.post("/api/candidates/decide")
async def decide(b: Decide, u=Depends(editor)):
    ids = []
    for h in b.handles:
        if b.add:
            ids.append(vet.accept(h))
        else:
            vet.settle(h, "rejected", f"Rejected by {u['login']}")
    ids = {i for i in ids if i}
    db.audit(u["login"], "add channels" if b.add else "reject channels", ", ".join(b.handles))
    if ids:
        jobs.start(jobs.job("first read", lambda: jobs.do_collect(ids)))
    return {"added": len(ids)}


@app.post("/api/ignore/{handle}", dependencies=E)
def ignore(handle: str):
    db.kv_set("ignored", sorted(set(db.kv_get("ignored", [])) | {handle.lower()[:40]}))
    return {"ok": True}


@app.get("/api/accounts", dependencies=V)
def accounts():
    return {"ready": bool(config.TG_API_ID and config.TG_API_HASH), "items": db.rows(
        "SELECT a.id,a.name,a.who,a.active,a.last_ok,a.last_error,a.paused_until,(SELECT COUNT(*) FROM sources s WHERE s.account_id=a.id) sources FROM tg_accounts a ORDER BY a.id")}


class TgStart(BaseModel):
    name: str = Field(min_length=2, max_length=40)
    phone: str = Field(max_length=25)


class TgFinish(BaseModel):
    token: str
    code: str = Field("", max_length=12)
    password: str = Field("", max_length=200)


@app.post("/api/accounts/start", dependencies=A)
async def tg_start(b: TgStart):
    return {"token": await telegram.login_start(b.name.strip(), re.sub(r"[\s()\-]", "", b.phone))}


@app.post("/api/accounts/finish")
async def tg_finish(b: TgFinish, u=Depends(admin)):
    r = await telegram.login_finish(b.token, b.code, b.password)
    if r == "password":
        return {"need_password": True}
    db.audit(u["login"], "connect Telegram account", r)
    return {"id": r}


@app.delete("/api/accounts/{aid}")
def del_account(aid: int, u=Depends(admin)):
    db.audit(u["login"], "remove Telegram account", aid)
    return {"ok": db.run("DELETE FROM tg_accounts WHERE id=?", (aid,))}


def account(aid):
    a = db.one("SELECT * FROM tg_accounts WHERE id=?", (aid,))
    if not a:
        raise HTTPException(404, "Account not found")
    return a


@app.get("/api/accounts/{aid}/dialogs", dependencies=A)
async def dialogs(aid: int):
    try:
        return await telegram.dialogs(account(aid))
    except RuntimeError as e:
        raise HTTPException(422, str(e))


class Pick(BaseModel):
    tg_id: int
    handle: Optional[str] = None
    title: str = Field(max_length=300)
    kind: Literal["channel", "group"]


class Picks(BaseModel):
    project: Project
    items: list[Pick] = Field(max_length=300)


@app.post("/api/accounts/{aid}/sources")
async def pick(aid: int, b: Picks, u=Depends(admin)):
    account(aid)
    ids = [i for i in (db.run("INSERT OR IGNORE INTO sources(handle,tg_id,account_id,title,project,kind,created) VALUES(?,?,?,?,?,?,?)",
                              (p.handle, p.tg_id, aid, p.title, b.project, p.kind, db.now())) for p in b.items) if i]
    if ids:
        db.audit(u["login"], "add sources from account", f"{aid}: {len(ids)}")
        jobs.start(jobs.job("first read", lambda: jobs.do_collect(set(ids))))
    return {"added": len(ids)}


# ---------------------------------------------------------------- reposting

class RouteIn(BaseModel):
    source_id: int
    target: str = Field(max_length=100)
    lang: str = Field(min_length=2, max_length=40)
    footer: str = Field("", max_length=500)
    mode: Mode = "approve"
    max_age_h: int = Field(6, ge=1, le=48)
    daily_cap: int = Field(5, ge=1, le=50)


@app.get("/api/routes", dependencies=V)
def routes():
    return db.rows("SELECT r.*,s.title source,(SELECT COUNT(*) FROM drafts d WHERE d.route_id=r.id AND d.status='published') published FROM routes r "
                   "JOIN sources s ON s.id=r.source_id ORDER BY r.id DESC")


@app.post("/api/routes")
async def add_route(b: RouteIn, u=Depends(editor)):
    if not db.one("SELECT 1 FROM sources WHERE id=? AND project='betting' AND kind='channel' AND COALESCE(platform,'telegram')='telegram'", (b.source_id,)):
        raise HTTPException(422, "Pick a channel from the Betting space")
    if b.mode == "auto" and u["role"] != "admin":
        raise HTTPException(403, "Only an admin can make a route automatic")
    try:
        t = clean_handle(b.target)
    except ValueError as e:
        raise HTTPException(422, str(e))
    t = t if t.lstrip("-").isdigit() else "@" + t.lower()
    chat = await repost.bot("getChat", chat_id=t)       # finds a typo or a missing bot now rather than at the first post
    if not db.run("INSERT OR IGNORE INTO routes(source_id,target,lang,footer,mode,max_age_h,daily_cap,created) VALUES(?,?,?,?,?,?,?,?)",
                  (b.source_id, t, b.lang.strip(), b.footer.strip(), b.mode, b.max_age_h, b.daily_cap, db.now())):
        raise HTTPException(409, "This route already exists")
    db.audit(u["login"], "add route", f"{b.source_id} to {t}, {b.mode}")
    return {"title": chat.get("title") or t}


class RoutePatch(BaseModel):
    active: Optional[bool] = None
    mode: Optional[Mode] = None


@app.patch("/api/routes/{rid}")
def patch_route(rid: int, b: RoutePatch, u=Depends(editor)):
    if b.mode == "auto" and u["role"] != "admin":
        raise HTTPException(403, "Only an admin can make a route automatic")
    if b.active is not None:
        db.run("UPDATE routes SET active=?, created=CASE WHEN ? THEN ? ELSE created END WHERE id=?", (int(b.active), b.active, db.now(), rid))
    if b.mode:
        db.run("UPDATE routes SET mode=? WHERE id=?", (b.mode, rid))
    db.audit(u["login"], "change route", f"{rid} {b.model_dump(exclude_none=True)}")
    return {"ok": True}


@app.delete("/api/routes/{rid}")
def del_route(rid: int, u=Depends(editor)):
    db.audit(u["login"], "delete route", rid)
    return {"ok": db.run("DELETE FROM routes WHERE id=?", (rid,))}


@app.get("/api/drafts", dependencies=V)
def drafts(status: str = "pending"):
    out = db.rows("SELECT d.*,r.target,r.lang,r.footer,r.mode,m.text source_text,m.msg_id,m.ts post_ts,m.url,s.title source,s.handle,s.tg_id,s.platform FROM drafts d JOIN routes r ON "
                  "r.id=d.route_id JOIN messages m ON m.id=d.message_id JOIN sources s ON s.id=m.source_id WHERE d.status=? ORDER BY d.id DESC LIMIT 100", (status,))
    for d in out:
        d["url"] = stats.msg_url(d["handle"], d["tg_id"], d["msg_id"], url=d.get("url") or "", platform=d.get("platform") or "telegram")
    return out


class DraftIn(BaseModel):
    text: str = Field(max_length=4000)


@app.put("/api/drafts/{did}", dependencies=E)
def edit_draft(did: int, b: DraftIn):
    d = db.one("SELECT m.text source,r.footer FROM drafts d JOIN messages m ON m.id=d.message_id JOIN routes r ON r.id=d.route_id WHERE d.id=?", (did,))
    if not d:
        raise HTTPException(404, "Draft not found")
    note = "; ".join(repost.problems(d["source"], b.text, d["footer"]))
    if not db.run("UPDATE drafts SET text=?, note=? WHERE id=? AND status IN('pending','failed')", (b.text.strip(), note, did)):
        raise HTTPException(409, "This draft has already been handled")
    return {"note": note}


@app.post("/api/drafts/{did}/publish")
async def publish(did: int, u=Depends(editor)):
    return {"message_id": await repost.publish(did, u["login"])}


@app.post("/api/drafts/{did}/reject")
def reject(did: int, u=Depends(editor)):
    return {"ok": db.run("UPDATE drafts SET status='rejected', done_by=? WHERE id=? AND status IN('pending','failed')", (u["login"], did))}


# ---------------------------------------------------------------- settings

@app.get("/api/prompts", dependencies=V)
def prompts():
    return {"lang": analyze.language(), "markets": analyze.markets(), "skip": stats.skipped(), "items": [
        {"name": n, "text": analyze.prompt(n), "default": d,
         "history": db.rows("SELECT id,user,created,text FROM prompts WHERE name=? ORDER BY id DESC LIMIT 20", (n,))} for n, d in analyze.PROMPTS.items()]}


class PromptIn(BaseModel):
    text: str = Field(min_length=20, max_length=12000)


@app.put("/api/prompts/{name}")
def save_prompt(name: str, b: PromptIn, u=Depends(editor)):
    if name not in analyze.PROMPTS:
        raise HTTPException(404, "Unknown prompt")
    db.run("INSERT INTO prompts(name,text,user,created) VALUES(?,?,?,?)", (name, b.text.strip(), u["login"], db.now()))
    return {"ok": True}


class LangIn(BaseModel):
    lang: Literal["English", "Russian", "Lithuanian", "Spanish"]


@app.put("/api/lang", dependencies=E)
def save_lang(b: LangIn):
    db.kv_set("content_lang", b.lang)
    return {"ok": True}


class MarketsIn(BaseModel):
    markets: str = Field(max_length=200)
    skip: str = Field("", max_length=200)


@app.put("/api/markets")
def save_markets(b: MarketsIn, u=Depends(editor)):
    m = analyze.clean_geos(re.findall(r"[A-Za-z]+", b.markets), 20)
    if not m:
        raise HTTPException(422, "Enter two-letter country codes, for example: LT, LV, ES")
    skip = [x for x in analyze.clean_geos(re.findall(r"[A-Za-z]+", b.skip), 40) if x not in m]
    db.kv_set("markets", m)
    db.kv_set("skip_markets", skip)
    db.audit(u["login"], "change markets", f"ours: {', '.join(m)}; hidden: {', '.join(skip) or 'none'}")
    return {"markets": m, "skip": skip}


@app.get("/api/users", dependencies=A)
def users():
    return db.rows("SELECT id,login,name,role,active,created FROM users ORDER BY id")


class UserIn(BaseModel):
    login: str = Field(min_length=2, max_length=60, pattern=r"^[\w.@-]+$")
    name: str = Field("", max_length=80)
    role: Literal["admin", "editor", "viewer"]
    password: str = Field(min_length=10, max_length=200)


@app.post("/api/users")
def add_user(b: UserIn, u=Depends(admin)):
    if not db.run("INSERT OR IGNORE INTO users(login,name,role,pw,created) VALUES(?,?,?,?,?)", (b.login, b.name or b.login, b.role, security.hash_pw(b.password), db.now())):
        raise HTTPException(409, "This login is taken")
    db.audit(u["login"], "add user", f"{b.login}, {b.role}")
    return {"ok": True}


class UserPatch(BaseModel):
    role: Optional[Literal["admin", "editor", "viewer"]] = None
    active: Optional[bool] = None
    password: Optional[str] = Field(None, min_length=10, max_length=200)


@app.patch("/api/users/{uid}")
def patch_user(uid: int, b: UserPatch, u=Depends(admin)):
    if uid == u["id"] and (b.active is False or b.role not in (None, "admin")):
        raise HTTPException(422, "You can't take away your own access")
    if b.role:
        db.run("UPDATE users SET role=? WHERE id=?", (b.role, uid))
    if b.active is not None:
        db.run("UPDATE users SET active=? WHERE id=?", (int(b.active), uid))
    if b.password:
        db.run("UPDATE users SET pw=? WHERE id=?", (security.hash_pw(b.password), uid))
    if b.active is False or b.password:
        db.run("DELETE FROM sessions WHERE user_id=?", (uid,))
    db.audit(u["login"], "change user", f"{uid} {[k for k, v in b.model_dump().items() if v is not None]}")
    return {"ok": True}


@app.get("/api/external", dependencies=V)
def external_settings():
    return external.public_settings()


class ExternalIn(BaseModel):
    x_auth_token: str = Field("", max_length=400)
    x_ct0: str = Field("", max_length=400)
    x_cookie: str = Field("", max_length=8000)
    x_rss_bridge: Optional[str] = Field(None, max_length=400)
    threads_rss_bridge: Optional[str] = Field(None, max_length=400)
    clear_x: bool = False


@app.put("/api/external")
def save_external(b: ExternalIn, u=Depends(admin)):
    for url in (b.x_rss_bridge, b.threads_rss_bridge):
        if url:
            try:
                external.check_url(url.replace("{handle}", "example"))
            except external.FetchError:
                raise HTTPException(422, "Bridge URLs must be public http or https addresses")
    out = external.save_settings(b.x_auth_token, b.x_ct0, b.x_cookie, b.x_rss_bridge, b.threads_rss_bridge, b.clear_x)
    db.audit(u["login"], "change external source settings", "x cookies updated" if (b.x_auth_token or b.x_ct0 or b.x_cookie or b.clear_x) else "bridges updated")
    return out


@app.get("/api/system", dependencies=A)
def system():
    bdir = Path(config.DB_PATH).resolve().parent / "backups"
    b = sorted(bdir.glob("radar-*.db")) if bdir.exists() else []
    return {"version": __version__, "jobs": db.rows("SELECT * FROM jobs ORDER BY id DESC LIMIT 40"), "audit": db.rows("SELECT * FROM audit ORDER BY id DESC LIMIT 40"),
            "usage": db.rows("SELECT * FROM ai_usage ORDER BY day DESC,model LIMIT 30"), "tokens": analyze.tokens_today(), "limit": config.AI_DAILY_TOKENS,
            "messages": db.val("SELECT COUNT(*) FROM messages"), "waiting": db.val("SELECT COUNT(*) FROM messages m JOIN sources s ON s.id=m.source_id WHERE s.active=1 "
            "AND m.analyzed IS NULL AND m.tries<3 AND m.ts>?", (db.now() - config.ANALYZE_DAYS * 86400,)), "db_mb": round(os.path.getsize(config.DB_PATH) / 1e6, 1),
            "backup": int(b[-1].stat().st_mtime) if b else None,
            **db.storage_status(),
            "keys": {"ANTHROPIC_API_KEY": bool(config.ANTHROPIC_API_KEY), "TELEGRAM_API_ID": bool(config.TG_API_ID and config.TG_API_HASH),
                     "PUBLISH_BOT_TOKEN": bool(config.BOT_TOKEN), "REPORT_CHAT_ID": bool(config.REPORT_CHAT_ID), "ALERT_CHAT_ID": bool(config.ALERT_CHAT_ID),
                     "AUTO_PUBLISH": config.AUTO_PUBLISH}}


@app.post("/api/system/check", dependencies=A)
async def self_check():
    """Real calls to every outside service, so a wrong key is found before it matters."""
    from . import collect

    async def web():
        async with collect.http_client() as c:
            p = await collect.fetch_web(c, "thepartnerkin", 0, 1)
        if not p["items"] or not p["members"] or not any(x["views"] for x in p["items"]):
            raise RuntimeError("The page loaded but posts, views or subscribers were not found. Telegram may have changed its layout.")
        return f"{len(p['items'])} posts, {p['members']} subscribers"

    async def ai(model):
        r = await analyze.ask(model, 'Return {"ok":true}', {"ping": 1}, 2000)
        if r.get("ok") is not True:
            raise RuntimeError("Unexpected answer")
        return model

    async def bot():
        return "@" + (await repost.bot("getMe"))["username"]

    async def disk():
        st = db.storage_status()
        if not st["storage_persistent"]:
            raise RuntimeError(st["volume_warning"] or "No Railway volume is attached: the database will be lost on the next deploy")
        return config.DB_PATH

    out = []
    for name, f in (("Telegram web preview", web), ("Claude, fast model", lambda: ai(config.MODEL_FAST)), ("Claude, smart model", lambda: ai(config.MODEL_SMART)),
                    ("Publishing bot", bot), ("Storage", disk)):
        try:
            out.append({"name": name, "ok": True, "detail": await f()})
        except Exception as e:
            out.append({"name": name, "ok": False, "detail": str(e)[:300] or type(e).__name__})
    return out


@app.get("/api/admin/backup")
def admin_backup(u=Depends(admin)):
    fd, path = tempfile.mkstemp(prefix="radar-backup-", suffix=".db")
    os.close(fd)
    os.remove(path)
    db.snapshot(path)
    db.audit(u["login"], "download backup", os.path.basename(path))
    name = time.strftime("radar-%Y%m%d.db")
    return FileResponse(path, filename=name, media_type="application/vnd.sqlite3",
                        background=BackgroundTask(lambda p=path: os.path.exists(p) and os.remove(p)))


@app.post("/api/collect")
async def collect_now(u=Depends(editor)):
    if "collect" in jobs.running or "analyze" in jobs.running:
        raise HTTPException(409, "Already running")
    jobs.start(jobs.cycle(True))
    return {"ok": True}


app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
