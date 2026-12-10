"""Alias routes: the live, stable model behind every alias (served by /v1/routes, the alias config and MCP).

League of Models only says which model to use; it never forwards requests (the OpenAI-compatible gateway that did,
with a stored OpenRouter key, has been retired, and no provider keys are stored).

Agents rely on a route, not on a ranking. So the route for an alias is deliberately sticky:

* auto   (default) follow the top pick (the best fit: inside the price limit, ranked by the best-fit score that
         weighs fit, cost and latency by the mode's priorities), but only switch when a new model beats the current
         one by at least `min_gain` score points (hysteresis), or when the current one stops being eligible/purchasable;
* pinned always use one model (it is still scored, so you can see what you are missing).

Each route carries ordered fallbacks: the next-best distinct models, for the caller to try in order; resolving a
route with needs (tool use, context) skips models that cannot serve them.

Route state lives in ws_routes; every change is written to pick_history (kind='route') and sent to the
workspace webhook as `route.changed`.
"""

import json
import threading
import time

from . import db, plans

DEFAULTS = {"mode": "auto", "pinned": None, "min_gain": 1.0, "fallbacks": 2}
MAX_MIN_GAIN = 20
POOL = 8                      # distinct candidates kept per route (route + fallbacks + spares for request filtering)
TTL = 300                     # seconds a client may cache a resolved route


# ── per-alias route configuration ────────────────────────────────────────────────────
def parse_config(raw, ws=None):
    """Validate a route config from the API. Raises ValueError; plans.Upgrade for gated controls."""
    if not isinstance(raw, dict):
        raise ValueError("expected an object")
    out = dict(DEFAULTS)
    mode = raw.get("mode", "auto")
    if mode not in ("auto", "pinned"):
        raise ValueError("mode must be auto or pinned")
    out["mode"] = mode
    if mode == "pinned":
        pinned = str(raw.get("pinned") or "").strip()[:120]
        if "/" not in pinned:
            raise ValueError("pin a model id like vendor/model")
        out["pinned"] = pinned
    gain = raw.get("min_gain", DEFAULTS["min_gain"])
    if not isinstance(gain, (int, float)) or isinstance(gain, bool) or not 0 <= gain <= MAX_MIN_GAIN:
        raise ValueError(f"min_gain must be 0-{MAX_MIN_GAIN} best-fit score points")
    out["min_gain"] = float(gain)
    fb = raw.get("fallbacks", DEFAULTS["fallbacks"])
    if not isinstance(fb, int) or isinstance(fb, bool) or not 0 <= fb <= 5:
        raise ValueError("fallbacks must be 0-5")
    out["fallbacks"] = fb
    if ws is not None:
        if (mode == "pinned" or out["min_gain"] != DEFAULTS["min_gain"]) and not plans.allows(ws, "routing_controls"):
            plans.require(ws, "routing_controls")
        lim = plans.limit(ws, "fallbacks")
        if lim is not None and fb > lim:
            raise plans.Upgrade(f"Your plan allows {lim} fallback model{'s' if lim != 1 else ''} per alias", "fallbacks", "pro")
    return out


def effective_config(ws, raw):
    """A stored config clamped to what the plan allows today (a downgrade must not break routing)."""
    cfg = {**DEFAULTS, **(raw or {})}
    if not plans.allows(ws, "routing_controls"):
        cfg.update(mode="auto", pinned=None, min_gain=DEFAULTS["min_gain"])
    lim = plans.limit(ws, "fallbacks")
    if lim is not None:
        cfg["fallbacks"] = min(cfg["fallbacks"], lim)
    return cfg


# ── route state ──────────────────────────────────────────────────────────────────────
def load(wsid):
    r = db.one("SELECT data, version, updated_at FROM ws_routes WHERE workspace_id=?", wsid)
    return (json.loads(r["data"]), r["version"]) if r else ({}, 0)


def _distinct(p, by):
    """Ranked candidates with one row per model (a model sold paid and ':free' counts once, as its cheaper row)."""
    seen, out = set(), []
    for mid in p["ranked"]:
        base = by[mid]["base"] if mid in by else mid
        if base not in seen:
            seen.add(base)
            out.append(mid)
    return out


def _choose(cfg, cands, score_of, old, by):
    """(model, reason). score_of: {model: best-fit score} (picks made before scores existed carry only fits)."""
    if cfg["mode"] == "pinned":
        if cfg["pinned"] in by:
            return cfg["pinned"], "pinned"
        if not cands:
            return None, "pinned model is not purchasable right now, and no other model qualifies"
        return cands[0], f"pinned model {cfg['pinned']} is not purchasable right now; following the top pick"
    if not cands:
        return None, "no eligible model with enough benchmark data"
    top = cands[0]
    cur = (old or {}).get("model")
    if cur and cur != top and cur in score_of and score_of[cur] is not None and cur in cands:
        gain = (score_of[top] or 0) - score_of[cur]
        if gain < cfg["min_gain"]:
            return cur, f"holding: the top pick is only +{gain:.1f} best-fit points (switch threshold {cfg['min_gain']:g})"
    if cur and cur != top:
        return top, "switched to the new top pick" if cur in by else "previous model left the market; switched to the top pick"
    return top, "top pick"


def model_brief(m, fit=None):
    low = m["cost"]["lowest"]
    return {"model": m["id"], "name": m["name"], "fit": fit, "context": m.get("ctx"), "tools": m.get("tools"),
            "reasoning": m.get("reasoning"),
            "cost": {"blended": low["blended"], "input": low["in"], "output": low["out"], "channel": low["channel"], "provider": low["provider"],
                     "via": low.get("via")}}


def update(ws, alias_picks, data, snap, notify=True, deal_impact=None):
    """Recompute every alias's route from fresh picks. Returns {alias: (from, to)} for routes that changed.
    deal_impact (deals.impact): a route that follows a pick a deal made possible says so in its reason."""
    by = {m["id"]: m for m in snap["models"]}
    prev, _ = load(ws["id"])
    cfgs = data.get("routes") or {}
    out, changed, now = {}, {}, time.time()
    for alias, p in alias_picks.items():
        cfg = effective_config(ws, cfgs.get(alias))
        cands = _distinct(p, by)
        old = prev.get(alias) or {}
        score_of = p.get("score_of") or p.get("fit_of") or {}
        model, reason = _choose(cfg, cands, score_of, old, by)
        deal = (((deal_impact or {}).get(alias) or {}).get("driven") or {}).get(model) if cfg["mode"] == "auto" else None
        if deal:
            d = deal["deal"]
            reason += f" (on a deal: {d['pct']:g}% off via {d['provider']}" + (f" until {d['ends']}" if d.get("ends") else "") + ")"
        fallbacks = [c for c in cands if c != model][:cfg["fallbacks"]]
        out[alias] = {
            "model": model, "reason": reason, "mode": cfg["mode"], "pinned": cfg["pinned"], "min_gain": cfg["min_gain"],
            "fit": (p.get("fit_of") or {}).get(model), "top_pick": cands[0] if cands else None,
            "since": old.get("since") if old.get("model") == model and old.get("since") else now,
            "fallbacks": fallbacks, "pool": [c for c in cands if c != model][:POOL],
            "fit_of": {c: (p.get("fit_of") or {}).get(c) for c in ([model] if model else []) + cands[:POOL]},
            "score": score_of.get(model), "score_of": {c: score_of.get(c) for c in ([model] if model else []) + cands[:POOL]},
            "eligible": p.get("n", 0),
            "deal": deal["deal"] if deal else None,
        }
        if prev and old.get("model") != model:
            changed[alias] = (old.get("model"), model)
    if out == {a: v for a, v in prev.items() if a in out} and set(prev) == set(out):
        return {}
    db.run("INSERT INTO ws_routes (workspace_id, data, version, updated_at) VALUES (?,?,1,?) "
           "ON CONFLICT(workspace_id) DO UPDATE SET data=excluded.data, version=ws_routes.version+1, updated_at=excluded.updated_at",
           ws["id"], json.dumps(out), now)
    for alias, (frm, to) in changed.items():
        db.run("INSERT INTO pick_history (workspace_id, alias, from_model, to_model, at, kind) VALUES (?,?,?,?,?, 'route')",
               ws["id"], alias, frm, to, now)
    hook = data.get("webhook") or {}
    if changed and notify and plans.allows(ws, "webhooks") and hook.get("url"):
        from .tenants import deal_notes, send_webhook  # late import: tenants imports this module
        threading.Thread(target=send_webhook, args=(hook, ws["id"], changed, snap.get("generated_at")),
                         kwargs={"event": "route.changed", "notes": deal_notes(deal_impact, changed), "retries": 2}, daemon=True).start()
    return changed


def resolve(ws, alias, snap, needs=None):
    """The route for one alias as served to agents, with fallbacks narrowed to what this request needs."""
    routes, ver = load(ws["id"])
    key = next((a for a in routes if a.lower() == (alias or "").lower()), None)
    if key is None:
        raise KeyError(f"no alias called {alias!r} in this workspace")
    r = routes[key]
    by = {m["id"]: m for m in snap["models"]}
    chain = serving_chain(r, by, needs or {})
    primary, rest = (chain[0], chain[1:]) if chain else (None, [])
    fit_of = r.get("fit_of") or {}
    return {
        "alias": key, "model": primary, "mode": r["mode"], "reason": r["reason"] if primary == r["model"] else
        (f"route {r['model']} cannot serve this request ({needs_text(needs)}); using the next fallback" if r["model"] else r["reason"]),
        "fit": fit_of.get(primary), "score": (r.get("score_of") or {}).get(primary), "since": r["since"], "top_pick": r.get("top_pick"),
        "details": model_brief(by[primary], fit_of.get(primary)) if primary in by else None,
        "fallbacks": [model_brief(by[m], fit_of.get(m)) for m in rest if m in by],
        "version": ver, "ttl_seconds": TTL, "generated_at": snap["generated_at"],
    }


def needs_text(needs):
    parts = []
    if (needs or {}).get("tools"):
        parts.append("needs tool use")
    if (needs or {}).get("context"):
        parts.append(f"needs ~{needs['context']:,} tokens of context")
    return ", ".join(parts) or "constraints"


def serves(m, needs):
    if needs.get("tools") and not m.get("tools"):
        return False
    if needs.get("context") and (m.get("ctx") or 0) and m["ctx"] < needs["context"]:
        return False
    return True


def serving_chain(route, by, needs):
    """Route model, then its fallbacks, then spare candidates — keeping only models that can serve the request.
    Its length is 1 + the configured fallback count."""
    want = 1 + len(route.get("fallbacks") or [])
    order = ([route["model"]] if route.get("model") else []) + list(route.get("fallbacks") or []) + list(route.get("pool") or [])
    seen, chain = set(), []
    for mid in order:
        if mid in seen or mid not in by:
            continue
        seen.add(mid)
        if serves(by[mid], needs):
            chain.append(mid)
        if len(chain) == want:
            break
    return chain
