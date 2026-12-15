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
* ``/chooser`` slash command: status, savings, last decision, Chooser modes (``/chooser coding``, ``modes``,
  ``default``, ``save``), apply/advise/off, profiles and session preferences; ``/chooser disable`` and
  ``/chooser uninstall confirm`` turn it off or remove it for this Hermes profile (they work from a gateway chat).
* A daemon thread keeps the workspace's Chooser modes in sync (``GET /v1/choose/modes``, ETag, disk cache) and checks
  once a day for a newer plugin version (``auto_update``). Neither runs on the model-call path.
* ``chooser_preferences`` tool: lets the agent change this session's preferences when the user asks in plain
  words ("use cheaper models for the rest of this chat"); it cannot loosen the caps and exclusions in config.yaml.
* ``lom-chooser:model-chooser`` skill: tells the agent what the Chooser does when the user asks about it.

Fail-open: if the API is slow (timeout, default 1.5 s), down, or returns an error, Hermes proceeds with the model it
would have used: the session's incumbent if the Chooser picked it within the last two minutes (the prompt cache is
kept), otherwise the agent's own configured model -- an unreachable Chooser must not freeze a session on a model it
chose hours ago.

Configuration: ``LOM_API_KEY`` (required) and, optionally, ``plugins.entries.lom-chooser`` in
``~/.hermes/config.yaml``. See README.md.
"""

import json
import logging
import sys
import time
import types
from pathlib import Path
from types import SimpleNamespace

from . import client as rc

logger = logging.getLogger(__name__)
PLUGIN_ID = "lom-chooser"
STICKY_SECONDS = 120   # how long a decided model survives the Chooser being unreachable (keep the cache, not the mistake)
RETRY_SECONDS = 300    # the same api_call_count sent again within this, with no answer in between, is a retry
_ANCHOR = "_lom_chooser_process_state"
_OWNER = object()  # this copy of the module; register() makes it the one whose hooks act


def _process_state():
    """The plugin's state, one per process, kept outside this module.

    Hermes can import the plugin again in a running process (a forced plugin re-discovery re-runs the module and
    register(); a plugin found in two places loads twice). Module globals would then start over, and the session
    preferences the agent or /chooser had set (e.g. constraints.countries=US) would silently stop reaching the
    Chooser, while a handler still bound to the old copy kept showing them. Every copy shares this dict instead."""
    anchor = sys.modules.get(_ANCHOR)
    if anchor is not None and getattr(anchor, "version", None) == rc.VERSION:
        return anchor.state
    if anchor is not None:  # another plugin version ran in this process: stop its background thread, start over
        bg = (getattr(anchor, "state", None) or {}).get("bg")
        if bg is not None:
            bg.set()
    anchor = types.ModuleType(_ANCHOR)
    anchor.version = rc.VERSION
    anchor.state = {"config": None, "client": None, "sessions": rc.Sessions(), "hermes_version": None, "current": None,
                    "pending": None, "pending_mode_changed": False, "modes": None, "updater": None, "bg": None,
                    "disabled": None, "ctx": None, "owner": None}
    sys.modules[_ANCHOR] = anchor
    return anchor.state


_state = _process_state()


def _stale():
    """True in a copy of the module that a later register() superseded: its hooks must not act twice."""
    return _state["owner"] is not None and _state["owner"] is not _OWNER


def _load_config():
    cfg = {}
    try:
        from hermes_cli.config import load_config  # Hermes' own config.yaml loader

        entries = ((load_config() or {}).get("plugins") or {}).get("entries") or {}
        cfg = entries.get(PLUGIN_ID) or entries.get("lom-router") or {}  # 1.0 used the "router" name
    except Exception as e:  # running outside Hermes (tests) or an older config layout
        logger.debug("lom-chooser: no Hermes config (%s)", e)
    return rc.Config(cfg if isinstance(cfg, dict) else {})


def _hermes_version():
    try:
        import importlib.metadata as md

        return md.version("hermes-agent")
    except Exception:
        return None


def configure(config=None, keep_sessions=False):
    """(Re)initialise from a Config (tests) or from env + Hermes config. keep_sessions (register): keep the sessions,
    their preferences and ledgers, and preferences held for the next session; only config and clients are rebuilt."""
    c = config or _load_config()
    cl = rc.ChooserClient(c)
    if _state["bg"] is not None:              # its thread holds the old ModesSync/Updater: stop it (register() starts a new one)
        _state["bg"].set()
        _state["bg"] = None
    _state.update(config=c, client=cl, modes=rc.ModesSync(c, cl), updater=rc.Updater(c, cl))
    if not keep_sessions:
        _state.update(sessions=rc.Sessions(), current=None, pending=None, pending_mode_changed=False)
    return c


def _log(msg, *args):
    (logger.info if _state["config"] and _state["config"].verbose else logger.debug)(msg, *args)


def _session(session_id):
    """The session, with any preferences set before it started (via /chooser) applied on first sight."""
    sess = _state["sessions"].get(session_id)
    if _state["pending"] is not None and not sess.ledger.calls and not sess.pending:
        sess.prefs = _state["pending"]
        sess.mode_changed = _state["pending_mode_changed"]
        _state["pending"], _state["pending_mode_changed"] = None, False
    _state["current"] = sess.id
    return sess


# ── llm_request middleware ──────────────────────────────────────────────────────────
def on_llm_request(request=None, model=None, provider=None, api_mode=None, session_id=None, platform=None,
                   api_call_count=None, api_request_id=None, **_):
    """Hermes calls this with the provider kwargs it is about to send. Return {"request": ...} to change them."""
    cfg = _state["config"]
    if not cfg or not cfg.api_key or not isinstance(request, dict) or _state["disabled"] or _stale():
        return None
    sess = _session(session_id)
    eff = rc.effective(cfg, sess)
    if eff["mode"] == "off":
        return None
    if model and model != sess.native_model:
        sess.configured_model = model                     # the baseline for savings, even after a native switch
    # Hermes retries a failed call by running this hook again with the same api_call_count and no answer in between
    retry = bool(sess.inflight and api_call_count and sess.inflight[0] == api_call_count
                 and time.time() - sess.inflight[1] <= RETRY_SECONDS)
    sess.inflight = (api_call_count, time.time()) if api_call_count else None
    decision, estimate = None, None
    if not retry and not eff["every_call"] and api_call_count and api_call_count > 1 and sess.turn_decision:
        decision = sess.turn_decision                     # once per user turn: reuse it inside the tool loop
        estimate = rc.request_estimate(request)
    else:
        cl = _state["client"]
        t0 = time.perf_counter()
        payload = rc.build_payload(cfg, request, default_model=sess.configured_model or model, provider=provider, session=sess,
                                   api_call_index=api_call_count, agent="hermes",
                                   agent_version=_state["hermes_version"], platform=platform,
                                   report_time=bool(getattr(cl, "reports_time", False)), retry=retry)
        decision = cl.choose(payload)
        _time_tax(sess, cl, decision, (time.perf_counter() - t0) * 1000)
        estimate = sess.last_input_estimate
        if decision is not None:
            sess.mode_changed = False                     # the server has acted on it (or could not: it says so in the log)
            sess.ledger.chosen += 1
            if not api_call_count or api_call_count <= 1:
                sess.turn_decision = decision
    host = rc.PROVIDER_MAP.get((provider or "").lower())
    if decision is None:
        if _state["client"].last_error:
            _log("lom-chooser: no decision (%s); request unchanged", _state["client"].last_error)
        # Keep the incumbent (and its warm cache) only for a blip: a decided model that is minutes old is a stale
        # choice made by a server that is now unreachable -- a session once parked on a rate-limited free SKU kept
        # hammering it for hours. Past STICKY_SECONDS the call goes back to the agent's own model (neutral).
        fresh = sess.last_decision_at is not None and (time.time() - sess.last_decision_at) <= STICKY_SECONDS
        if eff["mode"] == "apply" and fresh and sess.last_model and sess.last_model != request.get("model") \
                and host in rc.REWRITABLE and sess.last_provider == host:
            new = rc.with_model(cfg, request, sess.last_model, host)
            sess.pending[api_request_id or "_"] = {"model": sess.last_model, "provider": sess.last_provider, "fallback": True,
                                                   "estimate": estimate}
            return {"request": new, "source": PLUGIN_ID, "reason": "Chooser unavailable: kept the session's current model"}
        if sess.last_model and sess.last_model != request.get("model"):
            _log("lom-chooser: Chooser unreachable and the last decision is stale; back to %s", request.get("model"))
        sess.last_model, sess.last_provider = request.get("model"), host
        sess.pending[api_request_id or "_"] = {"model": request.get("model"), "provider": host, "estimate": estimate}
        return None

    sess.last_decision = decision
    sess.last_decision_at = time.time()
    new = rc.apply_decision(cfg, request, decision, provider, mode=eff["mode"]) \
        if api_mode in (None, "", "chat_completions") else None
    sent = new["model"] if new else request.get("model")
    applied_provider = decision.get("provider") if new else host
    sess.pending[api_request_id or "_"] = {"model": sent, "provider": applied_provider, "decision": decision,
                                           "applied": bool(new), "estimate": estimate}
    _log("lom-chooser: %s -> %s via %s, reasoning %s (%s; expected $%s)", decision.get("decision"),
         decision.get("model"), decision.get("provider"), (decision.get("reasoning") or {}).get("effort") or "n/a",
         "applied" if new else "advisory", (decision.get("cost") or {}).get("expected_request_usd"))
    if new is None:
        return None
    if new.get("model") != request.get("model"):
        _native_switch(sess, session_id, new["model"], provider)
    return {"request": new, "source": PLUGIN_ID, "name": "model-chooser",
            "reason": f"{decision.get('decision')}: {decision.get('reason', '')}"[:500]}


def _time_tax(sess, cl, decision, ms):
    """Count what asking the Chooser cost this call (request building and round trip) and keep it for the next request,
    which reports it (metadata.last_choice): against the answer's id, or without one when no answer came. A request the
    server rejected (HTTP 400) is logged with the server's own time, and a call the circuit breaker skipped cost nothing."""
    status = getattr(cl, "last_status", 0)
    if status is None:
        return
    sess.ledger.chooser_ms += ms
    sess.ledger.chooser_calls += 1
    if isinstance(decision, dict) and isinstance(decision.get("id"), str):
        sess.last_choice = {"id": decision["id"], "ms": round(ms, 1)}
    elif status != 400:
        sess.last_choice = {"ms": round(ms, 1)}


def _native_switch(sess, session_id, model, provider):
    """Move the agent itself, through Hermes's /model path, when Hermes offers that to plugins (ctx.switch_model).

    Then the following requests are built for the new model by Hermes: its cache-marker policy, context window
    (compression), reasoning config and system prompt follow it. Hermes 0.19 has no such API, so each call is
    rewritten in place instead (rc.with_model adds the cache breakpoints the new model needs); the conversation goes
    with it either way, because Hermes re-sends the whole history on every call. The request already built for this
    call is rewritten regardless. See docs/HERMES.md, "Switching through /model"."""
    fn = getattr(_state.get("ctx"), "switch_model", None)
    if not callable(fn):
        return False
    try:
        ok = bool(fn(session_id=session_id, model=model, provider=provider, scope="session"))
    except Exception as e:  # never break the call over it
        _log("lom-chooser: native switch to %s failed (%s); rewriting in place", model, e)
        return False
    if ok:
        sess.native_model = model
    return ok


# ── post_api_request hook ───────────────────────────────────────────────────────────
def on_post_api_request(session_id=None, api_request_id=None, response=None, response_model=None, **_):
    if _stale():
        return None
    sess = _state["sessions"].get(session_id)
    sess.inflight = None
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
        sess.note_cache(model, sess.last_prompt_tokens, sess.last_upstream, now=sess.last_at)
        # usage against the estimates, reported with the next request (the decision's id names an applied model)
        served = d.get("model") if p.get("applied") and d.get("model") else model
        sess.last_call = rc.last_call(served, usage, p.get("estimate"), d if p.get("applied") else None)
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
    if _stale():
        return
    s = _state["sessions"].get(session_id)
    if s.ledger.calls:
        led = s.ledger.as_dict()
        _log("lom-chooser: session %s: %s calls, %s switches, spent $%s, saved $%s vs default model",
             session_id, led["calls"], led["switches"], led["spent_usd"], led["saved_usd"])
    _drop(session_id)


def on_session_reset(session_id=None, **_):
    if not _stale():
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


def _underlying(layer):
    """What config.yaml, MODELFIT/LOM env vars and the session's local profile set, under the session's own overrides."""
    return rc.effective(_state["config"], SimpleNamespace(prefs={**rc._empty_layer(), "session": dict(layer["session"])}))


def _removal(layer, targets, source):
    """Plan dropping (group, field) settings from the session. Returns (ops, notes, remaining); changes nothing.
    Any setting: the session's own override is popped, which falls back to what config.yaml / env / the local profile
    set. Constraints are hard limits, so beyond that the user can lift a value those set, for this session (a REMOVE
    marker); the agent cannot, and `remaining` lists what keeps applying."""
    base, ops, notes, remaining = _underlying(layer), [], [], []
    for g, f in targets:
        under = base.get(g, {}).get(f) if g != "session" else None
        name = f"{g + '.' if g != 'session' else ''}{f}"
        own = f in layer[g] and layer[g][f] is not rc.REMOVE
        if g == "constraints" and under is not None:
            if source == "agent":
                if own:
                    ops.append((g, f, "pop"))
                    notes.append(f"{name} (this session's override)")
                remaining.append(f"{name}={_fmt_val(under)}")
            else:
                ops.append((g, f, "mask"))
                notes.append(f"{name} (was {_fmt_val(under)} from config.yaml or the profile)")
        elif f in layer[g]:
            ops.append((g, f, "pop"))
            notes.append(name + (f" (back to {_fmt_val(under)})" if under is not None else ""))
    return ops, notes, remaining


def _remaining_note(remaining):
    if not remaining:
        return ""
    return (f" STILL IN EFFECT: {', '.join(remaining)} is set in config.yaml (or a MODELFIT/LOM env var or a local profile); "
            "an agent cannot lift it. The user can, for this session, with "
            f"/chooser unset {' '.join(r.split('=')[0] for r in remaining)}, or by editing config.yaml.")


def _apply_removal(layer, ops):
    for g, f, how in ops:
        if how == "mask":
            layer[g][f] = rc.REMOVE
        else:
            layer[g].pop(f, None)


MODE_LISTS = ("countries", "exclude_countries", "vendors", "exclude_vendors", "models", "exclude_models")


def _mode_list_note(eff):
    """The allow/deny lists the active server mode adds on the Chooser's side: a request can tighten them, never drop them."""
    sync, name = _state["modes"], _active_server_mode(eff)
    m = (sync.find(name) if sync and name else None) or {}
    c = {k: v for k, v in (m.get("constraints") or {}).items() if k in MODE_LISTS and v}
    if not c:
        return ""
    return (f" Mode {m.get('name', name)} also enforces {', '.join(f'{k}={_fmt_val(v)}' for k, v in sorted(c.items()))} "
            "on the Chooser's side; to drop that, edit or leave the mode.")


def _in_effect(sess, layer):
    """One line: the constraints the next request carries, so a change can be checked right away."""
    eff = rc.effective(_state["config"], sess if sess is not None else SimpleNamespace(prefs=layer))
    c = eff["constraints"]
    sent = ", ".join(f"{k}={_fmt_val(v)}" for k, v in sorted(c.items())) or "none"
    return f" Constraints the next request sends: {sent}." + _mode_list_note(eff)


def set_prefs(assignments, session_id=None, source="user"):
    sess, label = _prefs_target(session_id)
    layer, done, switched, card = _layer(sess), [], "", ""
    planned, removals = [], []
    for group, field, value in assignments:       # validate everything first: a refused setting changes nothing
        if value is rc.REMOVE:
            if group == "session" and field in ("profile", "chooser_mode"):
                raise rc.PrefError("to leave a mode, pick another one or 'default'")
            removals.append((group, field))
            continue
        if source == "agent":
            value = _guard(group, field, value)
        planned.append((group, field, value))
    ops, notes, remaining = _removal(layer, removals, source)
    _apply_removal(layer, ops)
    for group, field, value in planned:
        if group == "session" and field in ("profile", "chooser_mode"):
            _pick_mode(layer, value)
            s = layer["session"]
            done.append(f"{'mode' if 'chooser_mode' in s else 'profile'}={s.get('chooser_mode') or s.get('profile')}")
            switched, card = _mode_switched(sess, layer), _mode_card(layer)
            continue
        layer[group][field] = value
        done.append(f"{group + '.' if group != 'session' else ''}{field}={_fmt_val(value)}")
    what = ([f"set {', '.join(done)}"] if done else []) + ([f"removed {', '.join(notes)}"] if notes else []) \
        + ([f"nothing to remove for {', '.join(f for _, f in removals)} in this session"] if removals and not notes else [])
    return (f"League of Models Chooser: {'; '.join(what)} for {label} (until it ends)." + switched
            + _remaining_note(remaining) + _in_effect(sess, layer) + card)


def _pick_mode(layer, name):
    """Record the session's mode/profile choice in `layer`: a local config.yaml profile, a synced server mode
    (canonical casing), 'default' (the workspace default mode) or, when nothing is known to disagree, the name as typed."""
    cfg, sync = _state["config"], _state["modes"]
    s = layer["session"]
    if str(name).lower() == "default":
        s.pop("profile", None)
        s["chooser_mode"] = "default"
        return
    if cfg.local_profile(name):
        s.pop("chooser_mode", None)
        s["profile"] = name
        return
    hit = sync.find(name) if sync else None
    if hit:
        s.pop("profile", None)
        s["chooser_mode"] = hit["name"]
        return
    if sync and sync.modes:
        raise rc.PrefError(f"unknown mode {name!r}; available: {_mode_names()}")
    _check_profile(name)
    s.pop("chooser_mode", None)
    s["profile"] = name


def _mode_switched(sess, layer):
    """A Chooser mode was just picked (not a local config.yaml profile, which has no default model): the next
    decision starts from that mode's default model (metadata.mode_changed). Returns what to tell the user."""
    name = layer["session"].get("chooser_mode")
    if not name:
        return ""
    if sess is not None:
        sess.mode_changed, sess.turn_decision = True, None    # a tool loop already under way re-chooses
    else:
        _state["pending_mode_changed"] = True
    sync = _state["modes"]
    shown = (sync.default_mode if sync else None) if name.lower() == "default" else name
    hit = sync.find(shown) if sync and shown else None
    dm = ((hit or {}).get("default_model") or {}).get("model")
    how = rc.effective(_state["config"], SimpleNamespace(prefs=layer))["mode"]
    if not dm or how == "off":
        return ""
    if how == "advise":
        return f" Advise mode: the Chooser will recommend its default model, {dm}, on the next call, not switch."
    return f" The next call switches to its default model, {dm}, if it passes that request's constraints."


def _pct_mix(d):
    d = {k: float(v) for k, v in (d or {}).items() if isinstance(v, (int, float)) and v > 0}
    z = sum(d.values())
    return " · ".join(f"{k} {round(v / z * 100)}%" for k, v in sorted(d.items(), key=lambda kv: -kv[1])) if z else ""


def _price_caps(c):
    bits = []
    if c.get("max_blended_cost") is not None:
        bits.append(f"<= ${c['max_blended_cost']}/M tokens (blended)")
    if c.get("max_cost_per_request") is not None:
        bits.append(f"<= ${c['max_cost_per_request']}/request")
    return " · ".join(bits)


def _hard_limits(c):
    bits = []
    if c.get("min_context"):
        bits.append(f"context >= {c['min_context'] // 1000}k")
    if c.get("require_tools"):
        bits.append("tool calling required")
    if c.get("reasoning"):
        bits.append("reasoning models only")
    if c.get("free"):
        bits.append("free models only")
    for key, label in (("models", "only models"), ("exclude_models", "never models"), ("vendors", "only vendors"),
                       ("exclude_vendors", "never vendors"), ("countries", "only countries"),
                       ("exclude_countries", "never countries"), ("providers", "only providers")):
        if c.get(key):
            bits.append(f"{label} {_fmt_val(c[key])}")
    return bits


def _tradeoff_in(layer):
    """(tradeoff {performance, cost, speed} summing to 1, or None = automatic; where it comes from) for a prefs layer."""
    eff = rc.effective(_state["config"], SimpleNamespace(prefs=layer))
    own = eff["tradeoff"] or {}
    if own.get("auto"):
        return None, "this session (automatic)" if (layer or {}).get("tradeoff") else "config.yaml (automatic)"
    nums = {k: v for k, v in own.items() if k in _TRI}
    if nums:
        return _norm_tri(nums), "this session" if (layer or {}).get("tradeoff") else "config.yaml"
    name = _active_server_mode(eff)
    hit = _state["modes"].find(name) if _state["modes"] and name else None
    if hit:
        return (_norm_tri(hit["tradeoff"]) if hit.get("tradeoff") else None), f"mode {hit['name']}"
    return None, "automatic"


def _mode_card(layer):
    """What the user just switched to, in three parts: tuning, cost vs. performance vs. latency, constraints.
    Empty when the pick is not a synced Chooser mode (a local config.yaml profile) or nothing is synced yet."""
    name = (layer or {}).get("session", {}).get("chooser_mode")
    sync = _state["modes"]
    if not name or not sync:
        return ""
    hit = sync.find(sync.default_mode if name.lower() == "default" else name)
    if not hit:
        return ""
    c, o = hit.get("constraints") or {}, hit.get("options") or {}
    tri, src = _tradeoff_in(layer)
    dm = (hit.get("default_model") or {}).get("model")
    if rc.effective(_state["config"], SimpleNamespace(prefs=layer))["mode"] == "off":
        dm = None                                  # the Chooser is off: no model is promised
    caps, hard = _price_caps(c), _hard_limits(c)
    opts = [f"reasoning effort {o.get('reasoning_effort') or 'auto'}", f"sufficiency {o.get('sufficiency') if o.get('sufficiency') is not None else 'auto'}"]
    opts += [f"{k.replace('_', ' ')} {o[k]}" for k in ("max_reasoning_effort", "min_switch_gain") if o.get(k) is not None]
    out = [f"Mode {hit['name']} ({hit.get('source') or 'n/a'}{', workspace default' if hit.get('is_default') else ''})"
           + (f": {hit['note']}" if hit.get("note") else ""),
           "Tuning",
           f"  benchmark mix: {_pct_mix(hit.get('performance')) or 'automatic (by task)'}",
           f"  options: {' · '.join(opts)}",
           "Cost vs. performance vs. latency",
           f"  priorities: {_fmt_tri(tri)} [from {src}]; soft, they weigh the models that pass the hard limits",
           f"  price cap: {caps or 'none'}" + ("; never exceeded" if caps else ""),
           *([f"  default model: {dm}"] if dm else []),
           "Constraints",
           f"  {' · '.join(hard) if hard else 'none beyond the price cap'}"]
    return "\n" + "\n".join(out)


def _mode_names():
    sync = _state["modes"]
    names = ["default"] + [m["name"] for m in (sync.modes if sync else [])]
    return ", ".join(names + list(_state["config"].profiles))


def unset_prefs(keys, session_id=None, source="user"):
    """Drop settings: a setting name, or a group name (constraints, weights...) for all of the session's own overrides
    in it. All names are checked before anything changes."""
    sess, label = _prefs_target(session_id)
    layer, targets = _layer(sess), []
    keys = [str(k).strip() for k in keys or [] if str(k).strip()]
    if not keys:
        raise rc.PrefError("name the settings to drop, e.g. keys=['constraints.countries', 'constraints.exclude_countries']")
    for k in keys:
        g = {"constraint": "constraints", "option": "options", "weight": "weights"}.get(k.lower(), k.lower())
        if g in ("constraints", "options", "weights", "performance", "tradeoff"):
            targets += [(g, f) for f in layer[g]]
        else:
            targets.append(rc.resolve_key(k))
    targets = list(dict.fromkeys(targets))
    ops, notes, remaining = _removal(layer, targets, source)
    _apply_removal(layer, ops)
    head = (f"League of Models Chooser: removed {', '.join(notes)} for {label}." if notes else
            f"League of Models Chooser: {', '.join(keys)} {'was' if len(keys) == 1 else 'were'} not set for {label}; "
            "nothing changed.")
    return head + _remaining_note(remaining) + _in_effect(sess, layer)


def clear_prefs(session_id=None):
    sess, label = _prefs_target(session_id)
    if sess is not None:
        sess.clear_prefs()
    else:
        _state["pending"], _state["pending_mode_changed"] = None, False
    return (f"League of Models Chooser: {label} is back to the '{_state['config'].profile}' profile and config defaults."
            + _in_effect(sess, _layer(sess) or rc._empty_layer()))


def _fmt_tradeoff(t):
    return "automatic" if not t else "/".join(f"{k[:4]} {round(float(t[k]) * 100)}%" for k in ("performance", "cost", "speed") if k in t)


def _fmt_caps(m):
    c = m.get("constraints") or {}
    bits = []
    if c.get("max_blended_cost") is not None:
        bits.append(f"<= ${c['max_blended_cost']}/M")
    if c.get("max_cost_per_request") is not None:
        bits.append(f"<= ${c['max_cost_per_request']}/request")
    if c.get("min_context"):
        bits.append(f"ctx >= {c['min_context'] // 1000}k")
    bits += [k.replace("require_", "") for k in ("require_tools", "free") if c.get(k)]
    if c.get("reasoning"):
        bits.append("reasoning")
    bits += [f"no {x}" for x in (c.get("exclude_vendors") or [])[:2]]
    return ", ".join(bits) or "no caps"


def list_modes():
    sync = _state["modes"]
    if not sync or not sync.modes:
        sync and sync.refresh()
    if not sync or not sync.modes:
        return "League of Models Chooser: no modes available yet (the League of Models API did not answer and nothing is cached)."
    sess, _ = _prefs_target()
    eff = rc.effective(_state["config"], sess)
    cur = (eff["server_mode"] or sync.default_mode or "").lower()
    if cur == "default":
        cur = (sync.default_mode or "").lower()
    lines = [f"Chooser modes (workspace default: {sync.default_mode or 'n/a'}; yours: {eff['server_mode'] or eff['profile']}):"]
    for m in sync.modes:
        dm = (m.get("default_model") or {}).get("model")
        lines.append(f"  {'*' if m.get('is_default') else ' '}{'>' if m['name'].lower() == cur else ' '} {m['name']:<14} "
                     f"tradeoff {_fmt_tradeoff(m.get('tradeoff'))}; {_fmt_caps(m)}; default model {dm or 'n/a'}"
                     + (f". {m['note']}" if m.get("note") else ""))
    lines.append("  * = workspace default, > = active here. Switch: /chooser <mode> or /chooser mode <name>; /chooser default goes back.")
    return "\n".join(lines)


def set_mode(name, session_id=None, source="user"):
    sess, label = _prefs_target(session_id)
    layer = _layer(sess)
    _pick_mode(layer, name)
    picked = layer["session"].get("chooser_mode") or layer["session"].get("profile")
    switched, card = _mode_switched(sess, layer), _mode_card(layer)
    if picked == "default":
        return (f"League of Models Chooser: {label} uses the workspace's default mode "
                f"({(_state['modes'].default_mode if _state['modes'] else None) or 'set by the server'})." + switched + card)
    return f"League of Models Chooser: set mode={picked} for {label} (until it ends)." + switched + card


_TRADEOFF_OF = {"performance": "performance", "quality": "performance", "cost": "cost", "savings": "cost", "price": "cost",
                "latency": "speed", "speed": "speed"}
_SAVED_OPTIONS = ("reasoning_effort", "max_reasoning_effort", "min_switch_gain", "sufficiency")


def save_mode(name, note="", overwrite=False, session_id=None):
    """POST /v1/choose/modes from the session's effective settings, then switch the session to the new mode."""
    cfg, sync = _state["config"], _state["modes"]
    name = (name or "").strip()
    if not name or len(name) > 60 or name.startswith("-"):
        raise rc.PrefError("usage: /chooser save <name> [note...] [--overwrite]")
    sess, label = _prefs_target(session_id)
    eff = rc.effective(cfg, SimpleNamespace(prefs=_layer(sess)))
    base = eff["server_mode"]
    if base is None or base.lower() == "default":
        base = sync.default_mode if sync else None
    tradeoff = {}
    for k, v in (eff["weights"] or {}).items():
        if k in _TRADEOFF_OF:
            tradeoff[_TRADEOFF_OF[k]] = v
    tradeoff.update({k: v for k, v in (eff["tradeoff"] or {}).items() if k != "auto"})
    if (eff["tradeoff"] or {}).get("auto"):
        tradeoff = {}
    body = {"name": name, "note": note or None, "base": base, "performance": eff["performance"] or None,
            "tradeoff": tradeoff or None,
            "constraints": {k: v for k, v in eff["constraints"].items() if v is not None} or None,
            "options": {k: v for k, v in eff["options"].items() if k in _SAVED_OPTIONS} or None,
            "overwrite": True if overwrite else None}
    body = {k: v for k, v in body.items() if v is not None}
    if (eff["tradeoff"] or {}).get("auto"):
        body["tradeoff"] = None        # automatic, not the base mode's
    try:
        status, resp = _state["client"].save_mode(body)
    except Exception as e:  # noqa: BLE001
        raise rc.PrefError(f"could not reach League of Models ({e!r})") from None
    if status == 409:
        raise rc.PrefError(f"a mode named {name!r} already exists; add --overwrite to replace it")
    if status == 403:
        raise rc.PrefError("saving modes needs a workspace API key (the beta key cannot)")
    if status not in (200, 201):
        err = resp.get("error") if isinstance(resp.get("error"), dict) else {}
        raise rc.PrefError(f"League of Models refused it (HTTP {status}): {err.get('message') or resp.get('error') or ''}".strip())
    saved = resp.get("name") or name
    if sync:
        sync.refresh(force=True)
    layer = _layer(sess)
    for g in ("constraints", "options", "weights", "performance", "tradeoff"):
        masked = [f for f, v in layer[g].items() if v is rc.REMOVE]
        layer[g].clear()          # now part of the mode itself
        layer[g].update({f: rc.REMOVE for f in masked})   # but a config.yaml value the user lifted stays lifted
    layer["session"].pop("profile", None)
    layer["session"]["chooser_mode"] = saved
    return f"League of Models Chooser: saved mode '{saved}' (based on {base or 'nothing'}) and switched {label} to it."


# ── /chooser tradeoff: the soft performance / cost / latency priorities ─────────────────
TRADEOFF_PRESETS = {"quality": (80, 10, 10), "balanced": (50, 30, 20), "thrifty": (25, 65, 10), "fast": (30, 20, 50)}
TRADEOFF_FALLBACK = {"performance": 0.5, "cost": 0.3, "speed": 0.2}
_TRI = ("performance", "cost", "speed")
TRADEOFF_USAGE = ("usage: /chooser tradeoff · /chooser tradeoff 50/30/20 (performance/cost/latency) · "
                  "/chooser tradeoff cost=60 [latency=10] · /chooser tradeoff quality|balanced|thrifty|fast · "
                  "/chooser tradeoff auto · /chooser tradeoff reset · add --save to store it in the active mode")


def _norm_tri(t):
    t = {k: max(0.0, float(t.get(k) or 0)) for k in _TRI}
    z = sum(t.values())
    return {k: round(v / z, 4) for k, v in t.items()} if z > 0 else None


def _active_server_mode(eff):
    sync = _state["modes"]
    name = eff["server_mode"]
    if name is None or name.lower() == "default":
        name = sync.default_mode if sync else None
    return name


def current_tradeoff(session_id=None):
    """(tradeoff {performance, cost, speed} summing to 1, or None = automatic; where it comes from)."""
    sess, _ = _prefs_target(session_id)
    return _tradeoff_in(_layer(sess))


def _fmt_tri(t):
    return ("automatic (leans to performance on hard requests, to cost and latency on easy ones)" if not t else
            f"performance {round(t['performance'] * 100)}% · cost {round(t['cost'] * 100)}% · latency {round(t['speed'] * 100)}%")


def _pct(v):
    v = str(v).strip().rstrip("%")
    try:
        x = float(v)
    except ValueError:
        raise rc.PrefError(f"{v!r} is not a number") from None
    if x < 0 or x > 100:
        raise rc.PrefError("priorities run from 0 to 100")
    return x


def parse_tradeoff_args(toks, current):
    """The new tradeoff from /chooser tradeoff's arguments: a dict summing to 1, or "auto"."""
    if len(toks) == 1 and toks[0].lower() in ("auto", "automatic"):
        return "auto"
    if len(toks) == 1 and toks[0].lower() in TRADEOFF_PRESETS:
        return _norm_tri(dict(zip(_TRI, TRADEOFF_PRESETS[toks[0].lower()])))
    if len(toks) == 1 and "/" in toks[0]:
        toks = toks[0].split("/")
    if len(toks) == 3 and all("=" not in t for t in toks):
        t = _norm_tri(dict(zip(_TRI, (_pct(x) for x in toks))))
        if not t:
            raise rc.PrefError("at least one priority must be above 0")
        return t
    given = {}
    for tok in toks:
        k, eq, v = tok.partition("=")
        key = _TRADEOFF_OF.get(k.strip().lower()) or {"perf": "performance", "lat": "speed"}.get(k.strip().lower())
        if not eq or not key:
            raise rc.PrefError(f"cannot read {tok!r}\n{TRADEOFF_USAGE}")
        x = _pct(v)
        given[key] = x / 100 if x > 1 or str(v).strip().endswith("%") else x
    if sum(given.values()) > 1 + 1e-9:
        raise rc.PrefError("the priorities you gave add up to more than 100%")
    base = current or TRADEOFF_FALLBACK
    rest = [k for k in _TRI if k not in given]
    left = 1 - sum(given.values())
    pool = sum(base[k] for k in rest)
    out = dict(given)
    for k in rest:  # the others keep their proportions to each other
        out[k] = left * (base[k] / pool if pool > 0 else 1 / len(rest))
    t = _norm_tri(out)
    if not t:
        raise rc.PrefError("at least one priority must be above 0")
    return t


def set_tradeoff(rest="", session_id=None):
    toks = rest.replace(",", " ").split()
    save = "--save" in toks
    toks = [t for t in toks if t != "--save"]
    sess, label = _prefs_target(session_id)
    cur, src = current_tradeoff(session_id)
    if not toks and not save:
        return (f"League of Models Chooser priorities for {label}: {_fmt_tri(cur)} [from {src}].\n"
                "These are soft: they weigh the models that pass your hard limits (the price cap is never exceeded).\n"
                + TRADEOFF_USAGE)
    layer = _layer(sess)
    if toks and toks[0].lower() == "reset":
        layer["tradeoff"].clear()
        for k in [k for k in layer["weights"] if k in _TRADEOFF_OF]:
            layer["weights"].pop(k)
        new, src = current_tradeoff(session_id)
        return f"League of Models Chooser: dropped this session's priorities; now {_fmt_tri(new)} [from {src}]."
    new = parse_tradeoff_args(toks, cur) if toks else cur
    if save:
        return _save_tradeoff(new, sess, label)
    layer["tradeoff"].clear()
    layer["tradeoff"].update({"auto": True} if new == "auto" else {**new, "auto": False})
    for k in [k for k in layer["weights"] if k in _TRADEOFF_OF]:
        layer["weights"].pop(k)       # a whole tradeoff replaces loose performance/cost/speed weights
    return (f"League of Models Chooser: priorities {_fmt_tri(None if new == 'auto' else new)} for {label} "
            "(until it ends; add --save to keep it in the mode). The price cap still applies.")


def _save_tradeoff(new, sess, label):
    eff = rc.effective(_state["config"], SimpleNamespace(prefs=_layer(sess)))
    if eff["mode_source"] == "local profile":
        raise rc.PrefError("the active profile lives in config.yaml; edit its tradeoff there")
    name = _active_server_mode(eff)
    if not name:
        raise rc.PrefError("no Chooser mode is active to save into; pick one with /chooser <mode>")
    body = {"name": name, "base": name, "tradeoff": None if new in ("auto", None) else new, "overwrite": True}
    try:
        status, resp = _state["client"].save_mode(body)
    except Exception as e:  # noqa: BLE001
        raise rc.PrefError(f"could not reach League of Models ({e!r})") from None
    if status == 403:
        raise rc.PrefError("saving modes needs a workspace API key (the beta key cannot)")
    if status not in (200, 201):
        err = resp.get("error") if isinstance(resp.get("error"), dict) else {}
        raise rc.PrefError(f"League of Models refused it (HTTP {status}): {err.get('message') or resp.get('error') or ''}".strip())
    if _state["modes"]:
        _state["modes"].refresh(force=True)
    layer = _layer(sess)
    layer["tradeoff"].clear()        # the mode carries it now
    return (f"League of Models Chooser: saved priorities {_fmt_tri(None if new in ('auto', None) else new)} "
            f"in mode '{resp.get('name') or name}' (every session using it; the price cap is unchanged).")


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
    sync = _state["modes"]
    why = {"session": "your choice for this session", "config": "config default"}.get(eff["mode_source"], eff["mode_source"])
    if eff["server_mode"] == "default" or (not eff["server_mode"] and eff["mode_source"] == "server default"):
        shown = f"workspace default mode{': ' + sync.default_mode if sync and sync.default_mode else ''}"
    else:
        shown = f"Chooser mode, {why}"
    lines = [f"Chooser preferences for {label}: profile '{eff['profile']}' ({shown})"
             + f", mode {eff['mode']}, {'every call' if eff['every_call'] else 'once per user turn'}"]
    for g in ("constraints", "weights", "tradeoff", "performance", "options"):
        shown = [f"{k}={_fmt_val(v)}{' *' if k in layer.get(g, {}) else ''}" for k, v in sorted(eff[g].items())]
        shown += [f"{k} removed *" for k, v in sorted(layer.get(g, {}).items()) if v is rc.REMOVE]
        if shown:
            lines.append(f"  {g}: " + ", ".join(shown))
    note = _mode_list_note(eff)
    if note:
        lines.append("  " + note.strip())
    if eff["task"]:
        lines.append(f"  task: {eff['task']}")
    if any(layer[g] for g in layer):
        lines.append("  * = this session's own override (ends with the session; /chooser clear to drop them)")
    return "\n".join(lines)


# ── /chooser command ────────────────────────────────────────────────────────────────
USAGE = ("usage: /chooser [status|explain|show|modes] · /chooser <mode> · /chooser mode <name> · /chooser default · "
         "/chooser tradeoff [50/30/20|cost=60|quality|balanced|thrifty|fast|auto|reset] [--save] · "
         "/chooser set key=value ... · /chooser save <name> [note] [--overwrite] · /chooser unset key ... · "
         "/chooser clear · /chooser unpin · /chooser apply|advise|off · /chooser reset · /chooser disable · /chooser uninstall")
# subcommands win over a mode of the same name
RESERVED = {"status", "explain", "show", "set", "unset", "clear", "reset", "apply", "advise", "off", "profiles", "profile",
            "mode", "modes", "default", "save", "route", "on", "disable", "uninstall", "tradeoff", "priorities", "priority",
            "unpin"}


def handle_command(raw_args=""):
    cfg = _state["config"] or configure()
    args = (raw_args or "").strip()
    verb, _, rest = args.partition(" ")
    verb, rest = verb.lower(), rest.strip()
    if len(verb) > 2 and verb[0] == "[" and verb[-1] == "]" and not rest:      # "/chooser [coding]"
        verb, args = verb[1:-1], verb[1:-1]
    if verb in ("mode", "profile") and len(rest) > 2 and rest[0] == "[" and rest[-1] == "]":
        rest = rest[1:-1].strip()                                             # "/chooser mode [coding]"
    if _state["modes"] and not _state["modes"].modes and verb not in RESERVED and args:
        _state["modes"].refresh()                         # first use before the background sync finished
    try:
        if verb in rc.MODES or verb in rc.MODE_ALIASES:
            cfg.mode = rc.norm_mode(verb)
            return f"League of Models Chooser: mode set to '{cfg.mode}' for this process."
        if verb == "disable":
            return disable()
        if verb == "uninstall":
            toks = rest.lower().split()
            return uninstall(confirm="confirm" in toks or "yes" in toks, purge="purge" in toks)
        if verb == "reset":
            _state["sessions"] = rc.Sessions()
            _state["current"] = _state["pending"] = None
            _state["pending_mode_changed"] = False
            return "League of Models Chooser: session stats and session preferences cleared."
        if verb == "show":
            return describe()
        if verb == "unpin":
            sess = _state["sessions"].get(_state["current"]) if _state["current"] else None
            if sess is None:
                return "League of Models Chooser: no session yet; nothing is pinned."
            sess.unpin = True
            return ("League of Models Chooser: unpinned. The Chooser picks again from the next call "
                    "(a /model switch pins the session to that model until you unpin or switch back).")
        if verb == "profiles":
            profiles, reachable = _profiles()
            return "\n".join([f"Chooser profiles (current: {rc.effective(cfg, _prefs_target()[0])['profile']}):"]
                             + [f"  {n:<12} [{src}] {note}" for n, src, note in profiles]
                             + ([] if reachable else ["  (Picks aliases unavailable: the League of Models API did not answer)"])
                             + ["Switch for this session: /chooser profile <name>"])
        if verb == "profile" or verb == "mode":
            if not rest:
                return describe()
            return set_prefs([("session", "chooser_mode" if verb == "mode" else "profile",
                               rc.parse_value("session", "profile", rest))])
        if verb == "modes":
            return list_modes()
        if verb == "default":
            return set_mode("default")
        if verb == "save":
            toks = rest.split()
            over = "--overwrite" in toks
            toks = [t for t in toks if t != "--overwrite"]
            return save_mode(toks[0] if toks else "", " ".join(toks[1:]), over)
        if verb in ("tradeoff", "priorities", "priority"):
            return set_tradeoff(rest)
        if verb == "set":
            return set_prefs(rc.parse_assignments(rest))
        if verb == "unset":
            return unset_prefs(rest.split())
        if verb == "clear":
            return clear_prefs()
        if args and verb not in RESERVED:
            sync = _state["modes"]
            hit = (sync.find(args) or sync.find(verb)) if sync else None
            if hit or cfg.local_profile(args):
                return set_mode(hit["name"] if hit else args)
            if sync and sync.modes:
                raise rc.PrefError(f"unknown mode or command {args!r}")
    except rc.PrefError as e:
        return f"League of Models Chooser: {e}\n{USAGE}"
    return _status(verb == "explain")


def _status(explain=False):
    cfg = _state["config"]
    sync, up = _state["modes"], _state["updater"]
    lines = [f"League of Models Chooser v{rc.VERSION}  mode={cfg.mode}  profile={cfg.profile}  api={cfg.base_url}"
             + ("" if cfg.api_key else "  (LOM_API_KEY not set: the Chooser is off)")]
    cl = _state["client"]
    if cl and cl.last_latency_ms is not None:
        lines.append(f"last API latency: {cl.last_latency_ms} ms")
    taxed = [s.ledger for s in _state["sessions"].all() if s.ledger.chooser_calls] if _state.get("sessions") else []
    if taxed:
        ms, n = sum(x.chooser_ms for x in taxed), sum(x.chooser_calls for x in taxed)
        lines.append(f"time tax: {ms / 1000:.1f} s asking the Chooser over {n} call{'s' if n != 1 else ''} "
                     f"({ms / n:.0f} ms per call)")
    if cl and cl.last_error:
        lines.append(f"last error: {cl.last_error}")
    if sync and sync.modes:
        lines.append(f"workspace default mode: {sync.default_mode or 'n/a'}; {len(sync.modes)} modes synced"
                     + (f" ({time.strftime('%H:%M:%S', time.localtime(sync.last_sync))})" if sync.last_sync else " (from cache)")
                     + "; /chooser modes lists them")
    elif sync and sync.last_error:
        lines.append(f"modes not synced: {sync.last_error}")
    if up and up.installed:
        lines.append(f"updated to v{up.installed}: restart Hermes to load it")
    elif up and up.available:
        lines.append(f"update available: v{up.available} (installed v{rc.VERSION}); "
                     + ("downloading on the next check" if cfg.auto_update else
                        "auto_update is off: re-run the install line or set auto_update: true"))
    for s in _state["sessions"].all():
        led = s.ledger.as_dict()
        eff = rc.effective(cfg, s)
        lines.append(f"session {s.id}{' (current)' if s.id == _state['current'] else ''}: {led['calls']} calls "
                     f"({led['chosen']} chosen, {led['switches']} switches), spent {_fmt_usd(led['spent_usd'])}, "
                     f"saved {_fmt_usd(led['saved_usd'])}" + (f" ({led['saved_percent']}%)" if led["saved_percent"] is not None else "")
                     + f" vs default; model {s.last_model or 'n/a'}; "
                     + (f"mode {((s.last_decision or {}).get('mode') or {}).get('name') or eff['server_mode'] or (sync.default_mode if sync else None) or 'default'}"
                        f" ({eff['mode_source']})" if not cfg.local_profile(eff["profile"]) else f"profile {eff['profile']}")
                     + (" + session overrides" if s.has_prefs() else ""))
        d = s.last_decision
        if d and (explain or len(lines) < 6):
            c, r = d.get("cost") or {}, d.get("reasoning") or {}
            lines.append(f"  last: {d.get('decision')} -> {d.get('model')} via {d.get('provider')}"
                         + (f", reasoning {r['effort']}" if r.get("effort") else "")
                         + f" [{(d.get('task') or {}).get('label')}, {(d.get('task') or {}).get('complexity')}] "
                         f"expected {_fmt_usd(c.get('expected_request_usd'))}. {d.get('reason', '')}")
            pin = d.get("pin") if isinstance(d.get("pin"), dict) else None
            if pin and pin.get("applied") and not s.unpin:
                lines.append(f"  pinned to {pin.get('model')} (you switched to it); /chooser unpin lets the Chooser pick again")
            lines.extend(_mode_fit_lines(d))
    if _state["pending"] is not None and any(_state["pending"][g] for g in _state["pending"]):
        lines.append("preferences waiting for the next session: " + describe().split("\n", 1)[0].split(": ", 1)[1])
    if len(lines) == 1:
        lines.append("no model calls yet in this process.")
    lines.append(USAGE)
    return "\n".join(lines)


def _mode_fit_lines(d):
    out = []
    m = d.get("mode")
    if isinstance(m, dict) and m.get("name"):
        dm = (m.get("default_model") or {}).get("model")
        out.append(f"  mode: {m['name']} ({m.get('source') or 'n/a'}{', workspace default' if m.get('is_default') else ''})"
                   + (f"; the mode's default model is {dm}" if dm else ""))
    f = d.get("fit")
    if isinstance(f, dict) and f:
        suff = f.get("sufficiency")
        if isinstance(suff, dict):
            bits = [f"{k}={v}" for k, v in suff.items() if isinstance(v, (str, int, float, bool))]
        else:
            bits = [f"sufficiency={suff}"] if suff is not None else []
        bits += [f"{k}={v}" for k, v in f.items() if k != "sufficiency" and isinstance(v, (str, int, float, bool))][:4]
        if bits:
            out.append("  fit: " + ", ".join(bits))
    return out


# ── disable / uninstall (this Hermes profile only) ────────────────────────────────────
def _hermes_home():
    try:
        from hermes_constants import get_hermes_home

        return Path(get_hermes_home())
    except Exception:  # outside Hermes (tests)
        import os

        return Path(os.environ.get("HERMES_HOME") or Path.home() / ".hermes")


def _plugin_dir():
    return Path(__file__).resolve().parent


def _stop_now():
    """Stop choosing in this process right away, and stop the background sync/updater (no re-download)."""
    _state["disabled"] = True
    if _state["config"]:
        _state["config"].auto_update = False
    if _state["bg"] is not None:
        try:
            _state["bg"].set()
        except Exception:  # noqa: BLE001
            pass


def _disable_in_config():
    """Remove the plugin from plugins.enabled (and list it in plugins.disabled) in this profile's config.yaml,
    the way `hermes plugins disable` does. Returns None, or why it could not."""
    try:
        import contextlib
        import io

        from hermes_cli import plugins_cmd

        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            plugins_cmd.cmd_disable(PLUGIN_ID)
        return None
    except (Exception, SystemExit) as e:  # noqa: BLE001 - older Hermes, or running outside it
        return str(e) or e.__class__.__name__


def _profile_label():
    home = _hermes_home()
    return (home.name if home.parent.name == "profiles" else "default") + f" ({home})"


ENABLE_AGAIN = (f"Turn it back on: `hermes -p <profile> plugins enable {PLUGIN_ID}` in a terminal, or re-run the install line "
                "with --enable.")


def disable():
    _stop_now()
    err = _disable_in_config()
    head = f"League of Models Chooser: disabled in Hermes profile {_profile_label()}. It stopped choosing models now"
    if err:
        return (head + f", but I could not update config.yaml ({err}), so it will load again after a restart. "
                f"Run `hermes plugins disable {PLUGIN_ID}` for this profile to make it stick.")
    return head + ("; after a restart (/restart in a gateway chat) it is not loaded at all. Files and key stay. "
                   + ENABLE_AGAIN)


def uninstall(confirm=False, purge=False):
    pdir = _plugin_dir()
    if not confirm:
        return (f"League of Models Chooser: this removes the plugin from Hermes profile {_profile_label()} only: it disables "
                f"it and deletes {pdir}. Other profiles are not touched. To go ahead: /chooser uninstall confirm "
                "(add `purge` to also remove the LOM_* lines, the API key, from this profile's .env). "
                "To only turn it off: /chooser disable")
    _stop_now()
    lines = [f"League of Models Chooser: uninstalling from Hermes profile {_profile_label()}."]
    err = _disable_in_config()
    lines.append(f"  could not update config.yaml ({err}): run `hermes plugins disable {PLUGIN_ID}`" if err else "  disabled in config.yaml")
    if pdir.name == PLUGIN_ID and (pdir / "plugin.yaml").exists():
        import shutil

        try:
            shutil.rmtree(pdir)
            lines.append(f"  removed {pdir}")
        except OSError as e:
            lines.append(f"  could not remove {pdir}: {e}")
    else:
        lines.append(f"  left {pdir} in place (not a user-installed {PLUGIN_ID} directory)")
    env = _hermes_home() / ".env"
    if purge and env.exists():
        try:
            kept = [ln for ln in env.read_text().splitlines(True) if not ln.lstrip().removeprefix("export ").startswith("LOM_")]
            env.write_text("".join(kept))
            lines.append(f"  removed the LOM_* lines from {env} (revoke the key in the app too: Settings -> API keys)")
        except OSError as e:
            lines.append(f"  could not edit {env}: {e}")
    elif not purge:
        lines.append(f"  the LOM_* lines stay in {env} (/chooser uninstall confirm purge removes them)")
    lines.append("Done. It stopped choosing now; restart Hermes (/restart in a gateway chat) to unload it.")
    return "\n".join(lines)


# ── chooser_preferences tool ────────────────────────────────────────────────────────
TOOL_SCHEMA = {
    "name": "chooser_preferences",
    "description": ("Show or change how the League of Models Chooser picks the model for the rest of THIS session "
                    "(not saved). Use only when the user asks, e.g. 'use cheaper models', 'only European models', "
                    "'switch to the Coding mode', 'think harder'. action=mode takes a Chooser mode name (list them with "
                    "action=modes) or 'default', and moves the session to that mode's default model on the next call; action=save_mode saves this session's settings as a new named mode "
                    "for the workspace (only when the user asks). action=set takes settings like "
                    "{\"weights.cost\": 0.7} or {\"constraints.exclude_countries\": \"CN\"} or "
                    "{\"options.reasoning_effort\": \"high\"}; action=profile is an alias of mode. action=tradeoff sets the soft "
                    "performance/cost/latency priorities, e.g. tradeoff='50/30/20', 'cost=60', 'quality', 'thrifty', "
                    "'auto' or 'reset' (different from the hard price cap, which is constraints.max_blended_cost); "
                    "save=true stores it in the active mode (only when the user asks). To REMOVE a setting the user "
                    "set earlier (e.g. 'drop the country limits'), use action=unset with keys such as "
                    "[\"constraints.countries\", \"constraints.exclude_countries\"] (or the group name \"constraints\" for all "
                    "of this session's constraints), or action=clear for everything; action=set with the value none does "
                    "the same. Then read the result: it lists the constraints the next request sends. Caps and "
                    "exclusions from config.yaml cannot be loosened."),
    "parameters": {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["show", "modes", "profiles", "mode", "profile", "save_mode", "tradeoff", "set", "unset", "clear"]},
            "tradeoff": {"type": "string", "description": "For action=tradeoff: '50/30/20' (performance/cost/latency), 'cost=60', a preset (quality, balanced, thrifty, fast), 'auto', 'reset', or empty to show."},
            "save": {"type": "boolean", "description": "For action=tradeoff: store it in the active mode for every session (only when the user asks)."},
            "mode": {"type": "string", "description": "For action=mode: a mode name, or 'default' (the workspace default)."},
            "profile": {"type": "string", "description": "For action=profile: 'default' or a mode/profile name."},
            "name": {"type": "string", "description": "For action=save_mode: the new mode's name."},
            "note": {"type": "string", "description": "For action=save_mode: what the mode is for."},
            "overwrite": {"type": "boolean", "description": "For action=save_mode: replace an existing mode of that name."},
            "settings": {"type": "object", "description": "For action=set: setting -> value, e.g. {\"weights.cost\": 0.7}. A value of none/null/[] removes the setting."},
            "keys": {"type": "array", "items": {"type": "string"}, "description": "For action=unset: settings to drop, e.g. constraints.countries, or a group name (constraints, weights, options) for all of this session's overrides in it."},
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
        elif action == "modes":
            text = list_modes()
        elif action == "mode":
            text = set_mode(str(args.get("mode") or args.get("profile") or ""), sid, "agent")
        elif action == "tradeoff":
            text = set_tradeoff(str(args.get("tradeoff") or "") + (" --save" if args.get("save") else ""), sid)
        elif action == "save_mode":
            text = save_mode(str(args.get("name") or ""), str(args.get("note") or ""), bool(args.get("overwrite")), sid)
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
            keys = args.get("keys") or args.get("settings") or []
            if isinstance(keys, str):
                keys = keys.replace(",", " ").split()
            elif isinstance(keys, dict):                  # {"constraints.countries": null}: the names to drop
                keys = list(keys)
            text = unset_prefs([str(k) for k in keys], sid, "agent")
        elif action == "clear":
            text = clear_prefs(sid)
        else:
            raise rc.PrefError(f"unknown action {action!r}")
        return json.dumps({"ok": True, "result": text})
    except rc.PrefError as e:
        return json.dumps({"ok": False, "error": str(e)})


def _start_background():
    """Modes sync + daily update check, in a daemon thread; once per process, only with a key."""
    try:
        if _state["config"].api_key and _state["bg"] is None and _state["modes"]:
            _state["bg"] = rc.start_background(_state["modes"], _state["updater"])
    except Exception as e:  # noqa: BLE001
        logger.debug("lom-chooser: background sync not started (%s)", e)


# ── registration ────────────────────────────────────────────────────────────────────
def register(ctx):
    configure(keep_sessions=True)             # a re-registration in a running process keeps session preferences
    _state["ctx"], _state["owner"] = ctx, _OWNER
    _state["hermes_version"] = _hermes_version()
    ctx.register_middleware("llm_request", on_llm_request)
    ctx.register_hook("post_api_request", on_post_api_request)
    ctx.register_hook("on_session_end", on_session_end)
    ctx.register_hook("on_session_reset", on_session_reset)
    ctx.register_command("chooser", handler=handle_command,
                         description="League of Models Chooser: status, savings, modes and session preferences.",
                         args_hint="[status|explain|modes|<mode>|mode <name>|default|tradeoff 50/30/20|save <name>|set k=v|unset k|clear|apply|advise|off|disable|uninstall]")
    if hasattr(ctx, "register_tool"):
        try:
            ctx.register_tool(name="chooser_preferences", toolset=PLUGIN_ID, schema=TOOL_SCHEMA,
                              handler=chooser_preferences_tool, check_fn=lambda: bool(_state["config"] and _state["config"].api_key),
                              requires_env=["LOM_API_KEY"], description=TOOL_SCHEMA["description"], emoji="🎯")
        except Exception as e:  # older Hermes, or the name is taken
            logger.debug("lom-chooser: tool not registered (%s)", e)
    skill = Path(__file__).parent / "skills" / "model-chooser" / "SKILL.md"
    if skill.exists() and hasattr(ctx, "register_skill"):
        try:
            ctx.register_skill("model-chooser", skill, description="How the League of Models Chooser picks models per call.")
        except Exception as e:  # older Hermes without plugin skills
            logger.debug("lom-chooser: skill not registered (%s)", e)
    _start_background()
    if not _state["config"].api_key:
        logger.warning("lom-chooser: LOM_API_KEY is not set; requests pass through unchanged")
