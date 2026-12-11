"""Pure scoring maths: normalisation, category composites, value, Pareto, alias picks.

Method (see README):
  * each metric is rescaled to 0-100 between its low and high quantile over currently
    purchasable models, so Elo, % and index scales can be averaged;
  * a category score is the weighted mean of the metrics a model has, provided those
    metrics carry at least `min_coverage` of the category's total weight. With a `prior` (the market's
    median score for that category), an untested benchmark counts at the prior instead of being skipped,
    so a model is only credited for what it was actually tested on: s = cov*raw + (1-cov)*prior;
  * an alias's fit treats a missing category the same way (it counts at that category's prior);
  * best fit: the price limit (and the other requirements) is a hard filter; the models that pass it are ranked by
    a 0-100 score that weighs the fit (performance), cost and latency by the mode's priorities;
  * $/Intelligence = blended $/M tokens / score * 100  (cost of 100 points at this efficiency). The blend is the
    workspace's cost basis: the deployment's fixed ratio, or the token mix its agents actually use (workload.py).
"""

import math


def quantile(sorted_vals, q):
    """Linear-interpolated quantile of an already-sorted list."""
    if not sorted_vals:
        return None
    pos = (len(sorted_vals) - 1) * q
    lo, hi = math.floor(pos), math.ceil(pos)
    if lo == hi:
        return sorted_vals[lo]
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (pos - lo)


def scale_for(values, low_q, high_q, min_n):
    """(lo, hi) anchors for a metric, or None when too few models carry it."""
    vals = sorted(v for v in values if v is not None)
    if len(vals) < min_n:
        return None
    lo, hi = quantile(vals, low_q), quantile(vals, high_q)
    return (lo, hi) if hi > lo else None


def normalize(v, scale):
    lo, hi = scale
    return max(0.0, min(100.0, 100.0 * (v - lo) / (hi - lo)))


def blended(price_in, price_out, blend, price_cached=None):
    """$/M for a token mix `blend` ({"input", "output"[, "cached"]}, any scale): the expected price of one token of that
    workload. "cached" is the share of input read from a prompt cache, billed at `price_cached` (the offer's cache-read
    price; the input price when the offer has none, so an offer without caching pays full price for it). The deployment
    default {"input": 3, "output": 1} has no cached share; a workspace's learned mix has one (workload.py)."""
    wi, wo, wc = blend["input"], blend["output"], blend.get("cached") or 0
    pc = price_in if price_cached is None else price_cached
    return (price_in * wi + pc * wc + price_out * wo) / (wi + wc + wo)


def offer_blended(c, blend):
    """blended() for one price offer (a channel candidate: {"in", "out", "cr"?})."""
    return blended(c["in"], c["out"], blend, c.get("cr"))


def composite(norm_scores, weights, min_coverage, confident_coverage, prior=None):
    """norm_scores: {metric: 0-100}; weights: {metric: w}. -> dict or None. Weights <= 0 are ignored.

    prior=None skips untested metrics (their weight is spread over the rest); a number counts each untested
    metric at `prior`. `raw` is always the skip-style mean of the metrics the model has.
    """
    weights = {k: w for k, w in weights.items() if w > 0}
    total = math.fsum(weights.values())
    have = {k: w for k, w in weights.items() if norm_scores.get(k) is not None}
    if not have or total <= 0:
        return None
    cov = math.fsum(have.values()) / total
    if cov < min_coverage:
        return None
    have_w = math.fsum(have.values())
    raw = math.fsum(norm_scores[k] * w for k, w in have.items()) / have_w
    s = raw if prior is None else (raw * have_w + prior * (total - have_w)) / total
    return {"s": round(s, 1), "raw": round(raw, 1), "cov": round(cov, 2), "n": len(have), "confident": cov >= confident_coverage}


def median(vals):
    vals = sorted(v for v in vals if v is not None)
    if not vals:
        return None
    mid = len(vals) // 2
    return vals[mid] if len(vals) % 2 else (vals[mid - 1] + vals[mid]) / 2


def usd_per_100(cost, score, floor):
    """Cost of 100 intelligence points. 0 for free models; None without a score."""
    if cost is None or score is None:
        return None
    if cost == 0:
        return 0.0
    return cost / max(score, floor) * 100.0


def pareto(points):
    """points: [(id, cost, score)] -> ids not dominated (nothing cheaper-or-equal AND better)."""
    best = -math.inf
    out = []
    for pid, cost, score in sorted(points, key=lambda p: (p[1], -p[2])):
        if score > best:
            out.append(pid)
            best = score
    return out


def fit_score(cat_scores, weights, min_share=0.6, priors=None):
    """Weighted alias fit from category scores ({cat: score|None}).

    Returns (fit, share) where share is the fraction of the alias's weight that had data,
    or (None, share) when that is below `min_share`. With `priors` ({cat: score}), a missing category
    counts at its prior instead of having its weight spread over the others.
    """
    weights = {c: w for c, w in weights.items() if w > 0}
    total = math.fsum(weights.values())
    have = {c: w for c, w in weights.items() if cat_scores.get(c) is not None}
    share = math.fsum(have.values()) / total if total else 0.0
    if not have or share < min_share:
        return None, round(share, 2)
    vals = {c: cat_scores[c] for c in have}
    if priors:
        vals.update({c: priors[c] for c in weights if c not in have and priors.get(c) is not None})
    return round(math.fsum(v * weights[c] for c, v in vals.items()) / math.fsum(weights[c] for c in vals), 1), round(share, 2)


# ── best fit: priorities over the models inside the price limit ───────────────────────
PRIORITY_KEYS = ("performance", "cost", "speed")
# Automatic priorities have no request to read, so best fit scores a typical (medium-complexity) request: the
# Auto-Chooser's weights for one (ranker.resolve_weights) without the reliability share.
AUTO_PRIORITIES = {"performance": 0.55, "cost": 0.30, "speed": 0.10}
# Cost points: blended $/M on a fixed log scale, so a model's points never depend on which other models qualify.
# $0.01/M or less (and free) = 100, $50/M or more = 0: about 27 points for each 10x cheaper.
COST_LO, COST_HI = 0.01, 50.0
NEUTRAL_POINTS = 50.0


def priorities(tradeoff):
    """A mode's priorities ({performance, cost, speed}) normalised to sum 1; None or empty = automatic."""
    t = {k: float((tradeoff or {}).get(k) or 0) for k in PRIORITY_KEYS}
    total = math.fsum(v for v in t.values() if v > 0)
    if total <= 0:
        t, total = dict(AUTO_PRIORITIES), math.fsum(AUTO_PRIORITIES.values())
    return {k: round(max(v, 0.0) / total, 4) for k, v in t.items()}


def cost_points(cost):
    """0-100, higher = cheaper: blended $/M log-scaled between COST_LO (100) and COST_HI (0). None without a price."""
    if cost is None:
        return None
    if cost <= COST_LO:
        return 100.0
    return max(0.0, min(100.0, 100.0 * (math.log(COST_HI) - math.log(cost)) / (math.log(COST_HI) - math.log(COST_LO))))


def speed_points(row):
    """0-100, higher = faster: the model's latency index (measured where possible, else estimated); 50 if unknown."""
    idx = (row.get("latency") or {}).get("index")
    return float(idx) if isinstance(idx, (int, float)) and not isinstance(idx, bool) else NEUTRAL_POINTS


def best_fit_score(fit, cost, speed, pri):
    """The best-fit score: fit (performance), cost points and speed points weighted by the priorities `pri`."""
    if fit is None or cost is None:
        return None
    return round(pri["performance"] * fit + pri["cost"] * cost_points(cost) + pri["speed"] * speed, 1)


def eligible(row, alias, cost):
    """Does a model row satisfy an alias's hard constraints at blended `cost`?"""
    if cost is None:
        return False
    cap = alias.get("max_cost")
    if cap is not None and cost > cap + 1e-12:
        return False
    floor = alias.get("min_cost")
    if floor and cost < floor - 1e-12:
        return False
    req = alias.get("require") or []
    if "free" in req and not row["free"]:
        return False
    if "tools" in req and not row["tools"]:
        return False
    if "reasoning" in req and not row["reasoning"]:
        return False
    if alias.get("min_context") and (row.get("ctx") or 0) < alias["min_context"]:
        return False
    return True


def _rank_key(c):
    """Best fit first: the priority score when there is one (else the fit), then the cheaper model."""
    s = c.get("score")
    return (-(c["fit"] if s is None else s), c["cost"])


def alias_picks(cands):
    """cands: [{id, cost, fit, score?}] already filtered by eligibility (the price limit and requirements).

    Returns the full ranking by best-fit score (the fit when a candidate has no score; ties go to the cheaper model),
    the top pick, the top three *different* models (`shortlist`: a model sold two ways, e.g. paid and ':free',
    appears once, as its cheaper row), and the cost/fit efficient frontier.
    """
    cands = [c for c in cands if c["fit"] is not None]
    if not cands:
        return {"top": None, "shortlist": [], "frontier": [], "ranked": [], "n": 0}
    ranked = sorted(cands, key=_rank_key)
    seen, shortlist = set(), []
    for c in ranked:
        key = c.get("base", c["id"])
        if key not in seen:
            seen.add(key)
            shortlist.append(c["id"])
            if len(shortlist) == 3:
                break
    return {
        "top": ranked[0]["id"],
        "shortlist": shortlist,
        "frontier": pareto([(c["id"], c["cost"], c["fit"]) for c in cands]),
        "ranked": [c["id"] for c in ranked],
        "n": len(cands),
    }


def validate_current(current_id, cands, alias_cands_all, picks):
    """How does the model the user runs today compare, within one alias?

    cands: eligible candidates; alias_cands_all: every row with a fit (any cost/constraint)
    """
    if not current_id:
        return None
    by_id = {c["id"]: c for c in alias_cands_all}
    cur = by_id.get(current_id)
    if cur is None:
        return {"id": current_id, "status": "no_data"}
    ids = {c["id"] for c in cands}
    out = {"id": current_id, "fit": cur["fit"], "cost": cur["cost"]}
    if cur.get("score") is not None:
        out["score"] = cur["score"]
    if current_id not in ids:
        out["status"] = "ineligible"
    else:
        out["status"] = "ok"
        out["rank"] = picks["ranked"].index(current_id) + 1
        out["of"] = picks["n"]
    # strictly better options: no more expensive and a higher best-fit score, best few first
    val = lambda c: c["fit"] if c.get("score") is None else c["score"]  # noqa: E731
    better = [c for c in cands if c["id"] != current_id and c["cost"] <= cur["cost"] + 1e-12 and val(c) > val(cur)]
    better.sort(key=_rank_key)
    out["better"] = [c["id"] for c in better[:3]]
    return out
