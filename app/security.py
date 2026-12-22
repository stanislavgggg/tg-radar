import base64
import hashlib
import hmac
import secrets
import time
from collections import defaultdict

from cryptography.fernet import Fernet, InvalidToken

from . import config, db

SESSION_DAYS = 14
_fails = defaultdict(list)


def hash_pw(pw):
    salt = secrets.token_bytes(16)
    return salt.hex() + ":" + hashlib.scrypt(pw.encode(), salt=salt, n=2**14, r=8, p=1).hex()


def check_pw(pw, stored):
    salt, h = stored.split(":")
    return hmac.compare_digest(hashlib.scrypt(pw.encode(), salt=bytes.fromhex(salt), n=2**14, r=8, p=1).hex(), h)


DUMMY = hash_pw("nobody")


def _fernet():
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(config.SECRET_KEY.encode()).digest()))


def encrypt(s):
    return _fernet().encrypt(s.encode()).decode()


def decrypt(s):
    try:
        return _fernet().decrypt(s.encode()).decode()
    except InvalidToken:
        raise RuntimeError("Session can't be decrypted: SECRET_KEY has changed. Connect the account again.")


def blocked(key, limit=8, window=900):
    _fails[key] = [t for t in _fails[key] if t > time.time() - window]
    return len(_fails[key]) >= limit


def login(login_, pw, ip):
    """Returns a session token, None for a wrong password, or raises when there were too many attempts."""
    keys = (f"ip:{ip}", f"u:{login_.lower()}")
    if any(blocked(k) for k in keys):
        raise PermissionError
    u = db.one("SELECT * FROM users WHERE login=? AND active=1", (login_,))
    if not check_pw(pw, u["pw"] if u else DUMMY) or not u:
        for k in keys:
            _fails[k].append(time.time())
        return None
    for k in keys:
        _fails.pop(k, None)
    token = secrets.token_urlsafe(32)
    db.run("INSERT INTO sessions VALUES(?,?,?)", (digest(token), u["id"], db.now() + SESSION_DAYS * 86400))
    return token


def digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


def user_for(token):
    return token and db.one("SELECT u.id,u.login,u.name,u.role FROM sessions s JOIN users u ON u.id=s.user_id "
                            "WHERE s.token=? AND s.expires>? AND u.active=1", (digest(token), db.now()))


def bootstrap():
    if db.val("SELECT COUNT(*) FROM users"):
        return
    if len(config.ADMIN_PASSWORD) < 10:
        raise SystemExit("First start: set ADMIN_PASSWORD (10+ characters) to create the first user")
    db.run("INSERT INTO users(login,name,role,pw,created) VALUES(?,?,'admin',?,?)",
           (config.ADMIN_LOGIN, config.ADMIN_LOGIN, hash_pw(config.ADMIN_PASSWORD), db.now()))
