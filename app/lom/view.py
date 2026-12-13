"""A workspace's slice of the market snapshot: only what it can buy through its approved providers.

The snapshot is built once for everyone (see build.py) and every price carries `via`, the provider you would pay.
A workspace that approves fewer providers gets a copy of the snapshot with the other offers removed, the lowest price,
$/100-points and efficiency frontier recomputed, models with no approved offer dropped, and the preset picks re-scored.
Benchmark scores and fits don't depend on price, so they carry over unchanged: they stay on the scale of the whole
market the deployment offers (a rebuild with fewer providers would rescale them to the smaller field, so a score would
mean something different in every workspace).

A workspace also prices on its own cost basis (workload.py: the token mix its agents use, or a fixed ratio), so its
view can differ from the snapshot by blend alone: lowest prices, $/100 points, frontiers and picks follow the blend.

regular() is the same market with every deal removed (see deals.py): what picks would be at regular prices.
"""

from . import deals as deals_mod
from . import picks as picks_mod
from . import scoring as sc
from .build import cost_block


def _reprice(snap, keep=lambda c: True, regular=False, blend=None):
    """snap with each model's offers filtered by `keep` (and at regular prices if `regular`), prices recomputed under
    `blend` (default: the snapshot's own cost basis)."""
    cfg = snap["config"]
    blend, floor = blend or cfg["blend"], cfg["score_floor_for_ratio"]
    rows = []
    for m in snap["models"]:
        chan = {k: [deals_mod.undo(c) if regular else c for c in v if keep(c)] for k, v in m["cost"]["channels"].items()}
        cost = cost_block({k: v for k, v in chan.items() if v}, blend)
        if not cost:
            continue
        b = cost["lowest"]["blended"]
        rows.append({**m, "cost": cost, "free": b == 0,
                     "usd_per_100": {cat: round(sc.usd_per_100(b, res["s"], floor), 4) for cat, res in m["scores"].items()}})
    for cat in cfg["categories"]:
        front = set(sc.pareto([(r["id"], r["cost"]["lowest"]["blended"], r["scores"][cat]["s"]) for r in rows if cat in r["scores"]]))
        for r in rows:
            r["frontier"] = {**r["frontier"], cat: r["id"] in front}
    return rows


def restrict(snap, ids, blend=None, basis=None):
    """snap restricted to the provider ids in `ids` (a set; None = every provider) and priced on the cost basis `blend`
    (None = the snapshot's; `basis` describes it, workload.resolve). The result is flagged `_view` so it is never
    restricted twice."""
    cfg = snap["config"]
    blend = blend or cfg["blend"]
    rows = _reprice(snap, keep=(lambda c: c.get("via") in ids) if ids is not None else (lambda c: True), blend=blend)
    providers = cfg.get("providers") or {}
    if ids is not None:
        providers = {**providers, "all": False, "approved": sorted(ids & set(providers.get("catalog") or ids))}
    view = {**snap, "models": rows, "_view": True,
            "config": {**cfg, "providers": providers, "blend": blend, **({"cost_basis": basis} if basis else {})}}
    view["alias_picks"] = picks_mod.score_workspace(view, cfg["aliases"], cfg.get("current_models"))
    view["deals"] = deals_mod.collect(rows, blend, snap.get("generated_ts") or 0,
                                      (cfg.get("deals") or {}).get("new_hours", deals_mod.DEFAULTS["new_hours"]))
    return view


def regular(snap):
    """snap (or a view) at regular prices: every deal removed. Only models and config are meaningful."""
    return {**snap, "models": _reprice(snap, regular=True), "deals": [], "_regular": True}
