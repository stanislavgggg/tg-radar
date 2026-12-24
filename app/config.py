"""Settings from environment variables. Everything the team changes day to day lives in the UI instead."""
import os


def s(name, default=""):
    return os.environ.get(name, "").strip() or default


def i(name, default):
    try:
        return int(s(name, str(default)))
    except ValueError:
        raise SystemExit(f"{name} must be a whole number")


DATA_DIR = s("DATA_DIR", "./data")
DB_PATH = s("DB_PATH", os.path.join(DATA_DIR, "radar.db"))
SECRET_KEY = s("SECRET_KEY")                      # encrypts Telegram sessions; losing it = reconnect accounts
ADMIN_LOGIN = s("ADMIN_LOGIN", "admin")
ADMIN_PASSWORD = s("ADMIN_PASSWORD")              # used once, to create the first user
COOKIE_SECURE = s("COOKIE_SECURE", "on") == "on"
PUBLIC_URL = s("PUBLIC_URL").rstrip("/")
TZ = s("TZ_NAME", "Europe/Vilnius")
SCHEDULER = s("SCHEDULER", "on") == "on"

COLLECT_EVERY_MIN = max(5, i("COLLECT_EVERY_MIN", 20))
SLOW_EVERY_MIN = i("SLOW_EVERY_MIN", 60)       # channels without an active repost route
MAX_SOURCES = i("MAX_SOURCES", 400)            # automatic selection stops adding here
VET_PER_RUN = i("VET_PER_RUN", 60)
BACKFILL_PAGES = i("BACKFILL_PAGES", 8)
REQUEST_DELAY_MS = i("REQUEST_DELAY_MS", 1500)
COMMENTS_PER_POST = i("COMMENTS_PER_POST", 80)
RETENTION_DAYS = i("RETENTION_DAYS", 180)

TG_API_ID = i("TELEGRAM_API_ID", 0)
TG_API_HASH = s("TELEGRAM_API_HASH")

ANTHROPIC_API_KEY = s("ANTHROPIC_API_KEY")
MODEL_FAST = s("MODEL_FAST", "claude-haiku-5-5")
MODEL_SMART = s("MODEL_SMART", "claude-sonnet-5-6")
AI_DAILY_TOKENS = i("AI_DAILY_TOKENS", 3_000_000)
ANALYZE_DAYS = i("ANALYZE_DAYS", 14)
ANALYZE_WAIT_H = i("ANALYZE_WAIT_H", 6)        # let a quiet channel gather a few posts before paying to read them

BOT_TOKEN = s("PUBLISH_BOT_TOKEN")
AUTO_PUBLISH = s("AUTO_PUBLISH", "off").lower() == "on"
REPORT_CHAT_ID = s("REPORT_CHAT_ID")
ALERT_CHAT_ID = s("ALERT_CHAT_ID")
DIGEST_HOUR = i("DIGEST_HOUR", 8)
WEEKLY_WEEKDAY = i("WEEKLY_WEEKDAY", 0)

# Optional. External sources work without these; X and Threads use them when public pages are blocked.
X_AUTH_TOKEN = s("X_AUTH_TOKEN")
X_CT0 = s("X_CT0")
X_COOKIE = s("X_COOKIE")
X_RSS_BRIDGE = s("X_RSS_BRIDGE").rstrip("/")
THREADS_RSS_BRIDGE = s("THREADS_RSS_BRIDGE").rstrip("/")
