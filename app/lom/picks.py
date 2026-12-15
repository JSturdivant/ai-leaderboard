"""Alias fit and picks, computed from a finished market snapshot.

The market snapshot (data/latest.json) is global: the same prices and benchmark scores for every customer.
What differs per workspace is only the alias definitions (weights, caps, requirements). Scoring an alias is
cheap (no network, no name matching), so it runs on demand per workspace from the snapshot — the build uses
the same function for the preset aliases, which keeps the two paths identical.
"""

from . import scoring as sc


def scaled_metrics(snapshot):
    """Benchmarks that have a usable 0-100 scale in this snapshot."""
    return {k for k, m in snapshot["metrics"].items() if m.get("scale")}


def alias_cat_scores(row, alias_def, cats, scaled, sc_cfg):
    """Category scores as one alias sees them: the shared ones, unless the alias re-weights a category's
    benchmarks via `metric_weights` ({category: {metric: weight}})."""
    over = alias_def.get("metric_weights") or {}
    norm = {m: d.get("s") for m, d in row["metrics"].items()}
    out = {}
    for c, c_cfg in cats.items():
        if c in over:
            w = {m: wt for m, wt in {**c_cfg["metrics"], **over[c]}.items() if m in scaled}
            res = sc.composite(norm, w, sc_cfg["min_coverage"], sc_cfg["confident_coverage"],
                               (sc_cfg.get("priors") or {}).get(c)) if w else None
        else:
            res = row["scores"].get(c)
        out[c] = res["s"] if res else None
    return out


def alias_weights(alias_def, cats, scaled):
    """The alias's dimension weights, with any dimension whose benchmarks it has all switched off set to 0
    (that dimension is off for this alias, so it is neither scored nor filled in with the market prior)."""
    over = alias_def.get("metric_weights") or {}
    out = dict(alias_def["weights"])
    for c, w in out.items():
        if c in cats:
            mw = {m: wt for m, wt in {**cats[c]["metrics"], **over.get(c, {})}.items() if m in scaled}
            if not any(wt > 0 for wt in mw.values()):
                out[c] = 0
    return out


def score_alias(rows, alias_def, cats, scaled, sc_cfg, current_id=None, keep_ranked=15):
    """rows: model rows (snapshot['models'] or the build's rows). Returns (fits, picks).

    Best fit, in two steps: the price limit (cap and floor) and the requirements are a hard filter; the models that
    pass are ranked by the best-fit score, the alias's fit (its performance tuning weights), cost and latency weighted by
    its priorities (`tradeoff`; none = automatic, see scoring.AUTO_PRIORITIES).

    fits:  {model id: (fit | None, share)}
    picks: the alias_picks() dict plus `unscored`, `current`, `fit_of`, `score_of`, the priorities and the limits the
           picks were made under.
    """
    fits, weights = {}, alias_weights(alias_def, cats, scaled)
    pri = sc.priorities(alias_def.get("tradeoff"))
    for r in rows:
        fits[r["id"]] = sc.fit_score(alias_cat_scores(r, alias_def, cats, scaled, sc_cfg),
                                     weights, alias_def.get("min_share", 0.6), sc_cfg.get("priors"))
    by = {r["id"]: r for r in rows}

    def candidates():
        out = []
        for r in rows:
            fit = fits[r["id"]][0]
            if fit is None:
                continue
            cost = r["cost"]["lowest"]["blended"]
            out.append({"id": r["id"], "base": r["base"], "cost": cost, "fit": fit,
                        "score": sc.best_fit_score(fit, cost, sc.speed_points(r), pri)})
        return out

    allc = candidates()
    ok = [c for c in allc if sc.eligible(by[c["id"]], alias_def, c["cost"])]
    # a ':free' SKU is explicit-only, like in the per-call Chooser (ranker.rank): 0 cost wins every scored pick, and
    # free SKUs share an upstream pool that 429s in bursts. A Free mode (max_cost 0 / require free) reaches only free
    # rows anyway, so it keeps them.
    if "free" not in (alias_def.get("require") or []) and any(c["cost"] > 0 for c in ok):
        ok = [c for c in ok if c["cost"] > 0]
    fallback = False
    if not ok:
        # Nothing inside the limits has enough benchmark data (typical for a free-only alias). Rather than leave the
        # alias empty, rank the eligible models on whatever data they do have (any share above zero).
        for r in rows:
            if fits[r["id"]][0] is None and sc.eligible(r, alias_def, r["cost"]["lowest"]["blended"]):
                fit, share = sc.fit_score(alias_cat_scores(r, alias_def, cats, scaled, sc_cfg), weights, 0.0, sc_cfg.get("priors"))
                if fit is not None:
                    fits[r["id"]] = (fit, share)
                    fallback = True
        if fallback:
            allc = candidates()
            ok = [c for c in allc if sc.eligible(by[c["id"]], alias_def, c["cost"])]
    picks = sc.alias_picks(ok)
    picks["unscored"] = sum(1 for r in rows if fits[r["id"]][0] is None and sc.eligible(r, alias_def, r["cost"]["lowest"]["blended"]))
    picks["current"] = sc.validate_current(current_id, ok, allc, picks)
    picks["ranked"] = picks["ranked"][:keep_ranked]
    keep = sorted({*picks["ranked"], *picks["shortlist"]})
    score = {c["id"]: c["score"] for c in ok}
    picks["fit_of"] = {mid: fits[mid][0] for mid in keep}
    picks["score_of"] = {mid: score.get(mid) for mid in keep}
    picks["fallback"] = fallback
    picks["priorities"] = pri
    picks["priorities_auto"] = not isinstance(alias_def.get("tradeoff"), dict)
    picks.update(cap=alias_def.get("max_cost"), floor=alias_def.get("min_cost"), require=list(alias_def.get("require") or []),
                 min_context=alias_def.get("min_context"))
    return fits, picks


def score_workspace(snapshot, alias_defs, current_models=None):
    """{alias: picks} for a workspace's effective alias definitions, from a snapshot."""
    cfg = snapshot["config"]
    scaled, cats, sc_cfg = scaled_metrics(snapshot), cfg["categories"], cfg["scoring"]
    out = {}
    for name, a in alias_defs.items():
        _, picks = score_alias(snapshot["models"], a, cats, scaled, sc_cfg, (current_models or {}).get(name))
        out[name] = picks
    return out
