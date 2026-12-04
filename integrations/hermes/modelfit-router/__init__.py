"""League of Models router for Hermes Agent: pick the best model + provider before every LLM call.

How it hooks in (Hermes >= 0.19):

* ``llm_request`` middleware: runs right before Hermes sends each provider request. The plugin posts a compact
  summary of the request to League of Models ``POST /v1/select`` and, when the answer is a model the current
  provider sells (OpenRouter / Nous Portal), rewrites ``request["model"]``. Otherwise the request goes out unchanged
  and the recommendation is logged (advisory).
* ``post_api_request`` hook: records the real token usage, so the session's spend and savings against your default
  model are realized numbers, and remembers which model now holds the prompt cache (the incumbent).
* ``on_session_end`` / ``on_session_reset``: forget the session.
* ``/router`` slash command: status, savings, last decision, and mode switching.
* ``modelfit-router:model-router`` skill: tells the agent what the router does when the user asks about it.

Fail-open: if the API is slow (timeout, default 1.5 s), down, or returns an error, Hermes proceeds with the model it
would have used (the session's incumbent if the router already switched it, so the prompt cache is kept).

Configuration: ``MODELFIT_API_KEY`` (required) and, optionally, ``plugins.entries.modelfit-router`` in
``~/.hermes/config.yaml``. See README.md.
"""

import logging
import time
from pathlib import Path

from . import client as rc

logger = logging.getLogger(__name__)
PLUGIN_ID = "modelfit-router"
_state = {"config": None, "client": None, "sessions": rc.Sessions(), "hermes_version": None}


def _load_config():
    cfg = {}
    try:
        from hermes_cli.config import load_config  # Hermes' own config.yaml loader

        entries = ((load_config() or {}).get("plugins") or {}).get("entries") or {}
        cfg = entries.get(PLUGIN_ID) or {}
    except Exception as e:  # running outside Hermes (tests) or an older config layout
        logger.debug("modelfit-router: no Hermes config (%s)", e)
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
    _state["config"] = c
    _state["client"] = rc.SelectClient(c)
    _state["sessions"] = rc.Sessions()
    return c


def _log(msg, *args):
    (logger.info if _state["config"] and _state["config"].verbose else logger.debug)(msg, *args)


# ── llm_request middleware ──────────────────────────────────────────────────────────
def on_llm_request(request=None, model=None, provider=None, api_mode=None, session_id=None, platform=None,
                   api_call_count=None, api_request_id=None, **_):
    """Hermes calls this with the provider kwargs it is about to send. Return {"request": ...} to change them."""
    cfg = _state["config"]
    if not cfg or not cfg.enabled or not isinstance(request, dict):
        return None
    sess = _state["sessions"].get(session_id)
    decision = None
    if not cfg.route_every_call and api_call_count and api_call_count > 1 and sess.turn_decision:
        decision = sess.turn_decision                     # once per user turn: reuse it inside the tool loop
    else:
        payload = rc.build_payload(cfg, request, default_model=model, provider=provider, session=sess,
                                   api_call_index=api_call_count, agent="hermes",
                                   agent_version=_state["hermes_version"], platform=platform)
        decision = _state["client"].select(payload)
        if decision is not None:
            sess.ledger.routed += 1
            if not api_call_count or api_call_count <= 1:
                sess.turn_decision = decision
    if decision is None:
        if _state["client"].last_error:
            _log("modelfit-router: no decision (%s); request unchanged", _state["client"].last_error)
        # keep the incumbent (and its warm cache) rather than snapping back to the default model
        if cfg.mode == "route" and sess.last_model and sess.last_model != request.get("model") \
                and rc.PROVIDER_MAP.get((provider or "").lower()) in rc.REWRITABLE and sess.last_provider == rc.PROVIDER_MAP.get((provider or "").lower()):
            new = dict(request, model=sess.last_model)
            sess.pending[api_request_id or "_"] = {"model": sess.last_model, "provider": sess.last_provider, "fallback": True}
            return {"request": new, "source": PLUGIN_ID, "reason": "router unavailable: kept the session's current model"}
        sess.pending[api_request_id or "_"] = {"model": request.get("model"), "provider": rc.PROVIDER_MAP.get((provider or "").lower())}
        return None

    sess.last_decision = decision
    new = rc.apply_decision(cfg, request, decision, provider) if (api_mode in (None, "", "chat_completions")) else None
    sent = new["model"] if new else request.get("model")
    applied_provider = decision.get("provider") if new else rc.PROVIDER_MAP.get((provider or "").lower())
    sess.pending[api_request_id or "_"] = {"model": sent, "provider": applied_provider, "decision": decision,
                                           "applied": bool(new)}
    _log("modelfit-router: %s -> %s via %s (%s; expected $%s)", decision.get("decision"), decision.get("model"),
         decision.get("provider"), "applied" if new else "advisory", (decision.get("cost") or {}).get("expected_request_usd"))
    if new is None:
        return None
    return {"request": new, "source": PLUGIN_ID, "name": "model-router",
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
        _log("modelfit-router: session %s: %s calls, %s switches, spent $%s, saved $%s vs default model",
             session_id, led["calls"], led["switches"], led["spent_usd"], led["saved_usd"])
    _state["sessions"].drop(session_id)


def on_session_reset(session_id=None, **_):
    _state["sessions"].drop(session_id)


# ── /router command ─────────────────────────────────────────────────────────────────
def _fmt_usd(x):
    return "n/a" if x is None else (f"${x:.4f}" if abs(x) < 1 else f"${x:.2f}")


def handle_command(raw_args=""):
    cfg = _state["config"] or configure()
    arg = (raw_args or "").strip().lower()
    if arg in rc.MODES:
        cfg.mode = arg
        return f"League of Models router: mode set to '{arg}' for this process."
    if arg in ("reset",):
        _state["sessions"] = rc.Sessions()
        return "League of Models router: session stats cleared."
    lines = [f"League of Models router v{rc.VERSION}  mode={cfg.mode}  api={cfg.base_url}"
             + ("" if cfg.api_key else "  (MODELFIT_API_KEY not set: routing is off)")]
    cl = _state["client"]
    if cl and cl.last_latency_ms is not None:
        lines.append(f"last API latency: {cl.last_latency_ms} ms")
    if cl and cl.last_error:
        lines.append(f"last error: {cl.last_error}")
    for s in _state["sessions"].all():
        led = s.ledger.as_dict()
        lines.append(f"session {s.id}: {led['calls']} calls ({led['routed']} routed, {led['switches']} switches), "
                     f"spent {_fmt_usd(led['spent_usd'])}, saved {_fmt_usd(led['saved_usd'])}"
                     + (f" ({led['saved_percent']}%)" if led["saved_percent"] is not None else "")
                     + f" vs default; current model {s.last_model or 'n/a'}")
        d = s.last_decision
        if d and (arg == "explain" or len(lines) < 6):
            c = d.get("cost") or {}
            lines.append(f"  last: {d.get('decision')} -> {d.get('model')} via {d.get('provider')} "
                         f"[{(d.get('task') or {}).get('label')}, {(d.get('task') or {}).get('complexity')}] "
                         f"expected {_fmt_usd(c.get('expected_request_usd'))}. {d.get('reason', '')}")
    if len(lines) == 1:
        lines.append("no routed calls yet in this process.")
    lines.append("usage: /router [route|advise|off|explain|reset]")
    return "\n".join(lines)


# ── registration ────────────────────────────────────────────────────────────────────
def register(ctx):
    configure()
    _state["hermes_version"] = _hermes_version()
    ctx.register_middleware("llm_request", on_llm_request)
    ctx.register_hook("post_api_request", on_post_api_request)
    ctx.register_hook("on_session_end", on_session_end)
    ctx.register_hook("on_session_reset", on_session_reset)
    ctx.register_command("router", handler=handle_command,
                         description="League of Models model router: status, savings and mode.",
                         args_hint="[route|advise|off|explain|reset]")
    skill = Path(__file__).parent / "skills" / "model-router" / "SKILL.md"
    if skill.exists() and hasattr(ctx, "register_skill"):
        try:
            ctx.register_skill("model-router", skill, description="How the League of Models router picks models per call.")
        except Exception as e:  # older Hermes without plugin skills
            logger.debug("modelfit-router: skill not registered (%s)", e)
    if not _state["config"].api_key:
        logger.warning("modelfit-router: MODELFIT_API_KEY is not set; requests pass through unchanged")
