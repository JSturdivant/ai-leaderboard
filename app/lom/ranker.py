"""The model ranking API: score every purchasable model for one request and return them best first.

Inputs (all optional): a prompt, a conversation, a task description, weights for the factors that matter, cost
limits and filters. The request is triaged (triage.py) into a mix of benchmark dimensions, a complexity and its
needs; then every model in the market snapshot that passes the hard filters is scored 0-100 on each factor:

  performance  weighted mean of the model's use-case scores (coding / agentic / reasoning / math / chat / multimodal /
               enterprise: the same 0-100 category scores as the leaderboard), using your mix or the triage's
  savings      estimated $ for this request, or over the next few turns of a conversation with prompt caching
               priced in (convcost.py), log-scaled against the other candidates (cheapest = 100)
  latency      time to a ~500-token answer, from measured endpoint data or an estimate (labelled)
  reliability  best endpoint uptime over the last day plus provider redundancy
  context      context window, log-scaled from 8k (0) to 2M (100)
  recency      release date, 100 today falling to 0 at two years old

The final score is the weighted mean of the factor scores. Everything is explained in the response.

Mode fit and request fit (see docs/CHOOSER_ALGORITHM.md): `performance_prior` (a Chooser mode's or profile's mix) is
blended with the triage's mix, the request counting more the more confident the triage is and the more the request
differs from the prior. `sufficiency` ("auto", "off", or a 0-1 strictness) sets the performance this request needs,
relative to the best eligible candidate; above that target, extra performance earns only HEADROOM_CREDIT of its
points, so a cheaper model that clears the bar can win. /v1/rank defaults to "off" (pure performance).

Cache-aware switching: with `current_model` (and a conversation), the model the conversation is already on is costed
with its warm prompt cache, every other model with a cold one (full input price once, plus any cache-write premium).
The response's `switching` block compares staying with switching over the horizon and recommends one.
"""

import math
import secrets
import time

from . import calibration as calibration_mod
from . import context as context_mod
from . import convcost
from . import scoring as sc
from . import triage as triage_mod

FACTORS = {
    "performance": "Benchmark quality for this request: weighted use-case scores (coding, agentic, reasoning, math, chat, multimodal, enterprise).",
    "savings": "Estimated cost of this request (or of the next turns, cache-aware), log-scaled across candidates (cheapest = 100).",
    "latency": "Time to this request's answer: time to first token + (answer + thinking tokens) / throughput, log-scaled "
               "(measured when available, otherwise estimated).",
    "reliability": "Best endpoint uptime over the last day plus number of providers serving the model.",
    "context": "Context window size, log-scaled from 8k tokens (0) to 2M tokens (100).",
    "recency": "How new the model is: 100 when released today, 0 at two years old.",
}
DIMENSIONS = ("coding", "agentic", "reasoning", "math", "chat", "multimodal", "enterprise")
ALIASES = {"quality": "performance", "capability": "performance", "cost": "savings", "price": "savings", "cheap": "savings",
           "speed": "latency", "fast": "latency", "uptime": "reliability", "stability": "reliability", "context_window": "context",
           "freshness": "recency", "new": "recency", "code": "coding", "agents": "agentic", "agent": "agentic",
           "tool_use": "agentic", "maths": "math", "conversation": "chat", "writing": "chat", "vision": "multimodal",
           "images": "multimodal", "compliance": "enterprise", "factuality": "enterprise", "hallucination": "enterprise"}
MAX_PROMPT = 400_000
MAX_MESSAGES = 1000
MAX_LIMIT = 50
NEUTRAL = 50.0
CTX_LO, CTX_HI = 8_000, 2_000_000

# request fit: how much the triage's mix moves a mode's prior mix (docs/CHOOSER_ALGORITHM.md, "Mix blending")
BLEND_BASE, BLEND_DIVERGENCE, BLEND_MAX = 0.3, 0.6, 0.85
BLEND_EXPLICIT_MAX = 0.25  # an explicitly selected mode keeps at least 75% of the mix
# sufficiency: required share of the best eligible performance
SUFF_AUTO_BASE, SUFF_AUTO_COMPLEXITY, SUFF_AUTO_TASK, SUFF_AUTO_TOOLS, SUFF_AUTO_UNCERTAIN = 0.80, 0.15, 0.03, 0.02, 0.05
SUFF_MIN, SUFF_MAX_AUTO = 0.70, 0.98
SUFF_AUTO_ESCALATION = 0.03   # per escalation level (a retry, a failing tool loop)
MANY_TOOLS = triage_mod.MANY_TOOLS
ESCALATION_UPGRADE_BAR = 0.5  # after a failure, a better model needs this share of the usual switch bar
FORMAT_POINTS = 2.0  # an ask that wants JSON: points off a model whose source says it has no JSON mode
HEADROOM_CREDIT = 0.25
SHORTFALL_PENALTY = 1.0  # extra cost per point below a lenient target; fades to 0 as the target reaches the best
HARD_TASKS = ("math", "logic", "debugging", "agentic", "research")
EASY_TASKS = ("conversation", "translation", "summarization", "extraction")
AUTO_FLOOR = {"low": 0.6, "medium": 0.75, "high": 0.85}
# anchored cost scale (the Chooser): 50 = the cost of staying on the current model, +COST_POINTS_PER_DECADE for each
# 10x cheaper, - for each 10x dearer, clamped to 0-100. The gap between two models depends only on their cost ratio.
COST_POINTS_PER_DECADE = 25.0
HOP_SECONDS_DEFAULT = 30.0  # how long a one-call hop keeps the session away from its model, when latency is unknown
MAX_MODEL_CACHES = 16


class RankError(ValueError):
    """A request problem, reported to the caller with the offending field."""

    def __init__(self, field, message):
        super().__init__(f"{field}: {message}")
        self.field = field


# ── request validation ──────────────────────────────────────────────────────────────
def _num(v, field, lo=0.0, hi=1e9, allow_none=True):
    if v is None and allow_none:
        return None
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or not lo <= v <= hi:
        raise RankError(field, f"must be a number between {lo:g} and {hi:g}")
    return float(v)


def _bool(v, field):
    if v is None:
        return None
    if not isinstance(v, bool):
        raise RankError(field, "must be true or false")
    return v


def _strs(v, field, upper=False, max_items=200):
    if v is None:
        return None
    if isinstance(v, str):
        v = [v]
    if not isinstance(v, list) or len(v) > max_items or not all(isinstance(x, str) and 0 < len(x) <= 120 for x in v):
        raise RankError(field, "must be a list of strings")
    return [x.strip().upper() if upper else x.strip().lower() for x in v]


def _mix(v, field):
    """A benchmark mix {dimension: weight}, friendly names accepted; None when absent."""
    if isinstance(v, dict):
        v = {ALIASES.get(str(k).lower(), str(k).lower()): x for k, x in v.items()}
    if v is None:
        return None
    if not isinstance(v, dict) or not v:
        raise RankError(field, 'must be an object like {"coding": 0.7, "reasoning": 0.3}')
    for k, x in v.items():
        if k not in DIMENSIONS:
            raise RankError(f"{field}.{k}", f"unknown dimension (expected {', '.join(DIMENSIONS)})")
        _num(x, f"{field}.{k}", 0, 100, allow_none=False)
    if not any(x > 0 for x in v.values()):
        raise RankError(field, "give at least one dimension a weight above 0")
    return v


def _model_caches(v, field="cache.model_caches"):
    """Prompt caches the session built on models other than the current one: [{model, cached_tokens,
    seconds_since_last_request, provider}]. A model in this list is priced warm (up to its cached tokens) while its
    cache lives, so returning to it re-sends only what was added since."""
    if v is None:
        return []
    if not isinstance(v, list) or len(v) > MAX_MODEL_CACHES:
        raise RankError(field, f"must be a list of at most {MAX_MODEL_CACHES} objects like "
                               '{"model": "vendor/model", "cached_tokens": 40000, "seconds_since_last_request": 90}')
    out = []
    for i, e in enumerate(v):
        f = f"{field}[{i}]"
        if not isinstance(e, dict) or not isinstance(e.get("model"), str) or "/" not in e["model"] or len(e["model"]) > 120:
            raise RankError(f, 'must be an object with "model" (vendor/model)')
        extra = set(e) - {"model", "cached_tokens", "seconds_since_last_request", "provider"}
        if extra:
            raise RankError(f"{f}.{sorted(extra)[0]}", "unknown field (expected model, cached_tokens, seconds_since_last_request, provider)")
        prov = e.get("provider")
        if prov is not None and (not isinstance(prov, str) or len(prov) > 80):
            raise RankError(f"{f}.provider", "must be a provider name")
        out.append({"model": e["model"].strip().lower(),
                    "cached_tokens": _num(e.get("cached_tokens"), f"{f}.cached_tokens", 0, 50_000_000, allow_none=False),
                    "seconds_since_last_request": _num(e.get("seconds_since_last_request"), f"{f}.seconds_since_last_request",
                                                       0, 1e9, allow_none=False),
                    "provider": prov.strip() if prov else None})
    return out


def parse_sufficiency(v, field="sufficiency"):
    """'auto', 'off' or a strictness 0-1 (1 = always demand the best). None when absent."""
    if v is None:
        return None
    if isinstance(v, str) and v.strip().lower() in ("auto", "off"):
        return v.strip().lower()
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or not 0 <= v <= 1:
        raise RankError(field, "must be 'auto', 'off' or a strictness from 0 to 1 (1 = always demand the best)")
    return float(v)


def parse(body):
    """Validate a /v1/rank body into a normalised request dict. Raises RankError."""
    if not isinstance(body, dict):
        raise RankError("body", "expected a JSON object")
    known = {"prompt", "messages", "task", "weights", "performance", "limits", "filters", "expected_output_tokens",
             "input_tokens", "prefix_tokens", "tools", "response_format", "limit", "dedupe", "explain", "current_model",
             "cache", "min_switch_gain", "performance_prior", "performance_prior_explicit", "sufficiency", "cost_scale",
             "quality_gate"}
    unknown = sorted(set(body) - known)
    if unknown:
        raise RankError(unknown[0], f"unknown field (expected one of: {', '.join(sorted(known))})")
    req = {}
    prompt = body.get("prompt")
    if prompt is not None and (not isinstance(prompt, str) or len(prompt) > MAX_PROMPT):
        raise RankError("prompt", f"must be a string of at most {MAX_PROMPT:,} characters")
    req["prompt"] = prompt or None
    msgs = body.get("messages")
    if msgs is not None:
        if not isinstance(msgs, list) or len(msgs) > MAX_MESSAGES:
            raise RankError("messages", f"must be a list of at most {MAX_MESSAGES} chat messages")
        size = 0
        for i, m in enumerate(msgs):
            if not isinstance(m, dict) or not isinstance(m.get("role"), str):
                raise RankError(f"messages[{i}]", 'must be an object like {"role": "user", "content": "..."}')
            c = m.get("content")
            if c is not None and not isinstance(c, (str, list)):
                raise RankError(f"messages[{i}].content", "must be a string or a list of content parts")
            size += len(c) if isinstance(c, str) else sum(len(str(p)) for p in (c or []))
        if size > MAX_PROMPT * 3:
            raise RankError("messages", "conversation is too large")
    req["messages"] = msgs or None
    task = body.get("task")
    if task is not None and (not isinstance(task, str) or len(task) > 4000):
        raise RankError("task", "must be a string of at most 4,000 characters")
    req["task"] = task or None
    req["tools"] = body.get("tools") if isinstance(body.get("tools"), list) and body.get("tools") else None
    req["response_format"] = body.get("response_format") or None

    weights = body.get("weights")
    if isinstance(weights, dict):  # friendly names: "speed" -> latency, "cost" -> savings, "quality" -> performance ...
        merged = {}
        for k, v in weights.items():
            key = ALIASES.get(str(k).lower(), str(k).lower())
            merged[key] = merged.get(key, 0) + v if isinstance(v, (int, float)) and not isinstance(v, bool) and key in merged else v
        weights = merged
    if weights is not None:
        if not isinstance(weights, dict) or not weights:
            raise RankError("weights", "must be an object like {\"performance\": 0.6, \"savings\": 0.4}")
        for k, v in weights.items():
            if k not in FACTORS and k not in DIMENSIONS:
                raise RankError(f"weights.{k}", f"unknown factor (factors: {', '.join(FACTORS)}; dimensions: {', '.join(DIMENSIONS)})")
            _num(v, f"weights.{k}", 0, 100, allow_none=False)
        if not any(v > 0 for v in weights.values()):
            raise RankError("weights", "give at least one factor a weight above 0")
    req["weights"] = weights
    req["performance"] = _mix(body.get("performance"), "performance")
    req["performance_prior"] = _mix(body.get("performance_prior"), "performance_prior")
    req["performance_prior_explicit"] = _bool(body.get("performance_prior_explicit"), "performance_prior_explicit") is True
    req["sufficiency"] = parse_sufficiency(body.get("sufficiency"))

    lim = body.get("limits") or {}
    if not isinstance(lim, dict):
        raise RankError("limits", "must be an object")
    allowed = {"max_cost_per_request", "max_blended_cost", "max_input_cost", "max_output_cost"}
    for k in lim:
        if k not in allowed:
            raise RankError(f"limits.{k}", f"unknown limit (expected {', '.join(sorted(allowed))})")
    req["limits"] = {k: _num(lim.get(k), f"limits.{k}", 0, 1e6) for k in allowed}

    f = body.get("filters") or {}
    if not isinstance(f, dict):
        raise RankError("filters", "must be an object")
    allowed_f = {"countries", "exclude_countries", "include_unknown_country", "open_weights", "vendors", "exclude_vendors",
                 "models", "exclude_models", "tools", "reasoning", "vision", "min_context", "free", "max_age_days",
                 "min_benchmark_coverage", "min_reliability", "min_performance"}
    for k in f:
        if k not in allowed_f:
            raise RankError(f"filters.{k}", f"unknown filter (expected {', '.join(sorted(allowed_f))})")
    req["filters"] = {
        "countries": _strs(f.get("countries"), "filters.countries", upper=True),
        "exclude_countries": _strs(f.get("exclude_countries"), "filters.exclude_countries", upper=True),
        "include_unknown_country": _bool(f.get("include_unknown_country"), "filters.include_unknown_country"),
        "open_weights": _bool(f.get("open_weights"), "filters.open_weights"),
        "vendors": _strs(f.get("vendors"), "filters.vendors"),
        "exclude_vendors": _strs(f.get("exclude_vendors"), "filters.exclude_vendors"),
        "models": _strs(f.get("models"), "filters.models", max_items=500),
        "exclude_models": _strs(f.get("exclude_models"), "filters.exclude_models", max_items=500),
        "tools": _bool(f.get("tools"), "filters.tools"),
        "reasoning": _bool(f.get("reasoning"), "filters.reasoning"),
        "vision": _bool(f.get("vision"), "filters.vision"),
        "free": _bool(f.get("free"), "filters.free"),
        "min_context": _num(f.get("min_context"), "filters.min_context", 0, 1e8),
        "max_age_days": _num(f.get("max_age_days"), "filters.max_age_days", 0, 1e5),
        "min_benchmark_coverage": _num(f.get("min_benchmark_coverage"), "filters.min_benchmark_coverage", 0, 1),
        "min_reliability": _num(f.get("min_reliability"), "filters.min_reliability", 0, 100),
        "min_performance": _num(f.get("min_performance"), "filters.min_performance", 0, 100),
    }
    cur = body.get("current_model")
    if cur is not None and (not isinstance(cur, str) or "/" not in cur or len(cur) > 120):
        raise RankError("current_model", "must be a model id like vendor/model")
    req["current_model"] = cur.strip().lower() if cur else None
    cache = body.get("cache") or {}
    if not isinstance(cache, dict):
        raise RankError("cache", "must be an object")
    allowed_c = {"cached_tokens", "seconds_since_last_request", "ttl_seconds", "expected_turns", "tokens_per_turn", "provider",
                 "model_caches", "context_reset"}
    for k in cache:
        if k not in allowed_c:
            raise RankError(f"cache.{k}", f"unknown field (expected {', '.join(sorted(allowed_c))})")
    prov = cache.get("provider")
    if prov is not None and (not isinstance(prov, str) or len(prov) > 80):
        raise RankError("cache.provider", "must be a provider name")
    turns = cache.get("expected_turns")
    if turns is not None and (isinstance(turns, bool) or not isinstance(turns, int) or not 1 <= turns <= 200):
        raise RankError("cache.expected_turns", "must be an integer from 1 to 200")
    req["cache"] = {
        "cached_tokens": _num(cache.get("cached_tokens"), "cache.cached_tokens", 0, 50_000_000),
        "seconds_since_last_request": _num(cache.get("seconds_since_last_request"), "cache.seconds_since_last_request", 0, 1e9),
        "ttl_seconds": _num(cache.get("ttl_seconds"), "cache.ttl_seconds", 0, 1e7),
        "expected_turns": turns,
        "tokens_per_turn": _num(cache.get("tokens_per_turn"), "cache.tokens_per_turn", 0, 10_000_000),
        "provider": prov.strip() if prov else None,
        "model_caches": _model_caches(cache.get("model_caches")),
        "context_reset": _bool(cache.get("context_reset"), "cache.context_reset") is True,
    }
    scale = body.get("cost_scale", "relative")
    if scale not in ("relative", "anchored"):
        raise RankError("cost_scale", 'must be "relative" (cheapest candidate = 100) or "anchored" (50 = the current model)')
    req["cost_scale"] = scale
    req["quality_gate"] = _bool(body.get("quality_gate"), "quality_gate") is True
    req["min_switch_gain"] = _num(body.get("min_switch_gain"), "min_switch_gain", 0, 100)
    req["expected_output_tokens"] = _num(body.get("expected_output_tokens"), "expected_output_tokens", 1, 2_000_000)
    req["input_tokens"] = _num(body.get("input_tokens"), "input_tokens", 0, 100_000_000)
    req["prefix_tokens"] = _num(body.get("prefix_tokens"), "prefix_tokens", 0, 100_000_000)
    lim_n = body.get("limit", 10)
    if isinstance(lim_n, bool) or not isinstance(lim_n, int) or not 1 <= lim_n <= MAX_LIMIT:
        raise RankError("limit", f"must be an integer from 1 to {MAX_LIMIT}")
    req["limit"] = lim_n
    req["dedupe"] = _bool(body.get("dedupe"), "dedupe") is not False
    req["explain"] = _bool(body.get("explain"), "explain") is not False
    return req


# ── weights ─────────────────────────────────────────────────────────────────────────
def resolve_weights(req, tri):
    """(factor weights summing to 1, performance mix summing to 1, how they were chosen)."""
    w = dict(req["weights"] or {})
    dims_in_weights = {k: float(w.pop(k)) for k in list(w) if k in DIMENSIONS}
    basis = "request"
    if req["weights"] is None:
        basis = "auto"
        # defaults lean on the triage: hard tasks buy quality, easy ones buy savings and speed
        w = {"performance": 0.55, "savings": 0.30, "latency": 0.10, "reliability": 0.05}
        if tri["complexity"] == "high":
            w.update(performance=0.70, savings=0.17, latency=0.06, reliability=0.07)
        elif tri["complexity"] == "low":
            w.update(performance=0.45, savings=0.35, latency=0.15, reliability=0.05)
        if tri["needs"]["tools"] or tri["category"] == "agentic":
            w["reliability"] += 0.05
        if int(tri["needs"].get("tool_count") or 0) > MANY_TOOLS[0]:
            w["reliability"] += 0.03       # many tools on offer: tool-call accuracy matters more
    if dims_in_weights:  # {"coding": 0.4, "reasoning": 0.2, ...} at the top level = performance with that mix
        w["performance"] = w.get("performance", 0) + sum(dims_in_weights.values())
    w = {k: float(v) for k, v in w.items() if v and v > 0}
    total = sum(w.values())
    w = {k: round(v / total, 4) for k, v in w.items()}
    mix_src = req["performance"] or (dims_in_weights if any(v > 0 for v in dims_in_weights.values()) else None)
    request_mix = _norm_mix(tri["dimensions"])
    prior = _norm_mix(req.get("performance_prior")) if req.get("performance_prior") else None
    fit = {"prior_mix": prior, "request_mix": request_mix, "request_weight": None, "divergence": None}
    if mix_src:
        mix_basis = "request"
        mix = _norm_mix(mix_src)
    elif prior:
        mix_basis = "blend"
        explicit = bool(req.get("performance_prior_explicit"))
        mix, fit["request_weight"], fit["divergence"] = blend_mix(prior, request_mix, tri.get("confidence") or 0.0, explicit)
        fit["prior_explicit"] = explicit
    else:
        mix_basis = "triage"
        mix = request_mix
    fit["blended_mix"] = mix
    return w, mix, {"weights": basis, "performance_mix": mix_basis, "fit": fit}


def _norm_mix(m):
    z = sum(float(m.get(d) or 0) for d in DIMENSIONS) or 1
    return {d: round(float(m[d]) / z, 4) for d in DIMENSIONS if m.get(d) and m[d] > 0}


def blend_mix(prior, request_mix, confidence, explicit=False):
    """Mode fit + request fit. The prior (a mode's mix) is moved toward the triage's mix by
    alpha = min(BLEND_MAX, confidence * (BLEND_BASE + BLEND_DIVERGENCE * divergence)), divergence = total variation
    distance between the two mixes (0 = same, 1 = disjoint). A mode the caller picked explicitly (`explicit`) is the
    caller's statement of the task, so the triage only nudges it: alpha = confidence * BLEND_BASE, capped at
    BLEND_EXPLICIT_MAX, with no divergence boost. Returns (mix, alpha, divergence)."""
    div = max(0.0, 1.0 - sum(min(prior.get(d, 0.0), request_mix.get(d, 0.0)) for d in DIMENSIONS))
    if explicit:
        alpha = max(0.0, min(BLEND_EXPLICIT_MAX, float(confidence) * BLEND_BASE))
    else:
        alpha = max(0.0, min(BLEND_MAX, float(confidence) * (BLEND_BASE + BLEND_DIVERGENCE * div)))
    mix = {d: (1 - alpha) * prior.get(d, 0.0) + alpha * request_mix.get(d, 0.0) for d in DIMENSIONS}
    return _norm_mix(mix), round(alpha, 3), round(div, 3)


def sufficiency_share(setting, tri):
    """(mode, strictness, required share q of the best eligible performance) for a sufficiency setting.

    auto: q = 0.80 + 0.15 * complexity_score, +0.03 for hard task types / -0.03 for easy ones, +0.02 when tools are
    needed, +0.05 * (1 - triage confidence); clamped to [0.70, 0.98]. A strictness s: q = 0.70 + 0.30 * s."""
    if setting is None or setting == "off":
        return "off", None, None
    if setting == "auto":
        cs = tri.get("complexity_score")
        if cs is None:
            cs = {"low": 0.15, "medium": 0.45, "high": 0.75}.get(tri.get("complexity"), 0.45)
        top = tri["task_types"][0]["type"] if tri.get("task_types") else None
        q = SUFF_AUTO_BASE + SUFF_AUTO_COMPLEXITY * cs
        q += SUFF_AUTO_TASK if top in HARD_TASKS else -SUFF_AUTO_TASK if top in EASY_TASKS else 0.0
        q += SUFF_AUTO_TOOLS if (tri.get("needs") or {}).get("tools") else 0.0
        q += SUFF_AUTO_UNCERTAIN * (1 - float(tri.get("confidence") or 0.0))
        q += SUFF_AUTO_ESCALATION * int((tri.get("escalation") or {}).get("level") or 0)   # the last answer failed
        n_tools = int((tri.get("needs") or {}).get("tool_count") or 0)
        q += 0.02 if n_tools > MANY_TOOLS[1] else 0.01 if n_tools > MANY_TOOLS[0] else 0.0  # harder to pick the right tool
        return "auto", None, round(max(SUFF_MIN, min(SUFF_MAX_AUTO, q)), 3)
    return "fixed", float(setting), round(SUFF_MIN + (1 - SUFF_MIN) * float(setting), 3)


def shortfall_slope(share):
    """Extra utility lost per point below the target: SHORTFALL_PENALTY * (1 - q) / (1 - SUFF_MIN). 0 at q = 1 (the
    target is the best candidate), so strictness 1 is exactly 'off'; 1 at the most lenient target."""
    if share is None:
        return 0.0
    return round(SHORTFALL_PENALTY * max(0.0, 1 - share) / (1 - SUFF_MIN), 4)


def performance_utility(perf, target, shortfall=0.0):
    """Sufficiency utility: full credit up to the target, HEADROOM_CREDIT per point above it, and (1 + shortfall) per
    point below it. The identity without a target."""
    if perf is None or target is None:
        return perf
    if perf >= target:
        return target + HEADROOM_CREDIT * (perf - target)
    return perf - shortfall * (target - perf)


def speed_score(lat, tokens):
    """0-100, higher = faster: time to first token + tokens / throughput, log-scaled between 0.5k s (100) and 30k s
    (0), k = max(1, tokens / 500), so a 500-token answer matches the market's latency index. Falls back to the index."""
    ttft, tps = lat.get("ttft_s"), lat.get("tokens_per_s")
    if ttft is None and not tps:
        return lat.get("index")
    t = (ttft if ttft is not None else 1.0) + tokens / max(tps or 60, 1)
    k = max(1.0, tokens / 500)
    lo, hi = 0.5 * k, 30.0 * k
    return max(0.0, min(100.0, 100 * (math.log(hi) - math.log(max(t, lo))) / (math.log(hi) - math.log(lo))))


# ── scoring helpers ─────────────────────────────────────────────────────────────────
def _log_scale(v, lo, hi):
    if v is None:
        return None
    if hi <= lo:
        return 100.0
    return max(0.0, min(100.0, 100 * (math.log(hi) - math.log(max(v, lo))) / (math.log(hi) - math.log(lo))))


def _usd(x):
    if x == 0:
        return "free"
    if x < 0.01:
        if x < 1e-6:
            return "<$0.000001"
        decimals = -math.floor(math.log10(x)) + 1          # two significant figures, never scientific notation
        return f"≈${x:.{decimals}f}"
    return f"≈${x:.2f}" if x >= 1 else f"≈${x:.3f}"


# ── the conversation being priced ───────────────────────────────────────────────────
def _msg_tokens(m):
    text, _ = triage_mod._content_text(m.get("content"))
    return triage_mod.estimate_tokens(text) + 4  # per-message framing


def new_from(msgs):
    """Index of the first message that is new this call: the trailing user message(s), or in a tool loop the tool
    results after the assistant's last call (neither was part of the previous prompt, so neither is cached)."""
    k = len(msgs)
    while k > 0 and isinstance(msgs[k - 1], dict) and msgs[k - 1].get("role") in ("user", "tool"):
        k -= 1
    return k


def conversation_plan(req, tri, cache_cfg, snapshot):
    """Token and cache assumptions: prefix already in the conversation, new tokens this turn, horizon, warm cache."""
    msgs = req["messages"] or []
    k = new_from(msgs)                                   # the trailing user turn(s) or tool results are new this call
    prefix = sum(_msg_tokens(m) for m in msgs[:k] if isinstance(m, dict))
    new = sum(_msg_tokens(m) for m in msgs[k:] if isinstance(m, dict))
    in_loop = k < len(msgs) and isinstance(msgs[-1], dict) and msgs[-1].get("role") == "tool"
    if req["prompt"]:
        new += triage_mod.estimate_tokens(req["prompt"])
    if req["tools"]:
        prefix += triage_mod.estimate_tokens(str(req["tools"]))  # tool schemas ride along in every request
    if req.get("prefix_tokens") is not None:  # the caller measured the conversation itself (e.g. sent a trimmed copy)
        prefix = int(req["prefix_tokens"])
    if req["input_tokens"] is not None:
        new = max(0, int(req["input_tokens"]) - prefix)
    if not prefix and not new:
        new = 1000
    c = req["cache"]
    # a context reset (the agent compacted its history): the prompt shrank, so only a cached prefix no longer than the
    # new one can still match (the system prompt and tools); a larger cached size is the old conversation, gone cold
    reset = bool(c.get("context_reset"))
    # The plan is in the client's estimate (about 4 characters a token), which billed_plan scales by each candidate's
    # tokenizer factor. The provider's cached count is already in the current model's own tokens, so it is converted
    # back before it can raise the prefix: raising the prefix to it directly scaled it twice and billed every
    # candidate for (factor - 1) x a conversation that does not exist (41% of the cost of warm calls in Dec 2026).
    f_cur = _tokenizer_of(req, req["current_model"])
    if c["cached_tokens"] is not None and not reset:
        prefix = max(prefix, int(round(int(c["cached_tokens"]) / f_cur)))
    users = [_msg_tokens(m) for m in msgs if isinstance(m, dict) and m.get("role") == "user"]
    per_turn = int(c["tokens_per_turn"]) if c["tokens_per_turn"] is not None else max(100, int(sum(users) / len(users)) if users else new)
    if c["tokens_per_turn"] is None and in_loop:
        per_turn = max(per_turn, new)                    # in a tool loop each call adds tool output, not a user message
    conversational = bool(req["current_model"]) or prefix > 0
    turns = c["expected_turns"] or (int(cache_cfg.get("default_turns", 5)) if conversational else 1)
    cur = _find_model(snapshot, req["current_model"]) if req["current_model"] else None
    vendor = (req["current_model"] or "").split("/")[0]
    ttl = c["ttl_seconds"] if c["ttl_seconds"] is not None else \
        (cache_cfg.get("ttl_seconds_by_vendor") or {}).get(vendor, cache_cfg.get("default_ttl_seconds", 300))
    age = c["seconds_since_last_request"] or 0
    min_cache = int(cache_cfg.get("min_cacheable_tokens", convcost.MIN_CACHEABLE))
    supports = bool(cur) and convcost.supports_cache(cur["cost"].get("channels"))
    # warm tokens are in the current model's own tokens (the provider's count, or the prefix scaled to them)
    warm_tokens = int(c["cached_tokens"]) if c["cached_tokens"] is not None else int(round(prefix * f_cur))
    if reset:
        warm_tokens = warm_tokens if c["cached_tokens"] is not None and warm_tokens <= prefix * max(1.0, f_cur) else 0
    warm = bool(cur) and supports and age < ttl and warm_tokens >= min_cache
    # caches on models that served earlier calls of the session (the plugin keeps a ledger): warm while they live
    others = {}
    for e in c.get("model_caches") or []:
        m = _find_model(snapshot, e["model"])
        if m is None or (cur and m["base"] == cur["base"]):
            continue
        m_ttl = (cache_cfg.get("ttl_seconds_by_vendor") or {}).get(m["vendor"], cache_cfg.get("default_ttl_seconds", 300))
        tok = int(e["cached_tokens"])
        m_prefix = prefix * _tokenizer_of(req, m["id"])  # the prefix in that model's own tokens, like its cache
        if reset and tok > m_prefix * 1.05:
            continue                                     # a cache of the conversation before it was compacted
        live = convcost.supports_cache(m["cost"].get("channels")) and e["seconds_since_last_request"] < m_ttl and tok >= min_cache
        if live and (m["base"] not in others or others[m["base"]]["tokens"] < tok):
            others[m["base"]] = {"tokens": min(tok, int(round(m_prefix))), "provider": e["provider"], "age": e["seconds_since_last_request"],
                                 "ttl": m_ttl, "model": m["id"]}
    return {"prefix": prefix, "new": new, "turns": turns, "tokens_per_turn": per_turn, "current": cur, "ttl": ttl, "age": age,
            "warm": warm, "warm_tokens": warm_tokens if warm else 0, "provider": c["provider"], "min_cacheable": min_cache,
            "current_supports_cache": supports, "conversational": conversational, "other_caches": others,
            "context_reset": reset}


def _call_blended(est, mp, blend):
    """$/M of one candidate on this call: the workspace's blend with its cached share replaced by the share of this
    call's input the candidate's cache really serves (none when it would start cold)."""
    prompt = mp["prefix"] + mp["new"]
    share = min(1.0, est["cached_first"] / prompt) if prompt else 0.0
    w_in = blend["input"] + (blend.get("cached") or 0)
    return sc.offer_blended(est["cand"], {"input": w_in * (1 - share), "cached": w_in * share, "output": blend["output"]})


def _tokenizer_of(req, model_id):
    """The tokenizer factor (billed tokens per estimated token) of a model's vendor; 1 without a model."""
    if not model_id:
        return 1.0
    return calibration_mod.tokenizer_factor(req.get("_calibration"), calibration_mod.vendor_of(model_id))[0] or 1.0


def _find_model(snapshot, model_id):
    return next((m for m in snapshot["models"] if m["id"] == model_id), None) or \
        next((m for m in snapshot["models"] if m["base"] == model_id.split(":")[0]), None)


# ── the ranking ─────────────────────────────────────────────────────────────────────
def rank(snapshot, req, tri=None):
    t0 = time.time()
    tri = tri or triage_mod.classify(req["prompt"], req["messages"], req["task"], req["tools"], req["response_format"])
    weights, mix, basis = resolve_weights(req, tri)
    cover_mix = basis["fit"]["prior_mix"] if basis["performance_mix"] == "blend" else None
    f, lim = req["filters"], req["limits"]
    cache_cfg = snapshot["config"].get("cache") or {}
    plan = conversation_plan(req, tri, cache_cfg, snapshot)
    in_tok = plan["prefix"] + plan["new"]
    out_tok = int(req["expected_output_tokens"] or tri["suggested_output_tokens"])
    cur_base = plan["current"]["base"] if plan["current"] else None
    cur_drop = {}
    needs_tools = f["tools"] if f["tools"] is not None else (True if tri["needs"]["tools"] else None)
    needs_vision = f["vision"] if f["vision"] is not None else (True if tri["needs"]["vision"] else None)
    # structured output: a response_format requires JSON mode; an ask that wants JSON only favours it. A model whose
    # source does not say (structured None) is not penalised.
    needs_json = bool(req.get("response_format"))
    wants_json = not needs_json and bool(tri["needs"].get("structured_output"))
    min_ctx = f["min_context"] or (in_tok + out_tok if in_tok + out_tok > 8000 else None)
    vendors_cfg = snapshot["config"].get("vendors") or {}
    today = time.time()
    think = req.get("_think")  # the Chooser's reasoning-token estimate: f(model, channel) -> tokens per turn
    anchored_cap = req.get("cost_scale") == "anchored"  # the Chooser: price limits hold on this call's own cache state
    avoid = {str(x).lower() for x in (req.get("_avoid") or ())}

    excluded, cands = {}, []

    def drop(reason):
        excluded[reason] = excluded.get(reason, 0) + 1
        if cur_base and m["base"] == cur_base:
            cur_drop.setdefault(m["id"], reason)

    for m in snapshot["models"]:
        vendor = "meta" if m["vendor"] == "meta-llama" else m["vendor"]
        country = m.get("country")
        if avoid and (m["id"].lower() in avoid or m["base"].lower() in avoid):
            drop("recent_failure"); continue             # its last call in this session failed (sessionstate.py)
        if f["models"] and m["id"] not in f["models"] and m["base"] not in f["models"]:
            drop("not_in_models_allowlist"); continue
        if f["exclude_models"] and (m["id"] in f["exclude_models"] or m["base"] in f["exclude_models"]):
            drop("excluded_model"); continue
        if f["vendors"] and vendor not in f["vendors"] and m["vendor"] not in f["vendors"]:
            drop("vendor_filter"); continue
        if f["exclude_vendors"] and (vendor in f["exclude_vendors"] or m["vendor"] in f["exclude_vendors"]):
            drop("vendor_filter"); continue
        if f["countries"]:
            if country is None and not f["include_unknown_country"]:
                drop("country_unknown"); continue
            if country is not None and country not in f["countries"]:
                drop("country_filter"); continue
        if f["exclude_countries"] and country in f["exclude_countries"]:
            drop("country_filter"); continue
        if f["open_weights"] is not None and bool(m.get("open_weights")) != f["open_weights"]:
            drop("open_weights_filter"); continue
        if needs_tools and not m.get("tools"):
            drop("needs_tool_use"); continue
        if f["reasoning"] is not None and bool(m.get("reasoning")) != f["reasoning"]:
            drop("reasoning_filter"); continue
        if needs_vision and not m.get("vision"):
            drop("needs_vision"); continue
        if needs_json and m.get("structured") is False:
            drop("needs_structured_output"); continue
        if min_ctx and (m.get("ctx") or 0) < min_ctx:
            drop("context_too_small"); continue
        if f["max_age_days"] is not None and m.get("age_days") is not None and m["age_days"] > f["max_age_days"]:
            drop("too_old"); continue
        is_cur = cur_base is not None and m["base"] == cur_base
        warm = {"tokens": plan["warm_tokens"], "provider": plan["provider"]} if is_cur and plan["warm"] else \
            plan["other_caches"].get(m["base"])
        # the conversation counted in this model's own tokens (its vendor's tokenizer factor)
        tf = calibration_mod.tokenizer_factor(req.get("_calibration"), calibration_mod.vendor_of(m["id"]) or vendor)
        mp, m_out = billed_plan(plan, out_tok, tf[0])
        est = convcost.best_channel(m["cost"].get("channels"), mp["prefix"], mp["new"], m_out, plan["turns"], warm,
                                    mp["tokens_per_turn"], plan["min_cacheable"], _thinker(think, m))
        if est is None:
            drop("no_price"); continue
        # the window has to hold the prompt, the answer and the thinking, with a margin for the estimate's error
        win = context_mod.window(m.get("ctx"), mp["prefix"] + mp["new"], m_out, est["think"], plan["turns"], mp["tokens_per_turn"])
        if m.get("ctx") and win["needed_now"] + win["reserve"] > m["ctx"]:
            drop("context_too_small"); continue
        usd, p_in, p_out, ch, prov = est["first"], est["cand"]["in"], est["cand"]["out"], est["channel"], est["provider"]
        if f["free"] is True and usd > 0:
            drop("not_free"); continue
        if f["free"] is False and usd == 0:
            drop("free_excluded"); continue
        blended = sc.offer_blended(est["cand"], snapshot["config"]["blend"])
        # The Chooser holds a price limit on this call too, with the cache it would really get here: the workspace's
        # blend assumes most input is read from a warm cache, so a model with a $3/M input price and cheap cache reads
        # passed a $1.5 limit and was then switched to cold, paying $3/M for the whole conversation
        # (call_blended_per_m). Checked as well as the usual blend, so it only ever tightens a limit.
        call_blended = _call_blended(est, mp, snapshot["config"]["blend"]) if anchored_cap else blended
        if (lim["max_cost_per_request"] is not None and usd > lim["max_cost_per_request"] + 1e-12) or \
           (lim["max_blended_cost"] is not None and max(blended, call_blended) > lim["max_blended_cost"] + 1e-12) or \
           (lim["max_input_cost"] is not None and p_in > lim["max_input_cost"] + 1e-12) or \
           (lim["max_output_cost"] is not None and p_out > lim["max_output_cost"] + 1e-12):
            drop("over_cost_limit"); continue
        rel = m.get("reliability")
        if f["min_reliability"] is not None and (rel is None or rel < f["min_reliability"]):
            drop("below_min_reliability"); continue
        cat = {d: (m["scores"].get(d) or {}).get("s") for d in DIMENSIONS}
        priors = (snapshot["config"].get("scoring") or {}).get("priors")
        if cover_mix is not None:  # judge data coverage on the mode's dimensions, not ones the request blend added
            _, prior_share = sc.fit_score(cat, cover_mix, 0.0)
            perf, share = sc.fit_score(cat, mix, 0.0, priors) if prior_share >= 0.5 else (None, prior_share)
        else:
            perf, share = sc.fit_score(cat, mix, 0.5, priors)
        if "performance" in weights and perf is None and not req.get("_keep_unscored"):
            drop("insufficient_benchmark_data"); continue
        if f["min_benchmark_coverage"] is not None and share < f["min_benchmark_coverage"]:
            drop("insufficient_benchmark_data"); continue
        if f["min_performance"] is not None and (perf is None or perf < f["min_performance"]):
            drop("below_min_performance"); continue
        # within the limit only thanks to its warm cache (the incumbent, or a model the session used earlier)
        warm_only = anchored_cap and lim["max_blended_cost"] is not None and est["cached_first"] > 0 and \
            _call_blended({**est, "cached_first": 0}, mp, snapshot["config"]["blend"]) > lim["max_blended_cost"] + 1e-12
        cands.append({"m": m, "vendor": vendor, "usd": usd, "est": est, "is_cur": is_cur, "in": p_in, "out": p_out, "channel": ch, "provider": prov,
                      "blended": blended, "call_blended": call_blended, "warm_only": warm_only, "perf": perf, "share": share, "cat": cat, "rel": rel, "window": win,
                      "warm_tokens": (warm or {}).get("tokens") or 0, "plan": mp, "out_tok": m_out, "tokenizer": tf})

    # A ':free' SKU rides OpenRouter's shared upstream pool: it 429s in bursts and its terms often allow training on
    # the traffic. It is never a mode's cheapest-wins pick -- free is an explicit choice (constraints free=true, a Free
    # mode's require) or the only class the price limit can reach. Without this a mode with any real budget silently
    # routes everyday work to a free SKU, and the rate-limit storm lands on the agent.
    if f["free"] is not True and any(not c["m"].get("free") for c in cands):
        paid = [c for c in cands if not c["m"].get("free")]
        for c in cands:
            if c["m"].get("free") and cur_base and c["m"]["base"] == cur_base:
                cur_drop.setdefault(c["m"]["id"], "free_not_requested")
        excluded["free_not_requested"] = excluded.get("free_not_requested", 0) + len(cands) - len(paid)
        cands = paid

    # sufficiency: the performance this request needs, relative to the best eligible candidate (a soft target). A model
    # that fits the price limit only because its cache is warm does not set the bar: a premium incumbent kept warm
    # otherwise raised the target and the quality floor above every model in the mode's price class, and stayed for good
    # (Dec 2026: gemini-4-neon in a $1.5/M mode, "no other model passes your filters").
    scored = [c for c in cands if c["perf"] is not None]
    best_c = max([c for c in scored if not c["warm_only"]] or scored, key=lambda c: (c["perf"], -c["est"]["total"]), default=None)
    s_mode, strictness, share = sufficiency_share(req.get("sufficiency"), tri)
    target = round(best_c["perf"] * share, 1) if share is not None and best_c and "performance" in weights else None
    shortfall = shortfall_slope(share) if target is not None else None
    # automatic quality floor (a hard guard rail below the target): with auto weights, don't let a near-useless model
    # win on price alone
    floor = None
    gate = req.get("quality_gate")
    if (basis["weights"] == "auto" or gate) and f["min_performance"] is None and "performance" in weights and best_c and best_c["perf"]:
        floor = round(best_c["perf"] * AUTO_FLOOR[tri["complexity"]], 1)
        # the Chooser's gate: a model below the floor is never a switch target, but staying is always allowed
        kept = [c for c in cands if (c["perf"] is not None and c["perf"] >= floor) or (gate and c["is_cur"])]
        for _ in range(len(cands) - len(kept)):
            drop("below_auto_quality_floor")
        cands = kept
    sufficiency = {"mode": s_mode, "strictness": strictness, "required_share": share, "target": target,
                   "headroom_credit": HEADROOM_CREDIT if target is not None else None, "shortfall_slope": shortfall,
                   "best_performance": best_c["perf"] if best_c else None,
                   "best_performance_model": best_c["m"]["id"] if best_c else None,
                   "best_request_usd": round(best_c["usd"], 6) if best_c else None,
                   "best_horizon_usd": round(best_c["est"]["total"], 6) if best_c else None}
    for c in cands:
        c["horizon"] = c["est"]["total"]
    paid = [c["horizon"] for c in cands if c["horizon"] > 0]
    lo, hi = (min(paid), max(paid)) if paid else (0, 0)
    anchored = req.get("cost_scale") == "anchored"
    if anchored:
        _anchor_costs(cands, plan, out_tok, paid)
    for c in cands:
        m = c["m"]
        lat = m.get("latency") or {}
        age = m.get("age_days")
        c["utility"] = performance_utility(c["perf"], target, shortfall or 0.0)
        f_scores = {
            "performance": c["perf"],
            "savings": c["cost_score"] if anchored else 100.0 if c["horizon"] == 0 else _log_scale(c["horizon"], lo, hi),
            "latency": speed_score(lat, c["out_tok"] + c["est"]["think"]),
            "reliability": c["rel"],
            "context": max(0.0, min(100.0, 100 * (math.log(max(m.get("ctx") or CTX_LO, CTX_LO)) - math.log(CTX_LO)) / (math.log(CTX_HI) - math.log(CTX_LO)))),
            "recency": None if age is None else max(0.0, 100 * (1 - age / 730)),
        }
        missing = [k for k in weights if f_scores.get(k) is None]
        c["factors"] = {k: round(v, 1) if v is not None else None for k, v in f_scores.items()}
        c["scored"] = {**c["factors"], "performance": round(c["utility"], 1) if c["utility"] is not None else None}
        c["score"] = round(math.fsum(w * (c["scored"][k] if c["scored"][k] is not None else NEUTRAL) for k, w in weights.items()), 2)
        # context pressure (the Chooser): a window that fills up within the horizon means a lossy compaction or
        # long-context decay, so it costs points (context.PRESSURE_POINTS at a full window)
        c["adjust"] = {}
        if req.get("_context_pressure") and c["window"]["pressure_points"] > 0:
            c["adjust"]["headroom"] = -c["window"]["pressure_points"]
            c["score"] = round(c["score"] - c["window"]["pressure_points"], 2)
        if wants_json and c["m"].get("structured") is False:
            c["adjust"]["format"] = -FORMAT_POINTS
            c["score"] = round(c["score"] - FORMAT_POINTS, 2)
        c["missing"] = missing

    cands.sort(key=lambda c: (-c["score"], c["horizon"], c["m"]["id"]))
    if req["dedupe"]:
        seen, uniq = set(), []
        for c in cands:
            if c["m"]["base"] not in seen:
                seen.add(c["m"]["base"])
                uniq.append(c)
        cands = uniq
    n = len(cands)
    perf_order = sorted((c["perf"] for c in cands if c["perf"] is not None), reverse=True)
    cost_order = sorted(c["horizon"] for c in cands)

    def render(i, c):
        m, lat = c["m"], c["m"].get("latency") or {}
        cp = c["plan"]
        bd = convcost.breakdown(c["est"]["cand"], cp["prefix"], cp["new"], c["out_tok"], c["warm_tokens"], plan["min_cacheable"],
                                c["est"]["think"])
        item = {
            "rank": i, "model": m["id"], "name": m["name"], "vendor": c["vendor"],
            "vendor_name": (vendors_cfg.get(c["vendor"]) or {}).get("label"),
            "country": m.get("country"), "open_weights": bool(m.get("open_weights")),
            "score": c["score"], "factors": c["factors"],
            "contributions": {**{k: round(w * (c["scored"][k] if c["scored"][k] is not None else NEUTRAL), 2) for k, w in weights.items()},
                              **c["adjust"]},
            "context_window": c["window"],
            "performance": {"score": c["perf"], "utility": c["scored"]["performance"], "coverage": c["share"],
                            "meets_target": None if target is None or c["perf"] is None else c["perf"] >= target,
                            "dimensions": c["cat"]},
            "cost": {"estimated_request_usd": round(c["usd"], 6), "input_per_m": c["in"], "output_per_m": c["out"],
                     "blended_per_m": round(c["blended"], 6), "call_blended_per_m": round(c["call_blended"], 6), "channel": c["channel"], "provider": c["provider"],
                     "via": c["est"]["cand"].get("via"), "horizon_usd": round(c["horizon"], 6), "horizon_turns": plan["turns"],
                     "breakdown": bd["usd"], "tokens": bd["tokens"], "prices_per_m": bd["prices_per_m"],
                     "tokenizer_factor": c["tokenizer"][0],
                     **({"basis": c["cost_basis"], "vs_stay": c["cost_ratio"], "return_usd": round(c["return_usd"], 6)}
                        if anchored else {})},
            "cache": _cache_view(c, plan),
            "is_current": c["is_cur"],
            "latency": {"basis": lat.get("basis"), "ttft_s": lat.get("ttft_s"), "tokens_per_s": lat.get("tokens_per_s")},
            "reliability": {"score": c["rel"], "providers": m.get("providers")},
            "context": m.get("ctx"), "tools": bool(m.get("tools")), "reasoning": bool(m.get("reasoning")),
            "vision": bool(m.get("vision")), "released": m.get("released"),
        }
        if req["explain"]:
            item["explanation"] = _explain(c, weights, mix, perf_order, cost_order, n, target)
        return item

    results = [render(i, c) for i, c in enumerate(cands[: req["limit"]], 1)]
    cur_i = next((i for i, c in enumerate(cands) if c["is_cur"]), None)
    current = (results[cur_i] if cur_i < len(results) else render(cur_i + 1, cands[cur_i])) if cur_i is not None else None
    switching = _switching(cands, plan, {**req, "_triage": tri}, out_tok, weights, target, floor) if req["current_model"] else None
    if switching and switching.get("excluded_reason") is None and plan["current"] and not any(c["is_cur"] for c in cands):
        switching["excluded_reason"] = next(iter(cur_drop.values()), "not_ranked")
    return {
        "object": "ranking",
        "id": "rank_" + secrets.token_hex(8),
        "generated_at": snapshot["generated_at"],
        "triage": {k: v for k, v in tri.items() if k != "empty"},
        "weights": weights,
        "performance_mix": mix,
        "basis": {k: v for k, v in basis.items() if k != "fit"},
        "fit": {**basis["fit"], "mix_basis": basis["performance_mix"], "sufficiency": sufficiency},
        "switching": switching,
        "assumptions": {"input_tokens": in_tok, "output_tokens": out_tok, "min_context": min_ctx,
                        "conversation": {"prefix_tokens": plan["prefix"], "new_tokens": plan["new"], "horizon_turns": plan["turns"],
                                         "tokens_per_turn": plan["tokens_per_turn"], "cache_ttl_seconds": plan["ttl"],
                                         "seconds_since_last_request": plan["age"], "current_model_cache_warm": plan["warm"],
                                         "context_reset": plan["context_reset"]},
                        "requires_tools": bool(needs_tools), "requires_vision": bool(needs_vision),
                        "structured_output": "required" if needs_json else "preferred" if wants_json else None,
                        "auto_quality_floor": floor,
                        "tokenizer_factors": _tokenizer_factors(cands),
                        "latency": "estimated from model size, price and reasoning support unless basis is 'measured'"},
        "candidates": n,
        "excluded": dict(sorted(excluded.items(), key=lambda kv: -kv[1])),
        "results": results,
        "current": current,
        "took_ms": int((time.time() - t0) * 1000),
    }


def _explain(c, weights, mix, perf_order, cost_order, n, target=None):
    out = []
    if c["perf"] is not None:
        dims = sorted(((d, c["cat"][d]) for d in mix if c["cat"].get(d) is not None), key=lambda kv: -mix[kv[0]])
        detail = ", ".join(f"{d} {s:.0f}" for d, s in dims[:3])
        pos = perf_order.index(c["perf"]) + 1 if c["perf"] in perf_order else None
        out.append(f"Performance {c['perf']:.1f} ({detail}){f', #{pos} of {n} candidates' if pos else ''}")
        if target is not None and "performance" in weights:
            if c["perf"] >= target:
                out.append(f"Clears the {target:.1f} this request needs; headroom above it counts at {HEADROOM_CREDIT:.0%}")
            else:
                out.append(f"Below the {target:.1f} this request needs")
    usd = c["usd"]
    pos = cost_order.index(c["horizon"]) + 1
    turns = len(c["est"]["per_turn"])
    if c["est"].get("think"):
        out.append(f"Includes ~{c['est']['think']:,} reasoning tokens per turn at the output rate")
    if turns > 1:
        out.append(f"Cost {_usd(usd)} this turn, {_usd(c['horizon'])} over {turns} turns via {c['provider']} (#{pos} cheapest of {n})")
    else:
        out.append(f"Cost {_usd(usd)} for this request via {c['provider']} (#{pos} cheapest of {n})")
    if c.get("is_cur") and c["est"]["cached_first"]:
        out.append(f"Your current model: {c['est']['cached_first']:,} prompt tokens already cached")
    lat = c["m"].get("latency") or {}
    if lat.get("ttft_s") is not None:
        out.append(f"Latency ~{lat['ttft_s']} s to first token, ~{lat['tokens_per_s']} tok/s ({lat.get('basis')})")
    if c["share"] is not None and c["share"] < 0.8 and c["perf"] is not None:
        out.append(f"Caution: benchmarks cover only {round(c['share'] * 100)}% of the performance mix")
    if c["missing"]:
        out.append(f"No data for {', '.join(c['missing'])}: scored as neutral (50)")
    return out


def _cache_view(c, plan):
    """Cache facts for one result: does it cache, is it warm for this conversation, what caching saves this turn."""
    cand = c["est"]["cand"]
    prompt = c["plan"]["prefix"] + c["plan"]["new"]
    inp, outp, cr, cw = convcost.prices(cand, prompt)
    no_cache = (prompt * inp + (c["out_tok"] + c["est"]["think"]) * outp) / 1e6
    return {"supported": cr is not None, "warm": bool(c["is_cur"] and plan["warm"]), "cached_tokens": c["est"]["cached_first"],
            "read_per_m": cr, "write_per_m": cw, "saved_this_turn_usd": round(no_cache - c["usd"], 6)}


def _switching(cands, plan, req, out_tok, weights=None, target=None, floor=None, sim_turns=50):
    """Stay on the current model (warm cache) or switch (cold cache on the new model)? Compared over the horizon."""
    cur_m = plan["current"]
    min_gain = req["min_switch_gain"] if req["min_switch_gain"] is not None else 2.0
    base = {"current_model": req["current_model"], "known": cur_m is not None, "min_switch_gain": min_gain,
            "horizon_turns": plan["turns"],
            "cache": {"supported": plan["current_supports_cache"], "warm": plan["warm"], "cached_tokens": plan["warm_tokens"],
                      "ttl_seconds": plan["ttl"], "seconds_since_last_request": plan["age"],
                      "expires_in_seconds": max(0, round(plan["ttl"] - plan["age"])) if plan["warm"] else 0},
            "excluded_reason": None}
    if cur_m is None:
        return {**base, "recommendation": "switch" if cands else "no_alternative",
                "best_alternative": cands[0]["m"]["id"] if cands else None,
                "reason": "The current model is not in today's market data (unknown id or no longer sold); use the top result."}
    cur = next((c for c in cands if c["is_cur"]), None)
    alt = next((c for c in cands if not c["is_cur"]), None)
    if alt is None:
        return {**base, "recommendation": "stay", "best_alternative": None, "reason": "No other model passes your filters."}

    def sim(c, warm):
        w, cp = plan["warm_tokens"] if warm else 0, c["plan"]
        per, _ = convcost.simulate(c["est"]["cand"], cp["prefix"], cp["new"], c["out_tok"], max(plan["turns"], sim_turns), w,
                                   cp["tokens_per_turn"], plan["min_cacheable"], c["est"]["think"])
        return per

    alt_per = sim(alt, False)
    out = {**base, "current_name": cur_m["name"], "best_alternative": alt["m"]["id"], "best_alternative_name": alt["m"]["name"],
           "best_alternative_score": alt["score"]}
    if cur is None:
        return {**out, "recommendation": "switch", "current_score": None,
                "reason": "Your current model does not pass this request's filters, limits or requirements; switch to the top result."}
    stay_per = sim(cur, plan["warm"])
    h = plan["turns"]
    # after a retry or a failing tool loop, moving up to a better model clears a lower bar (moving down does not)
    esc = int(((req.get("_triage") or {}).get("escalation") or {}).get("level") or 0)
    if esc and alt["perf"] is not None and cur["perf"] is not None and alt["perf"] > cur["perf"]:
        min_gain = round(min_gain * ESCALATION_UPGRADE_BAR, 2)
        out["min_switch_gain"] = min_gain
        out["escalated"] = True
    stay_h, alt_h = sum(stay_per[:h]), sum(alt_per[:h])
    gain = round(alt["score"] - cur["score"], 2)
    be = convcost.breakeven(stay_per, alt_per)
    lost = 0.0
    if plan["warm"]:
        th, ap = alt["est"]["think"], alt["plan"]
        cold1, _ = convcost.simulate(alt["est"]["cand"], ap["prefix"], ap["new"], alt["out_tok"], 1, 0, None, plan["min_cacheable"], th)
        warm1, _ = convcost.simulate(alt["est"]["cand"], ap["prefix"], ap["new"], alt["out_tok"], 1, plan["warm_tokens"], None,
                                     plan["min_cacheable"], th)
        lost = max(0.0, cold1[0] - warm1[0])
    out.update({
        "current_score": cur["score"], "score_gain": gain, "switching_cost_usd": round(lost, 6),
        "stay_horizon_usd": round(stay_h, 6), "switch_horizon_usd": round(alt_h, 6), "horizon_savings_usd": round(stay_h - alt_h, 6),
        "switch_now_extra_usd": round(alt_per[0] - stay_per[0], 6),
        "breakeven_turn": be,
    })
    # a cheaper model of (nearly) the same quality, judged on cost alone
    perf_cur = cur["perf"]
    eq = None
    if perf_cur is not None:
        for c in cands:
            if c["is_cur"] or c["perf"] is None or c["perf"] < perf_cur - 2:
                continue
            per = sim(c, False)
            saving = stay_h - sum(per[:h])
            if saving > 0 and (eq is None or saving > eq["horizon_savings_usd"]):
                eq = {"model": c["m"]["id"], "performance": c["perf"], "horizon_savings_usd": round(saving, 6),
                      "breakeven_turn": convcost.breakeven(stay_per, per)}
    out["cheaper_equivalent"] = eq
    if not plan["warm"]:
        cache_txt = "Your cache is cold (expired, unsupported or too short), so switching carries no cache penalty right now"
    elif out["switch_now_extra_usd"] > 0:
        cache_txt = (f"Your cache is warm ({plan['warm_tokens']:,} tokens, ~{out['cache']['expires_in_seconds']} s left), so switching "
                     f"costs {_usd(out['switch_now_extra_usd'])} more on the first turn")
    else:
        cache_txt = (f"Your cache is warm ({plan['warm_tokens']:,} tokens), but the alternative is cheaper even after paying "
                     "full price to rebuild it")
    if gain >= min_gain:
        rec = "switch"
        why = f"{alt['m']['id']} scores {gain:+.1f} higher with cache costs priced in (threshold {min_gain:g})."
    else:
        rec = "stay"
        why = f"The best alternative scores only {gain:+.1f} against your current model with cache costs priced in (threshold {min_gain:g})."
    if be == 1:
        why += " Switching to it is cheaper from the first turn."
    elif be:
        why += f" Switching to it breaks even on cost at turn {be}."
    elif stay_h < alt_h:
        why += " It never catches up on cost within 50 turns."
    if rec == "stay" and eq and eq["breakeven_turn"] and eq["breakeven_turn"] <= h:
        why += (f" For cost alone, {eq['model']} is about as good and saves {_usd(eq['horizon_savings_usd'])} over {h} turns "
                f"(breaks even at turn {eq['breakeven_turn']}).")
    out.update(recommendation=rec, reason=f"{why} {cache_txt}.")
    if req.get("cost_scale") == "anchored" and weights:
        out["ledger"] = _ledger(cur, alt, plan, out_tok, weights, min_gain, gain, target, floor)
        out["ledger"]["summary"] = _ledger_summary(out["ledger"], plan, rec)
        out["reason"] = out["ledger"]["summary"]
    return out


FACTOR_LABELS = {"performance": "quality", "savings": "cost", "latency": "speed", "reliability": "reliability",
                 "context": "context", "recency": "recency", "headroom": "headroom", "format": "JSON mode"}


def _ledger(cur, alt, plan, out_tok, weights, min_gain, gain, target, floor):
    """The switch decision in dollars: what the conversation costs on each side this call (cache reads when staying,
    porting it when switching), the call itself, the cost of coming back, the net, and how the mode's weights turn
    quality, cost and speed differences into the score gap compared with the threshold."""
    ci, ctx_i, in_i, cr_i, _ = _context_usd(cur, plan)
    ca, ctx_a, in_a, cr_a, wp_a = _context_usd(alt, plan)
    basis = alt.get("cost_basis") or "move"
    h = max(1, plan["turns"])
    if basis == "hop":
        stay_usd, switch_usd = cur["usd"], alt["usd"] + alt.get("return_usd", 0.0)
    else:
        stay_usd, switch_usd = cur["horizon"] / h, alt["horizon"] / h
    net = stay_usd - switch_usd

    def val(c, k):
        v = c["scored"].get(k)
        return NEUTRAL if v is None else v
    parts = {FACTOR_LABELS.get(k, k): round(w * (val(alt, k) - val(cur, k)), 2) for k, w in weights.items()}
    for k in set(alt.get("adjust") or {}) | set(cur.get("adjust") or {}):   # score adjustments (context headroom)
        parts[FACTOR_LABELS.get(k, k)] = round((alt.get("adjust") or {}).get(k, 0.0) - (cur.get("adjust") or {}).get(k, 0.0), 2)
    return {
        "basis": basis, "horizon_turns": h,
        "context_tokens": plan["prefix"], "new_tokens": plan["new"], "output_tokens": out_tok,
        "stay": {"model": cur["m"]["id"], "cached_tokens": ci, "cache_read_per_m": cr_i, "input_per_m": in_i,
                 "context_usd": round(ctx_i, 6), "call_usd": round(cur["usd"], 6), "horizon_usd": round(cur["horizon"], 6)},
        "switch": {"model": alt["m"]["id"], "cached_tokens": ca, "cache_read_per_m": cr_a, "input_per_m": in_a,
                   "write_premium_per_m": wp_a or None, "context_usd": round(ctx_a, 6), "call_usd": round(alt["usd"], 6),
                   "return_usd": round(alt.get("return_usd", 0.0), 6), "horizon_usd": round(alt["horizon"], 6)},
        "transport_usd": round(ctx_a, 6),
        "context_delta_usd": round(ctx_a - ctx_i, 6),
        "stay_usd": round(stay_usd, 6), "switch_usd": round(switch_usd, 6),
        "net_usd": round(round(stay_usd, 6) - round(switch_usd, 6), 6),     # adds up as shown
        "net_percent": round(100 * net / stay_usd, 1) if stay_usd > 0 else None,
        "quality": {"current": cur["perf"], "alternative": alt["perf"], "target": target, "floor": floor,
                    "alternative_meets_target": None if target is None or alt["perf"] is None else alt["perf"] >= target},
        "score": {**parts, "total": gain, "threshold": min_gain},
    }


def _per_m(x):
    return "n/a" if x is None else f"${x:g}/M"


def _ledger_summary(L, plan, rec):
    """The ledger in plain words, for the Chooser log."""
    s, w = L["stay"], L["switch"]
    n = L["context_tokens"]
    if not n:
        stay = f"Stay on {s['model']}: no conversation yet; this call {_usd(s['call_usd'])}."
    elif s["cached_tokens"]:
        stay = (f"Stay on {s['model']}: the {n:,}-token conversation is read from its cache "
                f"({s['cached_tokens']:,} tokens at {_per_m(s['cache_read_per_m'])}) for {_usd(s['context_usd'])}")
    else:
        stay = f"Stay on {s['model']}: no warm cache, so the {n:,}-token conversation costs {_usd(s['context_usd'])} at {_per_m(s['input_per_m'])}"
    stay += f"; this call {_usd(s['call_usd'])}."
    unc = n - w["cached_tokens"]
    port = f"{unc:,} tokens at {_per_m(w['input_per_m'])}" + (f" + {_per_m(w['write_premium_per_m'])} cache write" if w["write_premium_per_m"] else "")
    if w["cached_tokens"]:
        port += f", {w['cached_tokens']:,} still cached there from earlier at {_per_m(w['cache_read_per_m'])}"
    sw = (f"Switch to {w['model']}: porting the conversation costs {_usd(L['transport_usd'])} ({port}); " if n else
          f"Switch to {w['model']}: ") + f"this call {_usd(w['call_usd'])}"
    if L["basis"] == "hop" and w["return_usd"]:
        sw += f"; coming back later re-syncs {s['model']} for {_usd(w['return_usd'])}"
    sw += "."
    net, pct = L["net_usd"], L["net_percent"]
    when = "on this call" if L["basis"] == "hop" else f"per call over {L['horizon_turns']} turns (the session moves)"
    if pct is None:
        rel = ""
    elif pct < -100:
        rel = f" ({L['switch_usd'] / L['stay_usd']:.1f}× the cost of staying)"
    else:
        rel = f" ({abs(pct):g}%)"
    money = f"Net: switching {'saves' if net >= 0 else 'costs'} {_usd(abs(net))}{rel} {when}."
    q = L["quality"]
    qual = ""
    if q["current"] is not None and q["alternative"] is not None:
        qual = f" Quality {q['alternative']:.1f} vs {q['current']:.1f}"
        if q["target"] is not None:
            qual += f"; this ask needs about {q['target']:.1f}"
        if q["floor"] is not None:
            qual += f" (floor {q['floor']:.1f})"
        qual += "."
    sc_ = L["score"]
    terms = ", ".join(f"{k} {v:+.1f}" for k, v in sc_.items() if k not in ("total", "threshold") and abs(v) >= 0.05)
    verdict = f" Weighted by the mode: {terms or 'no difference'} = {sc_['total']:+.1f} vs threshold {sc_['threshold']:g}, so {rec}."
    return f"{stay} {sw} {money}{qual}{verdict}"


def _anchor_costs(cands, plan, out_tok, paid):
    """The anchored cost scale (the Chooser). Each candidate gets `cost_ratio`, its cost relative to staying on the
    current model, and `cost_score` = 50 + COST_POINTS_PER_DECADE * log10(1 / ratio), clamped to 0-100.

    With an eligible current model, an alternative is priced the cheaper of two ways:
      hop   this call on it (its context uncached unless it still holds a cache from earlier in the session), plus
            `return_usd`: re-syncing the current model afterwards, i.e. the tokens this call adds (or the whole
            conversation, if the current model's cache would expire meanwhile) at its uncached price instead of its
            cache-read price;
      move  the whole horizon on it, against the whole horizon on the current model (the context is ported once).
    Without one, costs are relative to the geometric mean of the candidates' horizon costs (ranking only)."""
    cur = next((c for c in cands if c["is_cur"]), None)
    eps = 1e-9
    for c in cands:
        c["return_usd"], c["hop_usd"] = 0.0, c["usd"]
    if cur is None:
        ref = math.exp(sum(math.log(x) for x in paid) / len(paid)) if paid else eps
        for c in cands:
            c["cost_ratio"] = max(c["horizon"], eps) / max(ref, eps)
            c["cost_basis"] = "reference"
    else:
        h = max(1, plan["turns"])
        for c in cands:
            if c["is_cur"]:
                c["cost_ratio"], c["cost_basis"] = 1.0, "stay"
                continue
            c["return_usd"] = _return_usd(cur, plan, _hop_seconds(c)) if h > 1 else 0.0
            c["hop_usd"] = c["usd"] + c["return_usd"]
            hop = max(c["hop_usd"], eps) / max(cur["usd"], eps)
            move = max(c["horizon"], eps) / max(cur["horizon"], eps)
            c["cost_ratio"], c["cost_basis"] = (hop, "hop") if hop <= move else (move, "move")
    for c in cands:
        c["cost_score"] = max(0.0, min(100.0, 50.0 - COST_POINTS_PER_DECADE * math.log10(max(c["cost_ratio"], eps))))
        c["cost_ratio"] = round(c["cost_ratio"], 4)


def _hop_seconds(c):
    lat = c["m"].get("latency") or {}
    if lat.get("ttft_s") is None and not lat.get("tokens_per_s"):
        return HOP_SECONDS_DEFAULT
    return (lat.get("ttft_s") or 1.0) + (c["out_tok"] + c["est"]["think"]) / max(lat.get("tokens_per_s") or 60, 1)


def _return_usd(cur, plan, hop_seconds):
    """What leaving the current model for one call costs when the session comes back to it: the tokens added
    meanwhile are re-sent at its uncached price (input + any write premium) instead of its cache-read price, or the
    whole conversation if its cache is cold or would expire during the hop. 0 when it has no prompt cache."""
    cp, out_tok = cur["plan"], cur["out_tok"]
    prompt = cp["prefix"] + cp["new"]
    inp, _, cr, cw = convcost.prices(cur["est"]["cand"], prompt + out_tok)
    if cr is None or prompt + out_tok < plan["min_cacheable"]:
        return 0.0
    premium = inp + max(0.0, (cw or 0) - inp) - cr
    survives = plan["warm"] and (plan["ttl"] - plan["age"]) > hop_seconds
    resync = cp["new"] + out_tok if survives else prompt + out_tok
    return max(0.0, resync * premium / 1e6)


def _context_usd(c, plan):
    """(context tokens cached on this model, $ for the conversation so far on it this call): cached tokens at the
    cache-read price, the rest at the input price plus any cache-write premium."""
    cp = c["plan"]
    prompt = cp["prefix"] + cp["new"]
    inp, _, cr, cw = convcost.prices(c["est"]["cand"], prompt)
    cached = c["est"]["cached_first"]
    premium = max(0.0, (cw or 0) - inp) if cr is not None and cw is not None and prompt >= plan["min_cacheable"] else 0.0
    return cached, (cached * (cr or 0) + (cp["prefix"] - cached) * (inp + premium)) / 1e6, inp, cr, premium


def _tokenizer_factors(cands):
    """{vendor: {"factor", "observations"}} for the vendors among the candidates whose tokens differ from the estimate's
    or that have measurements."""
    out = {}
    for c in cands:
        f, n = c["tokenizer"]
        if f != 1.0 or n:
            out.setdefault(calibration_mod.vendor_of(c["m"]["id"]) or c["vendor"], {"factor": f, "observations": n})
    return out


def billed_plan(plan, out_tok, factor):
    """The conversation plan and answer size in a model's own tokens: the client's estimates (about 4 characters a
    token) times its vendor's tokenizer factor. Cache sizes the providers reported and the reasoning estimate are in
    the model's tokens already, so they are not scaled."""
    if factor == 1.0:
        return plan, out_tok
    return ({**plan, "prefix": round(plan["prefix"] * factor), "new": round(plan["new"] * factor),
             "tokens_per_turn": round(plan["tokens_per_turn"] * factor)}, round(out_tok * factor))


def _thinker(think, m):
    """Reasoning tokens per turn for model m on a channel (None without an estimator)."""
    if think is None:
        return None
    return lambda c: think(m, c)


def performance_of(snapshot, model_id, mix, cover_mix=None):
    """Benchmark performance (0-100) of one model on a performance mix, scored exactly as rank() scores a candidate
    (cover_mix: the mode's prior, when the mix is a blend). None if the model is unknown or lacks the data."""
    m = _find_model(snapshot, model_id) if model_id and mix else None
    if m is None:
        return None
    cat = {d: (m["scores"].get(d) or {}).get("s") for d in DIMENSIONS}
    priors = (snapshot["config"].get("scoring") or {}).get("priors")
    if cover_mix:
        _, share = sc.fit_score(cat, cover_mix, 0.0)
        return sc.fit_score(cat, mix, 0.0, priors)[0] if share >= 0.5 else None
    return sc.fit_score(cat, mix, 0.5, priors)[0]


def quote(snapshot, req, tri, model_id, warm=False):
    """Price one model for this request regardless of filters (a baseline, e.g. the agent's configured default model).

    warm=True prices it with the conversation's warm prompt cache, as if it served the last turn. None if the model is
    unknown or has no price.
    """
    m = _find_model(snapshot, model_id)
    if m is None:
        return None
    cur = _find_model(snapshot, req["current_model"]) if req.get("current_model") else None
    serving = cur is not None and cur["base"] == m["base"]   # the model the session's cache is really on
    plan = conversation_plan({**req, "current_model": m["id"]}, tri, snapshot["config"].get("cache") or {}, snapshot)
    out_tok = int(req["expected_output_tokens"] or tri["suggested_output_tokens"])
    vendor = "meta" if m["vendor"] == "meta-llama" else m["vendor"]
    tf = calibration_mod.tokenizer_factor(req.get("_calibration"), calibration_mod.vendor_of(m["id"]) or vendor)[0]
    mp, out_tok = billed_plan(plan, out_tok, tf)
    w = None
    if warm and plan["warm"]:
        # The session's own cache when this is the model it is on. A model that only might have served it (the agent's
        # default) would hold the whole conversation in its own tokens, with whichever of its providers served it:
        # passing the incumbent's cache provider (e.g. an upstream of another vendor's model) never matched one of its
        # channels and priced the default cold on every call, overstating savings against it by 4-25x.
        w = {"tokens": plan["warm_tokens"], "provider": plan["provider"]} if serving else {"tokens": mp["prefix"], "provider": None}
    est = convcost.best_channel(m["cost"].get("channels"), mp["prefix"], mp["new"], out_tok, plan["turns"], w,
                                mp["tokens_per_turn"], plan["min_cacheable"], _thinker(req.get("_think"), m))
    if est is None:
        return None
    bd = convcost.breakdown(est["cand"], mp["prefix"], mp["new"], out_tok, est["cached_first"], plan["min_cacheable"],
                            est["think"])
    return {"model": m["id"], "name": m["name"], "estimated_request_usd": round(est["first"], 6), "horizon_usd": round(est["total"], 6),
            "prices_per_m": bd["prices_per_m"], "breakdown": bd["usd"], "reasoning_tokens": est["think"],
            "horizon_turns": plan["turns"], "provider": est["provider"], "via": est["cand"].get("via"), "channel": est["channel"],
            "cached_tokens": est["cached_first"], "tokenizer_factor": tf}


def options(snapshot):
    """What /v1/rank accepts, with the values present in today's data (for docs, forms and validation)."""
    models = snapshot["models"]
    countries, vendors = {}, {}
    vcfg = snapshot["config"].get("vendors") or {}
    for m in models:
        c = m.get("country") or "unknown"
        countries[c] = countries.get(c, 0) + 1
        v = "meta" if m["vendor"] == "meta-llama" else m["vendor"]
        vendors[v] = vendors.get(v, 0) + 1
    return {
        "factors": FACTORS,
        "dimensions": {d: snapshot["config"]["categories"][d]["label"] for d in DIMENSIONS if d in snapshot["config"]["categories"]},
        "task_types": {k: {"label": v[0], "dimensions": v[1]} for k, v in triage_mod.TASKS.items()},
        "countries": dict(sorted(countries.items(), key=lambda kv: -kv[1])),
        "vendors": {v: {"label": (vcfg.get(v) or {}).get("label"), "country": (vcfg.get(v) or {}).get("country"), "models": n}
                    for v, n in sorted(vendors.items(), key=lambda kv: -kv[1])},
        "models": len(models),
        "open_weight_models": sum(1 for m in models if m.get("open_weights")),
        "generated_at": snapshot["generated_at"],
        "limits": {"max_results": MAX_LIMIT, "max_prompt_chars": MAX_PROMPT, "max_messages": MAX_MESSAGES},
        "cache": snapshot["config"].get("cache") or {},
    }
