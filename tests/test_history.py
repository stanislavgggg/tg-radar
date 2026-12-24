import os
import sqlite3

from fastapi.testclient import TestClient

from app import config, db, main, stats
from conftest import src
from test_api import H, sign


def insight(sid, tag, age_d, project="market"):
    i = db.run("INSERT INTO insights(project,source_id,ts,title) VALUES(?,?,?,?)",
               (project, sid, db.now() - int(age_d * 86400), tag))
    db.run("INSERT INTO insight_tags VALUES(?,'tag',?)", (i, tag))
    return i


def test_trends_history_keeps_peak_from_five_weeks_ago():
    a, b, c = src("one"), src("two"), src("three")
    for s in (a, b, c):
        insight(s, "old-wave", 36)
        insight(s, "old-wave", 37)
    insight(a, "quiet-now", 1)
    active = stats.trends("market", mode="active")
    hist = stats.trends("market", weeks=8, mode="history")
    assert "old-wave" not in {t["tag"] for t in active}
    row = next(t for t in hist if t["tag"] == "old-wave")
    assert row["peak"] >= 2 and row["sources"] == 3
    assert row["week"] == 0 and row["peak_week"] < 6
    wide = stats.trends("market", weeks=0, mode="history")
    assert "old-wave" in {t["tag"] for t in wide}


def test_trends_api_history_mode():
    a, b = src("one"), src("two")
    insight(a, "festival", 40)
    insight(b, "festival", 40)
    with TestClient(main.app) as client:
        sign(client)
        active = client.get("/api/trends?project=market&mode=active").json()
        hist = client.get("/api/trends?project=market&mode=history&weeks=12").json()
        assert "festival" not in {t["tag"] for t in active["tags"]}
        row = next(t for t in hist["tags"] if t["tag"] == "festival")
        assert row["peak"] >= 1 and row["sources"] == 2 and hist["mode"] == "history"


def test_cleanup_keeps_insights_tags_and_digests():
    s = src()
    db.save_messages(s, [{"msg_id": 1, "ts": db.now() - 400 * 86400, "text": "old cited post about payouts", "views": 10}])
    i = db.run("INSERT INTO insights(project,source_id,ts,title) VALUES('market',?,?,?)", (s, db.now() - 40 * 86400, "kept"))
    db.run("INSERT INTO insight_tags VALUES(?,'tag','kept-theme')", (i,))
    db.run("INSERT INTO insight_sources SELECT ?,id FROM messages WHERE msg_id=1", (i,))
    db.run("INSERT INTO digests(project,kind,day,body,created) VALUES('market','daily','2026-11-01','{}',?)", (db.now(),))
    db.cleanup()
    assert db.val("SELECT COUNT(*) FROM insights") == 1
    assert db.val("SELECT tag FROM insight_tags") == "kept-theme"
    assert db.val("SELECT COUNT(*) FROM digests") == 1
    assert db.val("SELECT COUNT(*) FROM messages") == 1


def test_ephemeral_storage_warning_on_railway(monkeypatch):
    monkeypatch.delenv("RAILWAY_VOLUME_MOUNT_PATH", raising=False)
    monkeypatch.setenv("RAILWAY_ENVIRONMENT", "production")
    st = db.storage_status()
    # Test DB lives in a temp dir, not on a Railway volume.
    if not st["storage_persistent"]:
        assert st["volume_warning"]
        assert "/data" in st["volume_warning"]
    monkeypatch.setenv("RAILWAY_VOLUME_MOUNT_PATH", os.path.dirname(os.path.abspath(config.DB_PATH)))
    covered = db.storage_status()
    assert covered["storage_persistent"] is True and covered["volume_warning"] is None
    monkeypatch.delenv("RAILWAY_ENVIRONMENT", raising=False)
    monkeypatch.delenv("RAILWAY_PROJECT_ID", raising=False)
    local = db.storage_status()
    assert local["storage_persistent"] is True


def test_health_and_admin_backup_download(monkeypatch):
    monkeypatch.setenv("RAILWAY_PROJECT_ID", "proj")
    monkeypatch.delenv("RAILWAY_VOLUME_MOUNT_PATH", raising=False)
    with TestClient(main.app) as c:
        h = c.get("/health").json()
        assert h["ok"] is True and "storage_persistent" in h
        assert c.get("/api/admin/backup").status_code == 401
        sign(c)
        me = c.get("/api/me").json()
        assert "storage_persistent" in me
        r = c.get("/api/admin/backup")
        assert r.status_code == 200
        assert r.content[:16] == b"SQLite format 3\x00" or r.content.startswith(b"SQLite format 3")
        path = config.DB_PATH + ".check"
        open(path, "wb").write(r.content)
        assert sqlite3.connect(path).execute("SELECT COUNT(*) FROM users").fetchone()[0] >= 1
        os.remove(path)
        c.post("/api/users", headers=H, json={"login": "ed", "role": "editor", "password": "0123456789"})
        sign(c, "ed", "0123456789")
        assert c.get("/api/admin/backup").status_code == 403
