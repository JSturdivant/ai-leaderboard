"""The cost basis: how a workspace's input, cached-input and output prices are weighed into one blended $/M.

Rankings that have no single call to price (Picks, Auto-Alias routes, price limits, the matrix and the leaderboard)
compare models on one $/M figure. A fixed 3 input : 1 output blend (config.json `cost.blend`, the market convention)
fits a chat workload and badly misprices an agent's: a coding agent sends 20-100 input tokens per output token, and most
of that input is the conversation it sent a moment ago, read from a prompt cache at a tenth of the price. So each
workspace's cost basis is learned from the calls its agents make through the Auto-Chooser (docs/COST_BASIS.md):

Token classes (model-independent, so the same mix prices every model fairly):

  input    input tokens billed at the full input price (new this call, or the cache had expired)
  cached   input this call repeats from the session's previous call while a cache would still be live: an offer with
           prompt caching bills it at its cache-read price, an offer without one at its input price
  output   the visible answer. Thinking tokens are left out: they depend on the model, not the workload, and the
           Chooser prices them per call and per model (chooser.thinking_tokens, calibration.py)

  blended $/M = w_input * input + w_cached * (cache_read or input) + w_output * output      (scoring.blended)

Observations, per /v1/choose call:

  * the request: its input tokens and the cacheable part of them (the prefix the session's last call already sent,
    if that was within the cache TTL and at least the minimum cacheable size);
  * the agent's billed usage of its previous call (`metadata.last_call`): prompt and output tokens, less thinking;
  * the Chooser's own estimate of this call's answer, which counts EST_WEIGHT of a billed one (it is a guess, used
    until an agent reports usage).

Token sums, not averages of per-call ratios: cost is linear in tokens, so the mix that prices a workload is total
tokens by class (a 200k-token call costs what 200 1k-token calls cost, and weighs the same). Every sum decays with a
HALF_LIFE_DAYS half-life, so the basis follows a workload that changes. The estimate is shrunk toward the deployment
default by PRIOR_CALLS pseudo-calls (the cached share linearly, the output:input ratio in log space, since ratios are
multiplicative), so a handful of calls barely moves it.

Publishing: rankings use the *published* mix, not the live estimate. It is first published after MIN_CALLS calls (when
the workspace's own evidence weighs at least as much as the default) and
then moves at most every REPUBLISH_SECONDS, and only when the estimate moved materially (MOVE_CACHED points of cached
share, or MOVE_RATIO in the output:input ratio). Auto-Alias routes follow the best fit, so a basis that twitched with
every call would flap them (and their webhooks).

Answer length (the Auto-Chooser's per-call output estimate): the triage suggests a length from the task and its
complexity; it is scaled by the workspace's learned factor for that complexity (calibration.output_factor) and then
blended with this session's own typical answer (a running geometric mean of its billed answers), the session counting
more with every call: tokens = exp((n * log(session) + SESSION_PRIOR_N * log(base)) / (n + SESSION_PRIOR_N)).
"""

import json
import math
import time

from . import calibration as calibration_mod
from . import db
from .convcost import MIN_CACHEABLE

HALF_LIFE_DAYS = 7.0
PRIOR_CALLS = 20          # pseudo-calls of the deployment default: a workspace's own calls outweigh it after 20
EST_WEIGHT = 0.25         # the Chooser's estimate of an answer counts a quarter of a billed answer
MIN_CALLS = 20            # calls before a learned basis is published (= PRIOR_CALLS: its own calls weigh at least half)
REPUBLISH_SECONDS = 3600  # the published basis moves at most hourly...
MOVE_CACHED = 0.03        # ...and only when the cached share of input moved by 3 points
MOVE_RATIO = 0.10         # or the output:input ratio by 10%
RATIO_RANGE = (0.001, 5.0)  # output tokens per input token
MAX_CALL_TOKENS = 10_000_000
SESSION_PRIOR_N = 4       # calls of a session's own history it takes to outweigh the workspace estimate
SESSION_TTL = 2 * 86400   # sessions idle this long are forgotten (housekeeping)
ANSWER_RANGE = (16, 64_000)
SUMS = ("calls", "input", "cacheable", "billed_calls", "billed_prompt", "billed_output", "est_calls", "est_input",
        "est_output")
BASES = ("usage", "standard", "custom")


# ── the mix ──────────────────────────────────────────────────────────────────────────
def normalise(blend):
    """{"input", "cached", "output"} as fractions summing to 1 (None for an unusable blend)."""
    try:
        w = {k: float((blend or {}).get(k) or 0) for k in ("input", "cached", "output")}
    except (TypeError, ValueError):
        return None
    if any(v < 0 or not math.isfinite(v) for v in w.values()) or w["output"] <= 0 or w["input"] + w["cached"] <= 0:
        return None
    t = math.fsum(w.values())
    return {k: v / t for k, v in w.items()}


def describe(blend):
    """Plain figures for a blend: input:output ratio (cached input included), cached share of input, a label."""
    w = normalise(blend)
    if not w:
        return None
    inp = w["input"] + w["cached"]
    ratio, cached = inp / w["output"], w["cached"] / inp
    r = f"{ratio:.0f}" if ratio >= 10 else f"{ratio:.1f}".rstrip("0").rstrip(".")
    label = f"{r}:1 input:output" + (f", {round(100 * cached)}% of input cached" if cached >= 0.005 else "")
    return {"input_per_output": round(ratio, 3), "cached_share": round(cached, 4), "label": label}


def _prior(default):
    """(cached share of input, output per input token) of the deployment default blend."""
    w = normalise(default) or normalise({"input": 3, "output": 1})
    inp = w["input"] + w["cached"]
    return w["cached"] / inp, w["output"] / inp


def estimate(data, default):
    """The live estimate from the decayed sums `data` (see SUMS), shrunk toward the deployment default."""
    d = {k: float((data or {}).get(k) or 0) for k in SUMS}
    c0, r0 = _prior(default)
    n_req = d["calls"]
    c_obs = d["cacheable"] / d["input"] if d["input"] > 0 else c0
    cached = (n_req * c_obs + PRIOR_CALLS * c0) / (n_req + PRIOR_CALLS)
    lo, hi = RATIO_RANGE
    parts = [(PRIOR_CALLS, r0)]
    if d["billed_calls"] > 0 and d["billed_prompt"] > 0:
        parts.append((d["billed_calls"], min(max(d["billed_output"] / d["billed_prompt"], lo), hi)))
    if d["est_calls"] > 0 and d["est_input"] > 0:
        parts.append((EST_WEIGHT * d["est_calls"], min(max(d["est_output"] / d["est_input"], lo), hi)))
    wsum = math.fsum(w for w, _ in parts)
    ratio = math.exp(math.fsum(w * math.log(r) for w, r in parts) / wsum)
    t = 1.0 + ratio
    mix = {"input": round((1 - cached) / t, 4), "cached": round(cached / t, 4), "output": round(ratio / t, 4)}
    return {"mix": mix, "cached_share": round(cached, 4), "output_per_input": round(ratio, 5),
            "calls": round(n_req, 1), "billed_calls": round(d["billed_calls"], 1), "estimated_calls": round(d["est_calls"], 1),
            "observed": {"cached_share": round(c_obs, 4) if d["input"] > 0 else None,
                         "billed_output_per_input": round(d["billed_output"] / d["billed_prompt"], 5) if d["billed_prompt"] > 0 else None,
                         "estimated_output_per_input": round(d["est_output"] / d["est_input"], 5) if d["est_input"] > 0 else None},
            # how much of each figure is the workspace's own evidence (the rest is the deployment default)
            "weight": {"cached_share": round(n_req / (n_req + PRIOR_CALLS), 3),
                       "output_per_input": round((wsum - PRIOR_CALLS) / wsum, 3)}}


def moved(old, new):
    """Did the estimate move enough since `old` (a published mix) to republish?"""
    if not old:
        return True
    a, b = describe(old), describe(new)
    if not a or not b:
        return True
    return abs(a["cached_share"] - b["cached_share"]) >= MOVE_CACHED or \
        abs(math.log(b["input_per_output"] / a["input_per_output"])) >= math.log1p(MOVE_RATIO)


def decay(data, since, now):
    """`data` with every sum aged from `since` to `now`."""
    if not data or since is None or now <= since:
        return dict(data or {})
    f = 0.5 ** ((now - since) / (HALF_LIFE_DAYS * 86400))
    return {k: (float(v) * f if k in SUMS else v) for k, v in data.items()}


# ── observations ─────────────────────────────────────────────────────────────────────
def _tok(x):
    return min(max(float(x), 0.0), MAX_CALL_TOKENS) if isinstance(x, (int, float)) and not isinstance(x, bool) else None


def request_tokens(cache, conversation, current_model=None, min_cacheable=MIN_CACHEABLE):
    """(input tokens, cacheable tokens) of one call from the Chooser's view of it: `cache` is the parsed request's
    cache block (ranker.parse), `conversation` the ranking's assumptions.conversation. A call continues a session
    when the agent reports what it cached or names the model it is on; the prefix it repeats is cacheable while the
    previous call's cache would still be live."""
    conv = conversation or {}
    prefix, new = _tok(conv.get("prefix_tokens")) or 0.0, _tok(conv.get("new_tokens")) or 0.0
    inp = prefix + new
    cache = cache or {}
    known = cache.get("cached_tokens")
    if not inp or (known is None and not current_model):
        return inp, 0.0
    if conv.get("context_reset") and known is None:
        return inp, 0.0
    age, ttl = cache.get("seconds_since_last_request") or 0, conv.get("cache_ttl_seconds") or 300
    warm = min(_tok(known) if known is not None else prefix, prefix)
    return inp, (warm if age < ttl and warm >= min_cacheable else 0.0)


def billed_tokens(last_call):
    """(prompt tokens, visible answer tokens) the provider billed for the agent's previous call, or None."""
    lc = last_call or {}
    p, o = _tok(lc.get("prompt_tokens")), _tok(lc.get("output_tokens"))
    if not p or o is None:
        return None
    think = _tok(lc.get("reasoning_tokens")) or 0.0
    return p, max(o - think, 0.0) if think <= o else o


# ── storage ──────────────────────────────────────────────────────────────────────────
def _row(c, wsid):
    r = c.execute("SELECT data, published, published_at, updated_at FROM workload_mix WHERE workspace_id=?", (wsid,)).fetchone()
    if not r:
        return {}, None, None, None
    try:
        data = json.loads(r["data"]) or {}
    except ValueError:
        data = {}
    try:
        pub = json.loads(r["published"]) if r["published"] else None
    except ValueError:
        pub = None
    return data, pub, r["published_at"], r["updated_at"]


def _add(data, **kw):
    for k, v in kw.items():
        data[k] = float(data.get(k) or 0) + float(v)


def observe(wsid, default, *, cache=None, conversation=None, current_model=None, answer_tokens=None, last_call=None,
            min_cacheable=MIN_CACHEABLE, now=None):
    """Fold one Chooser call into the workspace's sums and republish when the estimate moved. Returns the newly
    published mix, or None when the published basis did not change. Never call it for the public beta key."""
    if not wsid:
        return None
    now = time.time() if now is None else now
    inp, cacheable = request_tokens(cache, conversation, current_model, min_cacheable)
    billed = billed_tokens(last_call)
    with db.tx() as c:
        data, pub, pub_at, upd = _row(c, wsid)
        data = decay(data, upd, now)
        if inp > 0:
            _add(data, calls=1, input=inp, cacheable=min(cacheable, inp))
            if answer_tokens:
                _add(data, est_calls=1, est_input=inp, est_output=_tok(answer_tokens) or 0)
        if billed:
            _add(data, billed_calls=1, billed_prompt=billed[0], billed_output=billed[1])
        est = estimate(data, default)
        new_pub = None
        ready = est["calls"] >= MIN_CALLS
        if ready and (pub is None or (now - (pub_at or 0) >= REPUBLISH_SECONDS and moved(pub, est["mix"]))):
            new_pub, pub, pub_at = est["mix"], est["mix"], now
        c.execute("INSERT INTO workload_mix (workspace_id, data, published, published_at, updated_at) VALUES (?,?,?,?,?) "
                  "ON CONFLICT(workspace_id) DO UPDATE SET data=excluded.data, published=excluded.published, "
                  "published_at=excluded.published_at, updated_at=excluded.updated_at",
                  (wsid, json.dumps(data), json.dumps(pub) if pub else None, pub_at, now))
    return new_pub


# ── history: the Chooser log the workspace already has ─────────────────────────────
def from_log(request, response):
    """The observations one logged /v1/choose call holds: (input, cacheable, estimated answer, billed or None).
    request/response: the stored bodies (chooserlog), or an export entry's. None when the call taught nothing."""
    if not isinstance(request, dict) or not isinstance(response, dict) or response.get("object") != "model.choice":
        return None
    meta = request.get("metadata") if isinstance(request.get("metadata"), dict) else {}
    a = response.get("assumptions") or {}
    inc = request.get("incumbent")
    inc = inc.get("model") if isinstance(inc, dict) else inc
    cache = {"cached_tokens": meta.get("cached_tokens"), "seconds_since_last_request": meta.get("seconds_since_last_request")}
    inp, cacheable = request_tokens(cache, a.get("conversation"), inc or request.get("default_model"))
    lc = meta.get("last_call") if isinstance(meta.get("last_call"), dict) else None
    return inp, cacheable, _tok(a.get("output_tokens")), billed_tokens(lc)


def fold(rows, now):
    """Decayed sums from [(at, observation from from_log)]."""
    data = {}
    for at, ob in rows:
        if not ob:
            continue
        inp, cacheable, ans, billed = ob
        f = 0.5 ** (max(now - at, 0) / (HALF_LIFE_DAYS * 86400))
        if inp:
            _add(data, calls=f, input=f * inp, cacheable=f * min(cacheable, inp))
            if ans:
                _add(data, est_calls=f, est_input=f * inp, est_output=f * ans)
        if billed:
            _add(data, billed_calls=f, billed_prompt=f * billed[0], billed_output=f * billed[1])
    return data


def needs_backfill(wsid):
    row = db.one("SELECT data FROM workload_mix WHERE workspace_id=?", wsid) if wsid else None
    if not row:
        return True
    try:
        return not (json.loads(row["data"]) or {}).get("backfilled")
    except ValueError:
        return True


def backfill(wsid, default, before=None, now=None):
    """Learn from the Chooser log the workspace already has (calls logged before `before`, the moment learning went
    live for it), merged with what live calls taught since. Runs once per workspace. Returns the calls folded in."""
    from . import chooserlog  # late: chooserlog imports chooser, which imports this module

    now = time.time() if now is None else now
    before = now if before is None else before
    rows = []
    for r in db.all_("SELECT at, request, response FROM chooser_log WHERE workspace_id=? AND status<400 AND at<? ORDER BY id",
                     wsid, before):
        rows.append((r["at"], from_log(chooserlog._body(r["request"]), chooserlog._body(r["response"]))))
    past = fold(rows, now)
    with db.tx() as c:
        data, pub, pub_at, upd = _row(c, wsid)
        if data.get("backfilled"):
            return 0
        data = decay(data, upd, now)
        _add(data, **{k: v for k, v in past.items() if k in SUMS})
        data["backfilled"] = True
        est = estimate(data, default)
        if pub is None and est["calls"] >= MIN_CALLS:
            pub, pub_at = est["mix"], now
        c.execute("INSERT INTO workload_mix (workspace_id, data, published, published_at, updated_at) VALUES (?,?,?,?,?) "
                  "ON CONFLICT(workspace_id) DO UPDATE SET data=excluded.data, published=excluded.published, "
                  "published_at=excluded.published_at, updated_at=excluded.updated_at",
                  (wsid, json.dumps(data), json.dumps(pub) if pub else None, pub_at, now))
    return sum(1 for _, ob in rows if ob)


def state(wsid, default, now=None):
    """What the workspace has learned: {"published", "published_at", "live", "updated_at"} (live: estimate())."""
    now = time.time() if now is None else now
    row = db.one("SELECT data, published, published_at, updated_at FROM workload_mix WHERE workspace_id=?", wsid) if wsid else None
    data, pub = {}, None
    if row:
        try:
            data = decay(json.loads(row["data"]) or {}, row["updated_at"], now)
            pub = json.loads(row["published"]) if row["published"] else None
        except ValueError:
            pass
    return {"published": pub, "published_at": (row or {}).get("published_at"), "updated_at": (row or {}).get("updated_at"),
            "live": estimate(data, default)}


def published(wsid):
    """The workspace's published mix, or None (cheap: one indexed row)."""
    row = db.one("SELECT published FROM workload_mix WHERE workspace_id=?", wsid) if wsid else None
    if not row or not row["published"]:
        return None
    try:
        return normalise(json.loads(row["published"]))
    except ValueError:
        return None


def reset(wsid):
    """Forget what the workspace has learned (its mix and its sessions)."""
    db.run("DELETE FROM workload_mix WHERE workspace_id=?", wsid)
    db.run("DELETE FROM chooser_sessions WHERE workspace_id=?", wsid)


# ── the workspace's cost basis ───────────────────────────────────────────────────────
def parse_preference(raw):
    """{"basis": usage|standard|custom, "custom": {"input", "cached"?, "output"}} -> stored form. Raises ValueError."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError('expected {"basis": "usage" | "standard" | "custom", "custom": {"input": 3, "cached": 0, "output": 1}}')
    basis = raw.get("basis")
    if basis not in BASES:
        raise ValueError(f"basis: must be one of: {', '.join(BASES)}")
    if basis != "custom":
        return {"basis": basis}
    w = raw.get("custom")
    if not isinstance(w, dict) or set(w) - {"input", "cached", "output"} or \
            any(isinstance(v, bool) or not isinstance(v, (int, float)) or not 0 <= v <= 1000 for v in w.values()):
        raise ValueError('custom: expected token weights from 0 to 1000, e.g. {"input": 10, "cached": 30, "output": 1}')
    n = normalise(w)
    if n is None:
        raise ValueError("custom: needs some input (or cached input) and some output")
    return {"basis": "custom", "custom": {k: round(v, 4) for k, v in n.items()}}


def resolve(preference, learned, default):
    """(blend, info) a workspace prices with. preference: its stored setting (None = usage); learned: its published
    mix (None until there is one); default: the deployment's blend."""
    pref = (preference or {}).get("basis") or "usage"
    if pref == "custom" and normalise((preference or {}).get("custom")):
        blend, source = normalise(preference["custom"]), "custom"
    elif pref == "usage" and learned:
        blend, source = learned, "usage"
    else:
        blend, source = dict(default), "standard"
    blend = {k: round(v, 4) for k, v in blend.items()}
    d = describe(blend) or {}
    return blend, {"source": source, "preference": pref, "label": d.get("label"), "input_per_output": d.get("input_per_output"),
                   "cached_share": d.get("cached_share"), "blend": blend}


# ── answer length (the Auto-Chooser's per-call output estimate) ───────────────────────
def session_before(wsid, session_id, last_call, now=None):
    """Fold the session's last billed answer into its history and into the workspace's output factor for the
    complexity the Chooser predicted it at. Returns {"calls", "tokens"} for the session (None when it has no history)."""
    if not wsid or not session_id:
        return None
    now = time.time() if now is None else now
    billed = billed_tokens(last_call)
    with db.tx() as c:
        r = c.execute("SELECT n, log_out, pending_tokens, pending_complexity FROM chooser_sessions WHERE workspace_id=? "
                      "AND session_id=?", (wsid, session_id)).fetchone()
        n, lo = (r["n"], r["log_out"]) if r else (0, None)
        if billed is not None and billed[1] > 0:
            v = billed[1]
            if r and r["pending_tokens"] and r["pending_complexity"]:
                x = min(max(v / r["pending_tokens"], calibration_mod.OUTPUT_RANGE[0]), calibration_mod.OUTPUT_RANGE[1])
                calibration_mod.record(c, wsid, "output", r["pending_complexity"], x, now)
            w = 1.0 / min(n + 1, calibration_mod.MAX_N)
            lo = math.log(v) if lo is None else (1 - w) * lo + w * math.log(v)
            n += 1
            c.execute("INSERT INTO chooser_sessions (workspace_id, session_id, n, log_out, updated_at) VALUES (?,?,?,?,?) "
                      "ON CONFLICT(workspace_id, session_id) DO UPDATE SET n=excluded.n, log_out=excluded.log_out, "
                      "pending_tokens=NULL, pending_complexity=NULL, updated_at=excluded.updated_at",
                      (wsid, session_id[:120], n, lo, now))
    return {"calls": n, "tokens": round(math.exp(lo))} if n and lo is not None else None


def session_after(wsid, session_id, predicted, complexity, now=None):
    """Remember the triage's suggested answer length for the session's call just decided, until its usage arrives."""
    if not wsid or not session_id or not predicted or not complexity:
        return
    now = time.time() if now is None else now
    db.run("INSERT INTO chooser_sessions (workspace_id, session_id, n, pending_tokens, pending_complexity, updated_at) "
           "VALUES (?,?,0,?,?,?) ON CONFLICT(workspace_id, session_id) DO UPDATE SET pending_tokens=excluded.pending_tokens, "
           "pending_complexity=excluded.pending_complexity, updated_at=excluded.updated_at",
           wsid, session_id[:120], float(predicted), complexity, now)


def answer_estimate(suggested, complexity, calibration=None, session=None):
    """(tokens, detail): the expected visible answer for one call from the triage's suggestion, the workspace's learned
    factor for the complexity and the session's own typical answer."""
    factor, n_w = calibration_mod.output_factor(calibration, complexity)
    base = max(float(suggested) * factor, 1.0)
    n_s = int((session or {}).get("calls") or 0)
    typical = (session or {}).get("tokens")
    tokens = base
    if n_s and typical:
        tokens = math.exp((n_s * math.log(max(typical, 1)) + SESSION_PRIOR_N * math.log(base)) / (n_s + SESSION_PRIOR_N))
    tokens = int(round(min(max(tokens, ANSWER_RANGE[0]), ANSWER_RANGE[1])))
    learned = bool(n_w) or bool(n_s and typical)
    return tokens, {"tokens": tokens, "basis": "learned" if learned else "triage", "triage_tokens": int(suggested),
                    "complexity": complexity, "workspace_factor": factor, "workspace_calls": n_w,
                    "session_calls": n_s, "session_tokens": typical,
                    "session_weight": round(n_s / (n_s + SESSION_PRIOR_N), 3) if n_s and typical else 0.0}


def prune_sessions(now=None):
    """Forget sessions idle for SESSION_TTL. Returns rows deleted."""
    return db.run("DELETE FROM chooser_sessions WHERE updated_at<?", (now or time.time()) - SESSION_TTL).rowcount


# ── offline: python3 -m lom.workload <chooser-log-export.json> ─────────────────────────
def analyse(doc, default=None, now=None):
    """The cost basis a Chooser log export (GET /api/chooser/log/export) implies, as observe() would learn it."""
    default = default or {"input": 3, "output": 1}
    entries = (doc or {}).get("entries") or []
    now = now or max((e.get("at") or 0 for e in entries), default=time.time())
    rows = [(e.get("at") or now, from_log(e.get("request"), e.get("response"))) for e in entries
            if (e.get("status") or 200) < 400]
    est = estimate(fold(rows, now), default)
    return {"entries": len(entries), "calls_used": sum(1 for _, ob in rows if ob), "estimate": est,
            "label": describe(est["mix"])["label"], "standard": describe(default)["label"]}


def main(argv=None):
    import argparse
    import sys

    ap = argparse.ArgumentParser(description="The cost basis a Chooser log export implies (docs/COST_BASIS.md).")
    ap.add_argument("export", help="a JSON file from Auto-Chooser -> Reporting -> export (GET /api/chooser/log/export)")
    ap.add_argument("--input", type=float, default=3, help="the standard blend's input weight (default 3)")
    ap.add_argument("--output", type=float, default=1, help="the standard blend's output weight (default 1)")
    args = ap.parse_args(argv)
    with open(args.export, encoding="utf-8") as f:
        out = analyse(json.load(f), {"input": args.input, "output": args.output})
    json.dump(out, sys.stdout, indent=2)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
