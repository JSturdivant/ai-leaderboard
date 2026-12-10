"""Context composition: what one model call is made of, in the categories an agent's context view uses.

A call is the standing instructions (system prompt, tool schemas), the earlier conversation (history), the ask, and
the current turn's tool results, plus what the model will write (the answer and its thinking). The Chooser treats
them differently (docs/CHOOSER_REVIEW.md): the triage weighs them separately, the fixed prefix and the history are
cached while tool results are new, and the window has to hold the conversation as it grows over the horizon.

The client measures the composition (`metadata.composition`, the Hermes plugin does), else the Chooser estimates it
from the messages it was sent. The response's `context` block prices each category on the chosen model, says how
full that model's window is now and at the horizon, and how much each part counted in the classification.
"""

from . import triage as triage_mod

CATEGORIES = ("system", "tools", "history", "ask", "tool_results")  # in prompt order: what a cache holds first
LABELS = {"system": "System prompt", "tools": "Tool schemas", "history": "History", "ask": "Ask",
          "tool_results": "Tool results"}
INT_FIELDS = CATEGORIES + ("tools_count", "images", "added_tokens", "added_tokens_avg")
MAX_CALLED = 50
RESERVE_TOKENS = 1024        # the window must also hold the estimate's error: max(this, RESERVE_SHARE of the prompt)
RESERVE_SHARE = 0.05
PRESSURE_FROM = 0.5          # window use at the horizon above which a model loses points
PRESSURE_POINTS = 8.0        # points lost at a full window (compaction or long-context decay within the horizon)


class CompositionError(ValueError):
    def __init__(self, field, message):
        super().__init__(f"{field}: {message}")
        self.field = field


def parse(v, field="metadata.composition"):
    """Validate a client-measured composition. Returns a dict (missing counts None) or None when absent."""
    if v is None:
        return None
    if not isinstance(v, dict):
        raise CompositionError(field, "must be an object")
    allowed = set(INT_FIELDS) | {"tools_called"}
    for k in v:
        if k not in allowed:
            raise CompositionError(f"{field}.{k}", f"unknown field (expected one of: {', '.join(sorted(allowed))})")
    out = {}
    for k in INT_FIELDS:
        x = v.get(k)
        if x is None:
            out[k] = None
            continue
        if isinstance(x, bool) or not isinstance(x, (int, float)) or not 0 <= x <= 100_000_000:
            raise CompositionError(f"{field}.{k}", "must be a number of tokens from 0 to 100000000")
        out[k] = int(x)
    called = v.get("tools_called")
    if called is not None:
        if not isinstance(called, list) or len(called) > MAX_CALLED or not all(isinstance(x, str) and 0 < len(x) <= 80 for x in called):
            raise CompositionError(f"{field}.tools_called", f"must be a list of up to {MAX_CALLED} tool names")
    out["tools_called"] = list(dict.fromkeys(called or []))
    return out


def _msg_tokens(m):
    text, _ = triage_mod._content_text(m.get("content"))
    n = triage_mod.estimate_tokens(text) + 4
    if m.get("tool_calls"):
        n += 12 * len(m["tool_calls"] or [])  # names and ids; arguments are not sent to the Chooser
    return n


def derive(messages, tools=None, prompt=None, input_tokens=None, tool_schema_tokens=None):
    """The composition estimated from the request itself (when the client sent none). A trimmed conversation is
    topped up to the client's `input_tokens`: what is missing is older history."""
    msgs = [m for m in (messages or []) if isinstance(m, dict)]
    parts = triage_mod.split_call(prompt, msgs)
    comp = {k: 0 for k in CATEGORIES}
    comp["system"] = sum(_msg_tokens(m) for m in parts["system"])
    comp["history"] = sum(_msg_tokens(m) for m in parts["before"])
    comp["ask"] = sum(_msg_tokens(m) for m in parts["ask_messages"]) + triage_mod.estimate_tokens(prompt or "")
    comp["tool_results"] = sum(_msg_tokens(m) for m in parts["turn"])
    comp["tools"] = int(tool_schema_tokens) if tool_schema_tokens is not None else \
        sum(triage_mod.estimate_tokens(str(t)) for t in (tools or []))
    if input_tokens is not None and input_tokens > sum(comp.values()):
        comp["history"] += int(input_tokens) - sum(comp.values())
    comp["tools_count"] = len(tools or [])
    comp["tools_called"] = list(dict.fromkeys(triage_mod.called_tools(msgs)))[:MAX_CALLED]
    comp["images"] = sum(triage_mod._content_text(m.get("content"))[1] for m in msgs)
    comp["added_tokens"] = comp["added_tokens_avg"] = None
    return comp


def fill(comp, derived, input_tokens=None):
    """A client composition with any missing category taken from the derived one; scaled to `input_tokens` when the
    client's own total disagrees by more than a few percent (the total is what is billed)."""
    out = dict(derived)
    for k, v in comp.items():
        if v is not None and v != []:
            out[k] = v
    total = sum(out[k] or 0 for k in CATEGORIES)
    if input_tokens and total and abs(total - input_tokens) / input_tokens > 0.05:
        f = input_tokens / total
        out.update({k: int(round((out[k] or 0) * f)) for k in CATEGORIES})
    return out


def reserve(prompt_tokens):
    return int(max(RESERVE_TOKENS, RESERVE_SHARE * prompt_tokens))


def window(ctx_len, prompt_tokens, out_tokens, think_tokens, turns, tokens_per_turn):
    """How full a model's context window is now and at the end of the horizon (each turn adds its answer and the next
    turn's new tokens; thinking is not kept in the history). Returns the numbers and the score points it loses."""
    need_now = prompt_tokens + out_tokens + think_tokens
    need_h = prompt_tokens + max(0, turns - 1) * (out_tokens + tokens_per_turn) + out_tokens + think_tokens
    res = reserve(prompt_tokens)
    if not ctx_len:
        return {"context_window": None, "needed_now": need_now, "needed_at_horizon": need_h, "reserve": res,
                "utilization": None, "utilization_at_horizon": None, "free": None, "pressure_points": 0.0}
    u_now, u_h = need_now / ctx_len, need_h / ctx_len
    points = PRESSURE_POINTS * max(0.0, min(1.0, (u_h - PRESSURE_FROM) / (1 - PRESSURE_FROM)))
    return {"context_window": int(ctx_len), "needed_now": int(need_now), "needed_at_horizon": int(need_h), "reserve": res,
            "utilization": round(u_now, 3), "utilization_at_horizon": round(u_h, 3), "free": int(ctx_len - need_now),
            "pressure_points": round(points, 2)}


def block(comp, source, chosen, evidence_share, plan):
    """The response's `context` block: each category's tokens, share, cache state and cost on the chosen model (counted
    in its tokens: the client's estimates times its tokenizer factor); the answer and thinking; the chosen model's
    window; how much each part counted in the triage."""
    cost = (chosen or {}).get("cost") or {}
    f = cost.get("tokenizer_factor") or 1.0    # categories in the chosen model's own tokens, like its cost
    comp = {**comp, **{k: int(round((comp.get(k) or 0) * f)) for k in CATEGORIES}}
    total = sum(comp.get(k) or 0 for k in CATEGORIES) or 1
    out = {"source": source, "total_tokens": sum(comp.get(k) or 0 for k in CATEGORIES), "tokenizer_factor": f, "composition": {},
           "tools_count": comp.get("tools_count"), "tools_called": comp.get("tools_called") or [],
           "images": comp.get("images") or 0, "added_tokens": comp.get("added_tokens"),
           "growth_per_call": plan.get("tokens_per_turn"), "evidence_share": evidence_share, "output": None, "window": None}
    toks, prices = cost.get("tokens") or {}, cost.get("prices_per_m") or {}
    cached_left = int(toks.get("cached") or 0)
    inp, cr = prices.get("input"), prices.get("cache_read")
    prem = max(0.0, (prices.get("cache_write") or 0) - (inp or 0)) if prices.get("cache_write") is not None else 0.0
    for k in CATEGORIES:
        n = int(comp.get(k) or 0)
        c = min(n, cached_left)
        cached_left -= c
        usd = None
        if inp is not None:
            usd = round((c * (cr if cr is not None else inp) + (n - c) * (inp + prem)) / 1e6, 6)
        out["composition"][k] = {"label": LABELS[k], "tokens": n, "share": round(n / total, 3), "cached_tokens": c,
                                 "cached": n > 0 and c >= n, "usd": usd}
    if chosen:
        bd = cost.get("breakdown") or {}
        out["output"] = {"answer_tokens": toks.get("output"), "thinking_tokens": toks.get("reasoning") or 0,
                         "usd": round((bd.get("output") or 0) + (bd.get("reasoning") or 0), 6)}
        out["window"] = chosen.get("context_window")
    return out
