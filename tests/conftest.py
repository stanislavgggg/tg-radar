import os, pathlib, sys
sys.path.insert(0, str(pathlib.Path(__file__).parents[1]))
os.environ.update(SECRET_KEY="k" * 40, ADMIN_PASSWORD="admin-pass-1", SCHEDULER="off", REQUEST_DELAY_MS="0", COOKIE_SECURE="off", ANALYZE_WAIT_H="2", TZ_NAME="Europe/Vilnius")
import pytest
from app import config, db, jobs, security


@pytest.fixture(autouse=True)
def fresh(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "t.db"))
    monkeypatch.setattr(config, "ANTHROPIC_API_KEY", "k")
    monkeypatch.setattr(config, "BOT_TOKEN", "1:t")
    security._fails.clear(); jobs.running.clear()
    db.init()


def src(handle="chan", project="market", kind="channel", **kw):
    return db.run("INSERT INTO sources(handle,title,project,kind,created,tg_id,account_id) VALUES(?,?,?,?,?,?,?)",
                  (handle, handle or "private", project, kind, db.now(), kw.get("tg_id"), kw.get("account_id")))


def msg(mid, text="A long enough message about traffic", views=100, age_h=5.0, **kw):
    return {"msg_id": mid, "ts": db.now() - int(age_h * 3600), "text": text, "views": views, **kw}


def page(ch, ids, text="Meta campaigns now need a new approval step", title="Name"):
    posts = "".join(f'''<div class="tgme_widget_message" data-post="{ch}/{i}"><div class="tgme_widget_message_text">{text} {i}</div>
      <span class="tgme_widget_message_views">1.2K</span><a class="tgme_widget_message_date"><time datetime="{__import__('datetime').datetime.fromtimestamp(db.now()-9000,__import__('datetime').timezone.utc).isoformat()}"></time></a></div>''' for i in ids)
    return f'''<div class="tgme_channel_info"><div class="tgme_channel_info_header_title"><span>{title}</span></div><div class="tgme_channel_info_counter">
      <span class="counter_value">32.1K</span><span class="counter_type">subscribers</span></div></div>{posts}'''
