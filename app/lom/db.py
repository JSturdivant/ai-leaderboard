"""SQLite storage for the SaaS layer (stdlib sqlite3, WAL mode, one connection per thread).

SQLite comfortably serves a single app instance with thousands of workspaces. The schema is plain SQL with
TEXT ids and JSON columns so it ports to Postgres unchanged when the app runs as several instances
(see docs/ARCHITECTURE.md). Migrations are append-only: add a new entry to MIGRATIONS, never edit one.
"""

import json
import os
import secrets
import sqlite3
import threading
import time
from contextlib import contextmanager

from . import settings

MIGRATIONS = [
    # 1: accounts, workspaces, sessions, keys, settings, recommendations, billing, usage, audit
    """
    CREATE TABLE users (
        id TEXT PRIMARY KEY, email TEXT NOT NULL UNIQUE, name TEXT NOT NULL DEFAULT '',
        pw_hash TEXT NOT NULL, created_at REAL NOT NULL, last_login_at REAL
    );
    CREATE TABLE workspaces (
        id TEXT PRIMARY KEY, name TEXT NOT NULL, plan TEXT NOT NULL DEFAULT 'free',
        plan_status TEXT NOT NULL DEFAULT 'active', plan_interval TEXT, current_period_end REAL,
        seats INTEGER NOT NULL DEFAULT 1, stripe_customer_id TEXT, stripe_subscription_id TEXT,
        created_at REAL NOT NULL
    );
    CREATE TABLE members (
        workspace_id TEXT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
        user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        role TEXT NOT NULL DEFAULT 'member', created_at REAL NOT NULL,
        PRIMARY KEY (workspace_id, user_id)
    );
    CREATE INDEX members_user ON members(user_id);
    CREATE TABLE sessions (
        token_hash TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        workspace_id TEXT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
        created_at REAL NOT NULL, expires_at REAL NOT NULL
    );
    CREATE TABLE api_keys (
        id TEXT PRIMARY KEY, workspace_id TEXT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
        name TEXT NOT NULL, prefix TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE,
        created_at REAL NOT NULL, last_used_at REAL, revoked_at REAL
    );
    CREATE INDEX api_keys_ws ON api_keys(workspace_id);
    CREATE TABLE ws_settings (
        workspace_id TEXT PRIMARY KEY REFERENCES workspaces(id) ON DELETE CASCADE,
        data TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 1, updated_at REAL NOT NULL
    );
    CREATE TABLE ws_recommendations (
        workspace_id TEXT PRIMARY KEY REFERENCES workspaces(id) ON DELETE CASCADE,
        data TEXT NOT NULL, updated_at REAL NOT NULL
    );
    CREATE TABLE pick_history (
        id INTEGER PRIMARY KEY AUTOINCREMENT, workspace_id TEXT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
        alias TEXT NOT NULL, from_model TEXT, to_model TEXT, at REAL NOT NULL
    );
    CREATE INDEX pick_history_ws ON pick_history(workspace_id, at);
    CREATE TABLE usage (
        workspace_id TEXT NOT NULL, day TEXT NOT NULL, metric TEXT NOT NULL, count INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (workspace_id, day, metric)
    );
    CREATE TABLE events (
        id INTEGER PRIMARY KEY AUTOINCREMENT, workspace_id TEXT, user_id TEXT, type TEXT NOT NULL,
        data TEXT, at REAL NOT NULL
    );
    CREATE INDEX events_ws ON events(workspace_id, at);
    CREATE TABLE billing_events (id TEXT PRIMARY KEY, type TEXT NOT NULL, received_at REAL NOT NULL);
    """,
    # 2: model routing: the live route per alias, history kinds, gateway request log, provider credentials
    """
    ALTER TABLE pick_history ADD COLUMN kind TEXT NOT NULL DEFAULT 'pick';
    CREATE TABLE ws_routes (
        workspace_id TEXT PRIMARY KEY REFERENCES workspaces(id) ON DELETE CASCADE,
        data TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 1, updated_at REAL NOT NULL
    );
    CREATE TABLE route_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT, workspace_id TEXT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
        alias TEXT, model TEXT, status INTEGER, attempts INTEGER NOT NULL DEFAULT 1, latency_ms INTEGER,
        prompt_tokens INTEGER, completion_tokens INTEGER, cost_usd REAL, stream INTEGER NOT NULL DEFAULT 0,
        error TEXT, at REAL NOT NULL
    );
    CREATE INDEX route_log_ws ON route_log(workspace_id, at);
    CREATE TABLE provider_keys (
        workspace_id TEXT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE, provider TEXT NOT NULL,
        sealed TEXT NOT NULL, hint TEXT NOT NULL, created_at REAL NOT NULL,
        PRIMARY KEY (workspace_id, provider)
    );
    """,
    # 3: the Chooser's audit log (every /v1/choose request and its answer); the gateway is retired, so the
    #    provider credentials it held are deleted (League of Models never stores model-provider keys)
    """
    CREATE TABLE chooser_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT, workspace_id TEXT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
        at REAL NOT NULL, status INTEGER NOT NULL, via TEXT, agent TEXT, session_id TEXT, profile TEXT,
        decision TEXT, model TEXT, provider TEXT, incumbent TEXT, default_model TEXT, reasoning_effort TEXT,
        category TEXT, complexity TEXT, expected_usd REAL, saved_usd REAL, took_ms REAL, error TEXT,
        request TEXT, response TEXT, request_bytes INTEGER, truncated INTEGER NOT NULL DEFAULT 0
    );
    CREATE INDEX chooser_log_ws ON chooser_log(workspace_id, id);
    CREATE INDEX chooser_log_session ON chooser_log(workspace_id, session_id, id);
    DELETE FROM provider_keys;
    """,
    # 4: enterprise accounts: email verification, single-use tokens (verify, password reset, invitations),
    #    API key scopes and expiry, the webhook delivery log, and audit-log queries by type
    """
    ALTER TABLE users ADD COLUMN email_verified_at REAL;
    CREATE TABLE auth_tokens (
        id TEXT PRIMARY KEY, token_hash TEXT NOT NULL UNIQUE, kind TEXT NOT NULL,
        user_id TEXT REFERENCES users(id) ON DELETE CASCADE, email TEXT,
        workspace_id TEXT REFERENCES workspaces(id) ON DELETE CASCADE, role TEXT, created_by TEXT,
        created_at REAL NOT NULL, expires_at REAL NOT NULL, used_at REAL
    );
    CREATE INDEX auth_tokens_ws ON auth_tokens(workspace_id, kind);
    CREATE INDEX auth_tokens_user ON auth_tokens(user_id, kind);
    ALTER TABLE api_keys ADD COLUMN scopes TEXT NOT NULL DEFAULT 'read,choose';
    ALTER TABLE api_keys ADD COLUMN expires_at REAL;
    ALTER TABLE api_keys ADD COLUMN created_by TEXT;
    ALTER TABLE api_keys ADD COLUMN last_used_ip TEXT;
    CREATE TABLE webhook_deliveries (
        id INTEGER PRIMARY KEY AUTOINCREMENT, workspace_id TEXT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
        event TEXT NOT NULL, url TEXT NOT NULL, status INTEGER, ok INTEGER NOT NULL DEFAULT 0, error TEXT,
        took_ms INTEGER, attempt INTEGER NOT NULL DEFAULT 1, body TEXT, at REAL NOT NULL
    );
    CREATE INDEX webhook_deliveries_ws ON webhook_deliveries(workspace_id, id);
    CREATE INDEX events_ws_type ON events(workspace_id, type, at);
    UPDATE users SET email_verified_at = created_at;
    """,
    # 5: where each session signed in from (for the active-sessions list) and quota alerts already sent
    """
    ALTER TABLE sessions ADD COLUMN ip TEXT;
    ALTER TABLE sessions ADD COLUMN user_agent TEXT;
    ALTER TABLE sessions ADD COLUMN last_seen_at REAL;
    CREATE INDEX sessions_user ON sessions(user_id);
    """,
    # 6: the Chooser log shows its triage (ask-first: how much the conversation counted) and its switch math in dollars
    """
    ALTER TABLE chooser_log ADD COLUMN task_type TEXT;
    ALTER TABLE chooser_log ADD COLUMN confidence REAL;
    ALTER TABLE chooser_log ADD COLUMN complexity_score REAL;
    ALTER TABLE chooser_log ADD COLUMN dependence TEXT;
    ALTER TABLE chooser_log ADD COLUMN context_weight REAL;
    ALTER TABLE chooser_log ADD COLUMN transport_usd REAL;
    ALTER TABLE chooser_log ADD COLUMN switch_net_usd REAL;
    """,
    # 7: the Chooser log shows each call's mode and the constraints that were enforced (after the mode merge)
    """
    ALTER TABLE chooser_log ADD COLUMN mode_name TEXT;
    ALTER TABLE chooser_log ADD COLUMN constraints TEXT;
    """,
    # 8: calibration from usage (calibration.py): tokenizer ratios per vendor and thinking ratios per model
    """
    CREATE TABLE chooser_calibration (
        workspace_id TEXT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE, kind TEXT NOT NULL, key TEXT NOT NULL,
        n INTEGER NOT NULL, ratio REAL NOT NULL, updated_at REAL NOT NULL, PRIMARY KEY (workspace_id, kind, key)
    );
    """,
    # 9: the Chooser time tax (timetax.py): the server's and the agent's time per call, calls that got no answer,
    #    the call's place in its turn, and the answer's id (the agent reports its own time with the next request)
    """
    ALTER TABLE chooser_log ADD COLUMN choice_id TEXT;
    ALTER TABLE chooser_log ADD COLUMN server_ms REAL;
    ALTER TABLE chooser_log ADD COLUMN client_ms REAL;
    ALTER TABLE chooser_log ADD COLUMN failed_ms REAL;
    ALTER TABLE chooser_log ADD COLUMN call_index INTEGER;
    CREATE INDEX chooser_log_choice ON chooser_log(workspace_id, choice_id);
    """,
    # 10: the cost basis learned from usage (workload.py): decayed token sums per workspace and the published mix;
    #     per-session answer lengths and the prediction awaiting the session's next billed usage
    """
    CREATE TABLE workload_mix (
        workspace_id TEXT PRIMARY KEY REFERENCES workspaces(id) ON DELETE CASCADE, data TEXT NOT NULL,
        published TEXT, published_at REAL, updated_at REAL NOT NULL
    );
    CREATE TABLE chooser_sessions (
        workspace_id TEXT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE, session_id TEXT NOT NULL,
        n INTEGER NOT NULL DEFAULT 0, log_out REAL, pending_tokens REAL, pending_complexity TEXT, updated_at REAL NOT NULL,
        PRIMARY KEY (workspace_id, session_id)
    );
    CREATE INDEX chooser_sessions_age ON chooser_sessions(updated_at);
    """,
    # 11: what the Chooser remembers about a session between calls (sessionstate.py): the model the user pinned by
    #     changing the agent's model mid-session, and models whose calls just failed (a retry of the same call)
    """
    CREATE TABLE chooser_session_state (
        workspace_id TEXT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE, session_id TEXT NOT NULL,
        first_default TEXT, last_default TEXT, pinned_model TEXT, pin_source TEXT, failures TEXT,
        last_fp TEXT, last_model TEXT, last_at REAL, updated_at REAL NOT NULL,
        PRIMARY KEY (workspace_id, session_id)
    );
    CREATE INDEX chooser_session_state_age ON chooser_session_state(updated_at);
    """,
]

_local = threading.local()
_init_lock = threading.Lock()
_initialised = set()


def new_id(prefix):
    return f"{prefix}_{secrets.token_hex(8)}"


def _private(path):
    """The database holds password hashes, emails, sessions and agents' Chooser requests: owner-only (0600) for the
    file and its -wal / -shm companions (SQLite creates those with the database file's permissions)."""
    if str(path) == ":memory:":
        return
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if not path.exists():
        os.close(os.open(path, os.O_WRONLY | os.O_CREAT, 0o600))
    for p in (path, path.with_name(path.name + "-wal"), path.with_name(path.name + "-shm")):
        try:
            if p.exists() and p.stat().st_mode & 0o077:
                os.chmod(p, 0o600)
        except OSError:  # not ours to change (e.g. a read-only mount): never refuse to start over it
            pass


def _connect(path):
    _private(path)
    conn = sqlite3.connect(str(path), timeout=10, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=10000")
    return conn


def migrate(conn):
    conn.execute("CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL)")
    row = conn.execute("SELECT version FROM schema_version").fetchone()
    have = row["version"] if row else 0
    for i, sql in enumerate(MIGRATIONS[have:], start=have + 1):
        conn.executescript("BEGIN;" + sql + ";COMMIT;")
        conn.execute("DELETE FROM schema_version")
        conn.execute("INSERT INTO schema_version VALUES (?)", (i,))


def conn():
    path = settings.get().db_path
    c = getattr(_local, "conns", {}).get(str(path))
    if c is None:
        c = _connect(path)
        with _init_lock:
            if str(path) not in _initialised:
                migrate(c)
                _initialised.add(str(path))
        _local.__dict__.setdefault("conns", {})[str(path)] = c
    return c


def release():
    """Close this thread's connections (the server calls it after every request: one thread per request)."""
    for c in getattr(_local, "conns", {}).values():
        try:
            c.close()
        except sqlite3.Error:
            pass
    _local.__dict__["conns"] = {}
    _local.actor = None


@contextmanager
def tx():
    c = conn()
    c.execute("BEGIN IMMEDIATE")
    try:
        yield c
        c.execute("COMMIT")
    except BaseException:
        c.execute("ROLLBACK")
        raise


def one(sql, *args):
    r = conn().execute(sql, args).fetchone()
    return dict(r) if r else None


def all_(sql, *args):
    return [dict(r) for r in conn().execute(sql, args).fetchall()]


def iter_(sql, *args):
    """Rows one at a time (a cursor, not a list): for results too large to hold in memory, e.g. a full export."""
    for r in conn().execute(sql, args):
        yield dict(r)


def run(sql, *args):
    return conn().execute(sql, args)


def set_actor(user_id, ip=None):
    """Who is acting in this thread (the server sets it per request): events without a user are attributed to them."""
    _local.actor = (user_id, ip)


def event(type_, workspace_id=None, user_id=None, **data):
    """Audit trail and product analytics in one table (signups, upgrades, key changes, ...)."""
    actor = getattr(_local, "actor", None)
    if actor:
        user_id = user_id or actor[0]
        if actor[1] and "ip" not in data:
            data["ip"] = actor[1]
    run("INSERT INTO events (workspace_id, user_id, type, data, at) VALUES (?,?,?,?,?)",
        workspace_id, user_id, type_, json.dumps(data) if data else None, time.time())


def bump_usage(workspace_id, metric, n=1, day=None):
    day = day or time.strftime("%Y-%m-%d", time.gmtime())
    run("INSERT INTO usage (workspace_id, day, metric, count) VALUES (?,?,?,?) "
        "ON CONFLICT(workspace_id, day, metric) DO UPDATE SET count = count + excluded.count",
        workspace_id, day, metric, n)
    r = one("SELECT count FROM usage WHERE workspace_id=? AND day=? AND metric=?", workspace_id, day, metric)
    return r["count"] if r else n


def usage_series(workspace_id, metric, days):
    """[(day, count)] for the last `days` UTC days, oldest first, with zero-filled gaps."""
    now = time.time()
    keys = [time.strftime("%Y-%m-%d", time.gmtime(now - i * 86400)) for i in range(days - 1, -1, -1)]
    rows = {r["day"]: r["count"] for r in all_("SELECT day, count FROM usage WHERE workspace_id=? AND metric=? AND day>=?",
                                                  workspace_id, metric, keys[0])}
    return [(d, rows.get(d, 0)) for d in keys]


def usage_today(workspace_id, metric):
    r = one("SELECT count FROM usage WHERE workspace_id=? AND day=? AND metric=?",
            workspace_id, time.strftime("%Y-%m-%d", time.gmtime()), metric)
    return r["count"] if r else 0
