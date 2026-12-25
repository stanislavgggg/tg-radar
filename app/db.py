"""SQLite in WAL mode: one process writes, the UI reads at the same time. Schema changes go to MIGRATIONS."""
import json
import os
import sqlite3
import time
from contextlib import contextmanager

from . import config

MIGRATIONS = ["""
CREATE TABLE users(id INTEGER PRIMARY KEY, login TEXT NOT NULL UNIQUE COLLATE NOCASE, name TEXT, role TEXT NOT NULL
  CHECK(role IN('admin','editor','viewer')), pw TEXT NOT NULL, active INTEGER DEFAULT 1, created INTEGER);
CREATE TABLE sessions(token TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, expires INTEGER);
CREATE TABLE tg_accounts(id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, who TEXT, session TEXT NOT NULL,
  active INTEGER DEFAULT 1, last_ok INTEGER, last_error TEXT, paused_until INTEGER DEFAULT 0, created INTEGER);
CREATE TABLE sources(id INTEGER PRIMARY KEY, handle TEXT UNIQUE COLLATE NOCASE, tg_id INTEGER UNIQUE,
  account_id INTEGER REFERENCES tg_accounts(id) ON DELETE SET NULL, title TEXT DEFAULT '',
  project TEXT NOT NULL CHECK(project IN('market','betting')), kind TEXT NOT NULL CHECK(kind IN('channel','group')),
  active INTEGER DEFAULT 1, members INTEGER, last_ok INTEGER, last_error TEXT, fails INTEGER DEFAULT 0, created INTEGER,
  CHECK(handle IS NOT NULL OR tg_id IS NOT NULL));
CREATE TABLE members_history(source_id INTEGER REFERENCES sources(id) ON DELETE CASCADE, day TEXT, members INTEGER,
  PRIMARY KEY(source_id,day));
CREATE TABLE messages(id INTEGER PRIMARY KEY, source_id INTEGER NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
  parent_id INTEGER REFERENCES messages(id) ON DELETE CASCADE, is_comment INTEGER NOT NULL DEFAULT 0, msg_id INTEGER NOT NULL,
  ts INTEGER NOT NULL, text TEXT DEFAULT '', media TEXT DEFAULT '', views INTEGER DEFAULT 0, reactions INTEGER DEFAULT 0,
  replies INTEGER DEFAULT 0, fwd_from TEXT DEFAULT '', mentions TEXT DEFAULT '', first_seen INTEGER,
  label TEXT, analyzed INTEGER, tries INTEGER DEFAULT 0, UNIQUE(source_id,is_comment,msg_id));
CREATE INDEX messages_src ON messages(source_id,ts); CREATE INDEX messages_ts ON messages(ts);
CREATE INDEX messages_todo ON messages(source_id,ts) WHERE analyzed IS NULL; CREATE INDEX messages_parent ON messages(parent_id);
CREATE VIRTUAL TABLE messages_fts USING fts5(text, content='messages', content_rowid='id', tokenize='unicode61 remove_diacritics 2');
CREATE TRIGGER m_ai AFTER INSERT ON messages BEGIN INSERT INTO messages_fts(rowid,text) VALUES(new.id,new.text); END;
CREATE TRIGGER m_ad AFTER DELETE ON messages BEGIN INSERT INTO messages_fts(messages_fts,rowid,text) VALUES('delete',old.id,old.text); END;
CREATE TRIGGER m_au AFTER UPDATE OF text ON messages BEGIN
  INSERT INTO messages_fts(messages_fts,rowid,text) VALUES('delete',old.id,old.text);
  INSERT INTO messages_fts(rowid,text) VALUES(new.id,new.text); END;
CREATE TABLE insights(id INTEGER PRIMARY KEY, project TEXT NOT NULL, source_id INTEGER NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
  ts INTEGER NOT NULL, title TEXT, summary TEXT, details TEXT, category TEXT, evidence TEXT, usefulness INTEGER,
  fav INTEGER DEFAULT 0, created INTEGER);
CREATE INDEX insights_ts ON insights(project,ts);
CREATE TABLE insight_tags(insight_id INTEGER REFERENCES insights(id) ON DELETE CASCADE, kind TEXT, tag TEXT, PRIMARY KEY(insight_id,kind,tag));
CREATE INDEX insight_tags_tag ON insight_tags(kind,tag);
CREATE TABLE insight_sources(insight_id INTEGER REFERENCES insights(id) ON DELETE CASCADE,
  message_id INTEGER REFERENCES messages(id) ON DELETE CASCADE, PRIMARY KEY(insight_id,message_id));
CREATE INDEX insight_sources_m ON insight_sources(message_id);
CREATE TABLE ads(id INTEGER PRIMARY KEY, project TEXT NOT NULL, source_id INTEGER NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
  message_id INTEGER REFERENCES messages(id) ON DELETE CASCADE, advertiser TEXT, adv_key TEXT, kind TEXT, offer TEXT, ts INTEGER,
  UNIQUE(message_id,adv_key));
CREATE INDEX ads_ts ON ads(project,ts);
CREATE TABLE digests(id INTEGER PRIMARY KEY, project TEXT, kind TEXT, day TEXT, body TEXT, created INTEGER, UNIQUE(project,kind,day));
CREATE TABLE prompts(id INTEGER PRIMARY KEY, name TEXT NOT NULL, text TEXT NOT NULL, user TEXT, created INTEGER);
CREATE TABLE routes(id INTEGER PRIMARY KEY, source_id INTEGER NOT NULL REFERENCES sources(id) ON DELETE CASCADE, target TEXT NOT NULL,
  lang TEXT NOT NULL, footer TEXT DEFAULT '', mode TEXT NOT NULL DEFAULT 'approve' CHECK(mode IN('approve','auto')),
  max_age_h INTEGER DEFAULT 6, daily_cap INTEGER DEFAULT 5, active INTEGER DEFAULT 1, created INTEGER, UNIQUE(source_id,target));
CREATE TABLE drafts(id INTEGER PRIMARY KEY, message_id INTEGER NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
  route_id INTEGER NOT NULL REFERENCES routes(id) ON DELETE CASCADE, status TEXT NOT NULL, kind TEXT, text TEXT DEFAULT '', note TEXT DEFAULT '',
  event_at INTEGER, created INTEGER, published_at INTEGER, tg_msg_id INTEGER, done_by TEXT, UNIQUE(message_id,route_id));
CREATE TABLE jobs(id INTEGER PRIMARY KEY, name TEXT, started INTEGER, finished INTEGER, ok INTEGER, detail TEXT);
CREATE TABLE ai_usage(day TEXT, model TEXT, calls INTEGER, tok_in INTEGER, tok_out INTEGER, PRIMARY KEY(day,model));
CREATE TABLE audit(id INTEGER PRIMARY KEY, ts INTEGER, user TEXT, action TEXT, detail TEXT);
CREATE TABLE kv(k TEXT PRIMARY KEY, v TEXT);
""", """
CREATE TABLE candidates(handle TEXT PRIMARY KEY COLLATE NOCASE, project TEXT NOT NULL, origin TEXT, status TEXT NOT NULL DEFAULT 'new'
  CHECK(status IN('new','review','added','rejected')), title TEXT, members INTEGER, last_post INTEGER, per_week REAL, fit INTEGER, reason TEXT,
  sample TEXT, tries INTEGER DEFAULT 0, checked INTEGER, created INTEGER);
CREATE INDEX candidates_status ON candidates(status);
ALTER TABLE sources ADD COLUMN last_try INTEGER;
""", """
CREATE TABLE translations(message_id INTEGER REFERENCES messages(id) ON DELETE CASCADE, lang TEXT, text TEXT, PRIMARY KEY(message_id,lang));
CREATE TRIGGER m_tr AFTER UPDATE OF text ON messages BEGIN DELETE FROM translations WHERE message_id=new.id; END;
""", """
ALTER TABLE insights ADD COLUMN dup_of INTEGER REFERENCES insights(id) ON DELETE SET NULL;
CREATE INDEX insights_dup ON insights(dup_of);
UPDATE messages SET label='signal' WHERE label='ads' AND id IN(SELECT message_id FROM insight_sources);
""", """
CREATE TABLE sources_v5(id INTEGER PRIMARY KEY, handle TEXT COLLATE NOCASE, tg_id INTEGER UNIQUE,
  account_id INTEGER REFERENCES tg_accounts(id) ON DELETE SET NULL, title TEXT DEFAULT '',
  project TEXT NOT NULL CHECK(project IN('market','betting')), kind TEXT NOT NULL CHECK(kind IN('channel','group')),
  active INTEGER DEFAULT 1, members INTEGER, last_ok INTEGER, last_error TEXT, fails INTEGER DEFAULT 0, created INTEGER,
  last_try INTEGER, platform TEXT NOT NULL DEFAULT 'telegram' CHECK(platform IN('telegram','rss','youtube','reddit','x','threads')),
  feed_url TEXT DEFAULT '', CHECK(handle IS NOT NULL OR tg_id IS NOT NULL));
INSERT INTO sources_v5(id,handle,tg_id,account_id,title,project,kind,active,members,last_ok,last_error,fails,created,last_try,platform,feed_url)
  SELECT id,handle,tg_id,account_id,title,project,kind,active,members,last_ok,last_error,fails,created,last_try,'telegram','' FROM sources;
DROP TABLE sources;
ALTER TABLE sources_v5 RENAME TO sources;
CREATE UNIQUE INDEX sources_platform_handle ON sources(platform, handle COLLATE NOCASE) WHERE handle IS NOT NULL;
ALTER TABLE messages ADD COLUMN url TEXT DEFAULT '';
ALTER TABLE messages ADD COLUMN ext_id TEXT DEFAULT '';
"""]


@contextmanager
def conn():
    c = sqlite3.connect(config.DB_PATH, timeout=30)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA foreign_keys=ON")
    try:
        yield c
        c.commit()
    except BaseException:
        c.rollback()
        raise
    finally:
        c.close()


def init():
    os.makedirs(os.path.dirname(os.path.abspath(config.DB_PATH)), exist_ok=True)
    with conn() as c:
        c.execute("PRAGMA journal_mode=WAL")
        # Table rebuilds need foreign keys off; SQLite ignores the pragma inside a transaction.
        c.execute("PRAGMA foreign_keys=OFF")
        v = c.execute("PRAGMA user_version").fetchone()[0]
        for n, sql in enumerate(MIGRATIONS[v:], v + 1):
            c.executescript(f"BEGIN;{sql}PRAGMA user_version={n};COMMIT;")
        c.commit()
        c.execute("PRAGMA foreign_keys=ON")
        c.execute("UPDATE drafts SET status='failed', note='Interrupted while sending. Check the channel before retrying.' WHERE status='sending'")
        c.execute("UPDATE jobs SET finished=?, ok=0, detail='Interrupted by a restart' WHERE finished IS NULL", (now(),))


def rows(sql, args=()):
    with conn() as c:
        return [dict(r) for r in c.execute(sql, args)]


def one(sql, args=()):
    r = rows(sql, args)
    return r[0] if r else None


def val(sql, args=()):
    r = one(sql, args)
    return next(iter(r.values())) if r else None


def run(sql, args=()):
    """INSERT returns the new id, or 0 if it was ignored. Everything else returns the number of rows changed."""
    with conn() as c:
        cur = c.execute(sql, args)
        if sql.lstrip()[:6].upper() == "INSERT":
            return cur.lastrowid if cur.rowcount > 0 else 0
        return cur.rowcount


def now():
    return int(time.time())


def kv_get(k, default=None):
    v = val("SELECT v FROM kv WHERE k=?", (k,))
    return default if v is None else json.loads(v)


def kv_set(k, v):
    run("INSERT INTO kv VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, json.dumps(v)))


def audit(user, action, detail=""):
    run("INSERT INTO audit(ts,user,action,detail) VALUES(?,?,?,?)", (now(), user, action, str(detail)[:500]))


def save_messages(source_id, items, parent_id=None, is_comment=0):
    """New messages are added, counters on known ones refreshed. An edited text is updated, not analysed twice."""
    new = 0
    with conn() as c:
        for p in items:
            cur = c.execute(
                "INSERT OR IGNORE INTO messages(source_id,parent_id,is_comment,msg_id,ts,text,media,views,reactions,replies,fwd_from,"
                "mentions,first_seen,url,ext_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (source_id, parent_id, is_comment, p["msg_id"], p["ts"], p["text"], p.get("media", ""), p.get("views", 0),
                 p.get("reactions", 0), p.get("replies", 0), p.get("fwd_from", ""), ",".join(p.get("mentions", [])), now(),
                 p.get("url", ""), p.get("ext_id", "")))
            if cur.rowcount:
                new += 1
                continue
            key = (source_id, is_comment, p["msg_id"])
            c.execute("UPDATE messages SET views=MAX(views,?), reactions=?, replies=MAX(replies,?) WHERE source_id=? AND is_comment=? AND msg_id=?",
                      (p.get("views", 0), p.get("reactions", 0), p.get("replies", 0), *key))
            c.execute("UPDATE messages SET text=? WHERE source_id=? AND is_comment=? AND msg_id=? AND text<>?", (p["text"], *key, p["text"]))
            if p.get("url"):
                c.execute("UPDATE messages SET url=? WHERE source_id=? AND is_comment=? AND msg_id=? AND (url IS NULL OR url='')", (p["url"], *key))
    return new


def snapshot(path):
    """Safe SQLite copy. VACUUM INTO needs the destination file not to exist."""
    if os.path.exists(path):
        os.remove(path)
    c = sqlite3.connect(config.DB_PATH)
    try:
        c.execute("VACUUM INTO ?", (path,))
    finally:
        c.close()
    return path


def backup(keep=7):
    d = os.path.join(os.path.dirname(os.path.abspath(config.DB_PATH)), "backups")
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, time.strftime("radar-%Y%m%d.db"))
    snapshot(path)
    for old in sorted(f for f in os.listdir(d) if f.startswith("radar-"))[:-keep]:
        os.remove(os.path.join(d, old))
    return path


def _covers(path, mount):
    if not mount:
        return False
    root = os.path.abspath(mount)
    return path == root or path.startswith(root + os.sep)


def _mount_for(path):
    try:
        lines = open("/proc/mounts", encoding="utf-8").read().splitlines()
    except OSError:
        return None
    best = ""
    for line in lines:
        parts = line.split()
        if len(parts) < 2:
            continue
        mp = parts[1].replace("\\040", " ")
        if path == mp or mp == "/" or path.startswith(mp.rstrip("/") + "/"):
            if len(mp) > len(best):
                best = mp
    return best or None


def storage_status():
    """Whether the SQLite file will survive a Railway redeploy."""
    db_path = os.path.abspath(config.DB_PATH)
    on_railway = bool(os.environ.get("RAILWAY_ENVIRONMENT") or os.environ.get("RAILWAY_PROJECT_ID"))
    mount = (os.environ.get("RAILWAY_VOLUME_MOUNT_PATH") or "").strip()
    persistent, warning = True, None
    if on_railway:
        persistent = _covers(db_path, mount)
        if not persistent:
            mounted = _mount_for(db_path)
            persistent = bool(mounted and mounted != "/" and _covers(db_path, mounted))
        if not persistent:
            warning = "Database is on ephemeral storage and will reset on redeploy — mount a Railway Volume at `/data`"
    return {"storage_persistent": persistent, "volume_warning": warning, "db_path": db_path, "on_railway": on_railway,
            "volume_mount": mount or None}


def cleanup():
    """Old raw messages go, except those an insight or a draft still refers to.
    Insights, insight tags and digests stay, so past themes and trends remain available."""
    n = run("DELETE FROM messages WHERE ts<? AND id NOT IN(SELECT message_id FROM insight_sources) AND id NOT IN(SELECT message_id FROM drafts) "
            "AND id NOT IN(SELECT parent_id FROM messages WHERE parent_id IS NOT NULL AND id IN(SELECT message_id FROM insight_sources))",
            (now() - config.RETENTION_DAYS * 86400,))
    run("DELETE FROM jobs WHERE started<?", (now() - 30 * 86400,))
    run("DELETE FROM sessions WHERE expires<?", (now(),))
    return n
