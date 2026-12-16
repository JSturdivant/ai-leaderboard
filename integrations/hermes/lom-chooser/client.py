"""Agent-agnostic core of the League of Models Chooser client (standard library only).

Hermes glue lives in __init__.py; an OpenClaw adapter can reuse everything here. Responsibilities:

* Config: environment variables + an optional dict from the host agent's config file.
* Preferences: what goes into each request, layered default (config) <- profile <- session overrides. A profile is
  a local one from the config's `profiles:` or one of the workspace's Picks aliases (resolved by the server);
  session overrides come from `/chooser set ...` or the `chooser_preferences` tool and end with the session.
* build_payload(): turn an OpenAI-style chat request into a compact POST /v1/choose body (trimmed conversation,
  tool digests, exact-ish token counts for the whole request, session cache state, constraints, weights).
* ChooserClient: a keep-alive HTTP client with a short timeout and a circuit breaker. It never raises: any failure
  returns None and the agent's request goes out unchanged (fail-open).
* Session / Ledger: per-session incumbent model, prompt-cache age, realized spend and savings.
* apply_decision(): rewrite the request's model and reasoning level when the host can apply the choice in place.

The Chooser only recommends; the request always goes from Hermes to the provider with Hermes' own keys.
"""

import copy
import hashlib
import http.client
import io
import json
import os
import tarfile
import threading
import time
import urllib.parse

VERSION = "1.9.0"
CLIENT = f"lom-chooser/{VERSION}"
DEFAULT_BASE_URL = "https://modelfit.3-210-251-208.sslip.io"
TRIAGE_MESSAGES = 8
TRIAGE_CHARS = 6000
SYSTEM_CHARS = 2000
TOOL_DESC_CHARS = 300
MODES = ("apply", "advise", "off")
MODE_ALIASES = {"route": "apply", "on": "apply"}       # "route" was the 1.0 name
# Hermes provider ids -> League of Models provider ids (who you pay)
PROVIDER_MAP = {"openrouter": "openrouter", "nous": "nous", "nous-portal": "nous", "nousresearch": "nous",
                "anthropic": "anthropic", "openai": "openai", "openai-codex": "openai", "gemini": "google",
                "google": "google", "xai": "xai", "deepseek": "deepseek", "mistral": "mistral", "zai": "zai",
                "kimi-coding": "moonshot", "minimax": "minimax", "alibaba": "alibaba", "xiaomi": "xiaomi"}
# where model ids are the market ids (vendor/model), so a choice can be applied by rewriting `model`
REWRITABLE = {"openrouter", "nous"}
EFFORTS = ("minimal", "low", "medium", "high", "xhigh")

# ── what a preference can set (validated here, so a typo never reaches the API and fails every call) ──────────
LIST, BOOL, NUM, INT, TEXT = "list", "bool", "number", "integer", "text"
FIELDS = {
    "constraints": {"providers": LIST, "countries": LIST, "exclude_countries": LIST, "models": LIST,
                    "exclude_models": LIST, "vendors": LIST, "exclude_vendors": LIST, "include_unknown_country": BOOL,
                    "open_weights": BOOL, "reasoning": BOOL, "require_tools": BOOL, "require_vision": BOOL, "free": BOOL,
                    "min_context": INT, "max_cost_per_request": NUM, "max_input_cost": NUM, "max_output_cost": NUM,
                    "max_blended_cost": NUM, "session_budget_usd": NUM, "min_performance": NUM, "min_reliability": NUM,
                    "max_age_days": INT},
    "options": {"min_switch_gain": NUM, "sufficiency": TEXT, "mid_turn_switch_gain": NUM, "alternatives": INT, "horizon_turns": INT,
                "reasoning_effort": ("auto", "off") + EFFORTS, "max_reasoning_effort": EFFORTS},
    "weights": {k: NUM for k in ("performance", "savings", "latency", "reliability", "context", "recency", "quality",
                                 "cost", "price", "speed", "uptime", "coding", "agentic", "reasoning", "math", "chat",
                                 "multimodal", "enterprise")},
    "performance": {k: NUM for k in ("coding", "agentic", "reasoning", "math", "chat", "multimodal", "enterprise")},
    "tradeoff": {"performance": NUM, "cost": NUM, "speed": NUM, "auto": BOOL},
    "session": {"profile": TEXT, "chooser_mode": TEXT, "task": TEXT, "mode": MODES + tuple(MODE_ALIASES), "every_call": BOOL},
}
CAPS = ("max_cost_per_request", "max_input_cost", "max_output_cost", "max_blended_cost", "session_budget_usd")
SHORTCUTS = {"budget": "constraints.session_budget_usd", "max_cost": "constraints.max_cost_per_request",
             "deny": "constraints.exclude_models", "allow": "constraints.models", "effort": "options.reasoning_effort",
             "country": "constraints.countries", "exclude_country": "constraints.exclude_countries"}
# a value that means "no such setting": parse_value returns REMOVE for it, and setting it drops the setting
REMOVE = None
REMOVE_WORDS = ("", "none", "null", "any", "all", "*", "unset", "remove")
COUNTRY_LISTS = ("countries", "exclude_countries")


def _truthy(v):
    return str(v).strip().lower() in ("1", "true", "yes", "on")


def _csv(v):
    if v is None or v == "":
        return None
    if isinstance(v, (list, tuple)):
        return [str(x).strip() for x in v if str(x).strip()]
    return [x.strip() for x in str(v).split(",") if x.strip()]


def _env(env, name, legacy=True):
    """LOM_CHOOSER_<name>, falling back to the 1.0 name LOM_ROUTER_<name>."""
    v = env.get("LOM_CHOOSER_" + name)
    if (v is None or v == "") and legacy:
        v = env.get("LOM_ROUTER_" + name)
    return v if v not in (None, "") else None


def norm_mode(m, default="apply"):
    m = MODE_ALIASES.get(str(m or "").strip().lower(), str(m or "").strip().lower())
    return m if m in MODES else default


class PrefError(ValueError):
    pass


def resolve_key(key):
    """'weights.cost' or a bare 'cost' -> ('weights', 'cost')."""
    key = SHORTCUTS.get(key.strip().lower(), key.strip().lower())
    if "." in key:
        group, field = key.split(".", 1)
        group = {"constraint": "constraints", "option": "options", "weight": "weights",
                 "trade-off": "tradeoff"}.get(group, group)
        if group in FIELDS and field in FIELDS[group]:
            return group, field
        raise PrefError(f"unknown setting {key!r}")
    for group in ("session", "constraints", "options", "weights"):
        if key in FIELDS[group]:
            return group, key
    raise PrefError(f"unknown setting {key!r}; try one of: " + ", ".join(
        f"{g}.<{'|'.join(list(FIELDS[g])[:4])}…>" for g in ("constraints", "weights", "options")) + ", profile, mode")


def _is_remove(raw):
    if raw is None or (isinstance(raw, (list, tuple)) and not any(str(x).strip() for x in raw)):
        return True
    return isinstance(raw, str) and raw.strip().lower() in REMOVE_WORDS


def parse_value(group, field, raw):
    """The validated value, or REMOVE for a value that means "drop this setting" (null, "", [], "none", "any"...)."""
    kind = FIELDS[group][field]
    if _is_remove(raw) and (kind == LIST or raw is None or str(raw).strip().lower() in ("", "null", "unset", "remove")):
        return REMOVE
    if isinstance(kind, tuple):
        v = str(raw).strip().lower()
        if v not in kind:
            raise PrefError(f"{group}.{field} must be one of: {', '.join(kind)}")
        return v
    if kind == LIST:
        v = _csv(raw)
        if not v:
            raise PrefError(f"{group}.{field} must be a comma-separated list")
        if any(x.lower() in REMOVE_WORDS for x in v):
            raise PrefError(f"{group}.{field}: to drop it, unset it or set it to none (not mixed with other values)")
        if field in COUNTRY_LISTS:
            bad = [x for x in v if len(x) != 2 or not x.isalpha()]
            if bad:
                raise PrefError(f"{group}.{field} takes two-letter country codes like US,FR (got {', '.join(bad)})")
            v = [x.upper() for x in v]
        return v
    if kind == BOOL:
        if isinstance(raw, bool):
            return raw
        v = str(raw).strip().lower()
        if v in ("1", "true", "yes", "on"):
            return True
        if v in ("0", "false", "no", "off"):
            return False
        raise PrefError(f"{group}.{field} must be true or false")
    if kind in (NUM, INT):
        try:
            v = float(raw) if kind == NUM else int(float(raw))
        except (TypeError, ValueError):
            raise PrefError(f"{group}.{field} must be a number") from None
        if v < 0:
            raise PrefError(f"{group}.{field} must be >= 0")
        return v
    v = str(raw).strip()
    if not 0 < len(v) <= 200:
        raise PrefError(f"{group}.{field} must be a short text")
    return v


def parse_assignments(text):
    """'weights.cost=0.6 providers=openrouter,nous' -> [(group, field, value)]."""
    out = []
    for part in (text or "").split():
        if "=" not in part:
            raise PrefError(f"expected key=value, got {part!r}")
        k, v = part.split("=", 1)
        g, f = resolve_key(k)
        out.append((g, f, parse_value(g, f, v)))
    if not out:
        raise PrefError("nothing to set: use key=value, e.g. weights.cost=0.6")
    return out


def _empty_layer():
    return {"constraints": {}, "options": {}, "weights": {}, "performance": {}, "tradeoff": {}, "session": {}}


def layer_from_dict(d, where="profile"):
    """A profile dict from the config (constraints/options/weights/performance + top-level shortcuts) -> a layer."""
    layer = _empty_layer()
    for k, v in (d or {}).items():
        if k in ("constraints", "options", "weights", "performance", "tradeoff") and isinstance(v, dict):
            for f, val in v.items():
                if f not in FIELDS[k]:
                    raise PrefError(f"{where}: unknown setting {k}.{f}")
                layer[k][f] = parse_value(k, f, val)
        else:
            g, f = resolve_key(k)
            layer[g][f] = parse_value(g, f, v)
    return layer


class Config:
    """Settings, from (lowest to highest precedence) defaults, the host config dict, then LOM_* env vars."""

    def __init__(self, cfg=None, env=None):
        cfg = dict(cfg or {})
        env = os.environ if env is None else env
        self.api_key = env.get("LOM_API_KEY") or cfg.get("api_key") or ""
        self.base_url = (env.get("LOM_BASE_URL") or cfg.get("base_url") or DEFAULT_BASE_URL).rstrip("/")
        self.mode = norm_mode(_env(env, "MODE") or cfg.get("mode") or "apply")
        self.timeout = float(_env(env, "TIMEOUT_MS") or cfg.get("timeout_ms") or 1500) / 1000.0
        every = _env(env, "EVERY_CALL")
        if every is None:
            every = cfg.get("choose_every_call", cfg.get("route_every_call", True))
        self.every_call = _truthy(every) if isinstance(every, str) else bool(every)
        self.providers = _csv(_env(env, "PROVIDERS")) or _csv(cfg.get("providers"))
        self.pin_upstream = _truthy(_env(env, "PIN_UPSTREAM") or cfg.get("pin_upstream", False))
        self.constraints = dict(cfg.get("constraints") or {})
        for key, envname in (("models", "ALLOW_MODELS"), ("exclude_models", "DENY_MODELS"),
                             ("countries", "COUNTRIES"), ("exclude_countries", "EXCLUDE_COUNTRIES")):
            if _env(env, envname):
                self.constraints[key] = _csv(_env(env, envname))
        for key, envname in (("max_cost_per_request", "MAX_REQUEST_USD"), ("session_budget_usd", "SESSION_BUDGET_USD")):
            if _env(env, envname):
                self.constraints[key] = float(_env(env, envname))
        self.weights = dict(cfg.get("weights") or {}) or None
        self.tradeoff = dict(cfg.get("tradeoff") or {}) or None
        # 1.2: server-side modes. mode_default = what to send when the user picked nothing (else the server decides)
        self.mode_default = (_env(env, "DEFAULT_MODE", legacy=False) or cfg.get("mode_default") or "").strip() or None
        self.auto_update = _truthy(_env(env, "AUTO_UPDATE", legacy=False) or cfg.get("auto_update", False))
        self.cache_dir = cfg.get("cache_dir") or os.path.join(os.path.dirname(os.path.abspath(__file__)), ".cache")
        self.performance = dict(cfg.get("performance") or {}) or None
        self.options = dict(cfg.get("options") or {})
        if _env(env, "REASONING", legacy=False):
            self.options["reasoning_effort"] = _env(env, "REASONING", legacy=False).strip().lower()
        self.profile = (_env(env, "PROFILE", legacy=False) or cfg.get("profile") or "default").strip()
        self.profiles = {}
        for name, d in (cfg.get("profiles") or {}).items():
            try:
                self.profiles[str(name)] = layer_from_dict(d, f"profiles.{name}")
            except PrefError as e:  # a bad profile must not stop the plugin; it is reported by /chooser
                self.profiles[str(name)] = {"error": str(e)}
        self.verbose = _truthy(_env(env, "VERBOSE") or cfg.get("verbose", False))

    @property
    def enabled(self):
        return self.mode != "off" and bool(self.api_key)

    @property
    def route_every_call(self):  # the 1.0 name
        return self.every_call

    @route_every_call.setter
    def route_every_call(self, v):
        self.every_call = bool(v)

    def local_profile(self, name):
        hit = {k.lower(): v for k, v in self.profiles.items()}.get((name or "").lower())
        return hit if hit and "error" not in hit else None


def wire_tradeoff(t):
    """The request's `tradeoff`: "auto" (automatic, ignoring the mode's), {performance, cost, speed}, or None (the mode's)."""
    t = t or {}
    if t.get("auto"):
        return "auto"
    nums = {k: v for k, v in t.items() if k in ("performance", "cost", "speed")}
    return nums or None


def effective(config, session=None):
    """The settings one request uses: config defaults <- profile <- the session's own overrides.
    Returns a dict with constraints, options, weights, performance, task, mode, every_call, profile and
    server_profile (a Picks alias name for the API to resolve, or None)."""
    prefs = (session.prefs if session else None) or _empty_layer()
    picked = prefs["session"].get("chooser_mode") or prefs["session"].get("profile")
    cfg_pick = config.profile if (config.profile or "default").lower() != "default" else config.mode_default
    name = picked or cfg_pick or "default"
    source = "session" if picked else ("config" if cfg_pick else "server default")
    local = config.local_profile(name)
    base = {"constraints": dict(config.constraints), "options": dict(config.options),
            "weights": dict(config.weights or {}), "performance": dict(config.performance or {}),
            "tradeoff": dict(config.tradeoff or {})}
    out = copy.deepcopy(base)
    for layer in (local, prefs):
        if not layer:
            continue
        for g in ("constraints", "options", "weights", "performance", "tradeoff"):
            out[g].update(layer.get(g) or {})
    for g in ("constraints", "options", "weights", "performance", "tradeoff"):
        out[g] = {k: v for k, v in out[g].items() if v is not REMOVE}   # a session removal masks config and profile
    sess = {**((local or {}).get("session") or {}), **prefs["session"]}
    out["task"] = sess.get("task")
    out["mode"] = norm_mode(sess.get("mode"), config.mode) if sess.get("mode") else config.mode
    out["every_call"] = sess["every_call"] if "every_call" in sess else config.every_call
    out["profile"] = name
    # what goes in the request's `mode`: a server mode name, "default" (the user went back to the workspace default),
    # or None (nothing picked: the server applies the workspace default mode anyway)
    out["server_profile"] = None if local or name.lower() == "default" else name
    out["server_mode"] = out["server_profile"] or ("default" if picked and not local else None)
    out["mode_source"] = source if not local else "local profile"
    out["picked"] = bool(picked)
    return out


# ── payload ─────────────────────────────────────────────────────────────────────────
def estimate_tokens(text):
    if not text:
        return 0
    cjk = sum(1 for ch in text if "぀" <= ch <= "鿿" or "가" <= ch <= "힯")
    return int((len(text) - cjk) / 4 + cjk / 1.4) + 1


def _content_text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(p.get("text", "") for p in content if isinstance(p, dict) and isinstance(p.get("text"), str))
    return ""


def _msg_tokens(m):
    if not isinstance(m, dict):
        return 0
    n = estimate_tokens(_content_text(m.get("content"))) + 4
    if m.get("tool_calls"):
        n += estimate_tokens(json.dumps(m["tool_calls"], default=str))
    return n


def _clip(content, n):
    if isinstance(content, str):
        return content if len(content) <= n else content[: n // 2] + "\n…\n" + content[-n // 2:]
    if isinstance(content, list):
        out = []
        for p in content:
            if not isinstance(p, dict):
                continue
            if p.get("type") in ("image_url", "image", "input_image"):
                out.append({"type": "image_url"})            # presence only: never upload image data
            elif isinstance(p.get("text"), str):
                out.append({"type": "text", "text": _clip(p["text"], n)})
        return out
    return None


def trim_messages(msgs):
    """Leading system prompt (clipped) + the last TRIAGE_MESSAGES messages (clipped, tool calls reduced to a count),
    always including the latest user message."""
    msgs = [m for m in (msgs or []) if isinstance(m, dict)]
    head = 0
    while head < min(2, len(msgs)) and msgs[head].get("role") in ("system", "developer"):
        head += 1
    out = [{"role": m["role"], "content": _clip(m.get("content"), SYSTEM_CHARS)} for m in msgs[:head]]
    start = max(head, len(msgs) - TRIAGE_MESSAGES)
    tail = msgs[start:]
    if not any(m.get("role") == "user" for m in tail):
        # a long tool loop: keep the user's ask (the Chooser's triage reads it first), even when older than the tail
        ask = next((m for m in reversed(msgs[head:start]) if m.get("role") == "user"), None)
        tail = ([ask] if ask else []) + tail
    for m in tail:
        role = m.get("role") or "user"
        item = {"role": role if role != "developer" else "system", "content": _clip(m.get("content"), TRIAGE_CHARS)}
        if m.get("tool_calls"):
            # the tool's name says what kind of work the turn is (code, browser, research …); arguments are never sent
            item["tool_calls"] = [{"type": "function", "function": {"name": n}} if n else {"type": "function"}
                                  for n in map(_tool_name, m["tool_calls"])]
        out.append(item)
    return out


def _tool_name(tc):
    f = tc.get("function") if isinstance(tc, dict) else None
    name = f.get("name") if isinstance(f, dict) else None
    return str(name)[:80] if name else None


def tool_digest(tools):
    out = []
    for t in tools or []:
        if not isinstance(t, dict):
            continue
        f = t.get("function") if isinstance(t.get("function"), dict) else t
        out.append({"type": "function", "function": {"name": str(f.get("name", ""))[:80],
                                                      "description": str(f.get("description", ""))[:TOOL_DESC_CHARS]}})
    return out


def token_counts(msgs, tools):
    """(prefix_tokens, input_tokens) for the whole request: prefix = everything before the trailing user turn(s), or in
    a tool loop before the tool results (neither was part of the last prompt, so neither can be cached)."""
    msgs = [m for m in (msgs or []) if isinstance(m, dict)]
    k = len(msgs)
    while k > 0 and msgs[k - 1].get("role") in ("user", "tool"):
        k -= 1
    tool_tok = estimate_tokens(json.dumps(tools, default=str)) if tools else 0
    prefix = sum(_msg_tokens(m) for m in msgs[:k]) + tool_tok
    return prefix, prefix + sum(_msg_tokens(m) for m in msgs[k:])


def fixed_prefix_tokens(msgs, tools):
    """The part of every request that stays the same across a session: the leading system prompt and the tool schemas.
    After a compaction it is all that can still be read from a prompt cache."""
    n = 0
    for m in msgs or []:
        if not isinstance(m, dict) or m.get("role") not in ("system", "developer"):
            break
        n += _msg_tokens(m)
    return n + (estimate_tokens(json.dumps(tools, default=str)) if tools else 0)


SHRINK = 0.95  # a request this much smaller than the last one means the history was compacted
GROWTH_EMA = 0.3  # weight of the newest call in the running growth-per-call average
MAX_CALLED = 50
IMAGE_TYPES = ("image_url", "image", "input_image")


def composition(msgs, tools):
    """What the whole request is made of, by category (the Chooser only sees a trimmed window of it): the system
    prompt, the tool schemas, the history, the ask (the latest user message) and this turn's tool calls and results;
    with the number of tools on offer, the names of the tools called this turn and the number of images. Counts and
    names only: no text, no tool arguments."""
    msgs = [m for m in (msgs or []) if isinstance(m, dict)]
    system = [m for m in msgs if m.get("role") in ("system", "developer")]
    convo = [m for m in msgs if m.get("role") not in ("system", "developer")]
    u = max((i for i, m in enumerate(convo) if m.get("role") == "user"), default=None)
    if u is None:
        before, ask, turn = [], [], convo
    else:
        s = u
        while s > 0 and convo[s - 1].get("role") == "user":
            s -= 1
        before, ask, turn = convo[:s], convo[s:u + 1], convo[u + 1:]
    called = [n for m in turn for n in map(_tool_name, m.get("tool_calls") or []) if n]
    images = sum(1 for m in msgs if isinstance(m.get("content"), list)
                 for p in m["content"] if isinstance(p, dict) and p.get("type") in IMAGE_TYPES)
    return {"system": sum(map(_msg_tokens, system)),
            "tools": estimate_tokens(json.dumps(tools, default=str)) if tools else 0,
            "history": sum(map(_msg_tokens, before)), "ask": sum(map(_msg_tokens, ask)),
            "tool_results": sum(map(_msg_tokens, turn)), "tools_count": len(tools or []),
            "tools_called": list(dict.fromkeys(called))[:MAX_CALLED], "images": images}


def request_estimate(request):
    """This plugin's own token count of a whole request (about 4 characters a token)."""
    msgs = request.get("messages") or request.get("input") or []
    return token_counts(msgs if isinstance(msgs, list) else [], request.get("tools") or None)[1]


def last_call(model, usage, estimate=None, decision=None):
    """`metadata.last_call` for the next request: what the provider billed for a call against this plugin's estimate
    of it, so the Chooser can calibrate its token counts. Token counts and the model id only. decision: the Chooser's
    decision when it was applied to the call (its reasoning estimate is then comparable with the thinking used)."""
    if not model or not isinstance(usage, dict):
        return None
    num = lambda x: int(x) if isinstance(x, (int, float)) and not isinstance(x, bool) and x >= 0 else None
    prompt = num(usage.get("prompt_tokens")) or num(sum(num(usage.get(k)) or 0 for k in
                                                        ("input_tokens", "cache_read_tokens", "cache_write_tokens"))) or None
    details = usage.get("completion_tokens_details") if isinstance(usage.get("completion_tokens_details"), dict) else {}
    think = num(usage.get("reasoning_tokens")) if usage.get("reasoning_tokens") is not None else num(details.get("reasoning_tokens"))
    r = ((decision or {}).get("reasoning") or {}) if (decision or {}).get("model") == model else {}
    out = {"model": str(model)[:200], "estimated_input_tokens": num(estimate), "prompt_tokens": prompt,
           "output_tokens": num(usage.get("completion_tokens", usage.get("output_tokens"))), "reasoning_tokens": think,
           "predicted_reasoning_tokens": num(r.get("expected_tokens_base")),
           "reasoning_effort": r.get("effort") if r.get("expected_tokens_base") else None}
    return {k: v for k, v in out.items() if v is not None}


def build_payload(config, request, *, default_model, provider, session, api_call_index=None, agent="hermes",
                  agent_version=None, platform=None, report_time=False, retry=False):
    """The POST /v1/choose body for one outgoing chat request (OpenAI chat-completions shape).
    report_time: the server takes `metadata.last_choice` (its answers carry `server_ms`); older servers reject it."""
    eff = effective(config, session)
    msgs = request.get("messages") or request.get("input") or []
    if not isinstance(msgs, list):
        msgs = []
    tools = request.get("tools") or None
    prefix, total = token_counts(msgs, tools)
    # a context reset: Hermes compacted the history, so this request is smaller than the last one (both measured the
    # same way here). Only the fixed prefix can still be cached, on any model.
    reset = bool(session.last_input_estimate) and total < session.last_input_estimate * SHRINK
    # growth per call: what this request added to the last one (a repeat of the same request adds nothing to learn from)
    added = total - session.last_input_estimate if session.last_input_estimate and not reset else None
    if added and added > 0:
        session.growth_avg = added if session.growth_avg is None else \
            GROWTH_EMA * added + (1 - GROWTH_EMA) * session.growth_avg
    session.last_input_estimate = total
    comp = composition(msgs, tools)
    comp["added_tokens"] = max(0, added) if added is not None else None
    comp["added_tokens_avg"] = int(round(session.growth_avg)) if session.growth_avg else None
    if reset:
        session.caches.clear()
    max_out = request.get("max_tokens") or request.get("max_completion_tokens") or request.get("max_output_tokens")
    meta = {"input_tokens": total, "prefix_tokens": prefix, "session_id": session.id[:120] if session.id else None,
            "platform": platform or None, "api_call_index": api_call_index or None,
            "session_spend_usd": round(session.ledger.spent, 6) if session.ledger.calls else None}
    if isinstance(max_out, int) and max_out > 0:
        meta["max_output_tokens"] = max_out
    if session.last_model and session.last_at:
        meta["seconds_since_last_request"] = round(max(0.0, time.time() - session.last_at), 1)
        if reset:
            meta["cached_tokens"] = fixed_prefix_tokens(msgs, tools)
        elif session.last_prompt_tokens:
            meta["cached_tokens"] = session.last_prompt_tokens
        if session.last_upstream:
            meta["cache_provider"] = session.last_upstream
    caches = session.model_caches()
    if caches:
        meta["model_caches"] = caches
    if session.mode_changed:
        meta["mode_changed"] = True
    if retry:                                 # the same call again: the last attempt got no answer (the server avoids that model)
        meta["retry"] = True
    if session.unpin:                         # /chooser unpin: the Chooser chooses again (sent once)
        meta["pinned_model"], session.unpin = False, False
    meta["composition"] = {k: v for k, v in comp.items() if v is not None and v != []}
    if reset:
        meta["context_reset"] = True
    if session.last_call:                     # the previous call's usage, sent once
        meta["last_call"], session.last_call = session.last_call, None
    if report_time and session.last_choice:   # the previous Chooser call's wall time, sent once (the time tax)
        meta["last_choice"], session.last_choice = session.last_choice, None
    constraints = {k: v for k, v in eff["constraints"].items() if v is not None}
    if not constraints.get("providers"):
        mapped = PROVIDER_MAP.get((provider or "").lower())
        providers = config.providers or ([mapped] if mapped else None)
        if providers:
            constraints["providers"] = providers
    body = {
        "messages": trim_messages(msgs),
        "default_model": default_model if default_model and "/" in default_model else None,
        "incumbent": {"model": session.last_model, "provider": session.last_provider} if session.last_model else None,
        "metadata": {k: v for k, v in meta.items() if v is not None},
        "constraints": constraints or None,
        "weights": eff["weights"] or None,
        "performance": eff["performance"] or None,
        "mode": eff["server_mode"],
        "tradeoff": wire_tradeoff(eff["tradeoff"]),
        "task": eff["task"],
        "options": {"explain": False, "alternatives": 2, **eff["options"]},
        "agent": {"name": agent, "version": agent_version, "client": CLIENT},
    }
    if tools:
        body["tools"] = tool_digest(tools)
    if request.get("response_format"):
        body["response_format"] = {"type": (request["response_format"] or {}).get("type", "json_object")} \
            if isinstance(request["response_format"], dict) else True
    return {k: v for k, v in body.items() if v is not None}


# ── HTTP ────────────────────────────────────────────────────────────────────────────
class ChooserClient:
    """POST /v1/choose over a kept-alive connection per thread. Never raises; returns the decision dict or None."""

    def __init__(self, config, failures_to_open=3, open_seconds=60):
        self.config = config
        u = urllib.parse.urlsplit(config.base_url)
        self.https = u.scheme == "https"
        self.host = u.hostname or "localhost"
        self.port = u.port
        self.prefix = u.path.rstrip("/") or ""
        self.path = self.prefix + "/v1/choose"
        self._local = threading.local()
        self._fails = 0
        self._open_until = 0.0
        self._failures_to_open, self._open_seconds = failures_to_open, open_seconds
        self.last_error = None
        self.last_latency_ms = None
        self.last_status = None     # the last choose(): its HTTP status, 0 when no answer came, None when not sent
        self.reports_time = False   # the server takes metadata.last_choice (its answers carry server_ms)

    def _conn(self):
        c = getattr(self._local, "conn", None)
        if c is None:
            cls = http.client.HTTPSConnection if self.https else http.client.HTTPConnection
            c = cls(self.host, self.port, timeout=self.config.timeout)
            self._local.conn = c
        return c

    def _drop(self):
        c = getattr(self._local, "conn", None)
        if c is not None:
            try:
                c.close()
            except Exception:
                pass
        self._local.conn = None

    def breaker_open(self):
        return time.time() < self._open_until

    def request(self, method, path, body=None, headers=None, auth=True, timeout=None):
        """One request on a fresh connection (background and command use, never the model-call path).
        Returns (status, lowercase headers dict, raw bytes); raises on network errors."""
        h = {"User-Agent": CLIENT, **(headers or {})}
        if auth:
            h["Authorization"] = f"Bearer {self.config.api_key}"
        data = None
        if body is not None:
            data = json.dumps(body, separators=(",", ":"), default=str).encode()
            h["Content-Type"] = "application/json"
        cls = http.client.HTTPSConnection if self.https else http.client.HTTPConnection
        c = cls(self.host, self.port, timeout=timeout or max(self.config.timeout, 5.0))
        try:
            c.request(method, self.prefix + path if path.startswith("/") else path, body=data, headers=h)
            r = c.getresponse()
            return r.status, {k.lower(): v for k, v in r.getheaders()}, r.read()
        finally:
            c.close()

    def save_mode(self, body):
        """POST /v1/choose/modes -> (status, parsed json or {}). Raises on network errors."""
        status, _, raw = self.request("POST", "/v1/choose/modes", body=body)
        try:
            return status, json.loads(raw or b"{}")
        except ValueError:
            return status, {}

    def profiles(self):
        """GET /v1/choose/profiles: [{"name", "source", ...}] or None. Used by /chooser profiles (not per call)."""
        try:
            c = self._conn()
            c.request("GET", self.prefix + "/v1/choose/profiles",
                      headers={"Authorization": f"Bearer {self.config.api_key}", "User-Agent": CLIENT})
            r = c.getresponse()
            raw = r.read()
            if r.status != 200:
                self.last_error = f"HTTP {r.status}: {raw[:200].decode('utf-8', 'replace')}"
                return None
            return json.loads(raw).get("data")
        except Exception as e:  # noqa: BLE001
            self._drop()
            self.last_error = repr(e)
            return None

    def choose(self, payload):
        self.last_status = None
        if time.time() < self._open_until:
            return None
        self.last_status = 0
        data = json.dumps(payload, separators=(",", ":"), default=str).encode()
        headers = {"Authorization": f"Bearer {self.config.api_key}", "Content-Type": "application/json",
                   "User-Agent": CLIENT}
        t0 = time.perf_counter()
        for attempt in (1, 2):  # one retry, only for a stale kept-alive connection
            try:
                c = self._conn()
                c.request("POST", self.path, body=data, headers=headers)
                r = c.getresponse()
                raw = r.read()
                self.last_latency_ms = round((time.perf_counter() - t0) * 1000, 1)
                self.last_status = r.status
                if r.status != 200:
                    self.last_error = f"HTTP {r.status}: {raw[:200].decode('utf-8', 'replace')}"
                    if r.status in (401, 403):  # a bad key will not fix itself: back off for longer
                        self._open_until = time.time() + 10 * self._open_seconds
                    self._fail()
                    return None
                self._fails = 0
                self.last_error = None
                out = json.loads(raw)
                if isinstance(out, dict) and "server_ms" in out:
                    self.reports_time = True
                return out
            except (http.client.RemoteDisconnected, BrokenPipeError, ConnectionResetError) as e:
                self._drop()
                if attempt == 2:
                    self.last_error = repr(e)
                    self._fail()
                    return None
            except Exception as e:  # timeout, DNS, bad JSON...: fail open
                self._drop()
                self.last_error = repr(e)
                self._fail()
                return None
        return None

    def _fail(self):
        self._fails += 1
        if self._fails >= self._failures_to_open:
            self._open_until = max(self._open_until, time.time() + self._open_seconds)
            self._fails = 0


# ── session state and savings ───────────────────────────────────────────────────────
def usage_cost(usage, prices):
    """USD for one call from normalized usage buckets and a decision's $/M prices (None if either is missing)."""
    if not usage or not prices or prices.get("input") is None:
        return None
    cr = prices.get("cache_read")
    cw = prices.get("cache_write")
    inp, out = prices["input"], prices.get("output") or 0
    fresh = usage.get("input_tokens") or 0
    read = usage.get("cache_read_tokens") or 0
    write = usage.get("cache_write_tokens") or 0
    output = usage.get("output_tokens") or 0
    return (fresh * inp + read * (cr if cr is not None else inp) + write * (cw if cw is not None else inp) + output * out) / 1e6


class Ledger:
    def __init__(self):
        self.calls = 0
        self.chosen = 0
        self.switches = 0
        self.spent = 0.0          # realized cost of the calls, at the chosen model's prices
        self.baseline = 0.0       # the same tokens at the default model's prices
        self.expected_saved = 0.0
        self.by_model = {}
        self.chooser_ms = 0.0     # the time tax: wall time spent asking the Chooser (request building and round trip)
        self.chooser_calls = 0

    @property
    def saved(self):
        return self.baseline - self.spent

    def as_dict(self):
        return {"calls": self.calls, "chosen": self.chosen, "switches": self.switches, "spent_usd": round(self.spent, 6),
                "baseline_usd": round(self.baseline, 6), "saved_usd": round(self.saved, 6),
                "saved_percent": round(100 * self.saved / self.baseline, 1) if self.baseline > 0 else None,
                "expected_saved_usd": round(self.expected_saved, 6), "by_model": dict(self.by_model),
                "chooser_ms": round(self.chooser_ms, 1), "chooser_calls": self.chooser_calls}


MAX_MODEL_CACHES = 16          # the server accepts at most this many entries in metadata.model_caches
CACHE_MEMORY_SECONDS = 3600    # forget a model's cache after this; no vendor keeps one longer


class Session:
    def __init__(self, sid):
        self.id = sid
        self.last_model = None      # the incumbent: the model that served the last call
        self.last_provider = None
        self.last_upstream = None
        self.last_at = None
        self.last_prompt_tokens = None
        self.last_input_estimate = None  # this plugin's own count of the last request, to notice a compaction
        self.growth_avg = None           # running average of what each call added to the conversation (tokens)
        self.last_call = None            # the last call's usage against the estimates, for the next request
        self.last_choice = None          # the last Chooser call's id and wall time, for the next request (the time tax)
        self.last_decision = None
        self.last_decision_at = None  # when the server last answered with a decision (a frozen server must not freeze the model too)
        self.configured_model = None  # Hermes's own model for the session (its config, or the user's /model)
        self.native_model = None      # the model Hermes itself was moved to through ctx.switch_model, if it offers that
        self.turn_decision = None   # reused inside a tool loop when every_call is off
        self.mode_changed = False   # the user just switched modes: the next decision starts from that mode's default model
        self.unpin = False          # /chooser unpin: tell the server to drop the session's pin with the next request
        self.inflight = None        # (api_call_count, time) of the call sent and not yet answered: asked again = a retry
        self.pending = {}           # api_request_id -> decision (until post_api_request)
        self.caches = {}            # model -> {tokens, at, upstream}: the prompt cache each model holds for this session
        self.ledger = Ledger()
        self.prefs = _empty_layer()  # this session's own overrides (/chooser set, the chooser_preferences tool)

    def note_cache(self, model, tokens, upstream=None, now=None):
        """Remember that `model` now holds `tokens` of this conversation in its prompt cache."""
        if not model or not tokens:
            return
        now = time.time() if now is None else now
        if any(c["tokens"] > tokens * 1.05 for c in self.caches.values()):
            self.caches.clear()                            # the prompt shrank: history was compressed, old prefixes are gone
        self.caches.pop(model, None)                       # newest last
        self.caches[model] = {"tokens": int(tokens), "at": now, "upstream": upstream}
        for k in [k for k, v in self.caches.items() if now - v["at"] > CACHE_MEMORY_SECONDS]:
            del self.caches[k]
        while len(self.caches) > MAX_MODEL_CACHES:
            self.caches.pop(next(iter(self.caches)))

    def model_caches(self, now=None):
        """The caches other models still hold, newest first, for metadata.model_caches. The server prices each warm
        while the vendor's cache TTL allows, so going back to a model re-sends only what was added since."""
        now = time.time() if now is None else now
        out = []
        for model, c in reversed(list(self.caches.items())):
            age = now - c["at"]
            if model == self.last_model or "/" not in model or age > CACHE_MEMORY_SECONDS:
                continue
            e = {"model": model[:120], "cached_tokens": c["tokens"], "seconds_since_last_request": round(max(0.0, age), 1)}
            if c.get("upstream"):
                e["provider"] = str(c["upstream"])[:80]
            out.append(e)
        return out[:MAX_MODEL_CACHES]

    def set_pref(self, group, field, value):
        self.prefs[group][field] = value

    def unset_pref(self, group, field):
        return self.prefs[group].pop(field, None) is not None

    def clear_prefs(self):
        self.prefs = _empty_layer()

    def has_prefs(self):
        return any(self.prefs[g] for g in self.prefs)


class Sessions:
    def __init__(self, max_sessions=512):
        self._d = {}
        self._lock = threading.Lock()
        self.max = max_sessions

    def get(self, sid):
        sid = sid or "default"
        with self._lock:
            s = self._d.get(sid)
            if s is None:
                if len(self._d) >= self.max:
                    self._d.pop(next(iter(self._d)))
                s = self._d[sid] = Session(sid)
            return s

    def drop(self, sid):
        with self._lock:
            self._d.pop(sid or "default", None)

    def all(self):
        with self._lock:
            return list(self._d.values())


# ── prompt-cache markers ───────────────────────────────────────────────────────────────
def needs_cache_markers(model, host):
    """Whether a model caches on this host only when the request carries `cache_control` breakpoints: Claude and
    Kimi on OpenRouter / Nous Portal, and Qwen on Nous Portal (Hermes's own anthropic_prompt_cache_policy)."""
    m = (model or "").lower()
    if host not in REWRITABLE:
        return False
    return "claude" in m or "kimi" in m or "moonshot" in m or (host == "nous" and "qwen" in m)


def has_cache_markers(messages):
    for msg in messages or []:
        if not isinstance(msg, dict):
            continue
        if "cache_control" in msg:
            return True
        c = msg.get("content")
        if isinstance(c, list) and any(isinstance(p, dict) and "cache_control" in p for p in c):
            return True
    return False


def add_cache_markers(messages, ttl="5m"):
    """Hermes's system_and_3 breakpoints (system prompt + last 3 messages that can carry one), envelope layout.

    Hermes adds these only when its configured model needs them; a call rewritten onto such a model would otherwise
    go out unmarked and re-bill the whole conversation every turn. Uses Hermes's own function when it is importable."""
    try:
        from agent.prompt_caching import apply_anthropic_cache_control
        return apply_anthropic_cache_control(messages, cache_ttl=ttl, native_anthropic=False)
    except Exception:
        pass
    marker = {"type": "ephemeral", **({"ttl": "1h"} if ttl == "1h" else {})}
    out = [dict(m) if isinstance(m, dict) else m for m in messages]

    def carries(m):
        c = m.get("content")
        return isinstance(c, str) and c != "" or isinstance(c, list) and bool(c) and isinstance(c[-1], dict)

    def mark(m):
        c = m.get("content")
        if isinstance(c, str):
            m["content"] = [{"type": "text", "text": c, "cache_control": dict(marker)}]
        else:
            m["content"] = list(c[:-1]) + [{**c[-1], "cache_control": dict(marker)}]

    idx = [i for i, m in enumerate(out) if isinstance(m, dict) and carries(m)]
    head = [idx[0]] if idx and out[idx[0]].get("role") == "system" else []
    rest = [i for i in idx if i not in head and out[i].get("role") != "system"]
    for i in head + rest[-(4 - len(head)):]:
        mark(out[i])
    return out


def with_model(config, request, model, host):
    """The request sent to `model` instead, with the cache breakpoints that model needs and Hermes did not add."""
    new = dict(request, model=model)
    msgs = new.get("messages")
    if isinstance(msgs, list) and needs_cache_markers(model, host) and not has_cache_markers(msgs):
        new["messages"] = add_cache_markers(msgs)
    return new


def apply_decision(config, request, decision, provider, mode=None):
    """The request to send instead, or None to leave it unchanged.

    Applied in place only on a provider whose model ids are market ids (OpenRouter, Nous Portal: same API, same
    key), and only when the chosen model is sold there: the model is rewritten and, when the Chooser recommends a
    reasoning level, `extra_body.reasoning` is set to it. Anything else is advisory.
    """
    if (mode or config.mode) != "apply" or not decision or decision.get("decision") not in ("switch", "choose", "select", "stay"):
        return None
    host = PROVIDER_MAP.get((provider or "").lower())
    if host not in REWRITABLE or decision.get("provider") != host:
        return None
    target = decision.get("request_model") or decision.get("model")
    if not target:
        return None
    new = dict(request)
    changed = False
    if target != request.get("model"):
        new = with_model(config, new, target, host)
        changed = True
    effort = (decision.get("reasoning") or {}).get("effort")
    if effort:
        extra = dict(new.get("extra_body") or {})
        cur = extra.get("reasoning") if isinstance(extra.get("reasoning"), dict) else {}
        if cur.get("effort") != effort or cur.get("enabled") is False:
            extra["reasoning"] = {**cur, "enabled": True, "effort": effort}
            new["extra_body"] = extra
            changed = True
    if changed and config.pin_upstream and host == "openrouter" and decision.get("upstream"):
        extra = dict(new.get("extra_body") or {})
        if "provider" not in extra:
            extra["provider"] = {"order": [decision["upstream"]], "allow_fallbacks": True}
            new["extra_body"] = extra
    return new if changed else None


# ── thin client: modes synced from the server, daily code-update check ─────────────────
def _read_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def _write_json(path, obj):
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(obj, f)
        os.replace(tmp, path)
    except Exception:
        pass


class ModesSync:
    """GET /v1/choose/modes with ETag, cached on disk (<cache_dir>/modes.json) for offline starts. Never raises."""

    def __init__(self, config, client, cache_dir=None):
        self.config, self.client = config, client
        self.cache_dir = cache_dir or config.cache_dir
        self.data = None
        self.etag = None
        self.poll_seconds = 900
        self.last_error = None
        self.last_sync = None
        self._load()

    def _load(self):
        d = _read_json(os.path.join(self.cache_dir, "modes.json"))
        if isinstance(d, dict) and isinstance(d.get("data"), list):
            self.data = d
            self.poll_seconds = self._poll(d)
            self.etag = (_read_json(os.path.join(self.cache_dir, "modes.etag.json")) or {}).get("etag")

    @staticmethod
    def _poll(d):
        try:
            return min(max(int(d.get("poll_seconds") or 900), 60), 86400)
        except (TypeError, ValueError):
            return 900

    @property
    def modes(self):
        return (self.data or {}).get("data") or []

    @property
    def default_mode(self):
        return (self.data or {}).get("default_mode")

    def find(self, name):
        n = (name or "").strip().lower()
        return next((m for m in self.modes if str(m.get("name", "")).lower() == n), None) if n else None

    def refresh(self, force=False):
        """True when the modes are fresh (200 or 304)."""
        if not self.config.api_key or (not force and self.client.breaker_open()):
            return False
        try:
            headers = {"If-None-Match": self.etag} if self.etag and not force else {}
            status, h, raw = self.client.request("GET", "/v1/choose/modes", headers=headers, timeout=10)
            if status == 304:
                self.last_sync, self.last_error = time.time(), None
                return True
            if status != 200:
                self.last_error = f"modes: HTTP {status}"
                return False
            d = json.loads(raw)
            if not isinstance(d, dict) or not isinstance(d.get("data"), list):
                raise ValueError("unexpected modes body")
            self.data, self.etag = d, h.get("etag")
            self.poll_seconds = self._poll(d)
            self.last_sync, self.last_error = time.time(), None
            _write_json(os.path.join(self.cache_dir, "modes.json"), d)
            _write_json(os.path.join(self.cache_dir, "modes.etag.json"), {"etag": self.etag})
            return True
        except Exception as e:  # noqa: BLE001
            self.last_error = f"modes: {e!r}"
            return False


def version_tuple(v):
    out = []
    for part in str(v or "0").split("."):
        digits = "".join(ch for ch in part if ch.isdigit())
        out.append(int(digits) if digits else 0)
    return tuple(out)


def extract_tarball(raw, dest):
    """Safely unpack a gzip tarball into dest (regular files only, no absolute paths or '..'). Returns the plugin
    root (the single top directory if there is one)."""
    os.makedirs(dest, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as tf:
        for m in tf.getmembers():
            parts = [p for p in m.name.split("/") if p not in ("", ".")]
            if not parts:
                continue
            if m.name.startswith("/") or ".." in parts:
                raise ValueError(f"unsafe path in tarball: {m.name}")
            target = os.path.join(dest, *parts)
            if m.isdir():
                os.makedirs(target, exist_ok=True)
            elif m.isreg():
                os.makedirs(os.path.dirname(target), exist_ok=True)
                with open(target, "wb") as f:
                    f.write(tf.extractfile(m).read())
            else:
                raise ValueError(f"unsupported entry in tarball: {m.name}")
    tops = [n for n in os.listdir(dest)]
    root = os.path.join(dest, tops[0]) if len(tops) == 1 and os.path.isdir(os.path.join(dest, tops[0])) else dest
    for need in ("__init__.py", "client.py", "plugin.yaml"):
        if not os.path.exists(os.path.join(root, need)):
            raise ValueError(f"tarball lacks {need}")
    return root


def install_tree(src, dst):
    """Copy src over dst file by file (atomic replace each), dropping files that no longer exist. Keeps dot-dirs
    (.cache) and __pycache__."""
    keep = set()
    for base, dirs, files in os.walk(src):
        rel = os.path.relpath(base, src)
        for f in files:
            r = os.path.normpath(os.path.join(rel, f))
            keep.add(r)
            target = os.path.join(dst, r)
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with open(os.path.join(base, f), "rb") as a, open(target + ".new", "wb") as b:
                b.write(a.read())
            os.replace(target + ".new", target)
    for base, dirs, files in os.walk(dst):
        dirs[:] = [d for d in dirs if not d.startswith(".") and d != "__pycache__"]
        for f in files:
            r = os.path.normpath(os.path.join(os.path.relpath(base, dst), f))
            if r not in keep and not f.endswith(".new"):
                try:
                    os.remove(os.path.join(base, f))
                except OSError:
                    pass


class Updater:
    """Once a day: GET /v1/choose/client. A newer version is only noted, or (auto_update) downloaded, sha256-verified
    and swapped into the plugin dir; the new code loads on the next Hermes start. Never raises."""

    CHECK_SECONDS = 86400

    def __init__(self, config, client, plugin_dir=None, cache_dir=None):
        self.config, self.client = config, client
        self.plugin_dir = plugin_dir or os.path.dirname(os.path.abspath(__file__))
        self.cache_dir = cache_dir or config.cache_dir
        self.available = None      # newer version string, when one exists and is not yet installed
        self.installed = None      # version staged/swapped in by auto-update (loads on next start)
        self.last_error = None
        self._state = os.path.join(self.cache_dir, "client_check.json")

    def due(self, now=None):
        last = (_read_json(self._state) or {}).get("at") or 0
        return (now or time.time()) - last >= self.CHECK_SECONDS

    def maybe_check(self):
        if self.config.api_key and not self.client.breaker_open() and self.due():
            self.check()

    def check(self):
        try:
            status, _, raw = self.client.request("GET", "/v1/choose/client", auth=False, timeout=10)
            if status != 200:
                raise ValueError(f"HTTP {status}")
            manifest = json.loads(raw)
            _write_json(self._state, {"at": time.time(), "latest": manifest.get("version")})
            latest = manifest.get("version")
            if version_tuple(latest) <= version_tuple(VERSION) or latest == self.installed:
                self.available = None
                return None
            self.available = latest
            if self.config.auto_update:
                self.apply(manifest)
            return latest
        except Exception as e:  # noqa: BLE001
            self.last_error = f"update check: {e!r}"
            return None

    def apply(self, manifest):
        """Download, verify, stage under .cache/update and swap. Raises ValueError on a bad hash or tarball."""
        tb = manifest.get("tarball") or {}
        want = str(tb.get("sha256") or "").lower()
        if not tb.get("url") or not want:
            raise ValueError("manifest has no tarball url/sha256")
        status, _, raw = self.client.request("GET", tb["url"], auth=False, timeout=30)
        if status != 200:
            raise ValueError(f"tarball HTTP {status}")
        got = hashlib.sha256(raw).hexdigest()
        if got != want:
            raise ValueError(f"tarball sha256 mismatch (expected {want[:12]}…, got {got[:12]}…)")
        stage = os.path.join(self.cache_dir, "update", str(manifest.get("version")))
        import shutil
        shutil.rmtree(stage, ignore_errors=True)
        root = extract_tarball(raw, stage)
        install_tree(root, self.plugin_dir)
        shutil.rmtree(os.path.join(self.cache_dir, "update"), ignore_errors=True)
        self.installed, self.available = manifest.get("version"), None
        return self.installed


def start_background(sync, updater, stop=None):
    """Daemon thread: sync modes now and every poll_seconds; check for code updates daily."""
    stop = stop or threading.Event()

    def loop():
        while not stop.is_set():
            try:
                sync.refresh()
                updater.maybe_check()
            except Exception:  # noqa: BLE001
                pass
            stop.wait(sync.poll_seconds)

    t = threading.Thread(target=loop, name="lom-chooser-sync", daemon=True)
    t.start()
    return stop
