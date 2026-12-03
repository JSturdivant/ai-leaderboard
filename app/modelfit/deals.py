"""Deals: promotions and discounts on models sold through the approved providers.

A deal is a price offer below that offer's regular price. Three kinds are found:

  promo      the provider publishes both prices: Nous Portal's `pricing.original`, and the `discount` fraction on
             an OpenRouter endpoint (its listed prices are already discounted).
  price_cut  an offer whose price fell by at least `min_price_cut_pct` since the last price that held for
             `price_cut_min_days` days; shown for `price_cut_window_days` after the change. Found from the price
             history this module keeps (data/price_history.json), so it covers the labs' direct list prices too.
  offer      an operator-announced lab promotion from config.json -> deals.offers (no machine-readable feed for
             those): {"id", "title", "via", "models": ["vendor/glob*"], "discount_pct" | "in"+"out", "starts",
             "ends", "url"}. Applied to the matching offers while the dates hold.

Every discounted candidate keeps its regular price (`reg_in`, `reg_out`) and a `deal` record, and is priced at the
deal price everywhere: the model's lowest price, the matrix, the ranking API and every alias's picks, so a deal that
brings a better model under an alias's cap (or makes it the cheaper of two equal fits) changes the picks, and the
routes follow (router.py). impact() re-scores the same aliases at regular prices to say which picks a deal changed.
"""

import datetime as dt
import fnmatch
import threading

from . import DATA_DIR
from . import scoring as sc
from .util import log, read_json, write_json_atomic

HISTORY = DATA_DIR / "price_history.json"
_regular_cache = {}  # id(snapshot or view) -> (it, its regular-price copy): every workspace on one view shares one
KINDS = {"promo": "Promo", "price_cut": "Price cut", "offer": "Announced offer"}
DEFAULTS = {"min_price_cut_pct": 10, "price_cut_window_days": 14, "price_cut_min_days": 7, "new_hours": 48, "offers": []}
MAX_SEGMENTS = 6
_lock = threading.Lock()


def settings(cfg):
    return {**DEFAULTS, **(cfg.get("deals") or {})}


def _day(ts):
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).date()


def _iso(ts):
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).isoformat(timespec="seconds") if ts else None


# ── candidates ───────────────────────────────────────────────────────────────────────
def tag(c, reg_in, reg_out, kind, source, since=None, **extra):
    """Mark candidate `c` (priced at the deal) as a deal off (reg_in, reg_out). Returns c."""
    c["reg_in"], c["reg_out"] = round(reg_in, 6), round(reg_out, 6)
    c["deal"] = {"kind": kind, "source": source, "since": since, **{k: v for k, v in extra.items() if v is not None}}
    return c


def undo(c):
    """The candidate at its regular price (no deal)."""
    if c.get("reg_in") is None:
        return c
    out = {k: v for k, v in c.items() if k not in ("reg_in", "reg_out", "deal")}
    ratio = c["reg_in"] / c["in"] if c["in"] else None
    out.update({"in": c["reg_in"], "out": c["reg_out"]})
    if out.get("cr") is not None and ratio:
        out["cr"] = round(out["cr"] * ratio, 9)
    return out


def regular(c):
    """(in, out) the candidate costs without its deal."""
    return (c["reg_in"], c["reg_out"]) if c.get("reg_in") is not None else (c["in"], c["out"])


def deal_id(kind, via, provider, mid):
    return f"{kind}|{via}|{provider}|{mid}"


def from_discount(c, fraction, source):
    """An OpenRouter endpoint with `discount` (0 < d < 1): its listed price is already the discounted one."""
    if fraction is None or not 0 < fraction < 1:
        return c
    return tag(c, c["in"] / (1 - fraction), c["out"] / (1 - fraction), "promo", source, pct=round(fraction * 100, 1))


# ── announced offers (config.json -> deals.offers) ───────────────────────────────────
def _active(offer, today):
    starts, ends = offer.get("starts"), offer.get("ends")
    return (not starts or str(starts) <= today) and (not ends or today <= str(ends))


def apply_offers(cfg, row, chan, now):
    """Apply the announced offers that cover `row` to its candidates (in place). An offer never stacks on another deal."""
    today = _day(now).isoformat()
    for o in settings(cfg).get("offers") or []:
        if not isinstance(o, dict) or not _active(o, today):
            continue
        pats = o.get("models") or ["*"]
        if not any(fnmatch.fnmatch(row["base"], p) or fnmatch.fnmatch(row["id"], p) for p in pats):
            continue
        for cands in chan.values():
            for c in cands:
                if c.get("deal") or (o.get("via") and c.get("via") != o["via"]):
                    continue
                if o.get("provider") and o["provider"].lower() not in (c.get("provider") or "").lower():
                    continue
                if o.get("discount_pct") is not None:
                    f = max(0.0, min(100.0, float(o["discount_pct"]))) / 100
                    new_in, new_out = c["in"] * (1 - f), c["out"] * (1 - f)
                elif o.get("in") is not None and o.get("out") is not None:
                    new_in, new_out = float(o["in"]), float(o["out"])
                else:
                    continue
                if new_in > c["in"] + 1e-12 or new_out > c["out"] + 1e-12 or (new_in, new_out) == (c["in"], c["out"]):
                    continue
                reg = (c["in"], c["out"])
                c["in"], c["out"] = round(new_in, 6), round(new_out, 6)
                if c.get("cr") is not None and reg[0]:
                    c["cr"] = round(c["cr"] * c["in"] / reg[0], 9)
                tag(c, reg[0], reg[1], "offer", o.get("source") or "announced", title=o.get("title"), url=o.get("url"),
                    ends=o.get("ends"), offer=o.get("id"))


# ── price history (price cuts) ───────────────────────────────────────────────────────
# {"prices": {"<model>|<via>|<provider>": [[since_ts, in, out], ...]}, "seen": {"<deal id>": first_seen_ts}}
def load_history():
    h = read_json(HISTORY, {}) or {}
    return {"prices": h.get("prices") or {}, "seen": h.get("seen") or {}}


def price_key(mid, c):
    return f"{mid}|{c.get('via')}|{c.get('provider')}"


def price_cut(history, mid, c, now, dcfg, blend):
    """Tag `c` as a price cut if its price fell enough, recently enough, from a price that held long enough."""
    if c.get("deal"):
        return c
    segs = (history.get("prices") or {}).get(price_key(mid, c)) or []
    if not segs:
        return c
    last = segs[-1]
    if abs(last[1] - c["in"]) < 1e-12 and abs(last[2] - c["out"]) < 1e-12:
        if len(segs) < 2:
            return c
        since, prev, prev_since = last[0], segs[-2], segs[-2][0]
    else:
        since, prev, prev_since = now, last, last[0]
    if now - since > dcfg["price_cut_window_days"] * 86400 or since - prev_since < dcfg["price_cut_min_days"] * 86400:
        return c
    b, rb = sc.blended(c["in"], c["out"], blend), sc.blended(prev[1], prev[2], blend)
    if rb <= 0 or b > rb * (1 - dcfg["min_price_cut_pct"] / 100) + 1e-12:
        return c
    return tag(c, prev[1], prev[2], "price_cut", "price history", since=since)


def remember(history, snap, now, path=None):
    """Record this snapshot's prices and which deals are live (for price cuts and `first seen`), then save."""
    prices = history.setdefault("prices", {})
    for m in snap["models"]:
        for cands in m["cost"]["channels"].values():
            for c in cands:
                k = price_key(m["id"], c)
                segs = prices.setdefault(k, [])
                if not segs or abs(segs[-1][1] - c["in"]) > 1e-12 or abs(segs[-1][2] - c["out"]) > 1e-12:
                    segs.append([now, c["in"], c["out"]])
                    del segs[:-MAX_SEGMENTS]
    history["seen"] = {d["id"]: d.get("since_ts") or now for d in snap.get("deals") or []}
    # forget offers not seen for twice the price-cut window (delisted models, renamed providers)
    horizon = now - 2 * max(DEFAULTS["price_cut_window_days"], 30) * 86400
    current = {price_key(m["id"], c) for m in snap["models"] for v in m["cost"]["channels"].values() for c in v}
    for k in [k for k, s in prices.items() if k not in current and s[-1][0] < horizon]:
        del prices[k]
    with _lock:
        try:
            write_json_atomic(path or HISTORY, history)
        except OSError as exc:
            log.warning("price history not saved: %s", exc)
    return history


# ── the deal list ────────────────────────────────────────────────────────────────────
def collect(models, blend, now, new_hours=48):
    """Every deal on offer in `models` (a snapshot's or a workspace view's rows), best first: deals that set the
    model's lowest price, then by size."""
    out = []
    for m in models:
        low, reg = m["cost"]["lowest"], m["cost"].get("regular")
        seen = set()
        for ch, cands in m["cost"]["channels"].items():
            for c in cands:
                d = c.get("deal")
                if not d:
                    continue
                key = (c.get("via"), c.get("provider"), c["in"], c["out"])
                if key in seen:  # a lab's own endpoint is listed under both "openrouter" and "primary"
                    continue
                seen.add(key)
                b, rb = sc.blended(c["in"], c["out"], blend), sc.blended(c["reg_in"], c["reg_out"], blend)
                best = (low.get("via"), low["provider"], low["in"], low["out"]) == key
                since = d.get("since") or now
                out.append({
                    "id": deal_id(d["kind"], c.get("via"), c.get("provider"), m["id"]),
                    "model": m["id"], "name": m["name"], "vendor": m["vendor"],
                    "via": c.get("via"), "provider": c.get("provider"), "channel": ch,
                    "kind": d["kind"], "kind_label": KINDS.get(d["kind"], d["kind"]), "source": d.get("source"),
                    "title": d.get("title"), "url": d.get("url"), "ends": d.get("ends"),
                    "in": c["in"], "out": c["out"], "reg_in": c["reg_in"], "reg_out": c["reg_out"],
                    "blended": round(b, 6), "reg_blended": round(rb, 6),
                    "pct": round(100 * (1 - b / rb), 1) if rb > 0 else 0.0,
                    "since_ts": since, "first_seen": _iso(since), "new": now - since <= new_hours * 3600,
                    # does the deal set the model's lowest price, and by how much it undercuts the model's regular lowest
                    "best_price": best,
                    "model_saving_pct": round(100 * (1 - low["blended"] / reg["blended"]), 1) if best and reg and reg["blended"] > 0 else 0.0,
                })
    out.sort(key=lambda d: (not d["best_price"], -d["model_saving_pct"], -d["pct"], d["model"]))
    return out


def stamp(chan, mid, seen):
    """Give every deal candidate its first-seen time (from the history), keyed like collect()'s ids."""
    for cands in chan.values():
        for c in cands:
            d = c.get("deal")
            if d and not d.get("since"):
                d["since"] = seen.get(deal_id(d["kind"], c.get("via"), c.get("provider"), mid))


# ── which picks the deals change ─────────────────────────────────────────────────────
def brief(m):
    """The deal behind a model's lowest price, if any: {pct, kind, via, provider, blended, regular, ends}."""
    low, reg = m["cost"]["lowest"], m["cost"].get("regular")
    d = low.get("deal")
    if not d or not reg:
        return None
    return {"kind": d["kind"], "via": low.get("via"), "provider": low["provider"], "blended": low["blended"],
            "regular": reg["blended"], "pct": round(100 * (1 - low["blended"] / reg["blended"]), 1) if reg["blended"] else 0.0,
            "ends": d.get("ends")}


def impact(snap, alias_defs, actual, current_models=None):
    """{alias: {...}} comparing `actual` picks (at deal prices) with the same aliases scored at regular prices.

    changed:  the top three differ because of deals
    driven:   {model: {rank, rank_regular, deal}} for each pick whose place is due to a deal (it would rank lower or
              not qualify at all at its regular price)
    """
    from . import picks as picks_mod  # late imports: view imports build, which imports this module
    from . import view

    if not any(m["cost"].get("regular") for m in snap["models"]):
        return {a: {"changed": False, "top": p.get("top"), "top_regular": p.get("top"), "shortlist": p["shortlist"],
                    "shortlist_regular": p["shortlist"], "driven": {}} for a, p in actual.items()}
    with _lock:
        hit = _regular_cache.get(id(snap))
    if hit is None or hit[0] is not snap:
        hit = (snap, view.regular(snap))
        with _lock:
            _regular_cache[id(snap)] = hit
            while len(_regular_cache) > 64:
                _regular_cache.pop(next(iter(_regular_cache)))
    reg_snap = hit[1]
    reg = picks_mod.score_workspace(reg_snap, alias_defs, current_models)
    by = {m["id"]: m for m in snap["models"]}
    out = {}
    for alias, p in actual.items():
        r = reg.get(alias) or {"shortlist": [], "top": None}
        driven = {}
        for i, mid in enumerate(p["shortlist"], 1):
            b = brief(by[mid]) if mid in by else None
            if not b:
                continue
            was = r["shortlist"].index(mid) + 1 if mid in r["shortlist"] else None
            if was is None or was > i:
                driven[mid] = {"rank": i, "rank_regular": was, "deal": b}
        out[alias] = {"changed": p["shortlist"] != r["shortlist"], "top": p.get("top"), "top_regular": r.get("top"),
                      "shortlist": p["shortlist"], "shortlist_regular": r["shortlist"], "driven": driven}
    return out


def attach(deal_list, imp):
    """Add `affects` to each deal: the aliases whose picks it changed, with rank now and at regular prices."""
    by_model = {}
    for alias, x in imp.items():
        for mid, d in x["driven"].items():
            by_model.setdefault(mid, []).append({"alias": alias, "rank": d["rank"], "rank_regular": d["rank_regular"]})
    for d in deal_list:
        d["affects"] = by_model.get(d["model"], []) if d["best_price"] else []
    return deal_list


def report(snap, alias_defs, actual, current_models=None, now=None):
    """The Deals section: every deal in this view of the market and the picks it changes."""
    cfg = snap["config"]
    now = now or snap.get("generated_ts") or 0
    dl = collect(snap["models"], cfg["blend"], now, (cfg.get("deals") or {}).get("new_hours", DEFAULTS["new_hours"]))
    imp = impact(snap, alias_defs, actual, current_models)
    attach(dl, imp)
    dl.sort(key=lambda d: (not d["affects"], not d["best_price"], -d["model_saving_pct"], -d["pct"], d["model"]))
    return {
        "generated_at": snap.get("generated_at"),
        "cost_basis": cfg["blend"],
        "approved_providers": (cfg.get("providers") or {}).get("approved"),
        "count": len(dl),
        "changing_picks": sum(1 for d in dl if d["affects"]),
        "deals": dl,
        "aliases": {a: x for a, x in imp.items() if x["changed"] or x["driven"]},
    }
