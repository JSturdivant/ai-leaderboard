"""Retention, enforced: what the privacy policy says we keep no longer than, deleted on a schedule.

Runs from the scheduler at most once an hour (and is cheap: three indexed DELETEs):
  * the Chooser log beyond its age limit, in every workspace (also ones that stopped calling, which the
    per-write pruning in chooserlog.record never reaches);
  * expired sessions, and single-use tokens (verification, reset, invitation, install codes) a while after expiry;
  * the Auto-Chooser's per-session answer lengths (workload.py) and session memory (pins, failed models;
    sessionstate.py) once a session has been idle for two days.
"""

import threading
import time

from . import auth, chooserlog, sessionstate, workload
from .util import log

EVERY = 3600
_last = {"at": 0.0}
_lock = threading.Lock()


def run(now=None):
    """Sweep now. Returns {what: rows deleted}."""
    now = now or time.time()
    sessions, tokens = auth.purge_expired(now)
    out = {"chooser_log": chooserlog.prune_all(now), "sessions": sessions, "auth_tokens": tokens,
           "chooser_sessions": workload.prune_sessions(now),
           "chooser_session_state": sessionstate.prune(now - workload.SESSION_TTL)}
    if any(out.values()):
        log.info("housekeeping: deleted %s", ", ".join(f"{n} {k}" for k, n in out.items() if n))
    return out


def maybe_run(now=None):
    """Sweep if the last sweep was more than EVERY seconds ago; never raises (the caller is a long-lived loop)."""
    now = now or time.time()
    with _lock:
        if now - _last["at"] < EVERY:
            return None
        _last["at"] = now
    try:
        return run(now)
    except Exception:  # noqa: BLE001 - retention must never stop the market-data refresher
        log.exception("housekeeping failed")
        return None
