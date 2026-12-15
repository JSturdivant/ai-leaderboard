"""What the Chooser remembers about an agent session between calls: the model the user pinned, and models whose calls
just failed (docs/CHOOSER_ALGORITHM.md, "Session memory"; the Dec 2026 log review, docs/CHOOSER_LOG_REVIEW.md).

* **Pin.** The agent's own model (`default_model`) is what the user configured. When it changes in the middle of a
  session (Hermes's /model, another agent's model picker), the user chose a model, and the Chooser keeps the session
  on it: it reported that switch back to a cheaper model as $87 of "savings" in one afternoon. The pin lasts until the
  user picks the session's original model again, changes the Chooser mode, or the client clears it
  (`metadata.pinned_model: false`). A client can also pin directly (`metadata.pinned_model: "<model id>"`).
* **Failures.** An agent retries a call that failed (a 429 from a shared pool, a provider error) by asking again for
  the same call: the same `api_call_index` and the same request, with no usage reported in between. The model chosen
  for the failed attempt is then avoided for FAILURE_COOLDOWN seconds, so the retry goes elsewhere instead of back
  into the same rate limit (50 such retries re-picked a rate-limited free SKU in Dec 2026). A client can say it is
  retrying (`metadata.retry: true`).

State is per workspace and session, kept in `chooser_session_state` and forgotten with the session (workload.SESSION_TTL).
The public beta key keeps none.
"""

import hashlib
import json
import time

from . import db

RETRY_WINDOW = 300        # s: the same call asked again within this is a retry of a call that failed
FAILURE_COOLDOWN = 600    # s: a model whose call failed is avoided for this long
MAX_FAILURES = 8          # models remembered per session


class StateError(ValueError):
    def __init__(self, field, message):
        super().__init__(f"{field}: {message}")
        self.field = field


def parse_pin(v, field="metadata.pinned_model"):
    """None (not given), False (clear the pin) or a model id."""
    if v is None or v is False:
        return v
    if not isinstance(v, str) or not 0 < len(v.strip()) <= 200:
        raise StateError(field, 'must be a model id like "anthropic/claude-opus-5.5", or false to clear the pin')
    return v.strip()


def fingerprint(body):
    """What identifies one model call of a session: its place in the turn, the size of the request and its last
    message. A retry repeats all three; the next call changes at least one."""
    meta = body.get("metadata") if isinstance(body.get("metadata"), dict) else {}
    msgs = body.get("messages") if isinstance(body.get("messages"), list) else []
    last = msgs[-1] if msgs and isinstance(msgs[-1], dict) else {}
    tail = {"role": last.get("role"), "content": last.get("content"), "tool_call_id": last.get("tool_call_id")}
    key = json.dumps([meta.get("api_call_index"), meta.get("input_tokens"), len(msgs), body.get("prompt"), tail],
                     sort_keys=True, default=str)[:20000]
    return hashlib.sha256(key.encode()).hexdigest()[:32]


def _model(v):
    return v.strip().lower() if isinstance(v, str) and v.strip() else None


def before(wsid, session_id, *, default_model=None, fp=None, reported_usage=False, retry=False, pin=None,
           mode_changed=False, now=None):
    """Update and return the session's memory before a decision.

    Returns {"pinned_model", "pin_source" ("default_changed" | "client"), "avoid" ({model: {"seconds_ago", "failures"}}),
    "retry_of" (the model whose call this one retries, or None)}; None without a workspace or session id."""
    if not wsid or not session_id:
        return None
    now = time.time() if now is None else now
    dm = _model(default_model)
    with db.tx() as c:
        r = c.execute("SELECT * FROM chooser_session_state WHERE workspace_id=? AND session_id=?",
                      (wsid, session_id[:120])).fetchone()
        r = dict(r) if r else {}
        first, last_dm = r.get("first_default"), r.get("last_default")
        pinned, source = r.get("pinned_model"), r.get("pin_source")
        failures = json.loads(r.get("failures") or "{}")
        # a retry: the same call asked again soon after, with no usage reported for the attempt (or the client says so)
        retry_of = None
        last_model, last_at = r.get("last_model"), r.get("last_at") or 0
        if last_model and now - last_at <= RETRY_WINDOW and (retry or (fp and fp == r.get("last_fp") and not reported_usage)):
            retry_of = last_model
            f = failures.get(last_model) or {}
            failures[last_model] = {"at": now, "n": int(f.get("n") or 0) + 1}
        # the pin: what the client says, else a change of the agent's own model in the middle of the session
        if pin is False or mode_changed:
            pinned, source = None, None
        if isinstance(pin, str):
            pinned, source = _model(pin), "client"
        elif dm and last_dm and dm != last_dm and pin is None:
            pinned, source = (None, None) if dm == first else (dm, "default_changed")
        failures = {m: f for m, f in failures.items() if now - f["at"] < FAILURE_COOLDOWN}
        if len(failures) > MAX_FAILURES:
            failures = dict(sorted(failures.items(), key=lambda kv: -kv[1]["at"])[:MAX_FAILURES])
        c.execute("INSERT INTO chooser_session_state (workspace_id, session_id, first_default, last_default, pinned_model, "
                  "pin_source, failures, last_fp, last_model, last_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?) "
                  "ON CONFLICT(workspace_id, session_id) DO UPDATE SET first_default=excluded.first_default, "
                  "last_default=excluded.last_default, pinned_model=excluded.pinned_model, pin_source=excluded.pin_source, "
                  "failures=excluded.failures, updated_at=excluded.updated_at",
                  (wsid, session_id[:120], first or dm, dm or last_dm, pinned, source, json.dumps(failures),
                   r.get("last_fp"), last_model, r.get("last_at"), now))
    avoid = {m: {"seconds_ago": round(now - f["at"]), "failures": f["n"]} for m, f in failures.items() if m != pinned}
    return {"pinned_model": pinned, "pin_source": source, "avoid": avoid, "retry_of": retry_of}


def after(wsid, session_id, fp, model, now=None):
    """Remember the call just decided (its fingerprint and model), to recognise a retry of it."""
    if not wsid or not session_id:
        return
    now = time.time() if now is None else now
    db.run("INSERT INTO chooser_session_state (workspace_id, session_id, last_fp, last_model, last_at, updated_at) "
           "VALUES (?,?,?,?,?,?) ON CONFLICT(workspace_id, session_id) DO UPDATE SET last_fp=excluded.last_fp, "
           "last_model=excluded.last_model, last_at=excluded.last_at, updated_at=excluded.updated_at",
           wsid, session_id[:120], fp, _model(model), now, now)


def prune(older_than):
    """Forget sessions idle since `older_than` (Unix seconds). Returns rows deleted."""
    return db.run("DELETE FROM chooser_session_state WHERE updated_at<?", older_than).rowcount
