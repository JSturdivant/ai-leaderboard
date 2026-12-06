"""Accounts, sessions and API keys.

* Passwords: scrypt (N=2^14, r=8, p=1) with a per-user salt, compared in constant time.
* Sessions: 256-bit random tokens in an HttpOnly, SameSite=Lax cookie; only an HMAC of the token is stored.
* API keys: "mf_live_" + 32 random characters, shown once; stored as an HMAC with a short display prefix.
* CSRF: every state-changing browser request must carry X-Requested-With (a custom header a cross-site form
  cannot send) and, when present, an Origin on the allowed list. Enforced in server.py.
"""

import hashlib
import hmac
import re
import secrets
import time

from . import db, settings, tenants

SESSION_DAYS = 30
COOKIE = "mf_session"
EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,190}\.[^@\s]{2,}$")
_DUMMY_HASH = None


class AuthError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


# ── passwords ────────────────────────────────────────────────────────────────────────
def hash_password(pw, salt=None, n=2 ** 14, r=8, p=1):
    salt = salt or secrets.token_bytes(16)
    dk = hashlib.scrypt(pw.encode("utf-8"), salt=salt, n=n, r=r, p=p, maxmem=64 * 1024 * 1024, dklen=32)
    return f"scrypt${n}${r}${p}${salt.hex()}${dk.hex()}"


def check_password(pw, stored):
    try:
        _, n, r, p, salt, want = stored.split("$")
        got = hash_password(pw, bytes.fromhex(salt), int(n), int(r), int(p)).split("$")[-1]
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(got, want)


def _token_hash(token):
    return hmac.new(settings.get().secret_key.encode(), token.encode(), hashlib.sha256).hexdigest()


# ── accounts ─────────────────────────────────────────────────────────────────────────
def normalise_email(email):
    email = (email or "").strip().lower()
    if not EMAIL_RE.match(email):
        raise AuthError("Enter a valid email address")
    return email


def signup(email, password, name="", own_workspace=True):
    """Create the user, their workspace (Free plan, starter aliases) and the owner membership.

    own_workspace=False (joining through an invitation) creates only the account; returns (user id, workspace id or None)."""
    email = normalise_email(email)
    if not isinstance(password, str) or len(password) < 8:
        raise AuthError("Use at least 8 characters for your password")
    if len(password) > 200:
        raise AuthError("That password is too long")
    name = (name or "").strip()[:80]
    pw_hash = hash_password(password)
    now = time.time()
    uid, wsid = db.new_id("usr"), db.new_id("ws")
    with db.tx() as c:
        if c.execute("SELECT 1 FROM users WHERE email=?", (email,)).fetchone():
            raise AuthError("An account with that email already exists. Sign in instead.", 409)
        c.execute("INSERT INTO users (id, email, name, pw_hash, created_at) VALUES (?,?,?,?,?)", (uid, email, name, pw_hash, now))
        if own_workspace:
            ws_name = f"{name.split()[0]}'s workspace" if name else "My workspace"
            c.execute("INSERT INTO workspaces (id, name, plan, created_at) VALUES (?,?,?,?)", (wsid, ws_name, "free", now))
            c.execute("INSERT INTO members (workspace_id, user_id, role, created_at) VALUES (?,?,?,?)", (wsid, uid, "owner", now))
    if not own_workspace:
        db.event("signup", None, uid, via="invite")
        return uid, None
    tenants.init_workspace(wsid, starter=True)
    db.event("signup", wsid, uid)
    return uid, wsid


def login(email, password):
    try:
        email = normalise_email(email)
    except AuthError:
        email = ""
    u = db.one("SELECT * FROM users WHERE email=?", email) if email else None
    if not u:
        global _DUMMY_HASH
        _DUMMY_HASH = _DUMMY_HASH or hash_password("not-a-real-password")
        check_password(password or "", _DUMMY_HASH)  # same work either way: no account-existence timing leak
        raise AuthError("Email or password is incorrect", 401)
    if not check_password(password or "", u["pw_hash"]):
        raise AuthError("Email or password is incorrect", 401)
    db.run("UPDATE users SET last_login_at=? WHERE id=?", time.time(), u["id"])
    return u


def default_workspace(user_id):
    r = db.one("SELECT workspace_id FROM members WHERE user_id=? ORDER BY created_at LIMIT 1", user_id)
    return r["workspace_id"] if r else None


# ── sessions ─────────────────────────────────────────────────────────────────────────
def create_session(user_id, workspace_id):
    token = secrets.token_urlsafe(32)
    now = time.time()
    db.run("INSERT INTO sessions (token_hash, user_id, workspace_id, created_at, expires_at) VALUES (?,?,?,?,?)",
           _token_hash(token), user_id, workspace_id, now, now + SESSION_DAYS * 86400)
    return token


def session(token):
    """(user, workspace, role) for a live session token, else None."""
    if not token or len(token) > 100:
        return None
    s = db.one("SELECT * FROM sessions WHERE token_hash=?", _token_hash(token))
    if not s or s["expires_at"] < time.time():
        return None
    m = db.one("SELECT role FROM members WHERE workspace_id=? AND user_id=?", s["workspace_id"], s["user_id"])
    if not m:  # removed from the workspace since signing in: move to another of theirs, if any
        other = default_workspace(s["user_id"])
        if not other:
            return None
        db.run("UPDATE sessions SET workspace_id=? WHERE token_hash=?", other, s["token_hash"])
        s["workspace_id"] = other
        m = db.one("SELECT role FROM members WHERE workspace_id=? AND user_id=?", other, s["user_id"])
    user = db.one("SELECT id, email, name, created_at, email_verified_at FROM users WHERE id=?", s["user_id"])
    ws = db.one("SELECT * FROM workspaces WHERE id=?", s["workspace_id"])
    return (user, ws, m["role"]) if user and ws else None


def end_session(token):
    if token:
        db.run("DELETE FROM sessions WHERE token_hash=?", _token_hash(token))


def cookie_header(token, max_age=SESSION_DAYS * 86400):
    parts = [f"{COOKIE}={token}", "Path=/", "HttpOnly", "SameSite=Lax", f"Max-Age={max_age}"]
    if settings.get().secure_cookies:
        parts.append("Secure")
    return "; ".join(parts)


# ── API keys ─────────────────────────────────────────────────────────────────────────
def create_key(workspace_id, name):
    name = (name or "").strip()[:60] or "API key"
    raw = "mf_live_" + secrets.token_urlsafe(24)
    kid = db.new_id("key")
    db.run("INSERT INTO api_keys (id, workspace_id, name, prefix, key_hash, created_at) VALUES (?,?,?,?,?,?)",
           kid, workspace_id, name, raw[:12], _token_hash(raw), time.time())
    return {"id": kid, "name": name, "prefix": raw[:12], "key": raw}


def list_keys(workspace_id):
    return db.all_("SELECT id, name, prefix, created_at, last_used_at FROM api_keys "
                   "WHERE workspace_id=? AND revoked_at IS NULL ORDER BY created_at", workspace_id)


def revoke_key(workspace_id, key_id):
    cur = db.run("UPDATE api_keys SET revoked_at=? WHERE id=? AND workspace_id=? AND revoked_at IS NULL",
                 time.time(), key_id, workspace_id)
    return cur.rowcount > 0


def key_workspace(raw):
    """The workspace an API key belongs to (and marks it used), or None."""
    if not raw or not raw.startswith("mf_") or len(raw) > 100:
        return None
    k = db.one("SELECT id, workspace_id FROM api_keys WHERE key_hash=? AND revoked_at IS NULL", _token_hash(raw))
    if not k:
        return None
    db.run("UPDATE api_keys SET last_used_at=? WHERE id=?", time.time(), k["id"])
    return db.one("SELECT * FROM workspaces WHERE id=?", k["workspace_id"])


# ── single-use tokens: email verification, password reset, invitations ──────────────────
ROLES = ("owner", "admin", "member", "viewer")
INVITE_ROLES = ("admin", "member", "viewer")
TTL = {"verify": 3 * 86400, "reset": 3600, "invite": 7 * 86400}


def create_token(kind, user_id=None, email=None, workspace_id=None, role=None, created_by=None):
    raw = secrets.token_urlsafe(32)
    tid = db.new_id("tok")
    now = time.time()
    db.run("INSERT INTO auth_tokens (id, token_hash, kind, user_id, email, workspace_id, role, created_by, created_at, expires_at) "
           "VALUES (?,?,?,?,?,?,?,?,?,?)", tid, _token_hash(raw), kind, user_id, email, workspace_id, role, created_by, now, now + TTL[kind])
    return tid, raw


def find_token(kind, raw):
    """A live (unused, unexpired) token of this kind, else None."""
    if not raw or len(raw) > 100:
        return None
    t = db.one("SELECT * FROM auth_tokens WHERE token_hash=? AND kind=?", _token_hash(raw), kind)
    if not t or t["used_at"] or t["expires_at"] < time.time():
        return None
    return t


def use_token(tid):
    db.run("UPDATE auth_tokens SET used_at=? WHERE id=?", time.time(), tid)


def is_verified(user_id):
    u = db.one("SELECT email_verified_at FROM users WHERE id=?", user_id)
    return bool(u and u["email_verified_at"])


def send_verification(user, base_url):
    from . import mail
    db.run("UPDATE auth_tokens SET used_at=? WHERE user_id=? AND kind='verify' AND used_at IS NULL", time.time(), user["id"])
    _, raw = create_token("verify", user_id=user["id"], email=user["email"])
    mail.send(user["email"], "Confirm your email for League of Models",
              f"Hi{(' ' + user['name'].split()[0]) if user.get('name') else ''},\n\nConfirm your email address to finish setting up "
              f"your workspace:\n\n{base_url}/verify?token={raw}\n\nThe link works for 3 days." + mail.footer())


def verify_email(raw):
    t = find_token("verify", raw)
    if not t:
        raise AuthError("This confirmation link has expired or was already used. Sign in to get a new one.", 400)
    use_token(t["id"])
    db.run("UPDATE users SET email_verified_at=COALESCE(email_verified_at, ?) WHERE id=?", time.time(), t["user_id"])
    return t["user_id"]


def request_password_reset(email, base_url):
    """Email a reset link if the account exists. Never reveals whether it does."""
    from . import mail
    try:
        email = normalise_email(email)
    except AuthError:
        return
    u = db.one("SELECT id, email, name FROM users WHERE email=?", email)
    if not u:
        return
    db.run("UPDATE auth_tokens SET used_at=? WHERE user_id=? AND kind='reset' AND used_at IS NULL", time.time(), u["id"])
    _, raw = create_token("reset", user_id=u["id"], email=u["email"])
    mail.send(u["email"], "Reset your League of Models password",
              f"Someone (hopefully you) asked to reset the password for {u['email']}.\n\nChoose a new password here:\n\n"
              f"{base_url}/reset?token={raw}\n\nThe link works for 1 hour. If you didn't ask for this, ignore this email: "
              "your password stays the same." + mail.footer())
    db.event("password.reset_requested", None, u["id"])


def _check_new_password(password):
    if not isinstance(password, str) or len(password) < 8:
        raise AuthError("Use at least 8 characters for your password")
    if len(password) > 200:
        raise AuthError("That password is too long")


def reset_password(raw, password):
    """Set a new password from a reset link; every existing session of the account is signed out."""
    t = find_token("reset", raw)
    if not t:
        raise AuthError("This reset link has expired or was already used. Ask for a new one.", 400)
    _check_new_password(password)
    use_token(t["id"])
    db.run("UPDATE users SET pw_hash=?, email_verified_at=COALESCE(email_verified_at, ?) WHERE id=?",
           hash_password(password), time.time(), t["user_id"])
    db.run("DELETE FROM sessions WHERE user_id=?", t["user_id"])
    db.event("password.reset", None, t["user_id"])
    return db.one("SELECT * FROM users WHERE id=?", t["user_id"])


def change_password(user_id, current, password, keep_token=None):
    u = db.one("SELECT pw_hash FROM users WHERE id=?", user_id)
    if not u or not check_password(current or "", u["pw_hash"]):
        raise AuthError("Your current password is incorrect", 400)
    _check_new_password(password)
    db.run("UPDATE users SET pw_hash=? WHERE id=?", hash_password(password), user_id)
    if keep_token:  # sign out every other session
        db.run("DELETE FROM sessions WHERE user_id=? AND token_hash<>?", user_id, _token_hash(keep_token))


def switch_session_workspace(token, user_id, workspace_id):
    if not db.one("SELECT 1 AS ok FROM members WHERE workspace_id=? AND user_id=?", workspace_id, user_id):
        raise AuthError("You are not a member of that workspace", 403)
    db.run("UPDATE sessions SET workspace_id=? WHERE token_hash=?", workspace_id, _token_hash(token))


def create_workspace(user_id, name):
    name = (name or "").strip()[:60]
    if not name:
        raise AuthError("Give the workspace a name")
    wsid = db.new_id("ws")
    now = time.time()
    with db.tx() as c:
        c.execute("INSERT INTO workspaces (id, name, plan, created_at) VALUES (?,?,?,?)", (wsid, name, "free", now))
        c.execute("INSERT INTO members (workspace_id, user_id, role, created_at) VALUES (?,?,?,?)", (wsid, user_id, "owner", now))
    tenants.init_workspace(wsid, starter=True)
    return wsid


def workspaces_of(user_id):
    return db.all_("SELECT w.id, w.name, w.plan, m.role FROM members m JOIN workspaces w ON w.id=m.workspace_id "
                   "WHERE m.user_id=? ORDER BY m.created_at", user_id)


# ── invitations ──────────────────────────────────────────────────────────────────────────
def pending_invites(workspace_id):
    return db.all_("SELECT id, email, role, created_by, created_at, expires_at FROM auth_tokens WHERE workspace_id=? "
                   "AND kind='invite' AND used_at IS NULL AND expires_at>? ORDER BY created_at", workspace_id, time.time())


def invite(ws, inviter, email, role, base_url):
    """Email an invitation; an account is created (or an existing one joins) when it is accepted."""
    from . import mail
    email = normalise_email(email)
    role = role if role in INVITE_ROLES else "member"
    if db.one("SELECT 1 AS ok FROM members m JOIN users u ON u.id=m.user_id WHERE m.workspace_id=? AND u.email=?", ws["id"], email):
        raise AuthError(f"{email} is already a member of this workspace", 409)
    db.run("UPDATE auth_tokens SET used_at=? WHERE workspace_id=? AND kind='invite' AND email=? AND used_at IS NULL",
           time.time(), ws["id"], email)  # re-inviting replaces the old link
    tid, raw = create_token("invite", email=email, workspace_id=ws["id"], role=role, created_by=inviter["id"])
    who = inviter.get("name") or inviter["email"]
    mail.send(email, f"{who} invited you to {ws['name']} on League of Models",
              f"{who} ({inviter['email']}) invited you to join the {ws['name']} workspace on League of Models as {'an' if role == 'admin' else 'a'} {role}.\n\n"
              f"Accept the invitation:\n\n{base_url}/invite?token={raw}\n\nThe link works for 7 days." + mail.footer())
    return tid


def invite_info(raw):
    t = find_token("invite", raw)
    if not t:
        return None
    ws = db.one("SELECT id, name FROM workspaces WHERE id=?", t["workspace_id"])
    by = db.one("SELECT name, email FROM users WHERE id=?", t["created_by"]) or {}
    has_account = bool(db.one("SELECT 1 AS ok FROM users WHERE email=?", t["email"]))
    return {"workspace": ws["name"] if ws else "", "email": t["email"], "role": t["role"],
            "invited_by": by.get("name") or by.get("email") or "", "has_account": has_account}


def accept_invite(raw, user):
    """Join the inviting workspace. The signed-in account must own the invited email address."""
    t = find_token("invite", raw)
    if not t:
        raise AuthError("This invitation has expired, was revoked or was already used. Ask for a new one.", 400)
    if t["email"] != user["email"]:
        raise AuthError(f"This invitation is for {t['email']}. Sign in with that address to accept it.", 403)
    use_token(t["id"])
    db.run("INSERT OR IGNORE INTO members (workspace_id, user_id, role, created_at) VALUES (?,?,?,?)",
           t["workspace_id"], user["id"], t["role"] or "member", time.time())
    db.run("UPDATE users SET email_verified_at=COALESCE(email_verified_at, ?) WHERE id=?", time.time(), user["id"])  # they got the email
    return t
