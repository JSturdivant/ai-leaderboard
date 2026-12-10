"""The alias config: one downloadable document mapping every alias in a workspace to the model it uses right now.

Served by GET /v1/aliases/config (JSON or dotenv) and by the MCP server's tools and resources. It is built from the
live routes (each alias's Best fit model, or its pin; see router.py), so every agent that loads it gets the same model per alias, plus the
fallbacks, cost and capability of each model and the alias's requirements.
"""

import datetime as dt
import hashlib
import json
import re

from . import router, tenants

SCHEMA = 1
FORMATS = ("json", "env")


def _iso(ts):
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).isoformat(timespec="seconds") if ts else None


def build(ws, snap, base_url="", only=None):
    """{alias: entry} for the workspace (or only the named aliases, any case), with version, etag and timestamps."""
    routes, ver = router.load(ws["id"])
    if router.needs_update(routes):
        tenants.recompute(ws, snap)
        routes, ver = router.load(ws["id"])
    want = {a.lower() for a in only} if only else None
    if want:
        missing = want - {a.lower() for a in routes}
        if missing:
            raise KeyError(f"no alias called {sorted(missing)[0]!r} in this workspace")
    recs = (tenants.recommendations(ws["id"]) or {}).get("aliases") or {}
    by = {m["id"]: m for m in snap["models"]}
    aliases = {}
    for alias, r in routes.items():
        if want and alias.lower() not in want:
            continue
        mid, rec = r.get("model"), recs.get(alias) or {}
        brief = router.model_brief(by[mid], r.get("fit")) if mid in by else {}
        aliases[alias] = {
            "model": mid,
            "name": brief.get("name"),
            "mode": r.get("mode"),
            "reason": r.get("reason"),
            "fit": r.get("fit"),
            "since": _iso(r.get("since")),
            "fallbacks": [f for f in r.get("fallbacks") or [] if f in by],
            "context": brief.get("context"),
            "tools": brief.get("tools"),
            "reasoning": brief.get("reasoning"),
            "cost": brief.get("cost"),
            "requirements": {"cap": rec.get("cap"), "floor": rec.get("floor"), "require": rec.get("require") or [], "min_context": rec.get("min_context")},
        }
    etag = hashlib.sha256(json.dumps(aliases, sort_keys=True).encode()).hexdigest()[:20]
    return {
        "object": "alias_config",
        "schema": SCHEMA,
        "workspace": ws.get("name"),
        "version": ver,
        "etag": etag,
        "generated_at": snap["generated_at"],
        "ttl_seconds": router.TTL,
        "api": {"base_url": f"{base_url}/v1" if base_url else None,
                "usage": "call each model id with your own provider; ask POST /v1/choose for a per-request choice"},
        "aliases": aliases,
    }


def env_name(alias):
    return "LOM_ALIAS_" + (re.sub(r"[^A-Za-z0-9]+", "_", alias).strip("_").upper() or "X")


def to_env(cfg):
    """dotenv text: LOM_ALIAS_<NAME>=vendor/model and LOM_ALIAS_<NAME>_FALLBACKS=a,b."""
    lines = [f"# LOM alias config (schema {cfg['schema']}, version {cfg['version']}, etag {cfg['etag']})",
             f"# generated {cfg['generated_at']}; refresh every {cfg['ttl_seconds']} s"]
    if cfg["api"]["base_url"]:
        lines.append(f"LOM_BASE_URL={cfg['api']['base_url']}")
    for alias, e in cfg["aliases"].items():
        key = env_name(alias)
        lines.append(f"# {alias}: {e['name'] or 'no eligible model'}" + (f" (fit {e['fit']:.1f}, {e['mode']})" if e["fit"] is not None else ""))
        lines.append(f"{key}={e['model'] or ''}")
        lines.append(f"{key}_FALLBACKS={','.join(e['fallbacks'])}")
    return "\n".join(lines) + "\n"


def render(cfg, fmt):
    """(bytes, content type) for a format in FORMATS."""
    if fmt == "env":
        return to_env(cfg).encode(), "text/plain; charset=utf-8"
    if fmt == "json":
        return json.dumps(cfg, indent=2).encode(), "application/json"
    raise ValueError(f"format must be one of {', '.join(FORMATS)}")
