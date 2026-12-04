"""Agent-agnostic core of the League of Models router client (standard library only).

Hermes glue lives in __init__.py; an OpenClaw adapter can reuse everything here. Responsibilities:

* Config: environment variables + an optional dict from the host agent's config file.
* build_payload(): turn an OpenAI-style chat request into a compact POST /v1/select body (trimmed conversation,
  tool digests, exact-ish token counts for the whole request, session cache state, constraints, weights).
* SelectClient: a keep-alive HTTP client with a short timeout and a circuit breaker. It never raises: any failure
  returns None and the agent's request goes out unchanged (fail-open).
* Session / Ledger: per-session incumbent model, prompt-cache age, realized spend and savings.
* apply_decision(): rewrite the request's model when the decision is a switch the host can make in place.
"""

import http.client
import json
import os
import threading
import time
import urllib.parse

VERSION = "1.0.0"
DEFAULT_BASE_URL = "https://modelfit.3-210-251-208.sslip.io"
TRIAGE_MESSAGES = 8
TRIAGE_CHARS = 6000
SYSTEM_CHARS = 2000
TOOL_DESC_CHARS = 300
MODES = ("route", "advise", "off")
# Hermes provider ids -> League of Models provider ids (who you pay)
PROVIDER_MAP = {"openrouter": "openrouter", "nous": "nous", "nous-portal": "nous", "nousresearch": "nous",
                "anthropic": "anthropic", "openai": "openai", "openai-codex": "openai", "gemini": "google",
                "google": "google", "xai": "xai", "deepseek": "deepseek", "mistral": "mistral", "zai": "zai",
                "kimi-coding": "moonshot", "minimax": "minimax", "alibaba": "alibaba", "xiaomi": "xiaomi"}
# where model ids are the market ids (vendor/model), so a decision can be applied by rewriting `model`
REWRITABLE = {"openrouter", "nous"}


def _truthy(v):
    return str(v).strip().lower() in ("1", "true", "yes", "on")


def _csv(v):
    if v is None or v == "":
        return None
    if isinstance(v, (list, tuple)):
        return [str(x).strip() for x in v if str(x).strip()]
    return [x.strip() for x in str(v).split(",") if x.strip()]


class Config:
    """Settings, from (lowest to highest precedence) defaults, the host config dict, then MODELFIT_* env vars."""

    def __init__(self, cfg=None, env=None):
        cfg = dict(cfg or {})
        env = os.environ if env is None else env
        self.api_key = env.get("MODELFIT_API_KEY") or cfg.get("api_key") or ""
        self.base_url = (env.get("MODELFIT_BASE_URL") or cfg.get("base_url") or DEFAULT_BASE_URL).rstrip("/")
        mode = (env.get("MODELFIT_ROUTER_MODE") or cfg.get("mode") or "route").strip().lower()
        self.mode = mode if mode in MODES else "route"
        self.timeout = float(env.get("MODELFIT_ROUTER_TIMEOUT_MS") or cfg.get("timeout_ms") or 1500) / 1000.0
        every = env.get("MODELFIT_ROUTER_EVERY_CALL", cfg.get("route_every_call", True))
        self.route_every_call = _truthy(every) if isinstance(every, str) else bool(every)
        self.providers = _csv(env.get("MODELFIT_ROUTER_PROVIDERS")) or _csv(cfg.get("providers"))
        self.pin_upstream = _truthy(env.get("MODELFIT_ROUTER_PIN_UPSTREAM", cfg.get("pin_upstream", False)))
        self.constraints = dict(cfg.get("constraints") or {})
        for key, envname in (("models", "MODELFIT_ROUTER_ALLOW_MODELS"), ("exclude_models", "MODELFIT_ROUTER_DENY_MODELS"),
                             ("countries", "MODELFIT_ROUTER_COUNTRIES"), ("exclude_countries", "MODELFIT_ROUTER_EXCLUDE_COUNTRIES")):
            if env.get(envname):
                self.constraints[key] = _csv(env[envname])
        for key, envname in (("max_cost_per_request", "MODELFIT_ROUTER_MAX_REQUEST_USD"),
                             ("session_budget_usd", "MODELFIT_ROUTER_SESSION_BUDGET_USD")):
            if env.get(envname):
                self.constraints[key] = float(env[envname])
        self.weights = dict(cfg.get("weights") or {}) or None
        self.options = dict(cfg.get("options") or {})
        self.verbose = _truthy(env.get("MODELFIT_ROUTER_VERBOSE", cfg.get("verbose", False)))

    @property
    def enabled(self):
        return self.mode != "off" and bool(self.api_key)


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
    """Leading system prompt (clipped) + the last TRIAGE_MESSAGES messages (clipped, tool calls reduced to a count)."""
    msgs = [m for m in (msgs or []) if isinstance(m, dict)]
    head = 0
    while head < min(2, len(msgs)) and msgs[head].get("role") in ("system", "developer"):
        head += 1
    out = [{"role": m["role"], "content": _clip(m.get("content"), SYSTEM_CHARS)} for m in msgs[:head]]
    for m in msgs[max(head, len(msgs) - TRIAGE_MESSAGES):]:
        role = m.get("role") or "user"
        item = {"role": role if role != "developer" else "system", "content": _clip(m.get("content"), TRIAGE_CHARS)}
        if m.get("tool_calls"):
            item["tool_calls"] = [{"type": "function"} for _ in m["tool_calls"]]
        out.append(item)
    return out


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
    """(prefix_tokens, input_tokens) for the whole request: prefix = everything before the trailing user turn(s)."""
    msgs = [m for m in (msgs or []) if isinstance(m, dict)]
    k = len(msgs)
    while k > 0 and msgs[k - 1].get("role") == "user":
        k -= 1
    tool_tok = estimate_tokens(json.dumps(tools, default=str)) if tools else 0
    prefix = sum(_msg_tokens(m) for m in msgs[:k]) + tool_tok
    return prefix, prefix + sum(_msg_tokens(m) for m in msgs[k:])


def build_payload(config, request, *, default_model, provider, session, api_call_index=None, agent="hermes",
                  agent_version=None, platform=None):
    """The POST /v1/select body for one outgoing chat request (OpenAI chat-completions shape)."""
    msgs = request.get("messages") or request.get("input") or []
    if not isinstance(msgs, list):
        msgs = []
    tools = request.get("tools") or None
    prefix, total = token_counts(msgs, tools)
    max_out = request.get("max_tokens") or request.get("max_completion_tokens") or request.get("max_output_tokens")
    meta = {"input_tokens": total, "prefix_tokens": prefix, "session_id": session.id[:120] if session.id else None,
            "platform": platform or None, "api_call_index": api_call_index or None,
            "session_spend_usd": round(session.ledger.spent, 6) if session.ledger.calls else None}
    if isinstance(max_out, int) and max_out > 0:
        meta["max_output_tokens"] = max_out
    if session.last_model and session.last_at:
        meta["seconds_since_last_request"] = round(max(0.0, time.time() - session.last_at), 1)
        if session.last_prompt_tokens:
            meta["cached_tokens"] = session.last_prompt_tokens
        if session.last_upstream:
            meta["cache_provider"] = session.last_upstream
    providers = config.providers
    if not providers:
        mapped = PROVIDER_MAP.get((provider or "").lower())
        providers = [mapped] if mapped else None
    constraints = {k: v for k, v in config.constraints.items() if v is not None}
    if providers:
        constraints["providers"] = providers
    body = {
        "messages": trim_messages(msgs),
        "default_model": default_model if default_model and "/" in default_model else None,
        "incumbent": {"model": session.last_model, "provider": session.last_provider} if session.last_model else None,
        "metadata": {k: v for k, v in meta.items() if v is not None},
        "constraints": constraints or None,
        "weights": config.weights,
        "options": {"explain": False, "alternatives": 2, **config.options},
        "agent": {"name": agent, "version": agent_version, "client": f"modelfit-router/{VERSION}"},
    }
    if tools:
        body["tools"] = tool_digest(tools)
    if request.get("response_format"):
        body["response_format"] = {"type": (request["response_format"] or {}).get("type", "json_object")} \
            if isinstance(request["response_format"], dict) else True
    return {k: v for k, v in body.items() if v is not None}


# ── HTTP ────────────────────────────────────────────────────────────────────────────
class SelectClient:
    """POST /v1/select over a kept-alive connection per thread. Never raises; returns the decision dict or None."""

    def __init__(self, config, failures_to_open=3, open_seconds=60):
        self.config = config
        u = urllib.parse.urlsplit(config.base_url)
        self.https = u.scheme == "https"
        self.host = u.hostname or "localhost"
        self.port = u.port
        self.path = (u.path.rstrip("/") or "") + "/v1/select"
        self._local = threading.local()
        self._fails = 0
        self._open_until = 0.0
        self._failures_to_open, self._open_seconds = failures_to_open, open_seconds
        self.last_error = None
        self.last_latency_ms = None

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

    def select(self, payload):
        if time.time() < self._open_until:
            return None
        data = json.dumps(payload, separators=(",", ":"), default=str).encode()
        headers = {"Authorization": f"Bearer {self.config.api_key}", "Content-Type": "application/json",
                   "User-Agent": f"modelfit-router/{VERSION}"}
        t0 = time.perf_counter()
        for attempt in (1, 2):  # one retry, only for a stale kept-alive connection
            try:
                c = self._conn()
                c.request("POST", self.path, body=data, headers=headers)
                r = c.getresponse()
                raw = r.read()
                self.last_latency_ms = round((time.perf_counter() - t0) * 1000, 1)
                if r.status != 200:
                    self.last_error = f"HTTP {r.status}: {raw[:200].decode('utf-8', 'replace')}"
                    if r.status in (401, 403):  # a bad key will not fix itself: back off for longer
                        self._open_until = time.time() + 10 * self._open_seconds
                    self._fail()
                    return None
                self._fails = 0
                self.last_error = None
                return json.loads(raw)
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
        self.routed = 0
        self.switches = 0
        self.spent = 0.0          # realized cost of the calls, at the selected model's prices
        self.baseline = 0.0       # the same tokens at the default model's prices
        self.expected_saved = 0.0
        self.by_model = {}

    @property
    def saved(self):
        return self.baseline - self.spent

    def as_dict(self):
        return {"calls": self.calls, "routed": self.routed, "switches": self.switches, "spent_usd": round(self.spent, 6),
                "baseline_usd": round(self.baseline, 6), "saved_usd": round(self.saved, 6),
                "saved_percent": round(100 * self.saved / self.baseline, 1) if self.baseline > 0 else None,
                "expected_saved_usd": round(self.expected_saved, 6), "by_model": dict(self.by_model)}


class Session:
    def __init__(self, sid):
        self.id = sid
        self.last_model = None      # the incumbent: the model that served the last call
        self.last_provider = None
        self.last_upstream = None
        self.last_at = None
        self.last_prompt_tokens = None
        self.last_decision = None
        self.turn_decision = None   # reused inside a tool loop when route_every_call is off
        self.pending = {}           # api_request_id -> decision (until post_api_request)
        self.ledger = Ledger()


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


def apply_decision(config, request, decision, provider):
    """The request to send instead, or None to leave it unchanged.

    Applied in place only when the decision is a switch to a model sold by the provider the host is already calling
    (OpenRouter or Nous Portal: same API, same key, market model ids). Anything else is advisory.
    """
    if config.mode != "route" or not decision or decision.get("decision") not in ("switch", "select", "stay"):
        return None
    host = PROVIDER_MAP.get((provider or "").lower())
    if host not in REWRITABLE or decision.get("provider") != host:
        return None
    target = decision.get("request_model") or decision.get("model")
    if not target or target == request.get("model"):
        return None
    new = dict(request)
    new["model"] = target
    if config.pin_upstream and host == "openrouter" and decision.get("upstream"):
        extra = dict(new.get("extra_body") or {})
        if "provider" not in extra:
            extra["provider"] = {"order": [decision["upstream"]], "allow_fallbacks": True}
            new["extra_body"] = extra
    return new
