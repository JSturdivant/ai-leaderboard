"""The Chooser performance report: what the Chooser's decisions saved, and what they bought, in a workspace.

Built from the Chooser log (chooserlog.py), so it covers what the log keeps (KEEP_DAYS, newest KEEP_ROWS rows).

The counterfactual for each decision is the **baseline**: the model the agent would have called without the Chooser.
That is the agent's configured `default_model` when the request sent one (priced as if it had served the session all
along, warm prompt cache included), else the session's `incumbent` (staying on the current model). Requests with
neither have no baseline and count only in the totals. A call that moved off a model the user switched the session to
in the middle (a new `default_model`) is not a saving: it is counted as `overridden` (mark_overrides).

Each decision with a baseline gets one outcome:

* ``cheaper``  — a different model that costs less than the baseline (money saved);
* ``upgraded`` — a different model that costs more and scores higher on this request's benchmark mix (capability
  bought for a harder task);
* ``kept``     — the baseline model itself;
* ``other``    — a different model at the same cost, or one that costs more without scoring higher (usually the
  baseline failed a constraint: tools, context, an excluded model, the budget).

Costs are the Chooser's own estimates at decision time (expected tokens, thinking tokens and prompt cache priced per
provider), not billed amounts. Performance is the benchmark score (0-100) on the request's blended mix, the same
number the Chooser ranks by; it is an estimate of capability, not a measured outcome. Rows logged before baselines
carried a `performance` have it recomputed from today's benchmarks with the logged mix.

The time tax (timetax.py) covers every logged call, rejected ones and `none` included: the wall time agents spent
asking the Chooser, per call, per user turn and per session, and by day.
"""

import json
import time

from . import chooserlog, context as context_mod, db, ranker, secretbox, timetax

MAX_DAYS = chooserlog.KEEP_DAYS
OUTCOMES = ("cheaper", "upgraded", "kept", "other")
COMPLEXITY = ("low", "medium", "high")
PERF_EPS = 0.5          # points: a smaller performance difference is "as good"
REL_EPS = 1e-4          # relative: a smaller cost difference is "the same cost"
TOP = 10
CSV_COLUMNS = ("id", "time_utc", "agent", "session_id", "mode", "category", "complexity", "decision", "baseline_kind",
               "baseline_model", "model", "provider", "reasoning_effort", "baseline_usd", "chooser_usd", "saved_usd",
               "baseline_performance", "chooser_performance", "performance_delta", "target", "meets_target", "outcome",
               "time_ms", "time_source")


def _num(v):
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _base_id(mid):
    return mid.split(":")[0] if isinstance(mid, str) else None


def _day(ts):
    return time.strftime("%Y-%m-%d", time.gmtime(ts))


def _r6(v):
    return round(v, 6) if v is not None else None


def _avg(xs, nd=1):
    xs = [x for x in xs if x is not None]
    return round(sum(xs) / len(xs), nd) if xs else None


def _share(n, d):
    return round(n / d, 4) if d else None


# ── one decision ────────────────────────────────────────────────────────────────────────
def facts(row, resp, snapshot=None):
    """What one logged decision contributes: cost and performance against its baseline, and its outcome.
    None when the request chose nothing (an error, or decision `none`)."""
    if not isinstance(resp, dict) or (row.get("status") or 200) >= 400:
        return None
    if resp.get("decision") not in ("choose", "switch", "stay") or not resp.get("model"):
        return None
    chosen_usd = _num((resp.get("cost") or {}).get("expected_request_usd"))
    if chosen_usd is None:
        return None
    fit = resp.get("fit") if isinstance(resp.get("fit"), dict) else {}
    suf = fit.get("sufficiency") if isinstance(fit.get("sufficiency"), dict) else {}
    task = resp.get("task") if isinstance(resp.get("task"), dict) else {}
    mode = resp.get("mode") if isinstance(resp.get("mode"), dict) else None
    profile = resp.get("profile") if isinstance(resp.get("profile"), dict) else None
    f = {"id": row["id"], "at": row["at"], "agent": row.get("agent"), "session_id": row.get("session_id"),
         "mode": (mode or {}).get("name") or (profile or {}).get("name") or row.get("profile"),
         "category": task.get("category"), "complexity": task.get("complexity"), "task": task.get("label"),
         "decision": resp["decision"], "model": resp["model"], "provider": resp.get("provider"),
         "reasoning_effort": (resp.get("reasoning") or {}).get("effort") if isinstance(resp.get("reasoning"), dict) else None,
         "chooser_usd": chosen_usd, "chooser_performance": _num(suf.get("chosen_performance")),
         "target": _num(suf.get("target")), "meets_target": suf.get("meets_target"),
         "baseline_kind": None, "baseline_model": None, "baseline_usd": None, "baseline_performance": None,
         "performance_source": None, "saved_usd": None, "performance_delta": None, "baseline_meets_target": None,
         "outcome": None, "traded_down": False, "reason": resp.get("reason"), "context": _context_facts(resp.get("context")),
         "pinned": bool((resp.get("pin") or {}).get("applied")) if isinstance(resp.get("pin"), dict) else False,
         "override": False, "claimed_saved_usd": None,
         "vs_incumbent_usd": _num(((resp.get("savings") or {}).get("vs_incumbent") or {}).get("request_usd"))
         if isinstance((resp.get("savings") or {}).get("vs_incumbent"), dict) else None}
    for kind in ("default", "incumbent"):
        b = resp.get(kind)
        if isinstance(b, dict) and isinstance(b.get("model"), str) and _num(b.get("expected_request_usd")) is not None:
            f.update(baseline_kind=kind, baseline_model=b["model"], baseline_usd=_num(b["expected_request_usd"]))
            if _num(b.get("performance")) is not None:
                f.update(baseline_performance=_num(b["performance"]), performance_source="logged")
            elif snapshot and isinstance(fit.get("blended_mix"), dict):
                cover = fit.get("mode_mix") if fit.get("mix_basis") == "blend" else None
                p = ranker.performance_of(snapshot, b["model"], fit["blended_mix"], cover)
                if p is not None:
                    f.update(baseline_performance=p, performance_source="recomputed")
            break
    if f["baseline_kind"] is None:
        return f
    base_usd, cp, bp = f["baseline_usd"], f["chooser_performance"], f["baseline_performance"]
    saved = base_usd - chosen_usd
    f["saved_usd"] = round(saved, 9)
    if cp is not None and bp is not None:
        f["performance_delta"] = round(cp - bp, 1)
    if f["target"] is not None and bp is not None:
        f["baseline_meets_target"] = bp >= f["target"]
    same_cost = abs(saved) <= max(1e-9, REL_EPS * max(base_usd, chosen_usd))
    dp = f["performance_delta"]
    if _base_id(f["baseline_model"]) == _base_id(f["model"]):
        f["outcome"] = "kept"
    elif same_cost:
        f["outcome"] = "other"
    elif saved > 0:
        f["outcome"] = "cheaper"
        f["traded_down"] = dp is not None and dp < -PERF_EPS
    else:
        f["outcome"] = "upgraded" if dp is None or dp > 0 else "other"
    return f


def _context_facts(cx):
    """What a decision's call was made of (the response's `context` block): tokens, cached tokens and cost per
    category, and the answer and thinking. None for rows logged before the Chooser reported it."""
    if not isinstance(cx, dict) or not isinstance(cx.get("composition"), dict):
        return None
    parts = {}
    for k in context_mod.CATEGORIES:
        v = cx["composition"].get(k) if isinstance(cx["composition"].get(k), dict) else {}
        parts[k] = (_num(v.get("tokens")) or 0, _num(v.get("cached_tokens")) or 0, _num(v.get("usd")) or 0.0)
    out = cx.get("output") if isinstance(cx.get("output"), dict) else {}
    parts["output"] = ((_num(out.get("answer_tokens")) or 0) + (_num(out.get("thinking_tokens")) or 0), 0, _num(out.get("usd")) or 0.0)
    win = cx.get("window") if isinstance(cx.get("window"), dict) else {}
    return {"parts": parts, "measured": cx.get("source") == "client", "use_at_horizon": _num(win.get("utilization_at_horizon")),
            "pressured": bool(_num(win.get("pressure_points")))}


def tokens_block(fs):
    """Where the tokens go: each part of the calls (system prompt, tool schemas, history, ask, tool results, the answer
    and thinking) as a share of the tokens and of the estimated spend, and how much of it was read from a cache."""
    xs = [f["context"] for f in fs if f.get("context")]
    if not xs:
        return None
    keys = context_mod.CATEGORIES + ("output",)
    tok = {k: sum(x["parts"][k][0] for x in xs) for k in keys}
    hit = {k: sum(x["parts"][k][1] for x in xs) for k in keys}
    usd = {k: sum(x["parts"][k][2] for x in xs) for k in keys}
    t_all, u_all = sum(tok.values()), sum(usd.values())
    labels = {**context_mod.LABELS, "output": "Answer + thinking"}
    uses = [x["use_at_horizon"] for x in xs if x["use_at_horizon"] is not None]
    return {"requests": len(xs), "measured": sum(1 for x in xs if x["measured"]), "total_tokens": int(t_all),
            "total_usd": _r6(u_all), "avg_tokens_per_call": int(t_all / len(xs)),
            "categories": [{"key": k, "label": labels[k], "tokens": int(tok[k]), "token_share": _share(tok[k], t_all),
                            "usd": _r6(usd[k]), "usd_share": _share(usd[k], u_all),
                            "cached_share": _share(hit[k], tok[k]) if k != "output" else None} for k in keys],
            "avg_window_use_at_horizon": _avg(uses, 3), "window_pressured": sum(1 for x in xs if x["pressured"])}


# ── the log, read once per report ───────────────────────────────────────────────────────
def load(wsid, since, agent=None, session=None, mode=None, snapshot=None):
    """(facts of every decision since `since`, request counts) for a workspace, oldest first."""
    where, args = ["workspace_id=?", "at>=?"], [wsid, since]
    if agent:
        where.append("agent=?")
        args.append(agent)
    if session:
        where.append("session_id=?")
        args.append(session)
    rows = db.all_(f"SELECT id, at, status, agent, session_id, profile, decision, took_ms, server_ms, client_ms, failed_ms, "
                   f"call_index, response FROM chooser_log WHERE {' AND '.join(where)} ORDER BY id", *args)
    want = mode.strip().lower() if isinstance(mode, str) and mode.strip() else None
    out, counts, took, timed = [], {"total": 0, "errors": 0, "none": 0}, [], []
    for r in rows:
        try:
            text = secretbox.reveal(r["response"])  # sealed at rest (chooserlog.py); legacy rows are plain JSON
            resp = json.loads(text) if text else None
        except ValueError:
            resp = None
        if want:
            m = (resp or {}).get("mode") if isinstance((resp or {}).get("mode"), dict) else {}
            p = (resp or {}).get("profile") if isinstance((resp or {}).get("profile"), dict) else {}
            if want not in {str(x).lower() for x in (m.get("name"), p.get("name"), r["profile"]) if x}:
                continue
        counts["total"] += 1
        timed.append(r)
        if r["took_ms"] is not None:
            took.append(r["took_ms"])
        if r["status"] >= 400:
            counts["errors"] += 1
            continue
        f = facts(r, resp, snapshot)
        if f is not None:
            f["time_ms"], f["time_source"] = timetax.row_ms(r)
        if f is None:
            counts["none"] += 1
            continue
        out.append(f)
    mark_overrides(out)
    counts["avg_took_ms"] = _avg(took, 2)
    counts["time_rows"] = timed
    return out, counts


def mark_overrides(fs):
    """Take out of the savings the calls where the Chooser overrode a model the user had switched the session to.

    The agent's `default_model` is the model it would call on its own; a change of it in the middle of a session is the
    user switching models (Hermes's /model). A Chooser that then moves the call elsewhere "saves" against the user's
    own choice: in Dec 2026, one such session claimed $87 of a week's $91. Those that came out cheaper keep their facts
    but get no outcome (`override`, with what they would have claimed); since the session memory (sessionstate.py) the Chooser
    keeps the user's model and such calls are `kept`. `fs` is oldest first."""
    first = {}
    for f in fs:
        sid = f.get("session_id")
        if not sid or f["baseline_kind"] != "default":
            continue
        start = first.setdefault(sid, f["baseline_model"])
        if f["baseline_model"] != start and not f["pinned"] and f["outcome"] == "cheaper":   # what it cost more stays counted
            f.update(override=True, claimed_saved_usd=f["saved_usd"], outcome=None)
    return fs


# ── aggregation ─────────────────────────────────────────────────────────────────────────
def _bucket(key):
    return {"key": key, "requests": 0, "baselined": 0, **{o: 0 for o in OUTCOMES}, "baseline_usd": 0.0, "chooser_usd": 0.0,
            "saved_usd": 0.0, "upgrade_cost_usd": 0.0, "net_saved_usd": 0.0, "_dp": []}


def _add(b, f):
    b["requests"] += 1
    if f["outcome"] is None:
        return
    b["baselined"] += 1
    b[f["outcome"]] += 1
    b["baseline_usd"] += f["baseline_usd"]
    b["chooser_usd"] += f["chooser_usd"]
    b["net_saved_usd"] += f["saved_usd"]
    if f["outcome"] == "cheaper":
        b["saved_usd"] += f["saved_usd"]
    elif f["outcome"] == "upgraded":
        b["upgrade_cost_usd"] -= f["saved_usd"]
    b["_dp"].append(f["performance_delta"])


def _finish(b):
    dp = b.pop("_dp")
    for k in ("baseline_usd", "chooser_usd", "saved_usd", "upgrade_cost_usd", "net_saved_usd"):
        b[k] = _r6(b[k])
    b["net_saved_pct"] = round(100 * b["net_saved_usd"] / b["baseline_usd"], 1) if b["baseline_usd"] else None
    b["upgrade_share"] = _share(b["upgraded"], b["baselined"])
    b["cheaper_share"] = _share(b["cheaper"], b["baselined"])
    b["avg_performance_delta"] = _avg(dp)
    return b


def _group(fs, key, order=None, limit=None):
    g = {}
    for f in fs:
        k = key(f) or "unknown"
        _add(g.setdefault(k, _bucket(k)), f)
    rows = [_finish(b) for b in g.values()]
    if order:
        rank = {k: i for i, k in enumerate(order)}
        rows.sort(key=lambda b: (rank.get(b["key"], len(rank)), b["key"]))
    else:
        rows.sort(key=lambda b: (-b["requests"], b["key"]))
    return rows[:limit] if limit else rows


def _example(f):
    return {k: f[k] for k in ("id", "at", "category", "complexity", "task", "mode", "baseline_model", "model",
                              "baseline_usd", "chooser_usd", "saved_usd", "baseline_performance", "chooser_performance",
                              "performance_delta", "reason")}


def _money(v):
    a = abs(v)
    return f"${a:,.2f}" if a >= 1 else f"${a:.4f}" if a >= 0.0001 else f"${a:.6f}"


def headline(rep):
    """One plain sentence for people (the app, chat commands)."""
    req, c, o, p = rep["requests"], rep["cost"], rep["outcomes"], rep["performance"]
    days = rep["window"]["days"]
    span = f"the last {days} days" if days > 1 else "the last 24 hours"
    if not req["decided"]:
        return f"No Chooser decisions in {span}."
    if not req["baselined"]:
        return (f"The Chooser made {req['decided']:,} decisions in {span}, but none named a default model or an incumbent, "
                "so there is nothing to compare against. Send default_model with each request to measure savings.")
    net = c["net_saved_usd"]
    s = (f"In {span} the Chooser made {req['decided']:,} decisions and "
         + (f"saved {_money(net)} ({c['net_saved_pct']:g}%)" if net >= 0 else f"spent {_money(net)} more ({-c['net_saved_pct']:g}%)")
         + " against the models your agents would otherwise have called.")
    up = o["upgraded"]
    if o["cheaper"]["count"]:
        s += f" {o['cheaper']['count']:,} went to cheaper models ({_money(o['cheaper']['saved_usd'])} saved)"
        s += (f"; {up['count']:,} were upgraded for harder tasks ({_money(up['cost_usd'])}"
              + (f", +{up['avg_performance_gain']:g} points" if up["avg_performance_gain"] is not None else "") + ")."
              if up["count"] else ".")
    elif up["count"]:
        s += f" {up['count']:,} were upgraded for harder tasks ({_money(up['cost_usd'])})."
    if p["avg_delta"] is not None:
        s += f" Benchmark performance per request: {p['avg_delta']:+g} points on average."
    if req.get("overridden"):
        s += (f" Not counted: {req['overridden']:,} calls moved off a model the user had switched to "
              f"({_money(c['overridden_claimed_usd'])} claimed against it).")
    t = rep.get("time_tax") or {}
    if t.get("avg_ms_per_call") is not None:
        s += (f" Time tax: {_duration(t['total_ms'])} in all, {_duration(t['avg_ms_per_call'])} per call"
              + (f", {_duration(t['avg_ms_per_turn'])} per turn" if t.get("avg_ms_per_turn") is not None else "") + ".")
    return s


def _duration(ms):
    if ms >= 3_600_000:
        return f"{ms / 3_600_000:.1f} h"
    if ms >= 60_000:
        return f"{ms / 60_000:.1f} min"
    return f"{ms / 1000:.1f} s" if ms >= 1000 else f"{ms:.0f} ms"


def aggregate(fs, counts, *, days, since, until, filters=None):
    """The report from decision facts (see facts()) and request counts (see load())."""
    based = [f for f in fs if f["outcome"] is not None]
    by_o = {o: [f for f in based if f["outcome"] == o] for o in OUTCOMES}
    tot = _finish(_add_all(_bucket("all"), fs))
    n_based = len(based)

    def outcome_block(o):
        xs = by_o[o]
        dp = [f["performance_delta"] for f in xs]
        blk = {"count": len(xs), "share": _share(len(xs), n_based),
               "usd": _r6(sum(f["saved_usd"] for f in xs)), "avg_performance_delta": _avg(dp),
               "met_target_share": _share(sum(1 for f in xs if f["meets_target"] is True),
                                          sum(1 for f in xs if f["meets_target"] is not None))}
        if o == "cheaper":
            blk["saved_usd"] = blk["usd"]
            blk["as_good"] = sum(1 for f in xs if f["performance_delta"] is not None and not f["traded_down"])
            blk["traded_down"] = sum(1 for f in xs if f["traded_down"])
        if o == "upgraded":
            gain = [d for d in dp if d is not None]
            cost = -sum(f["saved_usd"] for f in xs)
            blk["cost_usd"] = _r6(cost)
            blk["avg_performance_gain"] = _avg(gain)
            blk["usd_per_point"] = _r6(cost / sum(gain)) if gain and sum(gain) > 0 else None
            blk["by_complexity"] = {c: sum(1 for f in xs if f["complexity"] == c) for c in COMPLEXITY}
        return blk

    outcomes = {o: outcome_block(o) for o in OUTCOMES}
    both = [f for f in based if f["performance_delta"] is not None]
    tgt = [f for f in based if f["target"] is not None and f["meets_target"] is not None]
    tgt_b = [f for f in tgt if f["baseline_meets_target"] is not None]
    srcs = {}
    for f in based:
        k = f["performance_source"] or "missing"
        srcs[k] = srcs.get(k, 0) + 1
    performance = {
        "compared": len(both),
        "avg_chooser": _avg([f["chooser_performance"] for f in both]),
        "avg_baseline": _avg([f["baseline_performance"] for f in both]),
        "avg_delta": _avg([f["performance_delta"] for f in both]),
        "better_share": _share(sum(1 for f in both if f["performance_delta"] > PERF_EPS), len(both)),
        "as_good_or_better_share": _share(sum(1 for f in both if f["performance_delta"] >= -PERF_EPS), len(both)),
        "worse_share": _share(sum(1 for f in both if f["performance_delta"] < -PERF_EPS), len(both)),
        "with_target": len(tgt),
        "chooser_met_target_share": _share(sum(1 for f in tgt if f["meets_target"]), len(tgt)),
        "baseline_met_target_share": _share(sum(1 for f in tgt_b if f["baseline_meets_target"]), len(tgt_b)),
        # the default fell short of the bar the request needed and the Chooser cleared it
        "rescued": sum(1 for f in tgt_b if not f["baseline_meets_target"] and f["meets_target"]),
        # the default cleared the bar with room to spare and the Chooser found a cheaper model that also clears it
        "right_sized": sum(1 for f in tgt_b if f["baseline_meets_target"] and f["meets_target"] and f["outcome"] == "cheaper"),
        "missed": sum(1 for f in tgt if not f["meets_target"]),
        "sources": srcs,
    }
    first_at = fs[0]["at"] if fs else None
    span_days = max(1.0, min(days, (until - first_at) / 86400)) if first_at else None
    net = tot["net_saved_usd"]
    overrides = [f for f in fs if f["override"]]
    vs_inc = [f["vs_incumbent_usd"] for f in fs if f["vs_incumbent_usd"] is not None]
    cost = {"baseline_usd": tot["baseline_usd"], "chooser_usd": tot["chooser_usd"], "net_saved_usd": net,
            # what each decision saved against staying on the session's current model: what moving actually bought
            "vs_incumbent_usd": _r6(sum(vs_inc)) if vs_inc else None, "vs_incumbent_requests": len(vs_inc),
            # calls that moved off a model the user had switched to: not savings, see mark_overrides()
            "overridden_claimed_usd": _r6(sum(f["claimed_saved_usd"] or 0 for f in overrides)),
            "net_saved_pct": tot["net_saved_pct"], "gross_saved_usd": outcomes["cheaper"]["usd"],
            "upgrade_cost_usd": outcomes["upgraded"]["cost_usd"], "other_usd": outcomes["other"]["usd"],
            "kept_usd": outcomes["kept"]["usd"],
            "expected_spend_usd": _r6(sum(f["chooser_usd"] for f in fs)),
            "saved_per_1k_requests_usd": _r6(1000 * net / n_based) if n_based else None,
            "projected_30d_usd": _r6(net * 30 / span_days) if span_days and n_based else None}
    kinds = {"default": 0, "incumbent": 0}
    for f in based:
        kinds[f["baseline_kind"]] += 1

    # every day of the window, so a chart has no gaps
    days_out, idx = [], {}
    d0 = int(since // 86400) * 86400
    for t in range(d0, int(until) + 1, 86400):
        idx[_day(t)] = len(days_out)
        days_out.append(_bucket(_day(t)))
    for f in fs:
        i = idx.get(_day(f["at"]))
        if i is not None:
            _add(days_out[i], f)
    days_out = [{k: v for k, v in _finish(b).items() if k in ("key", "requests", "baselined", "cheaper", "upgraded",
                 "kept", "other", "baseline_usd", "chooser_usd", "saved_usd", "upgrade_cost_usd", "net_saved_usd",
                 "avg_performance_delta")} for b in days_out]
    for b in days_out:
        b["day"] = b.pop("key")

    moves = {}
    for f in based:
        if f["outcome"] == "kept":
            continue
        k = (f["baseline_model"], f["model"])
        m = moves.setdefault(k, {"from": k[0], "to": k[1], "count": 0, "net_saved_usd": 0.0, "_dp": [], "_o": {}})
        m["count"] += 1
        m["net_saved_usd"] += f["saved_usd"]
        m["_dp"].append(f["performance_delta"])
        m["_o"][f["outcome"]] = m["_o"].get(f["outcome"], 0) + 1
    move_rows = []
    for m in sorted(moves.values(), key=lambda m: (-m["count"], -abs(m["net_saved_usd"]))):
        o, dp = m.pop("_o"), m.pop("_dp")
        move_rows.append({**m, "net_saved_usd": _r6(m["net_saved_usd"]), "avg_performance_delta": _avg(dp),
                          "outcome": max(o, key=o.get)})
    models = {}
    for f in fs:
        x = models.setdefault(f["model"], {"model": f["model"], "requests": 0, "chooser_usd": 0.0})
        x["requests"] += 1
        x["chooser_usd"] += f["chooser_usd"]
    model_rows = sorted(models.values(), key=lambda x: (-x["requests"], x["model"]))[:TOP]
    for x in model_rows:
        x["share"] = _share(x["requests"], len(fs))
        x["chooser_usd"] = _r6(x["chooser_usd"])

    rep = {
        "object": "chooser.report",
        "window": {"days": days, "since": since, "until": until, "first_at": first_at,
                   "last_at": fs[-1]["at"] if fs else None, "span_days": round(span_days, 2) if span_days else None},
        "filters": {k: v for k, v in (filters or {}).items() if v},
        "requests": {"total": counts["total"], "errors": counts["errors"], "none": counts["none"], "decided": len(fs),
                     "baselined": n_based, "unbaselined": len(fs) - n_based, "baseline_kinds": kinds,
                     "overridden": len(overrides), "pinned": sum(1 for f in fs if f["pinned"]),
                     "sessions": len({f["session_id"] for f in fs if f["session_id"]}),
                     "avg_took_ms": counts.get("avg_took_ms")},
        "cost": cost,
        "outcomes": outcomes,
        "performance": performance,
        "by_complexity": _group(fs, lambda f: f["complexity"], order=COMPLEXITY),
        "by_category": _group(fs, lambda f: f["category"], limit=TOP),
        "by_mode": _group(fs, lambda f: f["mode"] or "(no mode)", limit=TOP),
        "by_agent": _group(fs, lambda f: f["agent"], limit=TOP),
        "by_day": days_out,
        "moves": move_rows[:TOP],
        "models": model_rows,
        "tokens": tokens_block(fs),
        "time_tax": timetax.block(counts.get("time_rows") or [], since, until),
        "examples": {
            "biggest_savings": [_example(f) for f in sorted(by_o["cheaper"], key=lambda f: -f["saved_usd"])[:5]],
            "biggest_upgrades": [_example(f) for f in sorted(by_o["upgraded"], key=lambda f: f["saved_usd"])[:5]],
        },
        "notes": [
            "Costs are the Chooser's estimates at decision time (expected answer and thinking tokens, prompt cache "
            "priced per provider), not billed amounts.",
            "Baseline: the request's default_model (priced with a warm cache, as if it had served the session all "
            "along), else the session's incumbent. Requests with neither are counted but not compared.",
            "Performance: benchmark score (0-100) on each request's blended mix, the number the Chooser ranks by. "
            "It estimates capability; it does not measure the answer.",
            "An agent in advise mode may not have applied every recommendation.",
            "Calls that moved off a model the user switched the session to mid-way are not counted as savings "
            "(requests.overridden, cost.overridden_claimed_usd); cost.vs_incumbent_usd is what moving off the "
            "session's current model saved.",
            "Where the tokens go: each call's parts as the client measured them (metadata.composition, Hermes plugin "
            "1.7+) or as the Chooser estimated them from the messages; costs on the chosen model, cache reads included.",
            "Time tax: the wall time agents spent asking the Chooser, per call as the agent measured it (request "
            "building and round trip; Hermes plugin 1.8+), else the server's time. A turn starts at api_call_index 1; "
            "calls that got no answer count on the next call's day.",
            f"The log keeps {chooserlog.KEEP_DAYS} days (newest {chooserlog.KEEP_ROWS:,} requests per workspace).",
        ],
    }
    rep["headline"] = headline(rep)
    return rep


def _add_all(b, fs):
    for f in fs:
        _add(b, f)
    return b


def clamp_days(v, default=30):
    try:
        d = int(v) if v not in (None, "") else default
    except (TypeError, ValueError):
        raise ValueError("days must be an integer from 1 to %d" % MAX_DAYS) from None
    if not 1 <= d <= MAX_DAYS:
        raise ValueError("days must be an integer from 1 to %d" % MAX_DAYS)
    return d


def build(wsid, days=30, agent=None, session=None, mode=None, snapshot=None, now=None):
    until = time.time() if now is None else now
    since = until - days * 86400
    fs, counts = load(wsid, since, agent=agent, session=session, mode=mode, snapshot=snapshot)
    return aggregate(fs, counts, days=days, since=since, until=until,
                     filters={"agent": agent, "session": session, "mode": mode})


def csv_rows(wsid, days=30, agent=None, session=None, mode=None, snapshot=None, now=None):
    """One row per decision (CSV_COLUMNS), oldest first."""
    until = time.time() if now is None else now
    fs, _ = load(wsid, until - days * 86400, agent=agent, session=session, mode=mode, snapshot=snapshot)
    for f in fs:
        yield [f["id"], time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(f["at"])), f["agent"] or "", f["session_id"] or "",
               f["mode"] or "", f["category"] or "", f["complexity"] or "", f["decision"], f["baseline_kind"] or "",
               f["baseline_model"] or "", f["model"], f["provider"] or "", f["reasoning_effort"] or "",
               _fmt(f["baseline_usd"]), _fmt(f["chooser_usd"]), _fmt(f["saved_usd"]), _fmt(f["baseline_performance"]),
               _fmt(f["chooser_performance"]), _fmt(f["performance_delta"]), _fmt(f["target"]),
               "" if f["meets_target"] is None else str(bool(f["meets_target"])).lower(), f["outcome"] or "",
               _fmt(f.get("time_ms")), f.get("time_source") or ""]


def _fmt(v):
    return "" if v is None else f"{v:.9f}".rstrip("0").rstrip(".") if isinstance(v, float) else str(v)
