"""The Chooser's audit log: every /v1/choose request a workspace makes, with the payload it sent and the answer.

What is stored: the request body as received (large conversations are cut down to the window the Chooser reads,
see chooser._window, and anything still over MAX_STORED is clipped and flagged) and the full response. Rows belong
to the workspace whose key (or session) made the call; the public beta key has no workspace and is not logged.

At rest: credentials in the request and the response (API keys, tokens, passwords, private keys an agent's
conversation happened to quote) are scrubbed before storage (redact.py), and both bodies are sealed with the
deployment's secret key (secretbox.py), so a copy of the database alone does not reveal what agents sent.

Retention: the newest KEEP_ROWS rows per workspace, and nothing older than KEEP_DAYS (housekeeping.py sweeps every
workspace, including ones that stopped calling).
"""

import json
import random
import time

from . import chooser, db, redact, secretbox

MAX_STORED = 128 * 1024    # bytes of request JSON kept per row
KEEP_ROWS = 5000
KEEP_DAYS = 30
PROMPT_CHARS = 20_000
SUMMARY_COLS = ("id", "at", "status", "via", "agent", "session_id", "profile", "decision", "model", "provider", "incumbent",
                "default_model", "reasoning_effort", "category", "complexity", "expected_usd", "saved_usd", "took_ms",
                "error", "request_bytes", "truncated", "task_type", "confidence", "complexity_score", "dependence",
                "context_weight", "transport_usd", "switch_net_usd", "mode_name", "constraints", "server_ms", "client_ms",
                "failed_ms", "call_index")


def _dump(obj):
    return json.dumps(obj, separators=(",", ":"), default=str)


def _protect(text):
    """What goes into a body column: credentials scrubbed, then sealed."""
    return secretbox.seal(redact.scrub(text)[0])


def _body(stored):
    """A stored body as a value: sealed bodies are opened (legacy rows were stored as plain JSON)."""
    if stored is None:
        return None
    text = secretbox.reveal(stored)
    if text is None:  # sealed under a previous LOM_SECRET_KEY
        return {"_unavailable": "this entry was stored under a previous secret key and can no longer be read"}
    try:
        return json.loads(text)
    except ValueError:
        return text


def _stored_request(body):
    """(json text, original size, truncated?) for the request body."""
    raw = _dump(body)
    size = len(raw.encode())
    if size <= MAX_STORED:
        return raw, size, False
    slim = dict(body) if isinstance(body, dict) else {"body": str(body)[:PROMPT_CHARS]}
    if isinstance(slim.get("messages"), list):
        slim["messages"] = chooser._window(slim["messages"])
    if isinstance(slim.get("prompt"), str) and len(slim["prompt"]) > PROMPT_CHARS:
        slim["prompt"] = slim["prompt"][:PROMPT_CHARS] + "…"
    if isinstance(slim.get("tools"), list):
        slim["tools"] = chooser._tool_digest(slim["tools"])
    out = _dump(slim)
    if len(out.encode()) > MAX_STORED:
        out = _dump({"_truncated": out[: MAX_STORED - 200]})
    return out, size, True


def record(wsid, *, body, response=None, status=200, error=None, via=None, server_ms=None, last_choice=None):
    """Store one call. Never raises (the answer has already been computed; logging must not break it).
    server_ms: the handler's wall time. last_choice: the agent's report of its previous call (timetax.parse_last_choice):
    its time goes on that call's row, or on this one as `failed_ms` when the previous call got no answer."""
    try:
        r = response or {}
        meta = body.get("metadata") if isinstance(body, dict) and isinstance(body.get("metadata"), dict) else {}
        failed_ms = None
        if last_choice:
            if last_choice.get("id"):
                db.run("UPDATE chooser_log SET client_ms=? WHERE workspace_id=? AND choice_id=? AND client_ms IS NULL",
                       last_choice["ms"], wsid, last_choice["id"])
            else:
                failed_ms = last_choice["ms"]
        idx = meta.get("api_call_index")
        idx = idx if isinstance(idx, int) and not isinstance(idx, bool) and 0 < idx < 1_000_000 else None
        agent = body.get("agent") if isinstance(body, dict) else None
        agent = agent.get("name") if isinstance(agent, dict) else agent
        inc = body.get("incumbent") if isinstance(body, dict) else None
        inc = inc.get("model") if isinstance(inc, dict) else inc
        sv = (r.get("savings") or {}).get("vs_default") or (r.get("savings") or {}).get("vs_incumbent") or {}
        task = r.get("task") or {}
        req_text, size, cut = _stored_request(body)
        prof = body.get("profile") if isinstance(body, dict) else None
        tri = r.get("triage") or {}
        sc = tri.get("scope") or {}
        ledger = ((r.get("switching") or {}).get("ledger") or {})
        mode = r.get("mode") if isinstance(r.get("mode"), dict) else {}
        applied = (r.get("constraints") or {}).get("applied") if isinstance(r.get("constraints"), dict) else None
        db.run("INSERT INTO chooser_log (workspace_id, at, status, via, agent, session_id, profile, decision, model, provider, "
               "incumbent, default_model, reasoning_effort, category, complexity, expected_usd, saved_usd, took_ms, error, "
               "request, response, request_bytes, truncated, task_type, confidence, complexity_score, dependence, "
               "context_weight, transport_usd, switch_net_usd, mode_name, constraints, choice_id, server_ms, "
               "failed_ms, call_index) "
               "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
               wsid, time.time(), int(status), via, str(agent)[:60] if agent else None,
               str(meta.get("session_id"))[:120] if meta.get("session_id") else None,
               str(prof)[:60] if isinstance(prof, str) else None, r.get("decision"), r.get("model"), r.get("provider"),
               str(inc)[:120] if isinstance(inc, str) else None,
               str(body.get("default_model"))[:120] if isinstance(body, dict) and isinstance(body.get("default_model"), str) else None,
               (r.get("reasoning") or {}).get("effort"), task.get("category"), task.get("complexity"),
               (r.get("cost") or {}).get("expected_request_usd"), sv.get("request_usd"), r.get("took_ms"),
               (error or "")[:500] or None, _protect(req_text), _protect(_dump(response if response is not None else {"error": error})),
               size, int(cut), task.get("task_type"), task.get("confidence"), tri.get("complexity_score"),
               sc.get("dependence"), sc.get("context_weight"), ledger.get("transport_usd"), ledger.get("net_usd"),
               str(mode.get("name"))[:60] if mode.get("name") else None, _dump(applied) if applied else None,
               str(r.get("id"))[:64] if r.get("id") else None, server_ms, failed_ms, idx)
        if random.random() < 0.02:
            prune(wsid)
    except Exception:  # noqa: BLE001 - an audit write failing must not fail the request
        import logging

        logging.getLogger(__name__).exception("chooser log write failed")


def prune(wsid):
    db.run("DELETE FROM chooser_log WHERE workspace_id=? AND at<?", wsid, time.time() - KEEP_DAYS * 86400)
    cut = db.one("SELECT id FROM chooser_log WHERE workspace_id=? ORDER BY id DESC LIMIT 1 OFFSET ?", wsid, KEEP_ROWS)
    if cut:
        db.run("DELETE FROM chooser_log WHERE workspace_id=? AND id<=?", wsid, cut["id"])


def prune_all(now=None):
    """The age limit across every workspace (record() prunes only the workspace that is writing). Returns rows deleted."""
    return db.run("DELETE FROM chooser_log WHERE at<?", (now or time.time()) - KEEP_DAYS * 86400).rowcount


def _with_constraints(row):
    """A row as a dict, its stored constraints JSON parsed (None when the call applied none)."""
    out = dict(row)
    try:
        out["constraints"] = json.loads(out["constraints"]) if out.get("constraints") else None
    except ValueError:
        out["constraints"] = None
    return out


def list_(wsid, limit=50, before=None, session=None, decision=None):
    where, args = ["workspace_id=?"], [wsid]
    if before:
        where.append("id<?")
        args.append(int(before))
    if session:
        where.append("session_id=?")
        args.append(session)
    if decision == "error":
        where.append("status>=400")
    elif decision:
        where.append("decision=?")
        args.append(decision)
    limit = max(1, min(200, int(limit)))
    rows = db.all_(f"SELECT {', '.join(SUMMARY_COLS)} FROM chooser_log WHERE {' AND '.join(where)} ORDER BY id DESC LIMIT ?",
                   *args, limit + 1)
    more = len(rows) > limit
    rows = [_with_constraints(r) for r in rows[:limit]]
    return {"items": rows, "next_before": rows[-1]["id"] if more and rows else None}


def get(wsid, log_id):
    r = db.one("SELECT * FROM chooser_log WHERE workspace_id=? AND id=?", wsid, int(log_id))
    if not r:
        return None
    out = _with_constraints({k: r[k] for k in r.keys() if k not in ("request", "response", "workspace_id")})
    for k in ("request", "response"):
        out[k] = _body(r[k])
    return out


EXPORT_MAX = 5000
EXPORT_ABOUT = (
    "Chooser log export from League of Models, written for offline analysis (e.g. by Claude Code). Each entry in "
    "'entries' is one call to POST /v1/choose, oldest first. 'request' is the payload the agent sent (long "
    "conversations are windowed; 'truncated' is true when content was trimmed for storage) and 'response' is the full "
    "recommendation. 'decision' is switch|stay|choose|none; 'status' >= 400 marks a rejected request ('error' says why). "
    "'at' is Unix seconds (UTC) and 'at_iso' the same time as ISO 8601. 'expected_usd' is the expected cost of the "
    "request on the chosen model and 'saved_usd' the expected saving against the default/incumbent model; 'took_ms' "
    "is the Chooser's decision time, 'server_ms' the server's whole time on the request, 'client_ms' the agent's own "
    "time on it (request building and round trip, reported with its next request) and 'failed_ms' the time the agent "
    "lost to a previous call that got no answer. 'call_index' is the call's place in its user turn (1 = first).")


def _export_where(wsid, session=None, decision=None):
    where, args = ["workspace_id=?"], [wsid]
    if session:
        where.append("session_id=?")
        args.append(session)
    if decision == "error":
        where.append("status>=400")
    elif decision:
        where.append("decision=?")
        args.append(decision)
    return " AND ".join(where), args


def _export_entry(r):
    e = {k: r[k] for k in r.keys() if k not in ("request", "response", "workspace_id")}
    e["at_iso"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(r["at"]))
    for k in ("request", "response"):
        e[k] = _body(r[k])
    return e


def export_stream(wsid, session=None, decision=None, limit=EXPORT_MAX):
    """The export document in pieces: ("meta", header) first, then ("entry", row) oldest first.

    The full log with every request and answer is tens of MB (a 1,700-call workspace is ~64 MB of JSON), so it is
    never assembled in memory as one string and never sent as one write: the caller starts receiving bytes at once
    and a proxy in front of the app (nginx's 60 s read timeout) cannot time the download out. Rows come from a
    cursor, so memory stays flat however large the log is.
    """
    w, args = _export_where(wsid, session, decision)
    limit = max(1, min(EXPORT_MAX, int(limit)))
    total = db.one(f"SELECT COUNT(*) AS n FROM chooser_log WHERE {w}", *args)["n"]
    # the newest `limit` rows, streamed oldest first (as the document says): find the oldest id kept, then walk up
    # from it, so no row's payload is ever sorted in memory
    cut = db.one(f"SELECT id FROM chooser_log WHERE {w} ORDER BY id DESC LIMIT 1 OFFSET ?", *args, limit - 1)
    first_id = cut["id"] if cut else 0
    ats = [r["at"] for r in db.iter_(f"SELECT at FROM chooser_log WHERE {w} AND id>=? ORDER BY id", *args, first_id)]
    yield "meta", {"kind": "chooser_log", "version": 1, "about": EXPORT_ABOUT,
                   "exported_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                   "workspace": wsid, "filters": {"session": session, "decision": decision},
                   "matching_rows": total, "entries_included": len(ats),
                   "retention": {"rows": KEEP_ROWS, "days": KEEP_DAYS},
                   "first_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ats[0])) if ats else None,
                   "last_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ats[-1])) if ats else None}
    for r in db.iter_(f"SELECT * FROM chooser_log WHERE {w} AND id>=? ORDER BY id", *args, first_id):
        yield "entry", _export_entry(r)


def export(wsid, session=None, decision=None, limit=EXPORT_MAX):
    """Everything an offline analysis needs: full request and response per row, oldest first, plus how it was selected.

    Returns (document, count). Only the newest `limit` rows that match are included. The HTTP route streams this
    (export_stream); this whole-document form is for callers that need the object (workload analysis, tests).
    """
    meta, entries = None, []
    for kind, part in export_stream(wsid, session=session, decision=decision, limit=limit):
        if kind == "meta":
            meta = part
        else:
            entries.append(part)
    doc = {"export": meta, "entries": entries}
    return doc, len(entries)


def stats(wsid, since=None):
    since = since if since is not None else time.time() - 86400
    s = db.one("SELECT COUNT(*) AS requests, SUM(CASE WHEN status>=400 THEN 1 ELSE 0 END) AS errors, "
               "SUM(CASE WHEN decision='switch' THEN 1 ELSE 0 END) AS switches, "
               "SUM(CASE WHEN decision='stay' THEN 1 ELSE 0 END) AS stays, "
               "COUNT(DISTINCT session_id) AS sessions, SUM(COALESCE(expected_usd,0)) AS expected_usd, "
               "SUM(COALESCE(saved_usd,0)) AS saved_usd, AVG(took_ms) AS took_ms "
               "FROM chooser_log WHERE workspace_id=? AND at>=?", wsid, since)
    sessions = db.all_("SELECT session_id, agent, COUNT(*) AS requests, MAX(at) AS last_at FROM chooser_log "
                       "WHERE workspace_id=? AND session_id IS NOT NULL GROUP BY session_id ORDER BY last_at DESC LIMIT 20", wsid)
    return {"last_24h": {k: (s[k] or 0) for k in s.keys()}, "sessions": sessions, "retention": {"rows": KEEP_ROWS, "days": KEEP_DAYS}}


def clear(wsid):
    db.run("DELETE FROM chooser_log WHERE workspace_id=?", wsid)
