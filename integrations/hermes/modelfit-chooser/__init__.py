"""League of Models Chooser for Hermes Agent: choose the best model, provider and reasoning level before every LLM call.

The Chooser only recommends. Hermes still sends every request itself, to its own provider, with its own keys;
League of Models never sees provider credentials or model responses.

How it hooks in (Hermes >= 0.19):

* ``llm_request`` middleware: runs right before Hermes sends each provider request. The plugin posts a compact
  summary of the request to League of Models ``POST /v1/choose`` and, when the answer is a model the current
  provider sells (OpenRouter / Nous Portal), rewrites ``request["model"]`` and the reasoning level. Otherwise the
  request goes out unchanged and the recommendation is logged (advisory).
* ``post_api_request`` hook: records the real token usage, so the session's spend and savings against your default
  model are realized numbers, and remembers which model now holds the prompt cache (the incumbent).
* ``on_session_end`` / ``on_session_reset``: forget the session (and its session-only preferences).
* ``/chooser`` slash command: status, savings, last decision, mode, profiles and session preferences.
* ``chooser_preferences`` tool: lets the agent change this session's preferences when the user asks in plain
  words ("use cheaper models for the rest of this chat"); it cannot loosen the caps and exclusions in config.yaml.
* ``modelfit-chooser:model-chooser`` skill: tells the agent what the Chooser does when the user asks about it.

Fail-open: if the API is slow (timeout, default 1.5 s), down, or returns an error, Hermes proceeds with the model it
would have used (the session's incumbent if the Chooser already switched it, so the prompt cache is kept).

Configuration: ``MODELFIT_API_KEY`` (required) and, optionally, ``plugins.entries.modelfit-chooser`` in
``~/.hermes/config.yaml``. See README.md.
"""

import json
import logging
import time
from pathlib import Path

from . import client as rc

logger = logging.getLogger(__name__)
PLUGIN_ID = "modelfit-chooser"
_state = {"config": None, "client": None, "sessions": rc.Sessions(), "hermes_version": None, "current": None,
          "pending": None}


def _load_config():
    cfg = {}
    try:
        from hermes_cli.config import load_config  # Hermes' own config.yaml loader

        entries = ((load_config() or {}).get("plugins") or {}).get("entries") or {}
        cfg = entries.get(PLUGIN_ID) or entries.get("modelfit-router") or {}  # 1.0 used the "router" name
    except Exception as e:  # running outside Hermes (tests) or an older config layout
        logger.debug("modelfit-chooser: no Hermes config (%s)", e)
    return rc.Config(cfg if isinstance(cfg, dict) else {})


def _hermes_version():
    try:
        import importlib.metadata as md

        return md.version("hermes-agent")
    except Exception:
        return None


def configure(config=None):
    """(Re)initialise from a Config (tests) or from env + Hermes config."""
    c = config or _load_config()
    _state.update(config=c, client=rc.ChooserClient(c), sessions=rc.Sessions(), current=None, pending=None)
    return c


def _log(msg, *args):
    (logger.info if _state["config"] and _state["config"].verbose else logger.debug)(msg, *args)


def _session(session_id):
    """The session, with any preferences set before it started (via /chooser) applied on first sight."""
    sess = _state["sessions"].get(session_id)
    if _state["pending"] is not None and not sess.ledger.calls and not sess.pending:
        sess.prefs = _state["pending"]
        _state["pending"] = None
    _state["current"] = sess.id
    return sess


# ── llm_request middleware ──────────────────────────────────────────────────────────
def on_llm_request(request=None, model=None, provider=None, api_mode=None, session_id=None, platform=None,
                   api_call_count=None, api_request_id=None, **_):
    """Hermes calls this with the provider kwargs it is about to send. Return {"request": ...} to change them."""
    cfg = _state["config"]
    if not cfg or not cfg.api_key or not isinstance(request, dict):
        return None
    sess = _session(session_id)
    eff = rc.effective(cfg, sess)
    if eff["mode"] == "off":
        return None
    decision = None
    if not eff["every_call"] and api_call_count and api_call_count > 1 and sess.turn_decision:
        decision = sess.turn_decision                     # once per user turn: reuse it inside the tool loop
    else:
        payload = rc.build_payload(cfg, request, default_model=model, provider=provider, session=sess,
                                   api_call_index=api_call_count, agent="hermes",
                                   agent_version=_state["hermes_version"], platform=platform)
        decision = _state["client"].choose(payload)
        if decision is not None:
            sess.ledger.chosen += 1
            if not api_call_count or api_call_count <= 1:
                sess.turn_decision = decision
    host = rc.PROVIDER_MAP.get((provider or "").lower())
    if decision is None:
        if _state["client"].last_error:
            _log("modelfit-chooser: no decision (%s); request unchanged", _state["client"].last_error)
        # keep the incumbent (and its warm cache) rather than snapping back to the default model
        if eff["mode"] == "apply" and sess.last_model and sess.last_model != request.get("model") \
                and host in rc.REWRITABLE and sess.last_provider == host:
            new = dict(request, model=sess.last_model)
            sess.pending[api_request_id or "_"] = {"model": sess.last_model, "provider": sess.last_provider, "fallback": True}
            return {"request": new, "source": PLUGIN_ID, "reason": "Chooser unavailable: kept the session's current model"}
        sess.pending[api_request_id or "_"] = {"model": request.get("model"), "provider": host}
        return None

    sess.last_decision = decision
    new = rc.apply_decision(cfg, request, decision, provider, mode=eff["mode"]) \
        if api_mode in (None, "", "chat_completions") else None
    sent = new["model"] if new else request.get("model")
    applied_provider = decision.get("provider") if new else host
    sess.pending[api_request_id or "_"] = {"model": sent, "provider": applied_provider, "decision": decision,
                                           "applied": bool(new)}
    _log("modelfit-chooser: %s -> %s via %s, reasoning %s (%s; expected $%s)", decision.get("decision"),
         decision.get("model"), decision.get("provider"), (decision.get("reasoning") or {}).get("effort") or "n/a",
         "applied" if new else "advisory", (decision.get("cost") or {}).get("expected_request_usd"))
    if new is None:
        return None
    return {"request": new, "source": PLUGIN_ID, "name": "model-chooser",
            "reason": f"{decision.get('decision')}: {decision.get('reason', '')}"[:500]}


# ── post_api_request hook ───────────────────────────────────────────────────────────
def on_post_api_request(session_id=None, api_request_id=None, response=None, response_model=None, **_):
    sess = _state["sessions"].get(session_id)
    p = sess.pending.pop(api_request_id or "_", None) or {}
    usage = (response or {}).get("usage") if isinstance(response, dict) else None
    model = p.get("model") or response_model
    prev = sess.last_model
    sess.last_model, sess.last_provider, sess.last_at = model, p.get("provider"), time.time()
    d = p.get("decision") or {}
    sess.last_upstream = d.get("upstream") if p.get("applied") else sess.last_upstream
    if usage:
        sess.last_prompt_tokens = usage.get("prompt_tokens") or (
            (usage.get("input_tokens") or 0) + (usage.get("cache_read_tokens") or 0) + (usage.get("cache_write_tokens") or 0))
    led = sess.ledger
    led.calls += 1
    if prev and model and prev != model:
        led.switches += 1
    led.by_model[model or "?"] = led.by_model.get(model or "?", 0) + 1
    if d:
        prices = _prices_for(d, model)
        base = (d.get("default") or d.get("incumbent") or {}).get("prices_per_m")
        spent = rc.usage_cost(usage, prices)
        baseline = rc.usage_cost(usage, base) if base else spent
        if spent is not None:
            led.spent += spent
            led.baseline += baseline if baseline is not None else spent
        sv = (d.get("savings") or {}).get("vs_default") or {}
        if p.get("applied") and sv.get("request_usd") is not None:
            led.expected_saved += sv["request_usd"]
    return None


def _prices_for(d, model):
    """$/M prices of the model that actually served the call, from the decision that preceded it."""
    if d.get("model") == model:
        return (d.get("cost") or {}).get("prices_per_m")
    for k in ("incumbent", "default"):
        b = d.get(k) or {}
        if b.get("model") == model:
            return b.get("prices_per_m")
    return None


def on_session_end(session_id=None, **_):
    s = _state["sessions"].get(session_id)
    if s.ledger.calls:
        led = s.ledger.as_dict()
        _log("modelfit-chooser: session %s: %s calls, %s switches, spent $%s, saved $%s vs default model",
             session_id, led["calls"], led["switches"], led["spent_usd"], led["saved_usd"])
    _drop(session_id)


def on_session_reset(session_id=None, **_):
    _drop(session_id)


def _drop(session_id):
    _state["sessions"].drop(session_id)
    if _state["current"] == (session_id or "default"):
        _state["current"] = None


# ── preferences: shared by /chooser and the chooser_preferences tool ─────────────────
def _fmt_usd(x):
    return "n/a" if x is None else (f"${x:.4f}" if abs(x) < 1 else f"${x:.2f}")


def _fmt_val(v):
    return ",".join(map(str, v)) if isinstance(v, list) else str(v)


def _prefs_target(session_id=None):
    """(session or None, label). Slash commands carry no session id, so they act on the session that made the
    most recent model call; before any call, they are held and applied to the next session that starts."""
    sid = session_id or _state["current"]
    if sid:
        return _state["sessions"].get(sid), f"session {sid}"
    if _state["pending"] is None:
        _state["pending"] = rc._empty_layer()
    return None, "the next session"


def _layer(sess):
    return sess.prefs if sess is not None else _state["pending"]


def _guard(group, field, value):
    """The agent (tool) may tighten config.yaml's limits, never loosen them."""
    cfg = _state["config"]
    base = cfg.constraints if group == "constraints" else {}
    have = base.get(field)
    if group == "constraints" and field in rc.CAPS and have is not None:
        return min(float(value), float(have))
    if group == "constraints" and field.startswith("exclude_") and have:
        return sorted(set(rc._csv(have)) | set(value))
    if group == "constraints" and field in ("models", "countries", "vendors", "providers") and (have or (field == "providers" and cfg.providers)):
        allowed = set(rc._csv(have) or cfg.providers or [])
        kept = [v for v in value if v in allowed]
        if not kept:
            raise rc.PrefError(f"{field} must stay within {sorted(allowed)} (set in config.yaml)")
        return kept
    if group == "session" and field == "mode" and rc.norm_mode(value) == "apply" and cfg.mode != "apply":
        raise rc.PrefError("only the user can turn applying on (config.yaml or /chooser apply)")
    return value


def set_prefs(assignments, session_id=None, source="user"):
    sess, label = _prefs_target(session_id)
    layer, done = _layer(sess), []
    for group, field, value in assignments:
        if source == "agent":
            value = _guard(group, field, value)
        if group == "session" and field == "profile":
            _check_profile(value)
        layer[group][field] = value
        done.append(f"{group + '.' if group != 'session' else ''}{field}={_fmt_val(value)}")
    return f"League of Models Chooser: set {', '.join(done)} for {label} (until it ends)."


def unset_prefs(keys, session_id=None):
    sess, label = _prefs_target(session_id)
    layer, gone = _layer(sess), []
    for k in keys:
        g, f = rc.resolve_key(k)
        if layer[g].pop(f, None) is not None:
            gone.append(k)
    return f"League of Models Chooser: cleared {', '.join(gone) or 'nothing'} for {label}."


def clear_prefs(session_id=None):
    sess, label = _prefs_target(session_id)
    if sess is not None:
        sess.clear_prefs()
    else:
        _state["pending"] = None
    return f"League of Models Chooser: {label} is back to the '{_state['config'].profile}' profile and config defaults."


def _profiles():
    """[(name, source, note)] for local profiles, 'default', and the workspace's Picks aliases (from the API)."""
    cfg = _state["config"]
    out = [("default", "config", "the settings in config.yaml")]
    out += [(n, "local", p.get("error") or "config.yaml profiles:") for n, p in cfg.profiles.items()]
    remote = _state["client"].profiles() if cfg.api_key else None
    for p in remote or []:
        if p.get("source") == "picks" and not cfg.local_profile(p["name"]):
            bits = [f"≤ ${p['max_blended_cost']}/M" if p.get("max_blended_cost") is not None else "no cost cap"]
            bits += [k.replace("require_", "") for k in ("free", "require_tools", "reasoning") if p.get(k)]
            out.append((p["name"], "picks", ", ".join(bits) + (f". {p['note']}" if p.get("note") else "")))
    return out, remote is not None


def _check_profile(name):
    if name.lower() == "default" or _state["config"].local_profile(name):
        return
    profiles, reachable = _profiles()
    if reachable and name.lower() not in {n.lower() for n, _, _ in profiles}:
        raise rc.PrefError(f"unknown profile {name!r}; available: {', '.join(n for n, _, _ in profiles)}")


def describe(session_id=None):
    sess, label = _prefs_target(session_id)
    cfg = _state["config"]
    eff = rc.effective(cfg, sess)
    layer = _layer(sess) or rc._empty_layer()
    lines = [f"Chooser preferences for {label}: profile '{eff['profile']}'"
             + (" (a Picks alias, resolved by League of Models)" if eff["server_profile"] else "")
             + f", mode {eff['mode']}, {'every call' if eff['every_call'] else 'once per user turn'}"]
    for g in ("constraints", "weights", "performance", "options"):
        if eff[g]:
            lines.append(f"  {g}: " + ", ".join(f"{k}={_fmt_val(v)}{' *' if k in layer.get(g, {}) else ''}"
                                                for k, v in sorted(eff[g].items())))
    if eff["task"]:
        lines.append(f"  task: {eff['task']}")
    if any(layer[g] for g in layer):
        lines.append("  * = this session's own override (ends with the session; /chooser clear to drop them)")
    return "\n".join(lines)


# ── /chooser command ────────────────────────────────────────────────────────────────
USAGE = ("usage: /chooser [status|explain|show|profiles] · /chooser profile <name> · /chooser set key=value ... · "
         "/chooser unset key ... · /chooser clear · /chooser apply|advise|off · /chooser reset")


def handle_command(raw_args=""):
    cfg = _state["config"] or configure()
    args = (raw_args or "").strip()
    verb, _, rest = args.partition(" ")
    verb, rest = verb.lower(), rest.strip()
    try:
        if verb in rc.MODES or verb in rc.MODE_ALIASES:
            cfg.mode = rc.norm_mode(verb)
            return f"League of Models Chooser: mode set to '{cfg.mode}' for this process."
        if verb == "reset":
            _state["sessions"] = rc.Sessions()
            _state["current"] = _state["pending"] = None
            return "League of Models Chooser: session stats and session preferences cleared."
        if verb == "show":
            return describe()
        if verb == "profiles":
            profiles, reachable = _profiles()
            return "\n".join([f"Chooser profiles (current: {rc.effective(cfg, _prefs_target()[0])['profile']}):"]
                             + [f"  {n:<12} [{src}] {note}" for n, src, note in profiles]
                             + ([] if reachable else ["  (Picks aliases unavailable: the League of Models API did not answer)"])
                             + ["Switch for this session: /chooser profile <name>"])
        if verb == "profile":
            if not rest:
                return describe()
            return set_prefs([("session", "profile", rc.parse_value("session", "profile", rest))])
        if verb == "set":
            return set_prefs(rc.parse_assignments(rest))
        if verb == "unset":
            return unset_prefs(rest.split())
        if verb == "clear":
            return clear_prefs()
    except rc.PrefError as e:
        return f"League of Models Chooser: {e}\n{USAGE}"
    return _status(verb == "explain")


def _status(explain=False):
    cfg = _state["config"]
    lines = [f"League of Models Chooser v{rc.VERSION}  mode={cfg.mode}  profile={cfg.profile}  api={cfg.base_url}"
             + ("" if cfg.api_key else "  (MODELFIT_API_KEY not set: the Chooser is off)")]
    cl = _state["client"]
    if cl and cl.last_latency_ms is not None:
        lines.append(f"last API latency: {cl.last_latency_ms} ms")
    if cl and cl.last_error:
        lines.append(f"last error: {cl.last_error}")
    for s in _state["sessions"].all():
        led = s.ledger.as_dict()
        eff = rc.effective(cfg, s)
        lines.append(f"session {s.id}{' (current)' if s.id == _state['current'] else ''}: {led['calls']} calls "
                     f"({led['chosen']} chosen, {led['switches']} switches), spent {_fmt_usd(led['spent_usd'])}, "
                     f"saved {_fmt_usd(led['saved_usd'])}" + (f" ({led['saved_percent']}%)" if led["saved_percent"] is not None else "")
                     + f" vs default; model {s.last_model or 'n/a'}; profile {eff['profile']}"
                     + (" + session overrides" if s.has_prefs() else ""))
        d = s.last_decision
        if d and (explain or len(lines) < 6):
            c, r = d.get("cost") or {}, d.get("reasoning") or {}
            lines.append(f"  last: {d.get('decision')} -> {d.get('model')} via {d.get('provider')}"
                         + (f", reasoning {r['effort']}" if r.get("effort") else "")
                         + f" [{(d.get('task') or {}).get('label')}, {(d.get('task') or {}).get('complexity')}] "
                         f"expected {_fmt_usd(c.get('expected_request_usd'))}. {d.get('reason', '')}")
    if _state["pending"] is not None and any(_state["pending"][g] for g in _state["pending"]):
        lines.append("preferences waiting for the next session: " + describe().split("\n", 1)[0].split(": ", 1)[1])
    if len(lines) == 1:
        lines.append("no model calls yet in this process.")
    lines.append(USAGE)
    return "\n".join(lines)


# ── chooser_preferences tool ────────────────────────────────────────────────────────
TOOL_SCHEMA = {
    "name": "chooser_preferences",
    "description": ("Show or change how the League of Models Chooser picks the model for the rest of THIS session "
                    "(not saved). Use only when the user asks, e.g. 'use cheaper models', 'only European models', "
                    "'switch to the Coding profile', 'think harder'. action=set takes settings like "
                    "{\"weights.cost\": 0.7} or {\"constraints.exclude_countries\": \"CN\"} or "
                    "{\"options.reasoning_effort\": \"high\"}; action=profile takes 'default' or a Picks alias "
                    "(list them with action=profiles). Caps and exclusions from config.yaml cannot be loosened."),
    "parameters": {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["show", "profiles", "profile", "set", "unset", "clear"]},
            "profile": {"type": "string", "description": "For action=profile: 'default' or a profile name."},
            "settings": {"type": "object", "description": "For action=set: setting -> value, e.g. {\"weights.cost\": 0.7}."},
            "keys": {"type": "array", "items": {"type": "string"}, "description": "For action=unset: settings to drop."},
        },
        "required": ["action"],
    },
}


def chooser_preferences_tool(args, **kw):
    sid = kw.get("session_id") or None
    action = str((args or {}).get("action") or "show").lower()
    try:
        if action == "show":
            text = describe(sid)
        elif action == "profiles":
            profiles, _ = _profiles()
            text = "\n".join(f"{n} [{src}]: {note}" for n, src, note in profiles)
        elif action == "profile":
            text = set_prefs([("session", "profile", rc.parse_value("session", "profile", args.get("profile") or ""))], sid, "agent")
        elif action == "set":
            settings = args.get("settings") or {}
            if not isinstance(settings, dict) or not settings:
                raise rc.PrefError("settings must be an object like {\"weights.cost\": 0.7}")
            pairs = []
            for k, v in settings.items():
                g, f = rc.resolve_key(k)
                pairs.append((g, f, rc.parse_value(g, f, v)))
            text = set_prefs(pairs, sid, "agent")
        elif action == "unset":
            text = unset_prefs([str(k) for k in (args.get("keys") or [])], sid)
        elif action == "clear":
            text = clear_prefs(sid)
        else:
            raise rc.PrefError(f"unknown action {action!r}")
        return json.dumps({"ok": True, "result": text})
    except rc.PrefError as e:
        return json.dumps({"ok": False, "error": str(e)})


# ── registration ────────────────────────────────────────────────────────────────────
def register(ctx):
    configure()
    _state["hermes_version"] = _hermes_version()
    ctx.register_middleware("llm_request", on_llm_request)
    ctx.register_hook("post_api_request", on_post_api_request)
    ctx.register_hook("on_session_end", on_session_end)
    ctx.register_hook("on_session_reset", on_session_reset)
    ctx.register_command("chooser", handler=handle_command,
                         description="League of Models Chooser: status, savings, profiles and session preferences.",
                         args_hint="[status|explain|show|profiles|profile <name>|set k=v|unset k|clear|apply|advise|off]")
    if hasattr(ctx, "register_tool"):
        try:
            ctx.register_tool(name="chooser_preferences", toolset=PLUGIN_ID, schema=TOOL_SCHEMA,
                              handler=chooser_preferences_tool, check_fn=lambda: bool(_state["config"] and _state["config"].api_key),
                              requires_env=["MODELFIT_API_KEY"], description=TOOL_SCHEMA["description"], emoji="🎯")
        except Exception as e:  # older Hermes, or the name is taken
            logger.debug("modelfit-chooser: tool not registered (%s)", e)
    skill = Path(__file__).parent / "skills" / "model-chooser" / "SKILL.md"
    if skill.exists() and hasattr(ctx, "register_skill"):
        try:
            ctx.register_skill("model-chooser", skill, description="How the League of Models Chooser picks models per call.")
        except Exception as e:  # older Hermes without plugin skills
            logger.debug("modelfit-chooser: skill not registered (%s)", e)
    if not _state["config"].api_key:
        logger.warning("modelfit-chooser: MODELFIT_API_KEY is not set; requests pass through unchanged")
