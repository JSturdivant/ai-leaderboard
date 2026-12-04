"""Model Selection API (POST /v1/select): one routing decision per LLM call, for agent runtimes.

Built for Hermes Agent (the plugin in integrations/hermes/), shaped so an OpenClaw client can send the same payload.
Before every model call the agent sends what it is about to send (prompt, conversation, tools), the model the
session is on (the incumbent, whose prompt cache may be warm), constraints (providers it can call, countries,
allow/deny lists, cost caps, a session budget) and weights. The answer is one model + provider, the expected cost of
the request, and the savings against staying on the incumbent and against the agent's configured default model.

Fast and local: no LLM is called. The request is classified by the stdlib naive-Bayes triage (triage.py) over a
bounded window of the conversation (system prompt head + the last few messages), cached by content hash, and every
purchasable model is scored by the ranker (ranker.py) with cache-aware costs (convcost.py). Typical: a few ms.

Decision rules:
* the incumbent is `incumbent.model`, else `default_model` (first call of a session: same model, cold cache);
* the ranker's switching block decides stay / switch: switch only when the best alternative beats the incumbent by
  `options.min_switch_gain` points (default 2) with cache costs priced in; inside a tool loop (api_call_index > 1)
  the bar is `options.mid_turn_switch_gain` (default 8), since a switch there throws away a cache built seconds ago;
* an incumbent that fails a constraint (excluded model, over budget, context too small...) is always switched away from.
"""

import hashlib
import json
import secrets
import threading
import time
from collections import OrderedDict

from . import ranker
from . import triage as triage_mod

SelectError = ranker.RankError

PROVIDER_ALIASES = {"nous-portal": "nous", "nousresearch": "nous", "nous_portal": "nous", "open-router": "openrouter",
                    "gemini": "google", "google-gemini": "google", "x-ai": "xai", "z-ai": "zai", "zhipu": "zai",
                    "kimi": "moonshot", "kimi-coding": "moonshot", "moonshotai": "moonshot", "dashscope": "alibaba",
                    "qwen": "alibaba", "openai-codex": "openai", "mistralai": "mistral"}
ROUTERS = {"openrouter", "nous"}  # model ids there are the market ids (vendor/model)
TRIAGE_MESSAGES = 8
TRIAGE_CHARS = 6000
SYSTEM_CHARS = 2000
TOOL_CHARS = 300
TRIAGE_CACHE = 4096
VIEW_CACHE = 32

_lock = threading.Lock()
_triage_cache = OrderedDict()
_view_cache = OrderedDict()

TOP_FIELDS = {"prompt", "messages", "task", "tools", "response_format", "incumbent", "default_model", "metadata",
              "constraints", "weights", "performance", "options", "agent"}
META_FIELDS = {"input_tokens", "prefix_tokens", "cached_tokens", "expected_output_tokens", "max_output_tokens",
               "seconds_since_last_request", "expected_turns", "tokens_per_turn", "api_call_index", "turn_index",
               "session_spend_usd", "session_id", "platform", "cache_provider"}
CONSTRAINT_FIELDS = {"providers", "countries", "exclude_countries", "include_unknown_country", "models", "exclude_models",
                     "vendors", "exclude_vendors", "open_weights", "reasoning", "require_tools", "require_vision",
                     "min_context", "max_cost_per_request", "max_input_cost", "max_output_cost", "max_blended_cost",
                     "session_budget_usd", "min_performance", "min_reliability", "max_age_days", "free"}
OPTION_FIELDS = {"min_switch_gain", "mid_turn_switch_gain", "alternatives", "explain", "horizon_turns"}


# ── request parsing ─────────────────────────────────────────────────────────────────
def _obj(body, key, allowed):
    v = body.get(key)
    if v is None:
        return {}
    if not isinstance(v, dict):
        raise SelectError(key, "must be an object")
    for k in v:
        if k not in allowed:
            raise SelectError(f"{key}.{k}", f"unknown field (expected one of: {', '.join(sorted(allowed))})")
    return v


def norm_provider(p):
    p = str(p).strip().lower()
    return PROVIDER_ALIASES.get(p, p)


def _model_id(v, field):
    if v is None:
        return None
    if not isinstance(v, str) or "/" not in v or len(v) > 120:
        raise SelectError(field, "must be a model id like vendor/model")
    return v.strip().lower()


def parse(body):
    """Validate a /v1/select body. Returns (rank request for ranker.rank, selection context). Raises SelectError."""
    if not isinstance(body, dict):
        raise SelectError("body", "expected a JSON object")
    unknown = sorted(set(body) - TOP_FIELDS)
    if unknown:
        raise SelectError(unknown[0], f"unknown field (expected one of: {', '.join(sorted(TOP_FIELDS))})")
    meta = _obj(body, "metadata", META_FIELDS)
    con = _obj(body, "constraints", CONSTRAINT_FIELDS)
    opt = _obj(body, "options", OPTION_FIELDS)
    agent = body.get("agent")
    if agent is not None and not isinstance(agent, (str, dict)):
        raise SelectError("agent", 'must be a string or an object like {"name": "hermes", "version": "0.19.0"}')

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
            raise SelectError("constraints.providers", 'must be a non-empty list of provider ids, e.g. ["openrouter", "nous"]')
        providers = sorted({norm_provider(p) for p in providers})

    # session budget: what is left caps this request
    max_req = con.get("max_cost_per_request")
    budget, spent = con.get("session_budget_usd"), meta.get("session_spend_usd")
    for k, v in (("constraints.session_budget_usd", budget), ("metadata.session_spend_usd", spent)):
        ranker._num(v, k, 0, 1e7)
    remaining = None
    if budget is not None:
        remaining = max(0.0, float(budget) - float(spent or 0))
        max_req = remaining if max_req is None else min(float(max_req), remaining)

    call_idx = meta.get("api_call_index")
    if call_idx is not None and (isinstance(call_idx, bool) or not isinstance(call_idx, int) or call_idx < 1):
        raise SelectError("metadata.api_call_index", "must be an integer >= 1 (1 = first model call of the user turn)")
    mid_turn = bool(call_idx and call_idx > 1)
    base_gain = ranker._num(opt.get("min_switch_gain"), "options.min_switch_gain", 0, 100)
    mid_gain = ranker._num(opt.get("mid_turn_switch_gain"), "options.mid_turn_switch_gain", 0, 100)
    gain = (mid_gain if mid_gain is not None else 8.0) if mid_turn else (base_gain if base_gain is not None else 2.0)
    alts = opt.get("alternatives", 3)
    if isinstance(alts, bool) or not isinstance(alts, int) or not 0 <= alts <= 10:
        raise SelectError("options.alternatives", "must be an integer from 0 to 10")
    explain = opt.get("explain", True)
    if not isinstance(explain, bool):
        raise SelectError("options.explain", "must be true or false")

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
        "weights": body.get("weights"), "performance": body.get("performance"),
        "filters": {k: v for k, v in filters.items() if v is not None},
        "limits": {k: v for k, v in {"max_cost_per_request": max_req, "max_input_cost": con.get("max_input_cost"),
                                     "max_output_cost": con.get("max_output_cost"),
                                     "max_blended_cost": con.get("max_blended_cost")}.items() if v is not None},
        "current_model": incumbent or default,
        "cache": {k: v for k, v in {"cached_tokens": meta.get("cached_tokens"),
                                    "seconds_since_last_request": meta.get("seconds_since_last_request"),
                                    "expected_turns": opt.get("horizon_turns") or meta.get("expected_turns"),
                                    "tokens_per_turn": meta.get("tokens_per_turn"),
                                    "provider": meta.get("cache_provider")}.items() if v is not None},
        "min_switch_gain": gain,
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
    req = ranker.parse(rank_body)
    if max_out is not None and req["expected_output_tokens"] is None:
        req["_max_output_tokens"] = float(max_out)
    ctx = {"incumbent": incumbent, "incumbent_provider": norm_provider(inc_provider) if inc_provider else None,
           "default": default, "providers": providers, "alternatives": alts, "explain": explain, "mid_turn": mid_turn,
           "switch_gain": gain, "budget_remaining": remaining, "agent": agent,
           "session_id": meta.get("session_id") if isinstance(meta.get("session_id"), str) else None}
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
    """System prompt head + the last TRIAGE_MESSAGES messages, each clipped: what the classifier needs, bounded."""
    if not isinstance(msgs, list):
        return msgs
    head = 0
    while head < min(2, len(msgs)) and isinstance(msgs[head], dict) and msgs[head].get("role") in ("system", "developer"):
        head += 1
    tail = msgs[max(head, len(msgs) - TRIAGE_MESSAGES):]
    out = [{**m, "content": _clip_content(m.get("content"), SYSTEM_CHARS)} for m in msgs[:head]]
    for m in tail:
        if isinstance(m, dict):
            keep = {k: m[k] for k in ("role", "tool_calls", "function_call", "name") if k in m}
            if "tool_calls" in keep:
                keep["tool_calls"] = [{"type": "function"}] * len(m["tool_calls"] or [])
            out.append({**keep, "content": _clip_content(m.get("content"), TRIAGE_CHARS)})
        else:
            out.append(m)
    return out


def _prefix_tokens(msgs, tools):
    k = len(msgs)
    while k > 0 and isinstance(msgs[k - 1], dict) and msgs[k - 1].get("role") == "user":
        k -= 1
    n = sum(ranker._msg_tokens(m) for m in msgs[:k] if isinstance(m, dict))
    return n + (triage_mod.estimate_tokens(json.dumps(tools)) if tools else 0)


def _new_tokens(msgs, prompt):
    k = len(msgs)
    while k > 0 and isinstance(msgs[k - 1], dict) and msgs[k - 1].get("role") == "user":
        k -= 1
    return sum(ranker._msg_tokens(m) for m in msgs[k:] if isinstance(m, dict)) + triage_mod.estimate_tokens(prompt or "")


def _tool_digest(tools):
    """Tool names and short descriptions: enough signal for the classifier, a fraction of the schema size."""
    out = []
    for t in tools or []:
        f = t.get("function", t) if isinstance(t, dict) else {}
        out.append(f"{f.get('name', '')}: {str(f.get('description', ''))[:TOOL_CHARS]}")
    return out


def classify(req):
    """Triage, cached by the content of the window it reads (agents resend the same turn many times in a tool loop)."""
    key = hashlib.sha1(json.dumps([req["prompt"], req["messages"], req["task"], _tool_digest(req["tools"]),
                                   bool(req["response_format"])], sort_keys=True, default=str).encode()).hexdigest()
    with _lock:
        hit = _triage_cache.get(key)
        if hit is not None:
            _triage_cache.move_to_end(key)
            return hit, True
    tri = triage_mod.classify(req["prompt"], req["messages"], req["task"], req["tools"], req["response_format"])
    with _lock:
        _triage_cache[key] = tri
        while len(_triage_cache) > TRIAGE_CACHE:
            _triage_cache.popitem(last=False)
    return tri, False


# ── the market slice the agent can call ─────────────────────────────────────────────
def provider_view(snap, providers):
    """snap with only the offers sold through `providers` (cheap: prices are not re-blended, picks not re-scored)."""
    if not providers:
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
    """The id to put in the request body for this provider: market ids on routers, best-effort native ids at labs."""
    if via in ROUTERS or "/" not in model_id:
        return model_id
    return model_id.split("/", 1)[1].split(":")[0]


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
    return {"expected_request_usd": c["estimated_request_usd"], "expected_horizon_usd": c["horizon_usd"],
            "horizon_turns": c["horizon_turns"], "tokens": c["tokens"], "breakdown": c["breakdown"],
            "prices_per_m": c["prices_per_m"]}


def select(snapshot, req, ctx):
    t0 = time.perf_counter()
    view = provider_view(snapshot, ctx["providers"])
    tri, cached = classify(req)
    if req.get("_max_output_tokens") and req["expected_output_tokens"] is None:
        tri = {**tri, "suggested_output_tokens": int(min(tri["suggested_output_tokens"], req["_max_output_tokens"]))}
    out = ranker.rank(view, req, tri)
    results, sw, cur = out["results"], out["switching"], out["current"]
    inc_id = req["current_model"]
    top_task = tri["task_types"][0] if tri["task_types"] else {}
    task = {"category": tri["category"], "task_type": top_task.get("type"), "label": top_task.get("label"),
            "confidence": tri["confidence"], "complexity": tri["complexity"], "language": tri["language"]["code"],
            "needs": tri["needs"], "dimensions": tri["dimensions"]}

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

    if not results:
        decision, chosen = "none", None
        reason = ("No model passes the constraints for this request (" +
                  ", ".join(f"{k}: {v}" for k, v in list(out["excluded"].items())[:4]) + "). Keep the current model.")
    elif not inc_id:
        decision, chosen = "select", results[0]
        reason = f"Best fit for this {task['label'] or task['category']} request."
    elif cur is None:
        decision, chosen = "switch", results[0]
        why = {"unknown_model": "is not in today's market data"}.get(excluded_reason,
                                                                      f"does not pass this request's constraints ({excluded_reason})")
        reason = f"The current model {why}; switching to the best fit."
    elif sw and sw.get("recommendation") == "switch":
        decision = "switch"
        chosen = next(r for r in results if not r["is_current"])
        reason = sw["reason"]
    else:
        decision, chosen = "stay", cur
        reason = (sw or {}).get("reason") or "The current model is the best fit."
    if ctx["mid_turn"] and decision == "switch" and cur is not None:
        reason += f" (Mid tool loop: switch bar raised to {ctx['switch_gain']:g} points.)"

    resp = {"object": "model.selection", "id": "sel_" + secrets.token_hex(8), "decision": decision,
            "model": chosen["model"] if chosen else (inc_id or None),
            "name": chosen["name"] if chosen else None,
            "provider": chosen["cost"]["via"] if chosen else ctx["incumbent_provider"],
            "upstream": chosen["cost"]["provider"] if chosen else None,
            "request_model": request_model(chosen["model"], chosen["cost"]["via"]) if chosen else None,
            "score": chosen["score"] if chosen else None,
            "task": task, "reason": reason}
    if chosen:
        resp["cost"] = _cost(chosen)
        req_usd, h_usd = chosen["cost"]["estimated_request_usd"], chosen["cost"]["horizon_usd"]
    else:
        req_usd = h_usd = None
    if inc_id:
        resp["incumbent"] = {"model": inc_id, "eligible": cur is not None, "excluded_reason": excluded_reason,
                             "score": cur["score"] if cur else None,
                             "expected_request_usd": inc_quote["estimated_request_usd"] if inc_quote else None,
                             "expected_horizon_usd": inc_quote["horizon_usd"] if inc_quote else None,
                             "provider": inc_quote["via"] if inc_quote else None,
                             "prices_per_m": inc_quote["prices_per_m"] if inc_quote else None,
                             "cache": {"warm": bool(sw and sw["cache"]["warm"]), "cached_tokens": sw["cache"]["cached_tokens"] if sw else 0,
                                       "expires_in_seconds": sw["cache"]["expires_in_seconds"] if sw else 0}}
    savings = {"vs_incumbent": None, "vs_default": None, "switching_cost_usd": 0.0, "breakeven_turn": None}
    if chosen and inc_quote:
        savings["vs_incumbent"] = _savings(inc_quote["estimated_request_usd"], inc_quote["horizon_usd"], req_usd, h_usd)
    if decision == "switch" and sw and cur is not None:
        savings["switching_cost_usd"] = sw.get("switching_cost_usd", 0.0)
        savings["breakeven_turn"] = sw.get("breakeven_turn")
    default = ctx["default"]
    if chosen and default:
        if default == inc_id and inc_quote:
            dq = inc_quote
        else:
            dq = ranker.quote(view, req, tri, default) or ranker.quote(snapshot, req, tri, default)
        if dq:
            resp["default"] = {"model": default, "expected_request_usd": dq["estimated_request_usd"],
                               "expected_horizon_usd": dq["horizon_usd"], "provider": dq["via"],
                               "prices_per_m": dq["prices_per_m"]}
            savings["vs_default"] = _savings(dq["estimated_request_usd"], dq["horizon_usd"], req_usd, h_usd)
    resp["savings"] = savings
    resp["alternatives"] = [{"model": r["model"], "provider": r["cost"]["via"], "score": r["score"],
                             "expected_request_usd": r["cost"]["estimated_request_usd"]}
                            for r in results if not chosen or r["model"] != chosen["model"]][: ctx["alternatives"]]
    if ctx["explain"] and chosen:
        resp["explanation"] = chosen.get("explanation", [])
    resp["constraints"] = {"providers": ctx["providers"], "candidates": out["candidates"], "excluded": out["excluded"],
                           "budget_remaining_usd": round(ctx["budget_remaining"], 6) if ctx["budget_remaining"] is not None else None,
                           "switch_gain_threshold": ctx["switch_gain"], "auto_quality_floor": out["assumptions"]["auto_quality_floor"]}
    resp["weights"] = out["weights"]
    resp["assumptions"] = out["assumptions"]
    resp["market_data_at"] = out["generated_at"]
    resp["triage_cached"] = cached
    resp["took_ms"] = round((time.perf_counter() - t0) * 1000, 2)
    return resp
