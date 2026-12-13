"""Workspaces: their alias definitions and tuning, their recommendations, and pick-change webhooks.

Stored settings (ws_settings.data, JSON):

  {"alias_defs":     {"Coding": {"note", "max_cost", "require", "min_context", "weights", ...}, ...},  # ordered
   "weights":        {"Coding": {"cats": {...}, "metrics": {...}}},   # sparse overlays (see weights.py)
   "caps":           {"Cheap": 0.2},                                  # sparse overlays, null = no cap
   "floors":         {"Big": 0.25},                                   # sparse overlays, null = no floor
   "current_models": {"Daily": "z-ai/glm-5.3-flash"},                 # what the workspace runs today
   "webhook":        {"url": "...", "secret": "sb1....", "legacy_token": false},   # secret sealed (secretbox.py)
   "routes":         {"Coding": {"mode": "auto", "pinned": null, "fallbacks": 2}},   # see router.py
   "approved_providers": ["openrouter", "anthropic"],   # null/absent = every provider the deployment offers
   "cost_basis":     {"basis": "usage"},   # usage (learned, workload.py) | standard (config 3:1) | custom {"custom": {...}}
   "chooser":        {"default_mode": "Default",                        # null = the preset Default; see "Chooser modes" below
                      "modes": {"Coding": {"tradeoff": {...}, "constraints": {...}, "options": {...}}}}}

Every change bumps `version` (the UI polls it so teammates and other tabs see edits) and re-scores the
workspace against the current market snapshot. Every new snapshot re-scores every workspace.
"""

import copy
import hashlib
import hmac
import http.client
import ipaddress
import json
import secrets
import socket
import threading
import time
from urllib.parse import urlparse

from . import LATEST, db, deals, plans, providers, recommend, router, secretbox, settings, view, workload
from . import picks as picks_mod
from . import weights as W
from .store import load_config
from .util import log, read_json

SELFHOST_WS = "ws_local"
HOOK_TIMEOUT = 5
_snap_lock = threading.Lock()
_snap = {"mtime": None, "data": None}


# ── the market snapshot (shared by every workspace) ──────────────────────────────────
def snapshot():
    """data/latest.json, parsed once per rebuild."""
    try:
        mtime = LATEST.stat().st_mtime_ns
    except OSError:
        return None
    with _snap_lock:
        if _snap["mtime"] != mtime:
            data = read_json(LATEST)
            if data is None:
                return _snap["data"]
            _snap.update(mtime=mtime, data=data)
        return _snap["data"]


_views = {"snap": None, "items": {}}
VIEW_CACHE = 128  # workspace views (provider set x cost basis) kept per snapshot
_json_cache = {}


def approved_ids(ws, snap):
    """The provider ids a workspace buys through (None = everything the snapshot holds): its own list narrowed to
    what the deployment offers."""
    if not ws:
        return None
    ids = get_settings(ws["id"])[0].get("approved_providers")
    if not isinstance(ids, list):
        return None
    ids = {i for i in ids if isinstance(i, str)}
    offered = (snap["config"].get("providers") or {}).get("offered")
    return ids & set(offered) if offered is not None else ids


def standard_blend(snap=None):
    """The deployment's blend (config.json cost.blend), also from a workspace view priced on another basis."""
    cfg = (snap or {}).get("config") or {}
    return (cfg.get("cost_basis") or {}).get("standard") or cfg.get("blend") or load_config()["cost"]["blend"]


def cost_basis(ws, snap=None):
    """(blend, info) the workspace prices on: the token mix its agents use (workload.py) unless it chose the
    deployment's standard blend or a custom one. The beta key / no workspace: the standard blend."""
    snap = snap or snapshot()
    default = standard_blend(snap)
    if not ws:
        return workload.resolve(None, None, default)
    pref = get_settings(ws["id"])[0].get("cost_basis")
    learned = workload.published(ws["id"]) if (pref or {}).get("basis", "usage") == "usage" else None
    blend, info = workload.resolve(pref, learned, default)
    return blend, {**info, "standard": default}


def view_for(ws, snap=None):
    """The workspace's slice of the market snapshot, priced on its cost basis (the snapshot itself when it approves
    everything and prices on the standard blend). Cached per snapshot, provider set and blend; an already-restricted
    view is returned as is."""
    snap = snap or snapshot()
    if not snap or snap.get("_view"):
        return snap
    ids = approved_ids(ws, snap)
    blend, basis = cost_basis(ws, snap) if ws else (None, None)
    if basis and basis["source"] == "standard":
        blend = None
    if ids is None and blend is None:
        return snap
    key = (frozenset(ids) if ids is not None else None, tuple(sorted(blend.items())) if blend else None)
    with _snap_lock:
        if _views["snap"] is not snap:
            _views.update(snap=snap, items={})
        hit = _views["items"].get(key)
    if hit is None:
        hit = view.restrict(snap, ids, blend, basis)
        with _snap_lock:
            if _views["snap"] is snap:
                if len(_views["items"]) >= VIEW_CACHE:
                    _views["items"].pop(next(iter(_views["items"])))
                _views["items"][key] = hit
    return hit


snapshot_for = view_for


def snapshot_json_for(ws):
    """The workspace's snapshot as JSON bytes: the file as built, or the cached serialization of its view."""
    snap = snapshot()
    if not snap:
        return None
    v = view_for(ws, snap)
    if v is snap:
        try:
            return LATEST.read_bytes()
        except OSError:
            return json.dumps(snap).encode()
    with _snap_lock:
        hit = _json_cache.get(id(v))
        if hit is None or hit[0] is not v:
            hit = _json_cache[id(v)] = (v, json.dumps(v).encode())
        while len(_json_cache) > 64:
            _json_cache.pop(next(iter(_json_cache)))
    return hit[1]


def remember_snapshot(data):
    with _snap_lock:
        try:
            _snap.update(mtime=LATEST.stat().st_mtime_ns, data=data)
        except OSError:
            _snap.update(mtime=None, data=data)


# ── settings ─────────────────────────────────────────────────────────────────────────
def presets():
    return load_config()["aliases"]


def _blank():
    return {"alias_defs": {}, "weights": {}, "caps": {}, "floors": {}, "current_models": {}, "webhook": {}, "routes": {}, "approved_providers": None,
            "chooser": {"default_mode": None, "modes": {}}, "cost_basis": None}


def init_workspace(wsid, starter=True, data=None):
    cfg = load_config()
    if data is None:
        data = _blank()
        names = (cfg.get("workspace_defaults") or {}).get("starter_aliases") if starter else None
        for name in (names or list(cfg["aliases"])):
            if name in cfg["aliases"]:
                data["alias_defs"][name] = {**copy.deepcopy(cfg["aliases"][name]), "preset": name}
    db.run("INSERT OR IGNORE INTO ws_settings (workspace_id, data, version, updated_at) VALUES (?,?,1,?)",
           wsid, json.dumps(data), time.time())
    return data


def get_settings(wsid):
    r = db.one("SELECT data, version, updated_at FROM ws_settings WHERE workspace_id=?", wsid)
    if not r:
        return init_workspace(wsid), 1, time.time()
    return {**_blank(), **json.loads(r["data"])}, r["version"], r["updated_at"]


def version(wsid):
    r = db.one("SELECT version FROM ws_settings WHERE workspace_id=?", wsid)
    return r["version"] if r else None


def _put(wsid, data):
    with db.tx() as c:
        c.execute("UPDATE ws_settings SET data=?, version=version+1, updated_at=? WHERE workspace_id=?",
                  (json.dumps(data), time.time(), wsid))
        return c.execute("SELECT version FROM ws_settings WHERE workspace_id=?", (wsid,)).fetchone()["version"]


def _ctx(data):
    return {"aliases": data["alias_defs"], "categories": load_config()["categories"]}


def clean(data):
    """Stored settings with anything that no longer validates dropped (aliases, categories, benchmarks)."""
    ctx = _ctx(data)
    return {**data, "chooser": _clean_chooser(data), "weights": W.parse(data.get("weights"), ctx), "caps": W.parse_caps(data.get("caps"), ctx),
            "floors": W.parse_floors(data.get("floors"), ctx),
            "current_models": {a: m for a, m in (data.get("current_models") or {}).items() if a in data["alias_defs"] and m},
            "routes": {a: {k: v for k, v in r.items() if k not in router.LEGACY} for a, r in (data.get("routes") or {}).items()
                       if a in data["alias_defs"] and isinstance(r, dict)},
            "approved_providers": [i for i in data["approved_providers"] if isinstance(i, str)] if isinstance(data.get("approved_providers"), list) else None,
            "cost_basis": _clean_cost_basis(data.get("cost_basis"))}


def _clean_cost_basis(raw):
    try:
        return workload.parse_preference(raw)
    except ValueError:
        return None


def effective_defs(data):
    """Alias definitions with the workspace's weights, caps, floors and priorities applied (what scoring uses).
    `tradeoff` is the mode's priorities as the Auto-Chooser sees them (None = automatic): best fit ranks by them too."""
    data = clean(data)
    modes = data["chooser"]["modes"]
    out = {}
    for n, d in data["alias_defs"].items():
        e = W.merge_alias(d, data["weights"].get(n), data["caps"].get(n, W.UNSET), data["floors"].get(n, W.UNSET))
        out[n] = {**e, "tradeoff": mode_tradeoff(n, d, modes.get(n) or {})}
    return out


def mode_tradeoff(name, d, stored):
    """A mode's priorities: the saved Chooser setting (None = automatic), else the alias definition's, else its preset's."""
    tradeoff = d.get("tradeoff") if isinstance(d.get("tradeoff"), dict) else (presets().get(d.get("preset") or name) or {}).get("tradeoff")
    if "tradeoff" in stored:
        tradeoff = stored["tradeoff"]
    try:
        return W.parse_tradeoff(tradeoff)
    except ValueError:
        return None


def public_settings(ws, data, ver):
    """What the UI and API see (the webhook secret only as a hint)."""
    data = clean(data)
    hook = data.get("webhook") or {}
    secret = webhook_secret(hook)
    return {"alias_defs": data["alias_defs"], "weights": data["weights"], "caps": data["caps"],
            "floors": data["floors"], "current_models": data["current_models"], "routes": data["routes"], "approved_providers": data["approved_providers"], "chooser": data["chooser"],
            "cost_basis": data["cost_basis"], "version": ver,
            "webhook": {"url": hook.get("url") or "", "secret_hint": (secret or "")[-4:], "has_secret": bool(secret)}}


def save_tuning(ws, raw_weights, raw_caps=None, raw_floors=None):
    """Validate and store weights (and caps / floors unless None). Custom weights need a plan that includes them."""
    data, _, _ = get_settings(ws["id"])
    ctx = _ctx(data)
    weights = W.parse(raw_weights, ctx, strict=True)
    if weights and not plans.allows(ws, "custom_weights"):
        plans.require(ws, "custom_weights")
    data["weights"] = weights
    if raw_caps is not None:
        data["caps"] = W.parse_caps(raw_caps, ctx, strict=True)
    if raw_floors is not None:
        data["floors"] = W.parse_floors(raw_floors, ctx, strict=True)
    ver = _put(ws["id"], data)
    recompute(ws)
    return data, ver


def add_alias(ws, name, raw=None, preset=None):
    data, _, _ = get_settings(ws["id"])
    name = (name or preset or "").strip()
    if name in data["alias_defs"]:
        raise ValueError(f"There is already an alias called {name}")
    plans.check_limit(ws, "aliases", len(data["alias_defs"]))
    cfg = load_config()
    if preset:
        if preset not in cfg["aliases"]:
            raise ValueError(f"Unknown preset {preset!r}")
        base = {**copy.deepcopy(cfg["aliases"][preset]), "preset": preset}
        raw = {**base, **(raw or {})}
    if len(data["alias_defs"]) >= W.MAX_ALIASES:
        raise ValueError("Too many aliases")
    data["alias_defs"][name] = W.parse_alias_def(name, raw or {}, cfg["categories"])
    ver = _put(ws["id"], data)
    recompute(ws)
    db.event("alias.added", ws["id"], alias=name, preset=preset)
    return data, ver


def remove_alias(ws, name):
    data, _, _ = get_settings(ws["id"])
    if name not in data["alias_defs"]:
        raise KeyError(name)
    for k in ("alias_defs", "weights", "caps", "floors", "current_models", "routes"):
        data.setdefault(k, {}).pop(name, None)
    ch = data.get("chooser") if isinstance(data.get("chooser"), dict) else {}
    (ch.get("modes") or {}).pop(name, None)
    if ch.get("default_mode") == name:
        ch["default_mode"] = None  # falls back to the preset Default
    data["chooser"] = {"default_mode": ch.get("default_mode"), "modes": ch.get("modes") or {}}
    ver = _put(ws["id"], data)
    recompute(ws)
    return data, ver


def reorder_aliases(ws, order):
    """Store the alias order. Names not listed keep their relative order after the listed ones."""
    data, _, _ = get_settings(ws["id"])
    if not isinstance(order, list):
        raise ValueError("expected a list of alias names")
    defs = data["alias_defs"]
    names = [n for n in dict.fromkeys(order) if n in defs]
    names += [n for n in defs if n not in names]
    data["alias_defs"] = {n: defs[n] for n in names}
    ver = _put(ws["id"], data)
    recompute(ws)
    return data, ver


def set_current(ws, alias, model_id):
    data, _, _ = get_settings(ws["id"])
    if alias not in data["alias_defs"]:
        raise KeyError(alias)
    model_id = (model_id or "").strip()[:120]
    if model_id:
        data["current_models"][alias] = model_id
    else:
        data["current_models"].pop(alias, None)
    ver = _put(ws["id"], data)
    recompute(ws)
    return data, ver


def set_route(ws, alias, raw):
    """Route controls for one alias (mode auto/pinned, fallback count)."""
    data, _, _ = get_settings(ws["id"])
    if alias not in data["alias_defs"]:
        raise KeyError(alias)
    data.setdefault("routes", {})[alias] = router.parse_config(raw, ws)
    ver = _put(ws["id"], data)
    recompute(ws)
    db.event("route.configured", ws["id"], alias=alias, mode=data["routes"][alias]["mode"])
    return data, ver


def set_approved_providers(ws, raw):
    """Save the providers this workspace buys through (a list of catalogue ids), or None to approve everything offered."""
    data, _, _ = get_settings(ws["id"])
    data["approved_providers"] = None if raw is None else providers.parse(raw, load_config())
    ver = _put(ws["id"], data)
    recompute(ws)
    db.event("providers.updated", ws["id"], approved=data["approved_providers"])
    return data, ver


def set_cost_basis(ws, raw):
    """Save how the workspace weighs input, cached-input and output prices ({"basis": "usage" | "standard" | "custom",
    "custom": {...}}; None = usage, the default). Picks, routes, price limits and the League follow at once."""
    data, _, _ = get_settings(ws["id"])
    data["cost_basis"] = workload.parse_preference(raw)
    ver = _put(ws["id"], data)
    recompute(ws)
    db.event("cost_basis.updated", ws["id"], basis=(data["cost_basis"] or {}).get("basis", "usage"))
    return data, ver


# ── Chooser modes (see docs/CHOOSER_MODES.md) ────────────────────────────────────────
# A mode is an alias plus Chooser settings stored under data["chooser"]["modes"][alias]:
# {"tradeoff": {...}|None, "constraints": {...}, "options": {...}}; each group is stored only when it was set.
REASONING_LEVELS = ("minimal", "low", "medium", "high", "xhigh")
LIST_CONSTRAINTS = ("models", "exclude_models", "vendors", "exclude_vendors", "countries", "exclude_countries")
ALIAS_CONSTRAINTS = ("max_blended_cost", "min_context", "require_tools", "reasoning", "free")  # live in the alias definition
MAX_LIST = 200
DEFAULT_MODE = "Default"
OPTION_DEFAULTS = {"reasoning_effort": "auto", "max_reasoning_effort": None, "min_switch_gain": None, "sufficiency": "auto"}
CONSTRAINT_DEFAULTS = {"max_blended_cost": None, "min_context": None, "require_tools": None, "reasoning": None, "free": None,
                       **{k: [] for k in LIST_CONSTRAINTS}, "max_cost_per_request": None, "providers": None}


class ModeExists(Exception):
    """POST /v1/choose/modes named a mode that exists, without overwrite (409)."""


def _provider_universe(data):
    ids = data.get("approved_providers")
    if isinstance(ids, list):
        return {i for i in ids if isinstance(i, str)}
    cfg = load_config()
    dep = providers.approved(cfg)
    return dep if dep is not None else set(providers.catalog(cfg))


def parse_mode_settings(raw, universe=None, strict=True):
    """Validate {tradeoff?, constraints?, options?} (only the groups given are returned). strict raises ValueError
    naming the field; otherwise (stored data) anything invalid is dropped."""
    def bad(msg):
        if strict:
            raise ValueError(msg)
    out = {}
    if not isinstance(raw, dict):
        bad("expected an object with tradeoff, constraints and options")
        return out
    for k in raw:
        if k not in ("tradeoff", "constraints", "options"):
            bad(f"unknown field {k!r}")
    if "tradeoff" in raw:
        try:
            out["tradeoff"] = W.parse_tradeoff(raw["tradeoff"])
        except ValueError as e:
            bad(str(e))
    if "constraints" in raw:
        c = raw["constraints"]
        good = {}
        if c is not None and not isinstance(c, dict):
            bad("constraints must be an object")
            c = {}
        for k, v in (c or {}).items():
            if k in ALIAS_CONSTRAINTS:
                continue  # set by the alias (performance mix, cost cap, context, requirements)
            if k in LIST_CONSTRAINTS:
                if not isinstance(v, list) or len(v) > MAX_LIST or not all(isinstance(x, str) and 0 < len(x.strip()) <= 120 for x in v):
                    bad(f"constraints.{k} must be a list of at most {MAX_LIST} strings")
                    continue
                good[k] = list(dict.fromkeys(x.strip() for x in v))
            elif k == "max_cost_per_request":
                if v is not None and not W._num(v, 1_000_000):
                    bad("constraints.max_cost_per_request must be a non-negative number (USD) or null")
                    continue
                good[k] = v
            elif k == "providers":
                if v is None:
                    good[k] = None
                    continue
                if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
                    bad("constraints.providers must be a list of provider ids or null")
                    continue
                ids = list(dict.fromkeys(x.strip().lower() for x in v if x.strip()))
                out_of = [i for i in ids if universe is not None and i not in universe]
                if out_of:
                    bad(f"constraints.providers: {out_of[0]!r} is not an approved provider of this workspace")
                    ids = [i for i in ids if i not in out_of]
                good[k] = ids or None
            else:
                bad(f"unknown constraint {k!r}")
        out["constraints"] = good
    if "options" in raw:
        o = raw["options"]
        good = {}
        if o is not None and not isinstance(o, dict):
            bad("options must be an object")
            o = {}
        for k, v in (o or {}).items():
            if k == "reasoning_effort":
                if v in ("auto", "off") + REASONING_LEVELS:
                    good[k] = v
                else:
                    bad("options.reasoning_effort must be auto, off, " + ", ".join(REASONING_LEVELS))
            elif k == "max_reasoning_effort":
                if v is None or v in REASONING_LEVELS:
                    good[k] = v
                else:
                    bad("options.max_reasoning_effort must be null or one of " + ", ".join(REASONING_LEVELS))
            elif k == "min_switch_gain":
                if v is None or W._num(v, 100):
                    good[k] = v
                else:
                    bad("options.min_switch_gain must be a number 0-100 or null")
            elif k == "sufficiency":
                if v in ("auto", "off") or W._num(v, 1):
                    good[k] = v
                else:
                    bad("options.sufficiency must be auto, off or a number 0-1")
            else:
                bad(f"unknown option {k!r}")
        out["options"] = good
    return out


def _clean_chooser(data):
    ch = data.get("chooser") if isinstance(data.get("chooser"), dict) else {}
    defs = data.get("alias_defs") or {}
    universe = _provider_universe(data)
    modes = {}
    for name, m in (ch.get("modes") or {}).items():
        if name in defs and isinstance(m, dict):
            kept = parse_mode_settings(m, universe, strict=False)
            if kept:
                modes[name] = kept
    dm = ch.get("default_mode")
    if not (isinstance(dm, str) and (dm in defs or dm in presets())):
        dm = None
    return {"default_mode": dm, "modes": modes}


def _find(names, name):
    """The canonical spelling of `name` among names (any case), or None."""
    low = (name or "").strip().lower() if isinstance(name, str) else ""
    return next((n for n in names if n.lower() == low), None) if low else None


def _default_model(name, ws, snap, routes, preset_pick=False):
    """{model, provider, request_model, pinned} for a mode: its Best fit model (the route primary, which follows the #1
    fit exactly), or the pinned model; for a virtual preset, the preset's top pick."""
    from . import chooser  # late import: chooser must not import tenants
    by = {m["id"]: m for m in (snap or {}).get("models", [])}
    mid, pinned = None, False
    r = (routes or {}).get(name)
    if r and r.get("model"):
        mid, pinned = r["model"], r.get("mode") == "pinned"
    elif preset_pick and snap:
        short = ((snap.get("alias_picks") or {}).get(name) or {}).get("shortlist") or []
        mid = short[0] if short else None
    m = by.get(mid)
    if not m:
        return None
    via = m["cost"]["lowest"].get("via") or m["cost"]["lowest"].get("provider")
    return {"model": mid, "provider": via, "request_model": chooser.request_model(mid, via), "pinned": pinned}


def _mode_object(name, d, stored, source, default_name, model):
    tradeoff = mode_tradeoff(name, d, stored)
    req = set(d.get("require") or [])
    cons = {**CONSTRAINT_DEFAULTS, **{k: list(v) for k, v in CONSTRAINT_DEFAULTS.items() if isinstance(v, list)}}
    cons.update(max_blended_cost=d.get("max_cost"), min_context=d.get("min_context"), require_tools=True if "tools" in req else None,
                reasoning=True if "reasoning" in req else None, free=True if "free" in req else None)
    cons.update(stored.get("constraints") or {})
    return {"name": name, "note": d.get("note") or "", "source": source, "is_default": name == default_name,
            "performance": {k: v for k, v in (d.get("weights") or {}).items() if v and v > 0},
            "tradeoff": tradeoff, "constraints": cons, "options": {**OPTION_DEFAULTS, **(stored.get("options") or {})},
            "default_model": model}


def chooser_modes(ws):
    """(default_mode name or None, [mode object]) for a workspace; a missing workspace (beta key) gets the presets only.
    The preset `Default` is listed (source "preset") when the workspace has no alias of that name."""
    cfg = presets()
    snap = view_for(ws)
    if ws is None:
        names = list(cfg)
        dm = _find(names, DEFAULT_MODE)
        return dm, [_mode_object(n, cfg[n], {}, "preset", dm, _default_model(n, None, snap, None, True)) for n in names]
    data = clean(get_settings(ws["id"])[0])
    defs = effective_defs(data)
    routes, _ = router.load(ws["id"])
    if router.needs_update(routes) and snap and defs:
        recompute(ws, snap)
        routes, _ = router.load(ws["id"])
    virtual = [n for n in cfg if n == DEFAULT_MODE and _find(defs, n) is None]
    all_names = virtual + list(defs)
    dm = data["chooser"]["default_mode"] or _find(all_names, DEFAULT_MODE)
    out = [_mode_object(n, cfg[n], {}, "preset", dm, _default_model(n, ws, snap, None, True)) for n in virtual]
    out += [_mode_object(n, d, data["chooser"]["modes"].get(n) or {}, "workspace", dm, _default_model(n, ws, snap, routes)) for n, d in defs.items()]
    return dm, out


def set_chooser(ws, raw):
    """PUT /api/workspace/chooser: {"default_mode"?, "modes"?: {name: {tradeoff?, constraints?, options?}}}. Per mode, the
    groups given replace the stored ones. Settings for a virtual preset add that preset as an alias first."""
    if not isinstance(raw, dict):
        raise ValueError("expected an object with default_mode and modes")
    for k in raw:
        if k not in ("default_mode", "modes"):
            raise ValueError(f"unknown field {k!r}")
    data, _, _ = get_settings(ws["id"])
    cfg = load_config()
    universe = _provider_universe(data)
    known = list(data["alias_defs"])
    virtual = [n for n in cfg["aliases"] if n == DEFAULT_MODE and _find(known, n) is None]
    parsed = {}
    modes = raw.get("modes")
    if modes is not None and not isinstance(modes, dict):
        raise ValueError("modes must be an object of mode name to settings")
    for name, m in (modes or {}).items():
        canon = _find(known + virtual, name)
        if canon is None:
            raise ValueError(f"modes.{name}: unknown mode")
        try:
            parsed[canon] = parse_mode_settings(m, universe)
        except ValueError as e:
            raise ValueError(f"modes.{canon}: {e}") from None
    dm = None
    has_dm = "default_mode" in raw
    if has_dm and raw["default_mode"] not in (None, ""):
        dm = _find(known + virtual, raw["default_mode"])
        if dm is None:
            raise ValueError(f"default_mode: unknown mode {raw['default_mode']!r}")
    for name in parsed:
        if name in virtual:
            add_alias(ws, name, preset=name)
    data, _, _ = get_settings(ws["id"])
    ch = _clean_chooser(data)
    for name, groups in parsed.items():
        ch["modes"][name] = {**ch["modes"].get(name, {}), **groups}
    if has_dm:
        ch["default_mode"] = dm
    data["chooser"] = ch
    ver = _put(ws["id"], data)
    db.event("chooser.updated", ws["id"], modes=sorted(parsed), default_mode=ch["default_mode"])
    if any("tradeoff" in g for g in parsed.values()):
        recompute(ws)  # the priorities rank best fit too, so the best fit models (and routes) can move
    return data, ver


def save_mode(ws, raw):
    """POST /v1/choose/modes: create (or, with overwrite, replace) a mode from {name, note?, base?, performance?, tradeoff?,
    constraints?, options?, overwrite?}. Returns (mode object, created). Raises ModeExists, ValueError, plans.Upgrade."""
    if not isinstance(raw, dict):
        raise ValueError("expected an object")
    name = raw.get("name")
    if not isinstance(name, str) or not W.NAME_RE.match(name.strip()):
        raise ValueError("name: mode names are 1-32 letters, digits, spaces, dots, dashes or underscores")
    name = name.strip()
    data, _, _ = get_settings(ws["id"])
    cfg = load_config()
    existing = _find(data["alias_defs"], name)
    if existing and raw.get("overwrite") is not True:
        raise ModeExists(f"There is already a mode called {existing}; send overwrite: true to replace it")
    name = existing or name
    d, stored = {}, {}
    if raw.get("base"):
        eff = effective_defs(data)
        base = _find(list(eff) + list(cfg["aliases"]), raw["base"])
        if base is None:
            raise ValueError(f"base: unknown mode {raw['base']!r}")
        src = eff.get(base) or cfg["aliases"][base]
        d = {k: copy.deepcopy(v) for k, v in src.items() if k != "preset"}
        stored = copy.deepcopy(clean(data)["chooser"]["modes"].get(base) or {})
    if raw.get("note") is not None:
        d["note"] = str(raw["note"])[:200]
    perf = raw.get("performance")
    if perf is not None:
        if not isinstance(perf, dict):
            raise ValueError("performance must be an object of dimension to weight")
        unknown = [c for c in perf if c not in cfg["categories"]]
        if unknown:
            raise ValueError(f"performance: unknown dimension {unknown[0]!r}")
        d["weights"] = dict(perf)
    if not d.get("weights"):
        raise ValueError("give the mode a performance mix (performance) or a base mode to copy")
    c = raw.get("constraints")
    if c is not None:
        if not isinstance(c, dict):
            raise ValueError("constraints must be an object")
        if "max_blended_cost" in c:
            d["max_cost"] = c["max_blended_cost"]
        if "min_context" in c:
            d["min_context"] = c["min_context"]
        if any(k in c for k in ("require_tools", "reasoning", "free")):
            req = set(d.get("require") or [])
            for key, flag in (("require_tools", "tools"), ("reasoning", "reasoning"), ("free", "free")):
                if key in c:
                    (req.add if c[key] else req.discard)(flag)
            d["require"] = [r for r in W.REQUIREMENTS if r in req]
    groups = {k: raw[k] for k in ("tradeoff", "constraints", "options") if k in raw}
    parsed = parse_mode_settings(groups, _provider_universe(data))
    if "tradeoff" in parsed:
        stored["tradeoff"] = parsed["tradeoff"]
    for g in ("constraints", "options"):
        if g in parsed:
            stored[g] = {**(stored.get(g) or {}), **parsed[g]}
    if existing:
        d = {**{k: v for k, v in data["alias_defs"][existing].items() if k in ("preset", "min_share", "metric_weights")}, **d}
    else:
        plans.check_limit(ws, "aliases", len(data["alias_defs"]))
        if len(data["alias_defs"]) >= W.MAX_ALIASES:
            raise ValueError("Too many aliases")
    data["alias_defs"][name] = W.parse_alias_def(name, d, cfg["categories"])
    ch = data["chooser"] if isinstance(data.get("chooser"), dict) else {"default_mode": None, "modes": {}}
    ch.setdefault("modes", {})
    if stored:
        ch["modes"][name] = stored
    else:
        ch["modes"].pop(name, None)
    data["chooser"] = ch
    _put(ws["id"], data)
    recompute(ws)
    db.event("mode.saved", ws["id"], mode=name, created=not existing)
    return next(m for m in chooser_modes(ws)[1] if m["name"] == name), not existing


def webhook_secret(hook):
    """The plaintext signing secret of a stored webhook (sealed at rest; settings written before sealing are plain)."""
    return secretbox.reveal((hook or {}).get("secret")) or ""


def set_webhook(ws, url, rotate=False):
    """Save the URL (and a new secret on first use or `rotate`). Returns ({url, secret (plaintext)}, version)."""
    plans.require(ws, "webhooks")
    data, _, _ = get_settings(ws["id"])
    url = (url or "").strip()
    if url:
        check_webhook_url(url)
    hook = dict(data.get("webhook") or {})
    hook["url"] = url
    secret = webhook_secret(hook)
    if rotate or not secret:
        secret = "whsec_" + secrets.token_urlsafe(24)
    hook["secret"] = secretbox.seal(secret)  # also seals a secret stored before sealing existed
    data["webhook"] = hook
    ver = _put(ws["id"], data)
    db.event("webhook.updated", ws["id"])
    return {**hook, "secret": secret}, ver


# ── recommendations ──────────────────────────────────────────────────────────────────
def recommendations(wsid):
    r = db.one("SELECT data, updated_at FROM ws_recommendations WHERE workspace_id=?", wsid)
    return json.loads(r["data"]) if r else None


def recompute(ws, snap=None, notify=True):
    """Re-score one workspace against the snapshot, store the result, log and announce #1 changes."""
    snap = view_for(ws, snap)  # this workspace's slice: only what its approved providers sell
    if not snap:
        return None
    data, _, _ = get_settings(ws["id"])
    data = clean(data)
    defs = effective_defs(data)
    custom = {n for n in data["weights"]}
    alias_picks = picks_mod.score_workspace(snap, defs, data["current_models"])
    # which picks today's deals changed (the picks above are at deal prices; this re-scores at regular prices)
    deal_impact = deals.impact(snap, defs, alias_picks, data["current_models"])
    router.update(ws, alias_picks, data, snap, notify, deal_impact)  # routes follow each alias's #1 fit (or its pin)
    recs = recommend.build(snap, alias_picks, custom, deal_impact)
    prev = recommendations(ws["id"])
    same = prev is not None and {k: v for k, v in prev.items() if k != "generated_at"} == {k: v for k, v in recs.items() if k != "generated_at"}
    if same:
        return prev
    now = time.time()
    db.run("INSERT INTO ws_recommendations (workspace_id, data, updated_at) VALUES (?,?,?) "
           "ON CONFLICT(workspace_id) DO UPDATE SET data=excluded.data, updated_at=excluded.updated_at",
           ws["id"], json.dumps(recs), now)
    changed = recommend.changes(prev, recs) if prev is not None else {}
    for alias, (frm, to) in changed.items():
        db.run("INSERT INTO pick_history (workspace_id, alias, from_model, to_model, at) VALUES (?,?,?,?,?)",
               ws["id"], alias, frm, to, now)
    if changed and notify and plans.allows(ws, "webhooks") and (data.get("webhook") or {}).get("url"):
        threading.Thread(target=send_webhook, args=(data["webhook"], ws["id"], changed, recs.get("generated_at")),
                         kwargs={"notes": deal_notes(deal_impact, changed), "retries": 2}, daemon=True).start()
    return recs


def deal_notes(deal_impact, changed):
    """{alias: deal} for changes whose new model is there because of a deal (for webhooks)."""
    out = {}
    for alias, (_, to) in changed.items():
        d = (((deal_impact or {}).get(alias) or {}).get("driven") or {}).get(to)
        if d:
            out[alias] = d["deal"]
    return out


def deals_report(ws):
    """The Deals section for a workspace (or a signed-out visitor: the preset aliases), on its slice of the market."""
    snap = view_for(ws)
    if not snap:
        return None
    if ws is None:
        defs, current = snap["config"]["aliases"], snap["config"].get("current_models")
        return deals.report(snap, defs, snap["alias_picks"], current)
    data = clean(get_settings(ws["id"])[0])
    defs = effective_defs(data)
    return deals.report(snap, defs, picks_mod.score_workspace(snap, defs, data["current_models"]), data["current_models"])


def history(ws, limit=100):
    days = plans.limit(ws, "history_days")
    since = time.time() - days * 86400 if days else 0
    return db.all_("SELECT alias, from_model, to_model, at, kind FROM pick_history WHERE workspace_id=? AND at>=? "
                   "ORDER BY at DESC LIMIT ?", ws["id"], since, limit)


def on_snapshot(snap):
    """Build hook: every workspace re-scores against the new market data."""
    remember_snapshot(snap)
    for ws in db.all_("SELECT * FROM workspaces"):
        try:
            recompute(ws, snap)
        except Exception:  # noqa: BLE001 - one bad workspace must not stop the others
            log.exception("re-scoring workspace %s failed", ws["id"])


# ── webhooks ─────────────────────────────────────────────────────────────────────────
_NAT64 = ipaddress.ip_network("64:ff9b::/96")


def _public_ip(ip):
    """True for a globally routable unicast address (IPv4 inside IPv4-mapped / NAT64 IPv6 is judged as IPv4)."""
    if ip.version == 6:
        if ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        elif ip in _NAT64:
            ip = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    return ip.is_global and not ip.is_multicast


def check_webhook_url(url):
    """Webhooks go to public https endpoints in the cloud (no SSRF into our own network).

    Returns the vetted IP address to connect to (cloud), so delivery cannot be re-pointed by a second DNS answer
    (DNS rebinding), or None (self-hosted, where a webhook on the LAN or this machine is the point)."""
    p = urlparse(url)
    if p.scheme not in ("http", "https") or not p.hostname:
        raise ValueError("Webhook URL must start with https://")
    if not settings.get().cloud:
        return None
    if p.scheme != "https":
        raise ValueError("Webhook URL must use https")
    if p.username or p.password:
        raise ValueError("Webhook URL must not contain credentials")
    try:
        addrs = [ai[4][0] for ai in socket.getaddrinfo(p.hostname, p.port or 443, proto=socket.IPPROTO_TCP)]
    except (OSError, UnicodeError, ValueError):
        raise ValueError("Webhook host does not resolve") from None
    if not addrs:
        raise ValueError("Webhook host does not resolve")
    for a in addrs:
        if not _public_ip(ipaddress.ip_address(a.split("%")[0])):
            raise ValueError("Webhook URL must be a public address")
    return addrs[0]


def _post(url, body, headers, pin=None, timeout=HOOK_TIMEOUT):
    """POST `body` to `url` and return (status, reason). Redirects are never followed (a public endpoint must not be
    able to bounce us into our own network); with `pin`, the TCP connection goes to that vetted address while TLS
    still verifies the certificate for the URL's host name."""
    p = urlparse(url)
    cls = http.client.HTTPSConnection if p.scheme == "https" else http.client.HTTPConnection
    conn = cls(p.hostname, p.port, timeout=timeout)
    if pin:
        conn._create_connection = lambda addr, t=None, src=None: socket.create_connection((pin, addr[1]), t, src)
    try:
        path = (p.path or "/") + (f"?{p.query}" if p.query else "")
        conn.request("POST", path, body=body, headers=headers)
        r = conn.getresponse()
        r.read(65536)
        return r.status, r.reason
    finally:
        conn.close()


def sign(secret, ts, body):
    return "v1=" + hmac.new(secret.encode(), f"{ts}.".encode() + body, hashlib.sha256).hexdigest()


RETRY_DELAYS = (10, 60)  # seconds before the 2nd and 3rd attempts of a pick-change notification
DELIVERIES_KEPT = 200    # per workspace


def send_webhook(hook, wsid, changed, generated_at, event="picks.changed", notes=None, retries=0):
    """POST the change, signed: X-LOM-Signature = v1=HMAC-SHA256(secret, "<timestamp>.<body>"). `notes`:
    {alias: deal} for changes a deal caused (the new model is cheaper than usual and qualifies or ranks higher for it).
    Every attempt is recorded in the delivery log; `retries` more attempts follow a failure (on this thread)."""
    body = json.dumps({"event": event, "workspace": wsid, "generated_at": generated_at,
                       "changed": {a: {"from": f, "to": t, **({"deal": notes[a]} if (notes or {}).get(a) else {})}
                                   for a, (f, t) in changed.items()}}).encode()
    ok, err = deliver(hook, wsid, event, body)
    for attempt, delay in enumerate(RETRY_DELAYS[:retries], start=2):
        if ok:
            break
        time.sleep(delay)
        ok, err = deliver(hook, wsid, event, body, attempt=attempt)
    if ok:
        db.event("webhook.sent", wsid, aliases=sorted(changed))
    else:
        db.event("webhook.failed", wsid, error=err)
    return ok, err


def deliver(hook, wsid, event, body, attempt=1):
    """One signed POST of `body`, logged to webhook_deliveries. Returns (ok, error)."""
    status, err, started = None, None, time.time()
    try:
        pin = check_webhook_url(hook["url"])
        secret = webhook_secret(hook)
        ts = str(int(time.time()))
        headers = {"Content-Type": "application/json", "User-Agent": "LOM-Webhooks/1.0",
                   "X-LOM-Timestamp": ts, "X-LOM-Signature": sign(secret, ts, body),
                   "X-LOM-Event": event}
        if hook.get("legacy_token") and not settings.get().cloud:  # receivers built for the old local sync hook
            headers["X-Sync-Token"] = secret
        status, reason = _post(hook["url"], body, headers, pin=pin if isinstance(pin, str) else None)
        if 300 <= status < 400:
            err = f"HTTP {status} {reason}: redirects are not followed; use the final URL"
        elif status >= 400:
            err = f"HTTP {status} {reason}"
    except Exception as exc:  # noqa: BLE001
        err = str(exc)[:200] or exc.__class__.__name__
    ok = err is None
    if not ok:
        log.warning("webhook for %s failed: %s", wsid, err)
    try:
        db.run("INSERT INTO webhook_deliveries (workspace_id, event, url, status, ok, error, took_ms, attempt, body, at) "
               "VALUES (?,?,?,?,?,?,?,?,?,?)", wsid, event, hook.get("url") or "", status, int(ok), err,
               int((time.time() - started) * 1000), attempt, body.decode()[:20000], started)
        db.run("DELETE FROM webhook_deliveries WHERE workspace_id=? AND id <= (SELECT id FROM webhook_deliveries "
               "WHERE workspace_id=? ORDER BY id DESC LIMIT 1 OFFSET ?)", wsid, wsid, DELIVERIES_KEPT)
    except Exception:  # noqa: BLE001 - the log is best-effort; the self-hosted workspace may have no row
        log.debug("could not log webhook delivery", exc_info=True)
    return ok, err


def deliveries(wsid, limit=50):
    rows = db.all_("SELECT id, event, url, status, ok, error, took_ms, attempt, at FROM webhook_deliveries "
                   "WHERE workspace_id=? ORDER BY id DESC LIMIT ?", wsid, limit)
    for r in rows:
        r["ok"] = bool(r["ok"])
    return rows


def redeliver(ws, delivery_id):
    """Send a logged delivery's payload again (newly signed) to the current webhook URL."""
    plans.require(ws, "webhooks")
    row = db.one("SELECT event, body FROM webhook_deliveries WHERE id=? AND workspace_id=?", delivery_id, ws["id"])
    if not row:
        return None
    data, _, _ = get_settings(ws["id"])
    hook = data.get("webhook") or {}
    if not hook.get("url"):
        raise ValueError("Set a webhook URL first")
    return deliver(hook, ws["id"], row["event"], (row["body"] or "{}").encode())


# ── self-hosted: one implicit workspace ──────────────────────────────────────────────
def selfhost_workspace():
    """The single workspace of a self-hosted install, created (and seeded from legacy files) on first use."""
    ws = db.one("SELECT * FROM workspaces WHERE id=?", SELFHOST_WS)
    if ws:
        return ws
    cfg = load_config()
    db.run("INSERT OR IGNORE INTO workspaces (id, name, plan, created_at) VALUES (?,?,?,?)",
           SELFHOST_WS, "Local workspace", "selfhost", time.time())
    data = _blank()
    for name, a in cfg["aliases"].items():
        data["alias_defs"][name] = {**copy.deepcopy(a), "preset": name}
    data["current_models"] = {a: m for a, m in (cfg.get("current_models") or {}).items() if m and a in cfg["aliases"]}
    legacy = W.read_legacy()
    if legacy:  # the weights.json an earlier single-user version wrote
        ctx = _ctx(data)
        data["weights"], data["caps"] = W.parse(legacy["aliases"], ctx), W.parse_caps(legacy["caps"], ctx)
        log.info("imported fit weights and caps from %s", legacy["path"])
    s = settings.get()
    old_hook = cfg.get("webhook") or {}
    url, secret = s.webhook_url or old_hook.get("url"), s.webhook_secret or old_hook.get("token")
    if url:
        data["webhook"] = {"url": url, "secret": secretbox.seal(secret or "whsec_" + secrets.token_urlsafe(24)),
                           "legacy_token": bool(secret)}
    init_workspace(SELFHOST_WS, data=data)
    return db.one("SELECT * FROM workspaces WHERE id=?", SELFHOST_WS)
