"""The Chooser time tax: the wall time agents spend asking the Chooser before their model calls.

Every logged call carries the time the server spent on it, ``server_ms`` (from the request reaching the handler to the
answer). When the agent reports its own time, ``client_ms`` (building the request and the round trip, network included;
the Hermes plugin sends it from 1.8 as ``metadata.last_choice`` with its next request), that is the call's tax; else the
server's time is (else the decision's own ``took_ms``, for rows logged before either). Calls that got no answer (a
timeout, a dropped connection, an HTTP error the server did not log) have no row of their own: the agent reports their
time without an id and it is stored on the next call's row (``failed_ms``), so it counts on the day it was reported.

Turns: a call whose ``metadata.api_call_index`` is 1 (or absent) starts a user turn; calls inside the tool loop
(index > 1) belong to the turn before them. Sessions stand for tasks.
"""

import time

FIELDS = {"id", "ms"}
MAX_MS = 600_000


class TimingError(ValueError):
    def __init__(self, field, message):
        super().__init__(f"{field}: {message}")
        self.field = field


def parse_last_choice(v, field="metadata.last_choice"):
    """Validate the agent's report of its previous Chooser call: {"id": "cho_…" (absent when it got no answer),
    "ms": wall time}. None when absent."""
    if v is None:
        return None
    if not isinstance(v, dict):
        raise TimingError(field, "must be an object")
    for k in v:
        if k not in FIELDS:
            raise TimingError(f"{field}.{k}", f"unknown field (expected one of: {', '.join(sorted(FIELDS))})")
    ms = v.get("ms")
    if isinstance(ms, bool) or not isinstance(ms, (int, float)) or not 0 <= ms <= MAX_MS:
        raise TimingError(f"{field}.ms", f"must be the call's wall time in milliseconds, from 0 to {MAX_MS}")
    cid = v.get("id")
    if cid is not None and (not isinstance(cid, str) or not cid.startswith("cho_") or len(cid) > 64):
        raise TimingError(f"{field}.id", "must be the id of the Chooser's answer (cho_…), or absent")
    return {"id": cid, "ms": round(float(ms), 1)}


def row_ms(r):
    """(ms, source) for one logged call: the agent's time, else the server's, else the decision's; (None, None)."""
    for k, src in (("client_ms", "agent"), ("server_ms", "server"), ("took_ms", "server")):
        v = r.get(k)
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return float(v), src
    return None, None


def _day(ts):
    return time.strftime("%Y-%m-%d", time.gmtime(ts))


def _r(v, nd=1):
    return round(v, nd) if v is not None else None


def _pct(xs, q):
    if not xs:
        return None
    s = sorted(xs)
    return s[min(len(s) - 1, int(q * len(s)))]


def block(rows, since, until):
    """The time tax from logged calls (dicts with at, session_id, call_index, client_ms, server_ms, took_ms,
    failed_ms), oldest first: totals, averages per call, turn and session, and every day of the window."""
    days, idx = [], {}
    for t in range(int(since // 86400) * 86400, int(until) + 1, 86400):
        idx[_day(t)] = len(days)
        days.append({"day": _day(t), "calls": 0, "failed_calls": 0, "turns": 0, "total_ms": 0.0})
    each, sessions, agent_n, server_side, network = [], {}, 0, [], []
    turns = failed_n = 0
    failed_ms = 0.0
    for r in rows:
        ms, src = row_ms(r)
        f = r.get("failed_ms")
        d = days[idx[_day(r["at"])]] if _day(r["at"]) in idx else None
        spent = 0.0
        if isinstance(f, (int, float)) and f > 0:
            failed_n += 1
            failed_ms += f
            each.append(f)
            spent += f
            if d:
                d["failed_calls"] += 1
        if ms is not None:
            each.append(ms)
            spent += ms
            start = not isinstance(r.get("call_index"), int) or r["call_index"] <= 1
            turns += start
            agent_n += src == "agent"
            srv = r.get("server_ms") if r.get("server_ms") is not None else r.get("took_ms")
            if srv is not None:
                server_side.append(srv)
                if src == "agent":
                    network.append(max(0.0, ms - srv))
            if d:
                d["calls"] += 1
                d["turns"] += start
        if d:
            d["total_ms"] += spent
        if r.get("session_id") and spent:
            sessions[r["session_id"]] = sessions.get(r["session_id"], 0.0) + spent
    calls = len(each) - failed_n
    total = sum(each)
    for d in days:
        n = d["calls"] + d["failed_calls"]
        d["avg_ms_per_call"] = _r(d["total_ms"] / n) if n else None
        d["avg_ms_per_turn"] = _r(d["total_ms"] / d["turns"]) if d["turns"] else None
        d["total_ms"] = _r(d["total_ms"])
    return {
        "calls": calls, "failed_calls": failed_n, "total_ms": _r(total), "total_seconds": _r(total / 1000, 2),
        "avg_ms_per_call": _r(total / len(each)) if each else None,
        "p50_ms": _r(_pct(each, 0.5)), "p95_ms": _r(_pct(each, 0.95)), "max_ms": _r(max(each)) if each else None,
        "turns": turns, "avg_ms_per_turn": _r(total / turns) if turns else None,
        "calls_per_turn": _r(calls / turns, 2) if turns else None,
        "sessions": len(sessions), "avg_ms_per_session": _r(sum(sessions.values()) / len(sessions)) if sessions else None,
        "measured_by_agent": agent_n, "agent_share": round(agent_n / calls, 4) if calls else None,
        "avg_server_ms": _r(sum(server_side) / len(server_side)) if server_side else None,
        "avg_network_ms": _r(sum(network) / len(network)) if network else None,
        "failed_ms": _r(failed_ms),
        "by_day": days,
    }
