"""The Chooser (POST /v1/choose; /v1/select is the original name): one model choice per LLM call, for agent runtimes.

The Chooser only recommends. It never sees provider credentials and never forwards the request: the agent makes
the call itself, with the model (and reasoning level) the Chooser picked, or ignores the advice.

Built for Hermes Agent (the plugin in integrations/hermes/), shaped so an OpenClaw client can send the same payload.
Before every model call the agent sends what it is about to send (prompt, conversation, tools), the model the
session is on (the incumbent, whose prompt cache may be warm), constraints (providers it can call, countries,
allow/deny lists, cost caps, a session budget) and weights. The answer is one model + provider, the expected cost of
the request, and the savings against staying on the incumbent and against the agent's configured default model.

Fast and local: no LLM is called. The request is classified by the stdlib naive-Bayes triage (triage.py) over a
bounded window of the conversation (system prompt head + the last few messages + the user's ask), ask first: the ask
decides how much the conversation counts (triage.classify_call). Cached by content hash, and every
purchasable model is scored by the ranker (ranker.py) with cache-aware costs (convcost.py). Typical: a few ms.

Decision rules:
* the incumbent is `incumbent.model`, else `default_model` (first call of a session: same model, cold cache);
* the ranker's switching block decides stay / switch: switch only when the best alternative beats the incumbent by
  `options.min_switch_gain` points (default 2) with cache costs priced in; inside a tool loop (api_call_index > 1)
  the bar is `options.mid_turn_switch_gain` (default 8), since a switch there throws away a cache built seconds ago;
* an incumbent that fails a constraint (excluded model, over budget, context too small...) is always switched away from;
* `metadata.mode_changed` (the user just switched modes): the mode's default model, when it passes this request's
  constraints, is chosen outright, without the switch bar (mode_default_pick). After that call the usual rules apply.

Chooser Modes (docs/CHOOSER_MODES.md): `mode` names a mode (an alias plus Chooser settings); with neither `mode` nor
`profile`, the workspace's default mode applies. A mode supplies its performance mix as the prior of the request fit,
its tradeoff as weights, and its constraints and options wherever the request does not set them (scalar caps: the
stricter; exclude lists: union; allow lists and providers: intersection). The scoring pipeline (filters, mode fit,
request fit, sufficiency, cost and speed, stay/switch, reasoning level) is described in docs/CHOOSER_ALGORITHM.md.
"""

import hashlib
import json
import secrets
import threading
import time
from collections import OrderedDict

from . import calibration as calibration_mod
from . import context as context_mod
from . import ranker
from . import sessionstate
from . import triage as triage_mod
from . import timetax
from . import workload as workload_mod

ChooseError = ranker.RankError

PROVIDER_ALIASES = {"nous-portal": "nous", "nousresearch": "nous", "nous_portal": "nous", "open-router": "openrouter",
                    "gemini": "google", "google-gemini": "google", "x-ai": "xai", "z-ai": "zai", "zhipu": "zai",
                    "kimi": "moonshot", "kimi-coding": "moonshot", "moonshotai": "moonshot", "dashscope": "alibaba",
                    "qwen": "alibaba", "openai-codex": "openai", "mistralai": "mistral"}
AGGREGATORS = {"openrouter", "nous"}  # model ids there are the market ids (vendor/model)
TRIAGE_MESSAGES = 8
TRIAGE_CHARS = 6000
SYSTEM_CHARS = 2000
TOOL_CHARS = 300
TRIAGE_CACHE = 4096
RESET_RATIO = 1.5  # cached_tokens above this multiple of the measured prefix: the history was compacted
VIEW_CACHE = 32

_lock = threading.Lock()
_triage_cache = OrderedDict()
_view_cache = OrderedDict()

TOP_FIELDS = {"prompt", "messages", "task", "tools", "response_format", "incumbent", "default_model", "metadata",
              "constraints", "weights", "performance", "options", "agent", "profile", "mode", "tradeoff"}
META_FIELDS = {"input_tokens", "prefix_tokens", "cached_tokens", "expected_output_tokens", "max_output_tokens",
               "seconds_since_last_request", "expected_turns", "tokens_per_turn", "api_call_index", "turn_index",
               "session_spend_usd", "session_id", "platform", "cache_provider", "model_caches", "mode_changed",
               "context_reset", "composition", "last_call", "last_choice", "pinned_model", "retry", "background"}
CONSTRAINT_FIELDS = {"providers", "countries", "exclude_countries", "include_unknown_country", "models", "exclude_models",
                     "vendors", "exclude_vendors", "open_weights", "reasoning", "require_tools", "require_vision",
                     "min_context", "max_cost_per_request", "max_input_cost", "max_output_cost", "max_blended_cost",
                     "session_budget_usd", "min_performance", "min_reliability", "max_age_days", "free"}
OPTION_FIELDS = {"min_switch_gain", "mid_turn_switch_gain", "alternatives", "explain", "horizon_turns", "reasoning_effort",
                 "max_reasoning_effort", "sufficiency", "min_complexity"}
COMPLEXITIES = ("low", "medium", "high")
ANSWER_TOKENS = {"low": 300, "medium": 800, "high": 2000}  # triage's base answer length per complexity
TRADEOFF_KEYS = {"performance": "performance", "cost": "savings", "speed": "latency"}  # tradeoff -> ranker factor

# how a mode's constraints merge into the request's (docs/CHOOSER_MODES.md)
MIN_CAPS = ("max_cost_per_request", "max_blended_cost", "max_input_cost", "max_output_cost", "session_budget_usd",
            "max_age_days")                                           # the lower value is stricter
MAX_FLOORS = ("min_context", "min_performance", "min_reliability")    # the higher value is stricter
MODE_BOOLS = ("require_tools", "require_vision", "reasoning", "free", "open_weights", "include_unknown_country")
UNION_LISTS = ("exclude_models", "exclude_vendors", "exclude_countries")
INTERSECT_LISTS = ("models", "vendors", "countries")
NOTHING = "(none)"  # an allow list whose intersection is empty: matches no model
MODE_OPTIONS = ("reasoning_effort", "min_switch_gain", "mid_turn_switch_gain", "sufficiency")

# ── reasoning levels ────────────────────────────────────────────────────────────────
EFFORTS = ("minimal", "low", "medium", "high", "xhigh")
EFFORT_CHOICES = ("auto", "off") + EFFORTS
# thinking tokens per call (docs/CHOOSER_REVIEW.md #11): a base per level, scaled by the kind of task and how hard
# it is, plus a share of the answer; then each model's measured ratio (calibration.py). Reasoning models spend
# thousands of tokens on a hard problem whatever the length of the answer.
THINKING_BASE = {"minimal": 192, "low": 768, "medium": 2048, "high": 6144, "xhigh": 12288}   # prior; calibrated per model
THINKING_TASK = {"math": 1.6, "logic": 1.5, "debugging": 1.3, "research": 1.2, "code_generation": 1.1, "data_analysis": 1.1,
                 "code_review": 1.0, "compliance": 1.0, "agentic": 0.8, "image_understanding": 0.8, "writing": 0.6,
                 "creative": 0.6, "summarization": 0.5, "extraction": 0.5, "conversation": 0.4, "translation": 0.4}
THINKING_PER_ANSWER_TOKEN = 0.5
THINKING_CAP = 32_000
THINKING_BUDGET = {"minimal": 1024, "low": 2048, "medium": 8192, "high": 24576, "xhigh": 32000}  # budget_tokens APIs
PROVIDER_EFFORTS = {"openai": ("minimal", "low", "medium", "high"), "xai": ("low", "high"),
                    "google": ("low", "medium", "high")}
DEFAULT_EFFORTS = ("minimal", "low", "medium", "high")  # OpenRouter, Nous Portal and most OpenAI-compatible APIs


# ── request parsing ─────────────────────────────────────────────────────────────────
def _obj(body, key, allowed):
    v = body.get(key)
    if v is None:
        return {}
    if not isinstance(v, dict):
        raise ChooseError(key, "must be an object")
    for k in v:
        if k not in allowed:
            raise ChooseError(f"{key}.{k}", f"unknown field (expected one of: {', '.join(sorted(allowed))})")
    return v


def norm_provider(p):
    p = str(p).strip().lower()
    return PROVIDER_ALIASES.get(p, p)


def _model_id(v, field):
    if v is None:
        return None
    if not isinstance(v, str) or "/" not in v or len(v) > 120:
        raise ChooseError(field, "must be a model id like vendor/model")
    return v.strip().lower()


def apply_profile(body, profiles):
    """Fold a Picks alias (`profile`) into the body. The alias supplies the performance mix (as the prior of the request
    fit, like a mode), its cost cap and its requirements; anything the body sets itself wins.
    Returns (body, profile summary or None)."""
    name = body.get("profile")
    if name is None:
        return body, None
    if not isinstance(name, str) or not 0 < len(name.strip()) <= 60:
        raise ChooseError("profile", "must be 'default' or the name of one of your Picks aliases")
    if name.strip().lower() == "default":
        return body, {"name": "default", "source": "default"}
    hit = {k.lower(): (k, v) for k, v in (profiles or {}).items()}.get(name.strip().lower())
    if hit is None:
        raise ChooseError("profile", f"unknown profile {name!r} (available: {', '.join(['default'] + sorted(profiles or {}))})")
    alias, d = hit
    if body.get("constraints") is not None and not isinstance(body["constraints"], dict):
        raise ChooseError("constraints", "must be an object")
    con, applied = dict(body.get("constraints") or {}), {}
    req = set(d.get("require") or [])
    for key, val in (("max_blended_cost", d.get("max_cost")), ("min_context", d.get("min_context") or None),
                     ("free", True if "free" in req else None), ("require_tools", True if "tools" in req else None),
                     ("reasoning", True if "reasoning" in req else None)):
        if val is not None and con.get(key) is None:
            con[key] = applied[key] = val
    out = {**body, "constraints": con}
    mix = {k: v for k, v in (d.get("weights") or {}).items() if k in ranker.DIMENSIONS and isinstance(v, (int, float)) and v > 0}
    if mix and body.get("performance") is None:
        out["_performance_prior"] = applied["performance"] = mix  # the prior of the request fit, like a mode's mix
    return out, {"name": alias, "source": "picks", "applied": applied}


def mode_from_alias(name, d):
    """A minimal mode object for a Picks alias definition (used when no mode objects are given)."""
    req = set(d.get("require") or [])
    return {"name": name, "source": "picks", "is_default": False, "performance": d.get("weights") or {}, "tradeoff": d.get("tradeoff"),
            "constraints": {"max_blended_cost": d.get("max_cost"), "min_context": d.get("min_context") or None,
                            "free": True if "free" in req else None, "require_tools": True if "tools" in req else None,
                            "reasoning": True if "reasoning" in req else None},
            "options": {}, "default_model": None}


def _isnum(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _list(v):
    if v is None:
        return []
    return [v] if isinstance(v, str) else list(v) if isinstance(v, list) else v


def resolve_mode(body, modes, default_mode, profiles):
    """Which mode applies: (mode object or None, 'request' | 'default' | None). Raises ChooseError for unknown names.

    `mode` (any case) wins over `profile`; "none" = no mode, "default" = the default mode. Neither given: the default
    mode, if `default_mode` names one of `modes`. With `modes` None, a named mode resolves against `profiles`."""
    name = body.get("mode")
    lookup = {k.lower(): v for k, v in (modes or {}).items()} if modes is not None else \
        {k.lower(): mode_from_alias(k, v) for k, v in (profiles or {}).items()}

    def default():
        if default_mode is None or modes is None:
            return None, None
        m = lookup.get(str(default_mode).lower())
        return (m, "default") if m is not None else (None, None)

    if name is None:
        return default() if body.get("profile") is None else (None, None)
    if not isinstance(name, str) or not 0 < len(name.strip()) <= 60:
        raise ChooseError("mode", "must be 'default', 'none' or the name of one of your Chooser modes")
    key = name.strip().lower()
    if key == "none":
        return None, None
    if key == "default":
        return default()
    hit = lookup.get(key)
    if hit is None:
        names = sorted((modes if modes is not None else profiles) or {})
        raise ChooseError("mode", f"unknown mode {name!r} (available: {', '.join(['default', 'none'] + names)})")
    return hit, "request"


def apply_mode(body, mode, selected_by, default_mode=None):
    """Fold a Chooser mode into the body: the request wins for fields it sets; scalar caps take the stricter value;
    exclude lists are unioned; allow lists and providers intersect when both are given. Returns (body, summary)."""
    for key in ("constraints", "options"):
        if body.get(key) is not None and not isinstance(body[key], dict):
            raise ChooseError(key, "must be an object")
    con, opt, applied = dict(body.get("constraints") or {}), dict(body.get("options") or {}), {}
    out = dict(body)
    mix = {k: v for k, v in (mode.get("performance") or {}).items() if k in ranker.DIMENSIONS and _isnum(v) and v > 0}
    if mix:
        out["_performance_prior"] = applied["performance"] = mix
    trade = mode.get("tradeoff")
    if isinstance(trade, dict) and body.get("weights") is None and body.get("tradeoff") is None:
        t = {k: float(v) for k, v in trade.items() if k in TRADEOFF_KEYS and _isnum(v) and v >= 0}
        if sum(t.values()) > 0:
            out["_mode_tradeoff"] = applied["tradeoff"] = {k: round(v / sum(t.values()), 4) for k, v in t.items()}
    mc = mode.get("constraints") or {}
    for k in MIN_CAPS + MAX_FLOORS:
        mv, rv = mc.get(k), con.get(k)
        if not _isnum(mv):
            continue
        if rv is None or (_isnum(rv) and (mv < rv if k in MIN_CAPS else mv > rv)):
            con[k] = applied[k] = mv
    for k in MODE_BOOLS:
        if isinstance(mc.get(k), bool) and con.get(k) is None:
            con[k] = applied[k] = mc[k]
    for k in UNION_LISTS:
        mv = [x for x in _list(mc.get(k)) if isinstance(x, str)]
        if mv:
            rv = _list(con.get(k))
            if not isinstance(rv, list):
                continue  # invalid in the request: let validation report it
            con[k] = rv + [x for x in mv if x.lower() not in {str(y).lower() for y in rv}]
            applied[k] = mv
    for k in INTERSECT_LISTS:
        mv = [x for x in _list(mc.get(k)) if isinstance(x, str)]
        if not mv:
            continue
        rv = con.get(k)
        if rv is None:
            con[k] = applied[k] = mv
        elif isinstance(rv, (list, str)):
            allowed = {x.strip().lower() for x in mv}
            both = [x for x in _list(rv) if isinstance(x, str) and x.strip().lower() in allowed]
            con[k] = both or [NOTHING]
            applied[k] = mv
    mp = mc.get("providers")
    if isinstance(mp, list) and mp:
        mp = sorted({norm_provider(p) for p in mp if isinstance(p, str) and p.strip()})
        rv = con.get("providers")
        if rv is None:
            con["providers"] = applied["providers"] = mp
        elif isinstance(rv, (list, str)) and _list(rv):
            con["providers"] = sorted({norm_provider(p) for p in _list(rv) if isinstance(p, str)} & set(mp)) or [NOTHING]
            applied["providers"] = mp
    mo = mode.get("options") or {}
    for k in MODE_OPTIONS:
        if mo.get(k) is not None and opt.get(k) is None:
            opt[k] = applied[k] = mo[k]
    mx, rx = mo.get("max_reasoning_effort"), opt.get("max_reasoning_effort")
    if isinstance(mx, str) and mx in EFFORTS:
        if rx is None or (isinstance(rx, str) and rx.strip().lower() in EFFORTS and EFFORTS.index(mx) < EFFORTS.index(rx.strip().lower())):
            opt["max_reasoning_effort"] = applied["max_reasoning_effort"] = mx
    out["constraints"], out["options"] = con, opt
    is_default = bool(mode.get("is_default")) or (default_mode is not None and str(default_mode).lower() == str(mode.get("name", "")).lower())
    return out, {"name": mode.get("name"), "source": mode.get("source"), "is_default": is_default, "selected_by": selected_by,
                 "applied": applied, "default_model": mode.get("default_model")}


def parse_tradeoff(v, field="tradeoff"):
    """{performance, cost, speed}: non-negative, normalised to sum 1. None when absent. "auto": automatic for this
    request, even when the mode sets a tradeoff (the weights then follow the request's difficulty)."""
    if v is None:
        return None
    if isinstance(v, str) and v.strip().lower() == "auto":
        return "auto"
    if not isinstance(v, dict) or not v:
        raise ChooseError(field, 'must be "auto" or an object like {"performance": 0.6, "cost": 0.3, "speed": 0.1}')
    for k, x in v.items():
        if k not in TRADEOFF_KEYS:
            raise ChooseError(f"{field}.{k}", "unknown key (expected performance, cost, speed)")
        ranker._num(x, f"{field}.{k}", 0, 100, allow_none=False)
    total = sum(float(x) for x in v.values())
    if total <= 0:
        raise ChooseError(field, "give at least one of performance, cost, speed a value above 0")
    return {k: round(float(v.get(k, 0)) / total, 4) for k in TRADEOFF_KEYS}


def _tradeoff_weights(trade, weights):
    """Tradeoff as ranker weights; with explicit weights too, the tradeoff replaces their performance/cost/speed part."""
    w = {}
    if isinstance(weights, dict):
        for k, v in weights.items():
            if ranker.ALIASES.get(str(k).lower(), str(k).lower()) not in TRADEOFF_KEYS.values():
                w[k] = v
    w.update({TRADEOFF_KEYS[k]: v for k, v in trade.items() if v > 0})
    return w


def _effort(v, field):
    if v is None:
        return None
    if not isinstance(v, str) or v.strip().lower() not in EFFORT_CHOICES:
        raise ChooseError(field, f"must be one of: {', '.join(EFFORT_CHOICES)}")
    return v.strip().lower()


def parse(body, profiles=None, modes=None, default_mode=None):
    """Validate a /v1/choose body. Returns (rank request for ranker.rank, selection context). Raises ChooseError.
    `profiles`: the workspace's Picks aliases (name -> definition), for the optional `profile` field.
    `modes`: the workspace's Chooser modes (name -> mode object, docs/CHOOSER_MODES.md); `default_mode`: the name of
    the mode that applies when the request names neither `mode` nor `profile` (None = no mode)."""
    if not isinstance(body, dict):
        raise ChooseError("body", "expected a JSON object")
    unknown = sorted(set(body) - TOP_FIELDS)
    if unknown:
        raise ChooseError(unknown[0], f"unknown field (expected one of: {', '.join(sorted(TOP_FIELDS))})")
    request_tradeoff = parse_tradeoff(body.get("tradeoff"))
    mode, selected_by = resolve_mode(body, modes, default_mode, profiles)
    mode_summary, profile = None, None
    if mode is not None:
        body, mode_summary = apply_mode(body, mode, selected_by, default_mode)
    elif body.get("mode") is None:
        body, profile = apply_profile(body, profiles)
    weights, weights_basis = body.get("weights"), "weights" if body.get("weights") is not None else "auto"
    if request_tradeoff == "auto":
        pass                      # automatic: the mode's tradeoff was skipped in apply_mode
    elif request_tradeoff is not None:
        weights, weights_basis = _tradeoff_weights(request_tradeoff, weights), "tradeoff"
    elif body.get("_mode_tradeoff"):
        weights, weights_basis = _tradeoff_weights(body["_mode_tradeoff"], None), "mode"
    meta = _obj(body, "metadata", META_FIELDS)
    con = _obj(body, "constraints", CONSTRAINT_FIELDS)
    opt = _obj(body, "options", OPTION_FIELDS)
    agent = body.get("agent")
    if agent is not None and not isinstance(agent, (str, dict)):
        raise ChooseError("agent", 'must be a string or an object like {"name": "hermes", "version": "0.19.0"}')

    inc = body.get("incumbent")
    inc_provider = None
    if isinstance(inc, dict):
        inc_provider = inc.get("provider")
        inc = inc.get("model")
    incumbent = _model_id(inc, "incumbent.model" if isinstance(body.get("incumbent"), dict) else "incumbent")
    default = _model_id(body.get("default_model"), "default_model")

    providers = con.get("providers")
    if providers is not None:
        if isinstance(providers, str):
            providers = [providers]
        if not isinstance(providers, list) or not providers or not all(isinstance(p, str) and 0 < len(p) <= 60 for p in providers):
            raise ChooseError("constraints.providers", 'must be a non-empty list of provider ids, e.g. ["openrouter", "nous"]')
        providers = sorted({norm_provider(p) for p in providers} - {norm_provider(NOTHING)})  # [] = none in common

    # session budget: what is left caps this request
    max_req = con.get("max_cost_per_request")
    budget, spent = con.get("session_budget_usd"), meta.get("session_spend_usd")
    for k, v in (("constraints.session_budget_usd", budget), ("metadata.session_spend_usd", spent)):
        ranker._num(v, k, 0, 1e7)
    remaining = None
    if budget is not None:
        remaining = max(0.0, float(budget) - float(spent or 0))
        max_req = remaining if max_req is None else min(float(max_req), remaining)

    mode_changed = meta.get("mode_changed")
    if mode_changed is not None and not isinstance(mode_changed, bool):
        raise ChooseError("metadata.mode_changed", "must be true or false")
    call_idx = meta.get("api_call_index")
    if call_idx is not None and (isinstance(call_idx, bool) or not isinstance(call_idx, int) or call_idx < 1):
        raise ChooseError("metadata.api_call_index", "must be an integer >= 1 (1 = first model call of the user turn)")
    mid_turn = bool(call_idx and call_idx > 1)
    # a context reset: the agent compacted its history, so every cache but the fixed prefix is cold. Reported by the
    # client, or inferred when it measured the conversation (prefix_tokens) well below the cache it says it holds. The
    # margin is wide because cached_tokens is the provider's count and prefix_tokens the client's estimate: tokenizers
    # differ by up to a third, while a compaction shrinks the prompt by far more.
    reset = meta.get("context_reset")
    if reset is not None and not isinstance(reset, bool):
        raise ChooseError("metadata.context_reset", "must be true or false")
    for k in ("cached_tokens", "prefix_tokens", "input_tokens"):
        ranker._num(meta.get(k), f"metadata.{k}", 0, 100_000_000)
    reset_inferred = not reset and meta.get("prefix_tokens") is not None and meta.get("cached_tokens") is not None \
        and float(meta["cached_tokens"]) > float(meta["prefix_tokens"]) * RESET_RATIO
    reset = bool(reset) or reset_inferred
    base_gain = ranker._num(opt.get("min_switch_gain"), "options.min_switch_gain", 0, 100)
    mid_gain = ranker._num(opt.get("mid_turn_switch_gain"), "options.mid_turn_switch_gain", 0, 100)
    base = base_gain if base_gain is not None else 2.0
    # mid tool loop the bar is higher (a switch throws away a cache built seconds ago), unless the cache is gone anyway
    gain = (mid_gain if mid_gain is not None else 8.0) if mid_turn and not reset else base
    alts = opt.get("alternatives", 3)
    if isinstance(alts, bool) or not isinstance(alts, int) or not 0 <= alts <= 10:
        raise ChooseError("options.alternatives", "must be an integer from 0 to 10")
    explain = opt.get("explain", True)
    if not isinstance(explain, bool):
        raise ChooseError("options.explain", "must be true or false")
    effort = _effort(opt.get("reasoning_effort"), "options.reasoning_effort") or "auto"
    max_effort = _effort(opt.get("max_reasoning_effort"), "options.max_reasoning_effort")
    if max_effort in ("auto", "off"):
        raise ChooseError("options.max_reasoning_effort", f"must be one of: {', '.join(EFFORTS)}")
    sufficiency = ranker.parse_sufficiency(opt.get("sufficiency"), "options.sufficiency")
    sufficiency = "auto" if sufficiency is None else sufficiency
    min_cx = opt.get("min_complexity")
    if min_cx is not None and min_cx not in COMPLEXITIES:
        raise ChooseError("options.min_complexity", f"must be one of: {', '.join(COMPLEXITIES)}")

    # what the call is made of (metadata.composition, measured by the client), else estimated from the messages
    retry = meta.get("retry")
    if retry is not None and not isinstance(retry, bool):
        raise ChooseError("metadata.retry", "must be true or false")
    background = meta.get("background")
    if background is not None and not isinstance(background, bool):
        raise ChooseError("metadata.background", "must be true or false")
    try:
        pin_request = sessionstate.parse_pin(meta.get("pinned_model"))
    except sessionstate.StateError as e:
        raise ChooseError(e.field, str(e).split(": ", 1)[-1]) from None
    try:
        comp = context_mod.parse(meta.get("composition"))
        last_call = calibration_mod.parse_last_call(meta.get("last_call"))
        last_choice = timetax.parse_last_choice(meta.get("last_choice"))
    except (context_mod.CompositionError, calibration_mod.CalibrationError, timetax.TimingError) as e:
        raise ChooseError(e.field, str(e).split(": ", 1)[-1]) from None
    tools_on_offer = body.get("tools") if isinstance(body.get("tools"), list) else None
    derived = context_mod.derive(body.get("messages") if isinstance(body.get("messages"), list) else None, tools_on_offer,
                                 body.get("prompt") if isinstance(body.get("prompt"), str) else None, meta.get("input_tokens"))
    composition = context_mod.fill(comp, derived, meta.get("input_tokens")) if comp else derived
    growth = (comp or {}).get("added_tokens_avg")
    max_out = meta.get("max_output_tokens")
    exp_out = meta.get("expected_output_tokens")
    filters = {
        "countries": con.get("countries"), "exclude_countries": con.get("exclude_countries"),
        "include_unknown_country": con.get("include_unknown_country"), "open_weights": con.get("open_weights"),
        "vendors": con.get("vendors"), "exclude_vendors": con.get("exclude_vendors"),
        "models": con.get("models"), "exclude_models": con.get("exclude_models"),
        "tools": con.get("require_tools"), "vision": con.get("require_vision"), "reasoning": con.get("reasoning"),
        "min_context": con.get("min_context"), "free": con.get("free"), "max_age_days": con.get("max_age_days"),
        "min_reliability": con.get("min_reliability"), "min_performance": con.get("min_performance"),
    }
    rank_body = {
        "prompt": body.get("prompt"), "messages": _window(body.get("messages")), "task": body.get("task"),
        "tools": body.get("tools"), "response_format": body.get("response_format"),
        "weights": weights, "performance": body.get("performance"),
        "performance_prior": body.get("_performance_prior"),
        "performance_prior_explicit": bool(body.get("_performance_prior")) and (mode_summary or {}).get("selected_by") == "request",
        "sufficiency": sufficiency,
        "filters": {k: v for k, v in filters.items() if v is not None},
        "limits": {k: v for k, v in {"max_cost_per_request": max_req, "max_input_cost": con.get("max_input_cost"),
                                     "max_output_cost": con.get("max_output_cost"),
                                     "max_blended_cost": con.get("max_blended_cost")}.items() if v is not None},
        "current_model": incumbent or default,
        "cache": {k: v for k, v in {"cached_tokens": meta.get("cached_tokens"),
                                    "seconds_since_last_request": meta.get("seconds_since_last_request"),
                                    "expected_turns": opt.get("horizon_turns") or meta.get("expected_turns"),
                                    # growth per call: what the client measured, else estimated (ranker.conversation_plan)
                                    "tokens_per_turn": meta.get("tokens_per_turn") or (growth if growth else None),
                                    "provider": meta.get("cache_provider"),
                                    "model_caches": meta.get("model_caches"),
                                    "context_reset": True if reset else None}.items() if v is not None},
        "min_switch_gain": gain,
        "cost_scale": "anchored", "quality_gate": True,
        "expected_output_tokens": exp_out if exp_out is not None else None,
        "limit": ranker.MAX_LIMIT, "dedupe": True, "explain": explain,
    }
    # token counts from the caller describe the whole request even when it sent a trimmed conversation
    msgs = body.get("messages")
    if meta.get("input_tokens") is not None:
        rank_body["input_tokens"] = meta["input_tokens"]
    if meta.get("prefix_tokens") is not None:
        rank_body["prefix_tokens"] = meta["prefix_tokens"]
    elif isinstance(msgs, list) and msgs:  # measure the full conversation: the triage only sees a clipped window of it
        rank_body["prefix_tokens"] = _prefix_tokens(msgs, body.get("tools"))
        if meta.get("input_tokens") is None:
            rank_body["input_tokens"] = rank_body["prefix_tokens"] + _new_tokens(msgs, body.get("prompt"))
    if max_out is not None and exp_out is None:
        ranker._num(max_out, "metadata.max_output_tokens", 1, 2_000_000)
    rank_body = {k: v for k, v in rank_body.items() if v is not None}
    try:
        req = ranker.parse(rank_body)
    except ranker.RankError as e:
        if e.field.startswith("cache.model_caches"):
            raise ChooseError("metadata." + e.field.split(".", 1)[1], str(e).split(": ", 1)[-1]) from None
        raise
    if max_out is not None and req["expected_output_tokens"] is None:
        req["_max_output_tokens"] = float(max_out)
    req["_context_pressure"] = True
    ctx = {"incumbent": incumbent, "incumbent_provider": norm_provider(inc_provider) if inc_provider else None,
           "default": default, "providers": providers, "alternatives": alts, "explain": explain, "mid_turn": mid_turn,
           "switch_gain": gain, "budget_remaining": remaining, "agent": agent, "profile": profile, "mode": mode_summary,
           "weights_basis": weights_basis, "mode_changed": bool(mode_changed),
           "context_reset": "inferred" if reset_inferred else ("reported" if reset else None),
           "reasoning_effort": effort, "max_reasoning_effort": max_effort, "min_complexity": min_cx,
           "composition": composition, "composition_source": "client" if comp else "estimated",
           "last_call": last_call, "last_choice": last_choice,
           "calibration": None,  # the server fills calibration in (calibration.load)
           "answer_history": None,  # and the session's typical answer (workload.session_before)
           "session_id": meta.get("session_id") if isinstance(meta.get("session_id"), str) else None,
           # session memory (sessionstate.py): what the client says, and what the server fills in before choose()
           "pin_request": pin_request, "retry": bool(retry), "background": background,
           "reported_usage": last_call is not None, "session_state": None}
    return req, ctx


# ── the conversation window the triage reads ────────────────────────────────────────
def _clip_content(c, n):
    if isinstance(c, str):
        return c if len(c) <= n else c[: n // 2] + "\n…\n" + c[-n // 2:]
    if isinstance(c, list):
        out = []
        for p in c:
            if not isinstance(p, dict):
                continue
            if p.get("type") in ("image_url", "image", "input_image"):
                out.append({"type": "image_url"})          # the classifier only needs to know an image is there
            elif isinstance(p.get("text"), str):
                out.append({"type": "text", "text": _clip_content(p["text"], n)})
        return out
    return c


def _window(msgs):
    """System prompt head + the last TRIAGE_MESSAGES messages, each clipped: what the classifier needs, bounded. The
    latest user message (the ask) is always kept, even in a tool loop longer than the window."""
    if not isinstance(msgs, list):
        return msgs
    head = 0
    while head < min(2, len(msgs)) and isinstance(msgs[head], dict) and msgs[head].get("role") in ("system", "developer"):
        head += 1
    start = max(head, len(msgs) - TRIAGE_MESSAGES)
    tail = msgs[start:]
    out = [{**m, "content": _clip_content(m.get("content"), SYSTEM_CHARS)} for m in msgs[:head]]
    if not any(isinstance(m, dict) and m.get("role") == "user" for m in tail):
        # a long tool loop: keep the user's ask, which decides the triage, even when it is older than the tail
        ask = next((m for m in reversed(msgs[head:start]) if isinstance(m, dict) and m.get("role") == "user"), None)
        if ask is not None:
            tail = [ask] + tail
    for m in tail:
        if isinstance(m, dict):
            keep = {k: m[k] for k in ("role", "tool_calls", "function_call", "name") if k in m}
            if "tool_calls" in keep:   # names only: which tools were called says what the work is; arguments never
                keep["tool_calls"] = [{"type": "function", "function": {"name": str(n)[:80]}} if n else {"type": "function"}
                                      for n in (((tc or {}).get("function") or {}).get("name") if isinstance(tc, dict) else None
                                                for tc in (m["tool_calls"] or []))]
            if isinstance(keep.get("function_call"), dict):
                keep["function_call"] = {"name": str(keep["function_call"].get("name") or "")[:80]}
            out.append({**keep, "content": _clip_content(m.get("content"), TRIAGE_CHARS)})
        else:
            out.append(m)
    return out


def _prefix_tokens(msgs, tools):
    k = ranker.new_from(msgs)
    n = sum(ranker._msg_tokens(m) for m in msgs[:k] if isinstance(m, dict))
    return n + (triage_mod.estimate_tokens(json.dumps(tools)) if tools else 0)


def _new_tokens(msgs, prompt):
    k = ranker.new_from(msgs)
    return sum(ranker._msg_tokens(m) for m in msgs[k:] if isinstance(m, dict)) + triage_mod.estimate_tokens(prompt or "")


def _tool_digest(tools):
    """Tool names and short descriptions: enough signal for the classifier, a fraction of the schema size."""
    out = []
    for t in tools or []:
        f = t.get("function", t) if isinstance(t, dict) else {}
        out.append(f"{f.get('name', '')}: {str(f.get('description', ''))[:TOOL_CHARS]}")
    return out


def classify(req):
    """Ask-first triage (triage.classify_call), cached by the content of the window it reads (agents resend the same
    turn many times in a tool loop)."""
    key = hashlib.sha1(json.dumps([req["prompt"], req["messages"], req["task"], _tool_digest(req["tools"]),
                                   bool(req["response_format"])], sort_keys=True, default=str).encode()).hexdigest()
    with _lock:
        hit = _triage_cache.get(key)
        if hit is not None:
            _triage_cache.move_to_end(key)
            return hit, True
    tri = triage_mod.classify_call(req["prompt"], req["messages"], req["task"], req["tools"], req["response_format"])
    with _lock:
        _triage_cache[key] = tri
        while len(_triage_cache) > TRIAGE_CACHE:
            _triage_cache.popitem(last=False)
    return tri, False


# ── the market slice the agent can call ─────────────────────────────────────────────
def provider_view(snap, providers):
    """snap with only the offers sold through `providers` (cheap: prices are not re-blended, picks not re-scored).
    None = every provider; [] = none (a mode's and the request's providers have nothing in common)."""
    if providers is None:
        return snap
    key = (id(snap), snap.get("generated_at"), tuple(providers))
    with _lock:
        hit = _view_cache.get(key)
        if hit is not None:
            return hit
    keep = set(providers)
    models = []
    for m in snap["models"]:
        chan = {k: [c for c in v if c.get("via") in keep] for k, v in (m["cost"].get("channels") or {}).items()}
        chan = {k: v for k, v in chan.items() if v}
        if chan:
            models.append({**m, "cost": {**m["cost"], "channels": chan}})
    view = {**snap, "models": models}
    with _lock:
        _view_cache[key] = view
        while len(_view_cache) > VIEW_CACHE:
            _view_cache.popitem(last=False)
    return view


def request_model(model_id, via):
    """The id to put in the request body for this provider: market ids on aggregators, best-effort native ids at labs."""
    if via in AGGREGATORS or "/" not in model_id:
        return model_id
    return model_id.split("/", 1)[1].split(":")[0]


# ── reasoning level ─────────────────────────────────────────────────────────────────
_index_cache = {}


def _model_index(snap):
    key = (id(snap), snap.get("generated_at"))
    with _lock:
        idx = _index_cache.get(key)
        if idx is None:
            _index_cache.clear()
            idx = _index_cache[key] = {m["id"]: m for m in snap["models"]}
    return idx


def auto_effort(tri, mid_turn):
    """The reasoning level this request needs: complexity first, raised for reasoning/maths, lowered for chit-chat
    and inside a tool loop (digesting a tool result rarely needs deep thought). Returns (level, [why])."""
    lvl = {"low": 1, "medium": 2, "high": 3}[tri["complexity"]]
    why = [f"{tri['complexity']} complexity"]
    top = tri["task_types"][0]["type"] if tri.get("task_types") else None
    d = tri.get("dimensions") or {}
    if d.get("reasoning", 0) + d.get("math", 0) >= 0.5 or top in ("math", "logic"):
        lvl += 1
        why.append("reasoning- or maths-heavy")
    elif tri["complexity"] == "low" and top in ("conversation", "extraction", "translation", "summarization"):
        lvl -= 1
        why.append("simple conversational task")
    if mid_turn and tri["complexity"] != "high" and lvl > 1:
        lvl -= 1
        why.append("inside a tool loop")
    return EFFORTS[max(0, min(3, lvl))], why


def _nearest(effort, levels):
    i = EFFORTS.index(effort)
    return min(levels, key=lambda lv: (abs(EFFORTS.index(lv) - i), -EFFORTS.index(lv)))


def reasoning_parameters(via, effort):
    """Where the level goes in the provider's request body."""
    if via in ("openai", "xai", "google"):
        return {"reasoning_effort": effort}
    if via == "anthropic":
        return {"thinking": {"type": "enabled", "budget_tokens": THINKING_BUDGET[effort]}}
    return {"reasoning": {"effort": effort}}  # OpenRouter, Nous Portal and most OpenAI-compatible routers


def recommend_reasoning(model, via, tri, ctx, answer_tokens, out_price, decided=None):
    """The reasoning level for `model` bought through `via`, with its estimated thinking tokens and cost.
    `decided` reuses an effort already chosen for another model (so baselines are priced at the same level)."""
    if not model or not model.get("reasoning"):
        return {"supported": False, "effort": None, "reason": "This model has no adjustable reasoning."}
    pref, levels = ctx["reasoning_effort"], PROVIDER_EFFORTS.get(via, DEFAULT_EFFORTS)
    if pref == "off":
        return {"supported": True, "effort": None, "levels": list(levels), "source": "off",
                "reason": "Reasoning recommendations are off for this request; the provider default applies."}
    if decided:
        effort, why, source = decided["effort_requested"], [], decided["source"]
    elif pref == "auto":
        (effort, why), source = auto_effort(tri, ctx["mid_turn"]), "auto"
    else:
        effort, why, source = pref, ["set by the request"], "request"
    requested = effort
    if ctx["max_reasoning_effort"] and EFFORTS.index(effort) > EFFORTS.index(ctx["max_reasoning_effort"]):
        effort = ctx["max_reasoning_effort"]
        why.append(f"capped at {effort}")
    fitted = _nearest(effort, levels)
    if fitted != effort:
        why.append(f"{via} offers {', '.join(levels)}")
    base = thinking_tokens(fitted, tri, answer_tokens)
    factor, n = calibration_mod.reasoning_factor(ctx.get("calibration"), (model or {}).get("id"))
    tokens = int(min(THINKING_CAP, round(base * factor)))
    usd = round(tokens * out_price / 1e6, 6) if out_price is not None else None
    return {"supported": True, "effort": fitted, "effort_requested": requested, "levels": list(levels), "source": source,
            "reason": "; ".join(why), "expected_tokens": tokens, "expected_tokens_base": base,
            "calibration": {"factor": factor, "observations": n}, "expected_usd": usd,
            "parameters": reasoning_parameters(via, fitted)}


def thinking_tokens(level, tri, answer_tokens):
    """The base estimate of thinking tokens per call at a reasoning level, before the model's own ratio."""
    top = tri["task_types"][0]["type"] if tri.get("task_types") else None
    hard = 0.6 + 0.8 * min(1.0, max(0.0, tri.get("complexity_score") or 0.0))
    return int(min(THINKING_CAP, round(THINKING_BASE[level] * THINKING_TASK.get(top, 1.0) * hard
                                       + THINKING_PER_ANSWER_TOKEN * (answer_tokens or 0))))


def thinking_estimator(tri, ctx, answer_tokens):
    """f(model, channel) -> reasoning tokens per turn, for the ranker: the level recommend_reasoning would pick for that
    model and provider, so thinking counts in cost caps, cost and speed scores, and the stay/switch comparison."""
    if ctx["reasoning_effort"] == "off":
        return None
    memo = {}

    def think(m, c):
        if not m.get("reasoning"):
            return 0
        via = c.get("via")
        if via not in memo:
            r = recommend_reasoning({"reasoning": True}, via, tri, ctx, answer_tokens, None)
            memo[via] = r.get("expected_tokens_base") or 0
        factor, _ = calibration_mod.reasoning_factor(ctx.get("calibration"), m.get("id"))
        return int(min(THINKING_CAP, round(memo[via] * factor)))
    return think


# ── the decision ────────────────────────────────────────────────────────────────────
def _pct(saved, base):
    return round(100 * saved / base, 1) if base and base > 0 else None


def _savings(base_req, base_h, req_usd, h_usd):
    if base_req is None:
        return None
    return {"request_usd": round(base_req - req_usd, 6), "horizon_usd": round(base_h - h_usd, 6),
            "percent": _pct(base_h - h_usd, base_h)}


def _cost(item):
    c = item["cost"]
    bd = {**c["breakdown"], "reasoning": c["breakdown"].get("reasoning", 0.0)}
    return {"expected_request_usd": c["estimated_request_usd"], "expected_horizon_usd": c["horizon_usd"],
            "horizon_turns": c["horizon_turns"], "tokens": c["tokens"], "breakdown": bd,
            "reasoning_usd": bd["reasoning"], "prices_per_m": c["prices_per_m"],
            "tokenizer_factor": c.get("tokenizer_factor", 1.0)}


def _fit(out, chosen, ctx):
    """The response's `fit` block: mode fit, request fit and sufficiency, for the chosen model."""
    f, s = out["fit"], out["fit"]["sufficiency"]
    perf = (chosen or {}).get("performance", {}).get("score") if chosen else None
    suff = {"mode": s["mode"], "strictness": s["strictness"], "required_share": s["required_share"], "target": s["target"],
            "chosen_performance": perf, "meets_target": None if s["target"] is None or perf is None else perf >= s["target"],
            "best_performance": s["best_performance"], "best_performance_model": s["best_performance_model"],
            "savings_vs_best_usd": None, "horizon_savings_vs_best_usd": None}
    if chosen and s["best_request_usd"] is not None:
        suff["savings_vs_best_usd"] = round(s["best_request_usd"] - chosen["cost"]["estimated_request_usd"], 6)
        suff["horizon_savings_vs_best_usd"] = round(s["best_horizon_usd"] - chosen["cost"]["horizon_usd"], 6)
    return {"mode_mix": f["prior_mix"], "request_mix": f["request_mix"], "request_weight": f["request_weight"],
            "divergence": f["divergence"], "blended_mix": f["blended_mix"], "mix_basis": f["mix_basis"],
            "weights_basis": ctx.get("weights_basis", "auto"), "sufficiency": suff}


def switching_view(sw, decision):
    """The stay/switch comparison against the current model, in dollars (ranker._ledger), or None without one."""
    if not sw or not sw.get("ledger"):
        return None
    return {"recommendation": sw["recommendation"], "decision": decision, "best_alternative": sw.get("best_alternative"),
            "score_gain": sw.get("score_gain"), "threshold": sw.get("min_switch_gain"), "ledger": sw["ledger"],
            "breakeven_turn": sw.get("breakeven_turn"), "cheaper_equivalent": sw.get("cheaper_equivalent"),
            "cache": sw.get("cache")}


def _gap_parts(a, b):
    """What a's score has over b's, by factor, in weighted points: {quality: -3.2, cost: +6.1, ...}."""
    ca, cb = a.get("contributions") or {}, b.get("contributions") or {}
    parts = {ranker.FACTOR_LABELS.get(k, k): round(ca.get(k, 0.0) - cb.get(k, 0.0), 2) for k in {**ca, **cb}}
    return {k: v for k, v in parts.items() if abs(v) >= 0.05}


def _terms(parts):
    shown = sorted(((k, v) for k, v in parts.items() if abs(v) >= 0.05), key=lambda kv: -abs(kv[1]))
    return ", ".join(f"{k} {v:+.1f}" for k, v in shown) or "no difference"


def _quality_clause(q):
    """'Quality 72.8 vs the 77.1 this ask needs (floor 57.5).' from the calculation's quality block."""
    if q.get("chosen") is None:
        return ""
    s = f" Quality {q['chosen']:.1f}"
    if q.get("target") is not None:
        s += f" vs the {q['target']:.1f} this ask needs" + (" (met)" if q.get("meets_target") else " (below it)")
    if q.get("floor") is not None:
        s += f"; floor {q['floor']:.1f}"
    return s + "."


def calculation_view(decision, chosen, cur, results, sw, out, ctx, fit, inc_id, excluded_reason, forced=None, pin=None):
    """The conclusions of the calculation behind a decision, for every decision type: a plain-words conclusion,
    the models compared (score and its weighted parts), the weights and quality bar that were applied, and what the
    filters removed. The stay/switch dollars are in `switching.ledger`; this block says what they came to."""
    weights = {k: v for k, v in (out.get("weights") or {}).items() if v}
    suff = (fit or {}).get("sufficiency") or {}
    quality = {"target": suff.get("target"), "required_share": suff.get("required_share"),
               "floor": out["assumptions"].get("auto_quality_floor"), "chosen": suff.get("chosen_performance"),
               "meets_target": suff.get("meets_target"), "best": suff.get("best_performance"),
               "best_model": suff.get("best_performance_model")}
    filters = {"candidates": out["candidates"], "excluded": out["excluded"]}
    ranking, seen = [], set()

    def add(r, role):
        if r is None or r["model"] in seen:
            return
        seen.add(r["model"])
        c = r["cost"]
        ranking.append({"model": r["model"], "role": role, "rank": r["rank"], "score": r["score"],
                        "quality": r["performance"]["score"], "meets_target": r["performance"].get("meets_target"),
                        "call_usd": c["estimated_request_usd"], "horizon_usd": c["horizon_usd"],
                        "cost_basis": c.get("basis"), "vs_stay": c.get("vs_stay"), "speed": r["factors"].get("latency"),
                        "parts": {ranker.FACTOR_LABELS.get(k, k): v for k, v in (r.get("contributions") or {}).items()}})
    add(chosen, "stay" if decision == "stay" else "chosen")
    add(cur, "incumbent")
    for r in results:
        if len(ranking) >= 4:
            break
        add(r, "alternative")
    ledger = (sw or {}).get("ledger")
    margin = None
    if chosen is not None and forced is None and decision in ("choose", "switch") and not (ledger and cur is not None):
        rival = next((r for r in results if r["model"] != chosen["model"] and (cur is None or r["model"] != cur["model"])), None)
        if rival is not None:
            margin = {"over": rival["model"], "points": round(chosen["score"] - rival["score"], 2),
                      "parts": _gap_parts(chosen, rival)}
    mid = f" (Mid tool loop: switch bar raised to {ctx['switch_gain']:g} points.)" if ctx.get("mid_turn") and not ctx.get("context_reset") and decision == "switch" and cur is not None else ""
    if decision == "none":
        ex = ", ".join(f"{k} {v}" for k, v in list(out["excluded"].items())[:4])
        conclusion = "No model passes the constraints" + (f" ({ex})" if ex else "") + ". Keep the current model."
    elif pin is not None:
        usd = ranker._usd(chosen["cost"]["estimated_request_usd"])
        own = ""
        if pin.get("chooser_pick") and pin["chooser_pick"] != chosen["model"]:
            own = (f" Left to itself the Chooser would pick {pin['chooser_pick']} at "
                   f"{ranker._usd(pin['chooser_pick_usd'])}; a pin is the user's call, so it is not second-guessed.")
        verb = "Stay on" if decision == "stay" else "Use"
        conclusion = f"{verb} {chosen['model']}: this session is pinned to it. Expected cost {usd} for this call." + own
    elif forced is not None:
        name = ctx["mode"]["name"]
        usd = ranker._usd(chosen["cost"]["estimated_request_usd"])
        if decision == "stay":
            conclusion = f"Stay on {chosen['model']}: the mode changed to {name} and this is already its default model."
        else:
            left = ""
            if cur is None and inc_id:
                left = (f"{inc_id} is not in today's market data. " if excluded_reason == "unknown_model"
                        else f"{inc_id} fails this request's constraints ({excluded_reason}). ")
            vs = ""
            if cur is not None:
                was = ranker._usd(cur["cost"]["estimated_request_usd"])
                vs = f" {cur['model']} scored {cur['score']:.1f} and would cost {was}."
            math = ""
            if ledger and cur is not None and ledger["switch"]["model"] == chosen["model"] and (sw or {}).get("recommendation") == "stay":
                net, sc = ledger["net_usd"], ledger["score"]
                math = (f" The usual math alone would have stayed: switching {'saves' if net >= 0 else 'costs'} {ranker._usd(abs(net))}"
                        f"{'' if net >= 0 else ' more'} per call, {sc['total']:+.1f} against the {sc['threshold']:g} a switch needs.")
            conclusion = (f"{left}Switched to {chosen['model']}: the mode changed to {name} and this is its default model "
                          f"(score {chosen['score']:.1f}, rank {chosen['rank']} of {len(results)}). Expected cost {usd} for this call."
                          + vs + math)
        conclusion += _quality_clause(quality)
    elif decision in ("stay", "switch") and ledger and cur is not None:
        L, sc = ledger, ledger["score"]
        alt, net = L["switch"]["model"], L["net_usd"]
        how = "one call there and back" if L["basis"] == "hop" else "the session moves"
        verb = "saves" if net >= 0 else "costs"
        more = "" if net >= 0 else " more"
        if decision == "stay":
            money = f"switching to {alt} would {verb[:-1]} {ranker._usd(abs(net))}{more} per call ({how})"
            lead = f"Stay on {cur['model']}"
        else:
            money = f"it {verb} {ranker._usd(abs(net))}{more} per call ({how})"
            lead = f"Switch to {alt}"
        conclusion = (f"{lead}: {money}; weighted by the mode, {_terms({k: v for k, v in sc.items() if k not in ('total', 'threshold')})} "
                      f"= {sc['total']:+.1f} against the {sc['threshold']:g} a switch needs." + _quality_clause(
                          {**quality, "chosen": L["quality"]["alternative"] if decision == "switch" else L["quality"]["current"],
                           "meets_target": L["quality"]["alternative_meets_target"] if decision == "switch" else (
                               None if quality["target"] is None or L["quality"]["current"] is None
                               else L["quality"]["current"] >= quality["target"])}) + mid)
    elif decision == "stay":
        conclusion = f"Stay on {inc_id}: no other model passes the constraints." + _quality_clause(quality)
    else:
        left = ""
        if decision == "switch" and cur is None:
            left = (f"Left {inc_id}: it is not in today's market data. " if excluded_reason == "unknown_model"
                    else f"Left {inc_id}: it fails this request's constraints ({excluded_reason}). ")
        if margin:
            conclusion = (f"{left}Chose {chosen['model']}: score {chosen['score']:.1f}, {margin['points']:.1f} ahead of "
                          f"{margin['over']} ({chosen['score'] - margin['points']:.1f}): {_terms(margin['parts'])}.")
        else:
            conclusion = f"{left}Chose {chosen['model']}: score {chosen['score']:.1f}, the only model that passes the constraints."
        conclusion += _quality_clause(quality) + (f" Expected cost {ranker._usd(chosen['cost']['estimated_request_usd'])} for this call." if chosen else "")
    return {"decision": decision, "conclusion": conclusion, "ranking": ranking, "margin": margin,
            "weights": {"basis": (fit or {}).get("weights_basis"), **weights}, "quality": quality, "filters": filters}


def triage_view(tri, cached=False):
    """The triage, as the response and the Chooser log show it: what was read (the ask, how much the conversation
    counted and why), what the classifier concluded, and what drove the complexity."""
    scope = tri.get("scope") or {"mode": "whole_request", "context_weight": None, "dependence": None, "reasons": []}
    return {"scope": scope, "task_types": tri["task_types"], "confidence": tri["confidence"],
            "category": tri["category"], "complexity": tri["complexity"], "complexity_score": tri.get("complexity_score"),
            "complexity_drivers": tri.get("complexity_drivers"), "signals": tri.get("signals", []), "needs": tri["needs"],
            "dimensions": tri["dimensions"], "language": tri["language"]["code"],
            "suggested_output_tokens": tri["suggested_output_tokens"], "cached": cached}


FILTER_NAMES = {"tools": "require_tools", "vision": "require_vision"}  # ranker filter -> request constraint


def applied_constraints(req):
    """The constraints this decision enforced, after the mode merge, in the request's own names: what reached the ranker,
    so a log shows whether a constraint arrived (an allow list the client dropped is absent here, not just unmet)."""
    out = {FILTER_NAMES.get(k, k): v for k, v in req["filters"].items() if v not in (None, False, [])}
    out.update({k: v for k, v in req["limits"].items() if v is not None})
    return dict(sorted(out.items()))


def mode_default_pick(ctx, results):
    """The user has just switched modes (`metadata.mode_changed`): the mode's default model as a ranked result, when it
    passes this request's constraints. Returns (result or None, why not or None); (None, None) when the call does not
    carry the flag or no mode applies."""
    mode = ctx.get("mode") or {}
    if not ctx.get("mode_changed") or not mode.get("name"):
        return None, None
    dm = ((mode.get("default_model") or {}).get("model") or "").lower()
    if not dm:
        return None, f"{mode['name']} has no default model"
    hit = next((r for r in results if r["model"].lower() == dm), None)
    if hit is None:
        return None, f"{mode['name']}'s default model {dm} does not pass this request's constraints"
    return hit, None


def _at_least(tri, level):
    """The triage with its complexity raised to `options.min_complexity` (the caller knows the work is hard)."""
    if not level or COMPLEXITIES.index(tri["complexity"]) >= COMPLEXITIES.index(level):
        return tri
    floor = {"medium": triage_mod.CX_LEVELS[0], "high": triage_mod.CX_LEVELS[1]}[level]
    return {**tri, "complexity": level, "complexity_score": max(tri["complexity_score"], floor),
            "complexity_drivers": {**tri["complexity_drivers"], "min_complexity": level},
            "suggested_output_tokens": max(tri["suggested_output_tokens"], ANSWER_TOKENS[level])}


# An agent's own bookkeeping turns (Hermes reviews each conversation to update its skills and memory): nobody waits on
# them and they need no premium model, yet their long, instruction-heavy prompts triage as hard agentic work. In
# Dec 2026 they were 11% of calls and 13 of them were moved to a $3/M model at $0.30-0.52 a call.
BACKGROUND_ASKS = ("review the conversation above and",)
BACKGROUND_TOPICS = ("skill", "memory", "memories")
BACKGROUND_MAX_EFFORT = "low"
# Leaving an incumbent that fails the constraints (or is not in the market) lands on the mode's own default model unless
# another model beats it by this many points for this ask: the same bar a switch needs inside a tool loop.
DEFAULT_LANDING_GAIN = 8.0


def background_call(req, ctx):
    """(True, source) when this call is the agent's own housekeeping: the client says so (`metadata.background`), or the
    latest user message is one of the agent's self-review prompts. (False, None) otherwise."""
    if ctx.get("background") is not None:
        return bool(ctx["background"]), "client"
    for m in reversed(req.get("messages") or []):
        if isinstance(m, dict) and m.get("role") == "user":
            text, _ = triage_mod._content_text(m.get("content"))
            head = " ".join(str(text or "").lower().split())[:240]
            if head.startswith(BACKGROUND_ASKS) and any(t in head for t in BACKGROUND_TOPICS):
                return True, "ask"
            return False, None
    return False, None


def _at_most(tri, level):
    """The triage with its complexity lowered to at most `level` (housekeeping is never hard)."""
    if COMPLEXITIES.index(tri["complexity"]) <= COMPLEXITIES.index(level):
        return tri
    cap = {"low": triage_mod.CX_LEVELS[0], "medium": triage_mod.CX_LEVELS[1]}[level] - 0.01
    return {**tri, "complexity": level, "complexity_score": min(tri["complexity_score"], cap),
            "complexity_drivers": {**tri["complexity_drivers"], "max_complexity": level},
            "suggested_output_tokens": min(tri["suggested_output_tokens"], ANSWER_TOKENS[level])}


def _call_usd(r):
    return r["cost"]["estimated_request_usd"] or 0.0


def default_landing(ctx, results):
    """The mode's default model as a ranked result when the incumbent has to be left and no model beats the default by
    DEFAULT_LANDING_GAIN points; None otherwise. The default is the workspace's own considered choice: the Chooser leaves
    it only for a clear gain, never for a near tie read off a noisy triage."""
    dm = (((ctx.get("mode") or {}).get("default_model") or {}).get("model") or ctx.get("default") or "").lower()
    if not dm or not results:
        return None
    hit = next((r for r in results if r["model"].lower() == dm), None)
    if hit is None or (results[0]["score"] or 0) - (hit["score"] or 0) >= DEFAULT_LANDING_GAIN:
        return None
    return hit


def _pinned(ctx):
    """(model, source) the session is pinned to, or (None, None): the session memory's pin, else the request's own."""
    st = ctx.get("session_state") or {}
    if st.get("pinned_model"):
        return st["pinned_model"], st.get("pin_source") or "session"
    pin = ctx.get("pin_request")
    return (pin.lower(), "client") if isinstance(pin, str) else (None, None)


def _pin_rank(view, req, tri, pin):
    """Rank the pinned model alone: the user's choice overrides the mode's price limit, quality bar and the constraints
    on which models are allowed; the providers the agent can call and what the request needs (tools, vision, the
    window) still apply, because a model that cannot serve the call is no choice."""
    filters = {**{k: None for k in req["filters"]}, "models": [pin], "min_context": req["filters"].get("min_context")}
    preq = {**req, "filters": filters, "limits": {k: None for k in req["limits"]}, "quality_gate": False, "_avoid": None,
            "_keep_unscored": True}
    return ranker.rank(view, preq, tri)


def choose(snapshot, req, ctx):
    t0 = time.perf_counter()
    view = provider_view(snapshot, ctx["providers"])
    tri, cached = classify(req)
    tri = _at_least(tri, ctx.get("min_complexity"))
    background, background_source = background_call(req, ctx)
    if background:  # housekeeping: medium at most, light reasoning, and (below) never moved to a dearer model
        tri = _at_most(tri, "medium")
        cap = ctx.get("max_reasoning_effort")
        if cap is None or EFFORTS.index(cap) > EFFORTS.index(BACKGROUND_MAX_EFFORT):
            ctx = {**ctx, "max_reasoning_effort": BACKGROUND_MAX_EFFORT}
    state = ctx.get("session_state") or {}
    avoid = sorted(state.get("avoid") or {})
    # the answer's length: the caller's figure, else the triage's suggestion refined by what this workspace's answers
    # at that complexity and this session's own answers have measured (workload.answer_estimate)
    if req["expected_output_tokens"] is None:
        n, output_est = workload_mod.answer_estimate(tri["suggested_output_tokens"], tri["complexity"],
                                                     ctx.get("calibration"), ctx.get("answer_history"))
        tri = {**tri, "suggested_output_tokens": n}
        if req.get("_max_output_tokens") and n > req["_max_output_tokens"]:
            tri["suggested_output_tokens"] = int(req["_max_output_tokens"])
            output_est = {**output_est, "tokens": tri["suggested_output_tokens"], "capped_by_max_output_tokens": True}
    else:
        output_est = {"tokens": int(req["expected_output_tokens"]), "basis": "client"}
    answer_tokens = int(req["expected_output_tokens"] or tri["suggested_output_tokens"])
    req = {**req, "_think": thinking_estimator(tri, ctx, answer_tokens), "_calibration": ctx.get("calibration"),
           "_avoid": avoid or None}
    out = ranker.rank(view, req, tri)
    avoid_note = None
    if avoid and not out["results"]:   # every model that fits just failed: a failing model beats none
        out = ranker.rank(view, {**req, "_avoid": None}, tri)
        avoid_note = "every model that fits failed recently, so recent failures were ignored"
    pin, pin_source = _pinned(ctx)
    pin_info, auto_out = None, out
    if pin:
        pout = _pin_rank(view, req, tri, pin)
        auto = out["results"][0] if out["results"] else None
        if pout["results"]:
            p = pout["results"][0]
            pin_info = {"model": p["model"], "source": pin_source, "applied": True, "note": None,
                        "chooser_pick": auto["model"] if auto else None,
                        "chooser_pick_usd": auto["cost"]["estimated_request_usd"] if auto else None,
                        "pinned_usd": p["cost"]["estimated_request_usd"]}
            out = pout
        else:
            pin_info = {"model": pin, "source": pin_source, "applied": False, "chooser_pick": auto["model"] if auto else None,
                        "note": f"{pin} cannot serve this call through the allowed providers "
                                f"({', '.join(list(pout['excluded'])[:3]) or 'not in the market'}); chose by the usual rules"}
    # long context from the measured prompt, not from the clipped window the triage read
    in_tok = out["assumptions"]["input_tokens"]
    tri = {**tri, "needs": {**tri["needs"], "long_context": in_tok > 32_000}}
    results, sw, cur = out["results"], out["switching"], out["current"]
    if out is not auto_out and cur is None:  # pinned away from the incumbent: judge the incumbent as the usual rules do
        sw, cur = auto_out["switching"], auto_out["current"]
    inc_id = req["current_model"]
    top_task = tri["task_types"][0] if tri["task_types"] else {}
    scope = tri.get("scope") or {}
    task = {"category": tri["category"], "task_type": top_task.get("type"), "label": top_task.get("label"),
            "confidence": tri["confidence"], "complexity": tri["complexity"], "language": tri["language"]["code"],
            "needs": tri["needs"], "dimensions": tri["dimensions"],
            "dependence": scope.get("dependence"), "context_weight": scope.get("context_weight")}

    # the incumbent, priced whether or not it passes the constraints (its cost is the baseline for savings)
    inc_quote = None
    if inc_id:
        inc_quote = {"model": cur["model"], "estimated_request_usd": cur["cost"]["estimated_request_usd"],
                     "horizon_usd": cur["cost"]["horizon_usd"], "via": cur["cost"]["via"],
                     "prices_per_m": cur["cost"]["prices_per_m"],
                     "cached_tokens": cur["cache"]["cached_tokens"]} if cur else \
            ranker.quote(view, req, tri, inc_id, warm=True) or ranker.quote(snapshot, req, tri, inc_id, warm=True)
    excluded_reason = (sw or {}).get("excluded_reason") if inc_id and not cur else None
    if inc_id and inc_quote is None:
        excluded_reason = "unknown_model"

    forced, forced_note = (None, None) if pin_info and pin_info["applied"] else mode_default_pick(ctx, results)
    pinned = results[0] if pin_info and pin_info["applied"] else None
    landing = None
    if not results:
        decision, chosen = "none", None
        if ctx["providers"] == []:
            reason = "The mode's providers and the request's providers have none in common. Keep the current model."
        else:
            reason = ("No model passes the constraints for this request (" +
                      ", ".join(f"{k}: {v}" for k, v in list(out["excluded"].items())[:4]) + "). Keep the current model.")
    elif pinned is not None:
        chosen = forced = pinned
        how = {"client": "the agent asked for", "default_changed": "the user switched this session to"}.get(
            pin_info["source"], "this session is pinned to")
        alt = ""
        if pin_info["chooser_pick"] and pin_info["chooser_pick"] != chosen["model"]:
            alt = (f" (the Chooser's own pick would be {pin_info['chooser_pick']}"
                   f" at ${pin_info['chooser_pick_usd']:.4f} vs ${pin_info['pinned_usd']:.4f})")
        if cur is not None and cur["model"] == chosen["model"]:
            decision = "stay"
        else:
            decision = "choose" if not inc_id else "switch"
        reason = f"Pinned: {how} {chosen['model']}; the Chooser keeps it{alt}."
    elif forced is not None:
        chosen, name = forced, ctx["mode"]["name"]
        if not inc_id:
            decision, reason = "choose", f"Mode {name}: starting on its default model {chosen['model']}."
        elif cur is not None and chosen["model"] == cur["model"]:
            decision, reason = "stay", f"Mode changed to {name}: already on its default model {chosen['model']}."
        else:
            decision, reason = "switch", f"Mode changed to {name}: switching to its default model {chosen['model']}."
    elif not inc_id:
        decision, chosen = "choose", results[0]
        reason = f"Best fit for this {task['label'] or task['category']} request."
    elif cur is None:
        decision, chosen = "switch", results[0]
        why = {"unknown_model": "is not in today's market data",
               "recent_failure": "failed on its last call in this session"}.get(excluded_reason,
                                                                      f"does not pass this request's constraints ({excluded_reason})")
        landing = default_landing(ctx, results)
        if landing is not None and landing["model"] != chosen["model"]:
            chosen = landing
            reason = (f"The current model {why}; switching to the mode's default model {chosen['model']} "
                      f"(no model beats it by {DEFAULT_LANDING_GAIN:g} points for this ask).")
        else:
            reason = f"The current model {why}; switching to the best fit."
    elif sw and sw.get("recommendation") == "switch" and background and \
            _call_usd(next(r for r in results if not r["is_current"])) > _call_usd(cur):
        decision, chosen = "stay", cur
        reason = ("Housekeeping call (the agent reviewing its own skills or memory): it stays on the current model "
                  "rather than moving to a dearer one.")
    elif sw and sw.get("recommendation") == "switch":
        decision = "switch"
        chosen = next(r for r in results if not r["is_current"])
        reason = sw["reason"]
    else:
        decision, chosen = "stay", cur
        reason = (sw or {}).get("reason") or "The current model is the best fit."
    if ctx["mid_turn"] and not ctx.get("context_reset") and decision == "switch" and cur is not None and forced is None:
        reason += f" (Mid tool loop: switch bar raised to {ctx['switch_gain']:g} points.)"
    if (sw or {}).get("escalated") and decision == "switch" and forced is None and cur is not None:
        reason += f" (The last answer did not work: moving up to a better model needs only {sw['min_switch_gain']:g} points.)"
    if ctx.get("context_reset") and inc_id and decision in ("stay", "switch"):
        how = "the cached size exceeds the conversation" if ctx["context_reset"] == "inferred" else "reported by the agent"
        reason += f" (Context was compacted, {how}: earlier caches are cold, so moving costs little.)"
    if forced_note and decision != "none":
        reason += f" (Mode changed, but {forced_note}; chose by the usual rules.)"
    if pin_info and not pin_info["applied"] and decision != "none":
        reason += f" (Pinned to {pin_info['model']}, but {pin_info['note']}.)"
    if avoid and decision != "none" and not avoid_note:
        reason += f" (Skipped after a failed call: {', '.join(avoid)}.)"
    if avoid_note and decision != "none":
        reason += f" ({avoid_note[0].upper()}{avoid_note[1:]}.)"

    resp = {"object": "model.choice", "id": "cho_" + secrets.token_hex(8), "decision": decision,
            "model": chosen["model"] if chosen else (inc_id or None),
            "name": chosen["name"] if chosen else None,
            "provider": chosen["cost"]["via"] if chosen else ctx["incumbent_provider"],
            "upstream": chosen["cost"]["provider"] if chosen else None,
            "request_model": request_model(chosen["model"], chosen["cost"]["via"]) if chosen else None,
            "score": chosen["score"] if chosen else None,
            "task": task, "reason": reason}
    idx = _model_index(snapshot)
    reasoning = None
    if chosen:  # costs come from the ranker with the thinking tokens already priced in
        resp["cost"] = _cost(chosen)
        reasoning = recommend_reasoning(idx.get(chosen["model"]), chosen["cost"]["via"], tri, ctx, answer_tokens,
                                        (chosen["cost"]["prices_per_m"] or {}).get("output"))
        if reasoning.get("expected_tokens") is not None:
            reasoning["expected_usd"] = resp["cost"]["reasoning_usd"]
        req_usd, h_usd = resp["cost"]["expected_request_usd"], resp["cost"]["expected_horizon_usd"]
    else:
        req_usd = h_usd = None
    resp["reasoning"] = reasoning

    def baseline(q, model_id):
        """A quote for the incumbent or the default, priced (by the ranker) at the level the same rules give it."""
        if not q:
            return None, None, None
        r = recommend_reasoning(idx.get(model_id), q["via"], tri, ctx, answer_tokens, (q["prices_per_m"] or {}).get("output"))
        return q["estimated_request_usd"], q["horizon_usd"], r
    inc_req, inc_h, inc_r = baseline(inc_quote, inc_id)
    fit = out["fit"]
    cover = fit["prior_mix"] if fit.get("mix_basis") == "blend" else None

    def perf(model_id):
        """Benchmark performance of a baseline model on this request's mix (same scale as the chosen model's)."""
        return ranker.performance_of(snapshot, model_id, fit["blended_mix"], cover)
    if inc_id:
        resp["incumbent"] = {"model": inc_id, "eligible": cur is not None, "excluded_reason": excluded_reason,
                             "score": cur["score"] if cur else None,
                             "performance": cur["performance"]["score"] if cur else perf(inc_id),
                             "expected_request_usd": inc_req, "expected_horizon_usd": inc_h,
                             "reasoning_effort": (inc_r or {}).get("effort"),
                             "provider": inc_quote["via"] if inc_quote else None,
                             "prices_per_m": inc_quote["prices_per_m"] if inc_quote else None,
                             "cache": {"warm": bool(sw and sw["cache"]["warm"]), "cached_tokens": sw["cache"]["cached_tokens"] if sw else 0,
                                       "expires_in_seconds": sw["cache"]["expires_in_seconds"] if sw else 0}}
    savings = {"vs_incumbent": None, "vs_default": None, "switching_cost_usd": 0.0, "breakeven_turn": None}
    if chosen and inc_quote:
        savings["vs_incumbent"] = _savings(inc_req, inc_h, req_usd, h_usd)
    about_chosen = forced is None or (sw or {}).get("best_alternative") == chosen["model"]   # the ledger prices the best alternative
    if decision == "switch" and sw and cur is not None and about_chosen:
        savings["switching_cost_usd"] = sw.get("switching_cost_usd", 0.0)
        savings["breakeven_turn"] = sw.get("breakeven_turn")
    default = ctx["default"]
    if chosen and default:
        if default == inc_id and inc_quote:
            dq = inc_quote
        else:  # priced as if it had served the session all along: its prompt cache would be warm too
            dq = ranker.quote(view, req, tri, default, warm=True) or ranker.quote(snapshot, req, tri, default, warm=True)
        if dq:
            d_req, d_h, d_r = baseline(dq, default)
            resp["default"] = {"model": default, "expected_request_usd": d_req, "expected_horizon_usd": d_h,
                               "performance": resp["incumbent"]["performance"] if default == inc_id else perf(default),
                               "reasoning_effort": (d_r or {}).get("effort"), "provider": dq["via"],
                               "prices_per_m": dq["prices_per_m"]}
            savings["vs_default"] = _savings(d_req, d_h, req_usd, h_usd)
    resp["savings"] = savings
    resp["alternatives"] = [{"model": r["model"], "provider": r["cost"]["via"], "score": r["score"],
                             "expected_request_usd": r["cost"]["estimated_request_usd"]}
                            for r in results if not chosen or r["model"] != chosen["model"]][: ctx["alternatives"]]
    if ctx["explain"] and chosen:
        resp["explanation"] = chosen.get("explanation", [])
    resp["constraints"] = {"providers": ctx["providers"], "applied": applied_constraints(req),
                           "candidates": out["candidates"], "excluded": out["excluded"],
                           "budget_remaining_usd": round(ctx["budget_remaining"], 6) if ctx["budget_remaining"] is not None else None,
                           "switch_gain_threshold": ctx["switch_gain"], "auto_quality_floor": out["assumptions"]["auto_quality_floor"]}
    resp["profile"] = ctx["profile"]
    resp["mode"] = ctx.get("mode")
    resp["fit"] = _fit(out, chosen, ctx)
    resp["weights"] = out["weights"]
    resp["assumptions"] = {**out["assumptions"], "reasoning_tokens": "estimated per model from the expected answer length "
                           "and the reasoning level; priced at the output rate and included in ranking, cost caps and costs",
                           "output_estimate": output_est}
    resp["triage"] = triage_view(tri, cached)
    resp["context"] = context_mod.block(ctx["composition"], ctx["composition_source"], chosen,
                                        (tri.get("scope") or {}).get("evidence_share"), out["assumptions"]["conversation"])
    resp["switching"] = switching_view(sw, decision) if forced is None or (decision == "switch" and about_chosen) else None
    resp["mode_switch"] = {"requested": True, "mode": (ctx.get("mode") or {}).get("name"),
                           "default_model": ((ctx.get("mode") or {}).get("default_model") or {}).get("model"),
                           "applied": forced is not None and pinned is None, "note": forced_note} if ctx.get("mode_changed") else None
    resp["calculation"] = calculation_view(decision, chosen, cur, results, sw, out, ctx, resp["fit"], inc_id, excluded_reason,
                                           forced=forced, pin=pin_info if pinned is not None else None)
    resp["pin"] = pin_info
    resp["background"] = {"applied": True, "source": background_source} if background else None
    resp["recent_failures"] = {"avoided": state.get("avoid") or {}, "ignored": avoid_note is not None,
                               "retry_of": state.get("retry_of")} if (avoid or state.get("retry_of")) else None
    resp["market_data_at"] = out["generated_at"]
    resp["triage_cached"] = cached
    resp["took_ms"] = round((time.perf_counter() - t0) * 1000, 2)
    return resp
