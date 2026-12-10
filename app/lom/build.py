"""Join the raw source caches into data/latest.json: the global market snapshot.

The snapshot is the same for every workspace (prices, benchmark scores, preset alias fits). Per-workspace
recommendations are derived from it afterwards (see picks.py and tenants.py), so one build serves everyone.
"""

import datetime as dt
import re
import statistics
import threading
import time

from . import LATEST
from . import scoring as sc
from .metrics import METRICS, SOURCE_LABELS
from .names import NameIndex, slug, strip_date
from .sources import BENCHMARK_SOURCES, SOURCES
from .store import load_raw, load_status
from .util import log, write_json_atomic
from . import deals as deals_mod
from . import modelmeta
from . import providers as prov
from . import picks as picks_mod

_write_lock = threading.Lock()
CHANNELS = ("primary", "openrouter", "nous")  # tie-break order for "lowest"
SCHEMA = 1


# ── helpers ───────────────────────────────────────────────────────────────────────────
def _variant(mid):
    return mid.split(":", 1)[1] if ":" in mid else None


def _price_ok(i, o):
    return i is not None and o is not None and i >= 0 and o >= 0


def _norm(s):
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def _first_party(vendor, provider, overrides):
    if provider in overrides.get(vendor, []):
        return True
    v, p = _norm(vendor), _norm(provider)
    short = min(len(v), len(p))
    return short >= 3 and (v.startswith(p) or p.startswith(v))


def _minimal(cands):
    """Keep only endpoints not beaten on input, output *and* cached-input price (a pricier endpoint with much cheaper
    cache reads can be the cheapest choice for a long conversation, so it must survive). Only offers from the same
    provider (`via`) beat each other: an equal price from another provider stays, because a workspace may approve one
    of them and not the other. A deal beats an offer only if it would at its regular price too, so the regular-price
    market (deals.impact) still has the offer that is cheapest once the deal ends."""
    def cr(c):
        return c.get("cr") if c.get("cr") is not None else c["in"]

    def beats(o, c):
        (oi, oo), (ci, co) = deals_mod.regular(o), deals_mod.regular(c)
        return (o.get("via") == c.get("via") and o["in"] <= c["in"] + 1e-12 and o["out"] <= c["out"] + 1e-12
                and cr(o) <= cr(c) + 1e-12 and oi <= ci + 1e-12 and oo <= co + 1e-12)
    out = []
    for c in sorted(cands, key=lambda c: (c["in"], c["out"], cr(c), deals_mod.regular(c))):
        if not any(beats(o, c) for o in out):
            out.append(c)
    return out


def lowest_price(chan, blend):
    """(blended, channel, candidate) of the cheapest offer across the channels, ties to the earlier channel; None if empty."""
    flat = [(sc.blended(c["in"], c["out"], blend), CHANNELS.index(ch), ch, c) for ch in CHANNELS for c in chan.get(ch) or []]
    if not flat:
        return None
    b, _, ch, c = min(flat, key=lambda t: (t[0], t[1]))
    return b, ch, c


def lowest_entry(b, ch, c):
    out = {"channel": ch, "provider": c["provider"], "in": c["in"], "out": c["out"], "blended": round(b, 6), "note": c["note"],
           "via": c.get("via")}
    if c.get("deal"):
        out["deal"] = c["deal"]
    return out


def cost_block(chan, blend):
    """{"lowest", "channels"[, "regular"]} for a model's offers, or None if there are none. `regular` is the lowest
    price with every deal removed, present only when a deal makes the model cheaper."""
    best = lowest_price(chan, blend)
    if not best:
        return None
    out = {"lowest": lowest_entry(*best), "channels": chan}
    if any(c.get("deal") for v in chan.values() for c in v):
        reg = lowest_price({k: [deals_mod.undo(c) for c in v] for k, v in chan.items()}, blend)
        if reg and reg[0] > best[0] + 1e-12:
            out["regular"] = lowest_entry(*reg)
    return out


def _cache_fields(src):
    """Cache prices of an endpoint / catalogue / price-table entry, in candidate form."""
    return {"cr": src.get("cache_read"), "cw": src.get("cache_write"), "long_tier": src.get("long_tier")}


def _endpoint_cands(eps, cost_cfg, vendor, first_party_only=False):
    tiers = {None} | set(cost_cfg.get("include_service_tiers") or [])
    overrides = cost_cfg.get("primary_openrouter_providers") or {}
    bad_quant = set(cost_cfg.get("exclude_quantizations") or [])
    out = []
    for e in eps:
        if e.get("tier") not in tiers or e.get("status") not in (0, None):
            continue
        if e.get("uptime") is not None and e["uptime"] < cost_cfg.get("min_uptime_pct", 0):
            continue
        if not _price_ok(e.get("in"), e.get("out")):
            continue
        first = _first_party(vendor, e.get("provider") or "", overrides)
        if first_party_only and not first:
            continue
        # aggressive quantisation is excluded for third parties; the lab's own serving is the reference
        if e.get("quant") in bad_quant and not first:
            continue
        note = e.get("quant") if e.get("quant") not in (None, "unknown") else None
        c = {"in": e["in"], "out": e["out"], "provider": e.get("provider") or "?", "note": note, "via": prov.OPENROUTER,
             **_cache_fields(e)}
        out.append(deals_mod.from_discount(c, e.get("discount"), "OpenRouter"))
    return _minimal(out)


def _date_of(ts):
    if not ts:
        return None
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).date().isoformat()


def _text_model(m, exclude):
    mid = m["id"]
    if mid.startswith("~") or "embed" in mid or _variant(mid) in exclude:
        return False
    return m.get("output_modalities") in ([], ["text"])


def _aggregate(metric, recs):
    """Collapse several records (effort levels, harnesses) for one model into one value."""
    if metric == "terminal_bench":
        best = {}
        for r in recs:
            a = r.get("agent") or "?"
            if a not in best or r["value"] > best[a]["value"]:
                best[a] = r
        vals = [r["value"] for r in best.values()]
        top = max(best.values(), key=lambda r: r["value"])
        return {"v": statistics.median(vals), "label": f"median of {len(vals)} harness(es); best {top['label']}", "n": len(recs)}
    top = max(recs, key=lambda r: r["value"])
    return {"v": top["value"], "label": top["label"], "n": len(recs)}


def category_priors(rows, norms, cat_w, sc_cfg):
    """{category: median skip-style score} over distinct models (a model sold paid and ':free' counts once)."""
    out = {}
    for cat, w in cat_w.items():
        by_base = {}
        for mid, row in rows.items():
            res = sc.composite(norms[mid], w, sc_cfg["min_coverage"], sc_cfg["confident_coverage"]) if w else None
            if res:
                by_base[row["base"]] = res["raw"]
        m = sc.median(by_base.values())
        if m is not None:
            out[cat] = round(m, 1)
    return out


# ── build ─────────────────────────────────────────────────────────────────────────────
def build(cfg, now=None, history=None):
    """history: the deals price history (deals.load_history()); read from disk when not given."""
    now = now or time.time()
    history = deals_mod.load_history() if history is None else history
    deal_cfg = deals_mod.settings(cfg)
    today = dt.datetime.fromtimestamp(now, dt.timezone.utc).date()
    cost_cfg, sc_cfg = cfg["cost"], cfg["scoring"]
    blend = cost_cfg["blend"]
    exclude = set(cost_cfg.get("exclude_variants") or [])
    approved = prov.approved(cfg)  # None = every provider; otherwise prices come only from these
    or_ok, nous_ok = prov.allows(approved, prov.OPENROUTER), prov.allows(approved, prov.NOUS)

    disabled = set((cfg.get("refresh") or {}).get("disabled_sources") or [])
    raws = {name: (None if name in disabled else load_raw(name)) for name in SOURCES}
    or_raw, nous_raw, ll_raw = raws["openrouter"], raws["nous"], raws["litellm"]
    or_models = {m["id"]: m for m in (or_raw or {}).get("models", [])}
    or_eps = (or_raw or {}).get("endpoints", {})
    nous_models = {m["id"]: m for m in (nous_raw or {}).get("models", [])}

    # LiteLLM first-party prices, indexed by slug
    ll_index = {}
    vendors_of = cost_cfg.get("primary_litellm_providers") or {}
    for e in (ll_raw or {}).get("entries", []):
        if e.get("deprecated") and e["deprecated"] < today.isoformat():
            continue
        ll_index.setdefault(slug(e["key"]), []).append(e)

    # ── 1. candidate rows: every purchasable text model on OpenRouter or Nous ─────────
    rows = {}
    for src in (or_models, nous_models):
        for mid, m in src.items():
            if mid in rows or not _text_model(m, exclude):
                continue
            exp = (or_models.get(mid) or {}).get("expiration")
            if exp and exp < today.isoformat():
                continue
            om, nm = or_models.get(mid), nous_models.get(mid)
            first = om or nm
            vendor = mid.split("/")[0]
            rows[mid] = {
                "id": mid,
                "base": mid.split(":")[0],
                "name": first["name"],
                "vendor": vendor,
                "released": _date_of(first.get("created")),
                "ctx": first.get("context_length"),
                "tools": bool((om or {}).get("tools") or (nm or {}).get("tools")),
                "reasoning": bool((om or {}).get("reasoning") or (nm or {}).get("reasoning")),
                # JSON mode / structured outputs; None when the source predates the field (unknown, not "no")
                "structured": (any(x.get("structured") for x in (om, nm) if x and "structured" in x)
                               if any(x and "structured" in x for x in (om, nm)) else None),
                "canonical": (om or {}).get("canonical_slug"),
                "vision": "image" in ((om or nm or {}).get("input_modalities") or []),
                "_hf": (om or {}).get("hf"),
            }

    # measured speed from Artificial Analysis, used when OpenRouter has no measured endpoint data
    aa_perf = NameIndex(cfg.get("name_overrides"))
    for p in (raws.get("aa") or {}).get("perf", []):
        for n in [p["name"], *(p.get("aliases") or [])]:
            aa_perf.add(n, p)
    hf_of = {}  # mid -> Hugging Face repository id (open-weight models), for exact-id benchmark matching

    # ── 2. prices from the three channels (approved providers only), then the lowest ─
    for mid, row in list(rows.items()):
        om, nm = or_models.get(mid), nous_models.get(mid)
        chan = {c: [] for c in CHANNELS}
        if om and or_ok:
            eps = or_eps.get(mid)
            if eps is None:  # endpoint list not fetched: fall back to the catalogue price
                if _price_ok(om.get("in"), om.get("out")):
                    chan["openrouter"] = [{"in": om["in"], "out": om["out"], "provider": "catalogue price", "note": None,
                                           "via": prov.OPENROUTER, **_cache_fields(om)}]
            else:
                chan["openrouter"] = _endpoint_cands(eps, cost_cfg, row["vendor"])
                chan["primary"] += _endpoint_cands(eps, cost_cfg, row["vendor"], first_party_only=True)
        if nm and nous_ok and _price_ok(nm.get("in"), nm.get("out")):
            c = {"in": nm["in"], "out": nm["out"], "provider": "Nous Portal", "note": None, "via": prov.NOUS}
            if nm.get("orig_in") is not None and nm["orig_in"] > nm["in"] + 1e-12:
                c["note"] = f"promo (was ${nm['orig_in']:g}/${nm['orig_out']:g})"
                deals_mod.tag(c, nm["orig_in"], nm["orig_out"] if nm.get("orig_out") is not None else nm["out"], "promo", "Nous Portal")
            chan["nous"] = [c]
        if _variant(mid) != "free":
            cands = [row["base"], row["canonical"] or ""]
            cands_s = [slug(c) for c in cands if c]
            hits = next((ll_index[c] for c in cands_s if c in ll_index), None) or next(
                (ll_index[strip_date(c)] for c in cands_s if strip_date(c) in ll_index), None
            )
            if hits:  # only the model's own lab counts as a primary source (not e.g. a host re-listing it)
                chan["primary"] += _minimal(
                    [{"in": h["in"], "out": h["out"], "provider": f"{h['provider']} (list price)", "note": None,
                      "via": prov.litellm_via(cfg, h["provider"]), **_cache_fields(h)}
                     for h in hits
                     if _price_ok(h["in"], h["out"]) and row["vendor"] in vendors_of.get(h["provider"], [])
                     and prov.allows(approved, prov.litellm_via(cfg, h["provider"]))]
                )
        # deals: announced lab offers, then price cuts against the price history (promos are tagged at the source)
        deals_mod.apply_offers(cfg, row, chan, now)
        for cands in chan.values():
            for c in cands:
                deals_mod.price_cut(history, mid, c, now, deal_cfg, blend)
        deals_mod.stamp(chan, mid, history.get("seen") or {})
        cost = cost_block({k: _minimal(v) for k, v in chan.items() if v}, blend)
        if not cost:
            del rows[mid]  # nothing to buy it from right now (through an approved provider)
            continue
        cost["channels"] = {k: v[:6] for k, v in cost["channels"].items()}
        row["cost"] = cost
        b = cost["lowest"]["blended"]
        row["free"] = b == 0
        # facts the ranking API filters and scores on (see modelmeta.py)
        eps = or_eps.get(mid) or []
        hf_of[mid] = row.pop("_hf", None)
        row["open_weights"] = modelmeta.open_weights(row, hf_of[mid])
        row["country"] = modelmeta.country(row["vendor"], cfg.get("vendors"))
        row["reliability"], row["providers"] = modelmeta.reliability(eps)
        perf, _ = aa_perf.lookup([slug(row["base"])] + ([slug(row["canonical"])] if row["canonical"] else []))
        row["latency"] = modelmeta.latency(row, eps, max(perf, key=lambda p: p.get("tokens_per_s") or 0) if perf else None)

    # ── 3. attach benchmark metrics ───────────────────────────────────────────────────
    values = {mid: {} for mid in rows}  # mid -> metric -> {v,label,how,n}
    # 3a. metrics embedded in OpenRouter's catalogue (matched by exact id)
    for mid, row in rows.items():
        # a ':free' variant shares its base model's benchmarks; free-only models carry their own
        b = (or_models.get(row["base"]) or or_models.get(mid) or {}).get("benchmarks") or {}
        aa = b.get("artificial_analysis") or {}
        for key, src in (("aa_intelligence", "intelligence_index"), ("aa_coding", "coding_index"), ("aa_agentic", "agentic_index")):
            if aa.get(src) is not None:
                values[mid][key] = {"v": float(aa[src]), "label": "Artificial Analysis via OpenRouter", "how": "exact", "n": 1}
        for e in b.get("design_arena") or []:
            if e.get("arena") == "models" and e.get("category") == "codecategories" and e.get("elo") is not None:
                values[mid]["design_arena_code"] = {"v": float(e["elo"]), "label": "Design Arena codecategories", "how": "exact", "n": 1}
    # 3b. name-matched metrics (Arena, Epoch, Artificial Analysis, LiveBench, BenchLM, Vellum, HELM). AA's own API
    #     runs after the OpenRouter copy above, so a direct AA value replaces the republished one.
    indexes = {}
    for src_name in BENCHMARK_SOURCES:
        if src_name == "hf_openllm":
            continue
        for rec in (raws.get(src_name) or {}).get("records", []):
            idx = indexes.setdefault(rec["metric"], NameIndex(cfg.get("name_overrides")))
            for n in [rec["name"], *(rec.get("aliases") or [])]:
                idx.add(n, rec)
    matched_labels = set()
    for mid, row in rows.items():
        cands = [slug(row["base"])] + ([slug(row["canonical"])] if row["canonical"] else [])
        for metric, idx in indexes.items():
            recs, how = idx.lookup(cands)
            if recs:
                agg = _aggregate(metric, recs)
                agg["how"] = how
                values[mid][metric] = agg
                matched_labels.update((metric, r["label"]) for r in recs)
    # 3c. Hugging Face Open LLM Leaderboard: exact repository id only (fine-tunes and merges share base-model names)
    hf_recs = {}
    for rec in (raws.get("hf_openllm") or {}).get("records", []):
        hf_recs.setdefault((rec["metric"], rec["hf_id"]), []).append(dict(rec, label=rec["name"]))
    for mid, row in rows.items():
        hf = (hf_of.get(mid) or hf_of.get(row["base"]) or "").lower()
        if not hf:
            continue
        for metric in {m for m, _ in hf_recs}:
            recs = hf_recs.get((metric, hf))
            if recs:
                agg = _aggregate(metric, recs)
                agg["how"] = "exact"
                values[mid][metric] = agg

    # ── 4. normalise every metric against the purchasable population ─────────────────
    used = {m for c in cfg["categories"].values() for m in c["metrics"]}
    scales = {}
    for metric in used:
        pop = {}
        for mid, row in rows.items():
            if metric in values[mid]:
                pop[row["base"]] = values[mid][metric]["v"]
        sc_ = sc.scale_for(pop.values(), sc_cfg["low_quantile"], sc_cfg["high_quantile"], sc_cfg["min_metric_population"])
        if sc_:
            scales[metric] = sc_

    # ── 5. category scores, $/intelligence, efficiency frontier ──────────────────────
    cats = cfg["categories"]
    cat_w = {cat: {m: wt for m, wt in c["metrics"].items() if m in scales} for cat, c in cats.items()}
    norms = {}
    for mid, row in rows.items():
        for metric, d in values[mid].items():
            if metric in scales:
                d["s"] = round(sc.normalize(d["v"], scales[metric]), 1)
        row["metrics"] = values[mid]
        norms[mid] = {m: d.get("s") for m, d in values[mid].items()}
    # Priors: each category's median (skip-style) score over distinct purchasable models. An untested benchmark
    # then counts at the market median instead of being skipped, so thinly tested models are not flattered.
    priors = category_priors(rows, norms, cat_w, sc_cfg) if sc_cfg.get("impute_missing", True) else {}
    sc_cfg = {**sc_cfg, "priors": priors}
    for mid, row in rows.items():
        norm = norms[mid]
        row["scores"], row["usd_per_100"] = {}, {}
        for cat, w in cat_w.items():
            res = sc.composite(norm, w, sc_cfg["min_coverage"], sc_cfg["confident_coverage"], priors.get(cat)) if w else None
            if res:
                row["scores"][cat] = res
                row["usd_per_100"][cat] = round(
                    sc.usd_per_100(row["cost"]["lowest"]["blended"], res["s"], sc_cfg["score_floor_for_ratio"]), 4
                )
    for cat in cats:
        pts = [(r["id"], r["cost"]["lowest"]["blended"], r["scores"][cat]["s"]) for r in rows.values() if cat in r["scores"]]
        front = set(sc.pareto(pts))
        for r in rows.values():
            r.setdefault("frontier", {})[cat] = r["id"] in front

    # ── 6. preset alias fit + picks (workspaces re-score from the snapshot with their own definitions) ──
    aliases = cfg["aliases"]  # the preset library; also the "reset to defaults" baseline in the UI
    alias_out = {}
    row_list = list(rows.values())
    for name, a in aliases.items():
        fits, picks = picks_mod.score_alias(row_list, a, cats, set(scales), sc_cfg, (cfg.get("current_models") or {}).get(name))
        for r in row_list:
            r.setdefault("fit", {})[name], r.setdefault("fit_cov", {})[name] = fits[r["id"]]
        alias_out[name] = picks

    # ── 7. metadata, provenance, diagnostics ──────────────────────────────────────────
    status = load_status()
    sources = {}
    for name, mod in SOURCES.items():
        st = status.get(name) or {}
        sources[name] = {
            "label": mod.LABEL, "url": mod.URL, "ok": st.get("ok"), "fetched_at": st.get("fetched_at"),
            "error": st.get("error"), "records": st.get("records"), "note": st.get("note"),
            "interval_minutes": cfg["refresh"]["intervals_minutes"].get(name), "disabled": name in disabled,
        }
    published = {}
    for raw in raws.values():
        for k, v in ((raw or {}).get("published") or {}).items():
            if v:
                published[k] = v
    metric_meta = {}
    for metric in sorted(used):
        meta = dict(METRICS[metric])
        meta["source_label"] = SOURCE_LABELS.get(meta["source"], meta["source"])
        meta["scale"] = {"lo": scales[metric][0], "hi": scales[metric][1]} if metric in scales else None
        meta["models"] = sum(1 for r in rows.values() if metric in r["metrics"])
        src_raw = raws.get(meta["source"]) or {}
        if meta["source"] == "aa" and not src_raw.get("records"):
            src_raw = raws.get("openrouter") or {}  # no AA key: the indices came from OpenRouter
        meta["as_of"] = published.get(metric) or _date_of(src_raw.get("fetched_at"))
        metric_meta[metric] = meta
    families = {strip_date(slug(r["base"])) for r in rows.values()}
    unmatched = []
    for idx_metric, idx in indexes.items():
        if idx_metric not in scales:
            continue
        seen = set()
        for recs in idx.exact.values():
            for r in recs:
                k = (idx_metric, r["label"])
                if k in matched_labels or k in seen or strip_date(slug(r["label"].split("(")[0].split("_")[0])) in families:
                    continue
                seen.add(k)
                unmatched.append({"metric": idx_metric, "name": r["label"], "value": round(r["value"], 2),
                                  "norm": round(sc.normalize(r["value"], scales[idx_metric]), 1)})
    unmatched.sort(key=lambda u: -u["norm"])

    for r in rows.values():
        r["age_days"] = (today - dt.date.fromisoformat(r["released"])).days if r["released"] else None
        r.pop("canonical", None)

    return {
        "schema": SCHEMA,
        "generated_at": dt.datetime.fromtimestamp(now, dt.timezone.utc).isoformat(timespec="seconds"),
        "generated_ts": now,
        "config": {
            "blend": blend,
            "categories": {k: {"label": c["label"], "short": c.get("short", k.title()), "explain": c.get("explain", ""), "metrics": c["metrics"]}
                           for k, c in cats.items()},
            "aliases": aliases,
            "vendors": cfg.get("vendors") or {},
            "cache": cfg.get("cache") or {},
            "providers": prov.describe(cfg),
            "deals": {k: deal_cfg[k] for k in ("min_price_cut_pct", "price_cut_window_days", "price_cut_min_days", "new_hours")},
            "current_models": cfg.get("current_models") or {},
            "age": cfg["age"],
            "score_floor_for_ratio": sc_cfg["score_floor_for_ratio"],
            "scoring": {**{k: sc_cfg[k] for k in ("low_quantile", "high_quantile", "min_coverage", "confident_coverage")},
                        "priors": sc_cfg["priors"]},
        },
        "sources": sources,
        "metrics": metric_meta,
        "models": sorted(rows.values(), key=lambda r: r["id"]),
        "alias_picks": alias_out,
        "deals": deals_mod.collect(rows.values(), blend, now, deal_cfg["new_hours"]),
        "diagnostics": {"unmatched": unmatched[:40], "models_without_scores": sum(1 for r in rows.values() if not r["scores"])},
    }


def build_and_write(cfg):
    """Build the snapshot, write it, then let every workspace re-score against it."""
    history = deals_mod.load_history()
    data = build(cfg, history=history)
    with _write_lock:  # the scheduler and a manual refresh can both rebuild; never interleave the writes
        write_json_atomic(LATEST, data)
        deals_mod.remember(history, data, data["generated_ts"])
    log.info("wrote %s (%d models)", LATEST, len(data["models"]))
    for hook in list(ON_SNAPSHOT):
        try:
            hook(data)
        except Exception:  # noqa: BLE001 - a tenant-side failure must never lose the market data
            log.exception("snapshot hook failed")
    return data


# Called with every new snapshot (the server registers tenants.on_snapshot; the CLI does too).
ON_SNAPSHOT = []
