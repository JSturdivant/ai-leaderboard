"""A workspace's slice of the market snapshot: only what it can buy through its approved providers.

The snapshot is built once for everyone (see build.py) and every price carries `via`, the provider you would pay.
A workspace that approves fewer providers gets a copy of the snapshot with the other offers removed, the lowest price,
$/100-points and efficiency frontier recomputed, models with no approved offer dropped, and the preset picks re-scored.
Benchmark scores and fits don't depend on price, so they carry over unchanged: they stay on the scale of the whole
market the deployment offers (a rebuild with fewer providers would rescale them to the smaller field, so a score would
mean something different in every workspace).
"""

from . import picks as picks_mod
from . import scoring as sc
from .build import lowest_entry, lowest_price


def restrict(snap, ids):
    """snap restricted to the provider ids in `ids` (a set). The result is flagged `_view` so it is never restricted twice."""
    cfg = snap["config"]
    blend, floor = cfg["blend"], cfg["score_floor_for_ratio"]
    rows = []
    for m in snap["models"]:
        chan = {k: [c for c in v if c.get("via") in ids] for k, v in m["cost"]["channels"].items()}
        chan = {k: v for k, v in chan.items() if v}
        best = lowest_price(chan, blend)
        if not best:
            continue
        b = best[0]
        rows.append({**m, "cost": {"lowest": lowest_entry(*best), "channels": chan}, "free": b == 0,
                     "usd_per_100": {cat: round(sc.usd_per_100(b, res["s"], floor), 4) for cat, res in m["scores"].items()}})
    for cat in cfg["categories"]:
        front = set(sc.pareto([(r["id"], r["cost"]["lowest"]["blended"], r["scores"][cat]["s"]) for r in rows if cat in r["scores"]]))
        for r in rows:
            r["frontier"] = {**r["frontier"], cat: r["id"] in front}
    providers = {**(cfg.get("providers") or {}), "all": False, "approved": sorted(ids & set((cfg.get("providers") or {}).get("catalog") or ids))}
    view = {**snap, "models": rows, "_view": True, "config": {**cfg, "providers": providers}}
    view["alias_picks"] = picks_mod.score_workspace(view, cfg["aliases"], cfg.get("current_models"))
    return view
