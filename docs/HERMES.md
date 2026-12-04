# Model router for Hermes Agent

> League of Models: Model Selection API (`POST /v1/select`) and the `modelfit-router` Hermes Agent plugin.

The router picks the best model and provider for **every LLM call** an agent makes. It takes the call's prompt,
conversation, tools and token counts, plus your constraints and weights. It returns one model, the expected cost of the
request, and the savings against staying where you are. The decision is made locally on the League of Models server
by a classifier and a cost model, with no LLM in the loop. It typically takes 5–20 ms of server time, and the result
is the same for the same input.

* [How it works](#how-it-works)
* [Quickstart (Hermes)](#quickstart-hermes)
* [Plugin configuration](#plugin-configuration)
* [API reference: `POST /v1/select`](#api-reference-post-v1select)
* [Cost model, switching and savings](#cost-model-switching-and-savings)
* [Task classification (local NLP)](#task-classification-local-nlp)
* [Privacy: what leaves the agent](#privacy-what-leaves-the-agent)
* [Limits and known constraints](#limits-and-known-constraints)
* [Other agents (OpenClaw)](#other-agents-openclaw)
* [Development](#development)
* [Troubleshooting](#troubleshooting)

---

## How it works

```
Hermes agent loop                    modelfit-router plugin                 League of Models server
─────────────────                    ──────────────────────                 ───────────────────────
build provider request ──llm_request middleware──► trim + count tokens
                                                   + session state ──POST /v1/select──► triage (naive Bayes, cached)
                                                                                      ► filter market by constraints
                                                                                      ► score: benchmarks × task mix,
                                                                                        cache-aware cost, latency,
                                                                                        reliability
                                                                                      ► stay / switch vs incumbent
                                                   ◄──────────── model, provider, cost, savings ─┘
rewrite request.model (if the
provider sells it) ◄─────────────────────────────┘
send to OpenRouter / Nous Portal
post_api_request hook ───────────────────────────► record real usage → realized spend & savings,
                                                   incumbent + cache age for the next call
```

1. **Before every provider call**, Hermes (0.19+) runs its `llm_request` middleware chain with the exact kwargs it is
   about to send. The plugin reads the messages, tools and `max_tokens` and builds a compact selection request. It
   sends the system prompt head and the last 8 messages, clipped, with images reduced to placeholders and tool
   schemas reduced to names and descriptions. It also sends exact-ish token counts for the **whole** request.
2. The server **classifies** the request into a task type (code generation, debugging, agentic/tool use, math,
   summarization, translation, …) and a mix of seven benchmark dimensions, plus complexity, language and needs
   (tools, vision, long context, structured output).
3. It **filters** the market to models that are sold through the providers the agent can call, meet your
   constraints, support what the request needs (tool calling, vision), and have a context window large enough for
   the input plus output.
4. It **scores** each candidate 0–100 on performance (benchmarks weighted by the task mix), savings (cache-aware cost
   of this call and the next few turns), latency and reliability. It combines the scores with your weights, or with
   automatic weights that buy quality on hard tasks and price and speed on easy ones.
5. It **decides** against the **incumbent**, the model that served the session's last call and holds its prompt
   cache. A switch must beat staying by `min_switch_gain` points with cache costs priced in. Inside a tool loop the
   bar rises to `mid_turn_switch_gain`. An incumbent that breaks a constraint is always left.
6. The plugin **applies** the decision by rewriting `request["model"]` when the current provider sells the model
   (OpenRouter, Nous Portal). Otherwise the decision is advisory and only logged. After the call, real token usage
   is recorded, so `/router` reports realized spend and savings.

**Fail-open.** On timeout (default 1.5 s), an HTTP error or no network, the request goes out unchanged. If the router
had already moved the session to another model, the plugin keeps that model so the prompt cache survives. After 3
consecutive failures, a circuit breaker skips routing for 60 s. After a 401 or 403 it skips routing for 10 minutes.

---

## Quickstart (Hermes)

Requirements: Hermes Agent **0.19 or later** (needs `llm_request` middleware), using OpenRouter or Nous Portal as the
provider so the plugin can switch models in place.

**1. Get an API key.** Create a workspace key under *Settings → API keys* (`mf_live_…`). For a quick trial, use the
public beta key `mf_beta_public`. It is rate-limited per IP: 30 requests a minute, 1,000 a day.

**2. Install the plugin.**

```bash
hermes plugins install JSturdivant/ai-leaderboard/integrations/hermes/modelfit-router
```

To install by hand instead, copy the directory into your Hermes home:

```bash
cp -r integrations/hermes/modelfit-router ~/.hermes/plugins/modelfit-router
```

**3. Set the key and enable the plugin.** Hermes plugins are opt-in.

```bash
echo 'MODELFIT_API_KEY=mf_live_...' >> ~/.hermes/.env
```

```bash
hermes plugins enable modelfit-router
```

**4. Check it.** Start a session, ask for something, then run:

```
/router explain
```

```
League of Models router v1.0.0  mode=route  api=https://modelfit.ai
last API latency: 38.2 ms
session 20261204_101500_ab12: 6 calls (6 routed, 1 switches), spent $0.0213, saved $0.0874 (80.4%) vs default; current model qwen/qwen3-coder
  last: stay -> qwen/qwen3-coder via openrouter [Debugging, medium] expected $0.0031. The best alternative scores only +0.8 …
```

To watch decisions in the log, set `MODELFIT_ROUTER_VERBOSE=1` and run `hermes logs`.

---

## Plugin configuration

Settings come from three places. Later ones win: built-in defaults, then `plugins.entries.modelfit-router` in
`~/.hermes/config.yaml`, then environment variables.

```yaml
plugins:
  enabled: [modelfit-router]
  entries:
    modelfit-router:
      mode: route                  # route (switch models) | advise (log only) | off
      base_url: https://modelfit.ai
      timeout_ms: 1500             # the router's time budget per call; on timeout the call proceeds unchanged
      route_every_call: true       # false: one decision per user turn, reused inside the tool loop
      providers: [openrouter]      # providers the agent may be routed through (default: Hermes' current provider)
      pin_upstream: false          # OpenRouter only: prefer the cheapest upstream host the router priced
      weights:                     # optional; omit for automatic weights that follow task complexity
        performance: 0.6           # aliases accepted: quality, cost/price, speed, uptime ...
        cost: 0.3
        latency: 0.1
      constraints:
        countries: [US, FR]        # model maker's country (ISO-3166 alpha-2)
        exclude_countries: [CN]
        models: []                 # allowlist (vendor/model); empty = all
        exclude_models: [vendor/model]
        vendors: []                # e.g. [anthropic, openai, qwen]
        exclude_vendors: []
        open_weights: null         # true = open-weight models only
        min_context: 128000
        max_cost_per_request: 0.05 # USD, expected cost of one call
        max_input_cost: 5          # $/M input tokens
        max_output_cost: 20        # $/M output tokens
        session_budget_usd: 2.00   # the remaining budget caps each call
        min_performance: 60        # 0-100 benchmark floor for the task
      options:
        min_switch_gain: 2         # points a switch must win by (with cache costs priced in)
        mid_turn_switch_gain: 8    # the bar inside a tool loop (api_call_index > 1)
        horizon_turns: 5           # turns the cost of staying vs switching is compared over
```

| Environment variable | Overrides | Example |
|---|---|---|
| `MODELFIT_API_KEY` | `api_key` (**required**) | `mf_live_…` |
| `MODELFIT_BASE_URL` | `base_url` | `http://localhost:8787` (self-hosted) |
| `MODELFIT_ROUTER_MODE` | `mode` | `advise` |
| `MODELFIT_ROUTER_TIMEOUT_MS` | `timeout_ms` | `800` |
| `MODELFIT_ROUTER_EVERY_CALL` | `route_every_call` | `false` |
| `MODELFIT_ROUTER_PROVIDERS` | `providers` | `openrouter,nous` |
| `MODELFIT_ROUTER_PIN_UPSTREAM` | `pin_upstream` | `true` |
| `MODELFIT_ROUTER_ALLOW_MODELS` / `_DENY_MODELS` | `constraints.models` / `exclude_models` | `qwen/qwen3-coder,openai/gpt-6.2-sol` |
| `MODELFIT_ROUTER_COUNTRIES` / `_EXCLUDE_COUNTRIES` | `constraints.countries` / `exclude_countries` | `CN,RU` |
| `MODELFIT_ROUTER_MAX_REQUEST_USD` | `constraints.max_cost_per_request` | `0.05` |
| `MODELFIT_ROUTER_SESSION_BUDGET_USD` | `constraints.session_budget_usd` | `2` |
| `MODELFIT_ROUTER_VERBOSE` | `verbose` | `1` |

**Slash command:** `/router` shows status and savings. `/router explain` shows the last decision with its reason.
`/router route|advise|off` changes the mode for the running process, and `/router reset` clears the stats.

**Skill:** the plugin ships the skill `modelfit-router:model-router`. It explains the router to the agent, so
Hermes can answer questions like "why did the model change?" or "how much have we saved?"

---

## API reference: `POST /v1/select`

**Authentication:** `Authorization: Bearer <key>`. A workspace key (`mf_live_…`) selects within that workspace's
approved providers and counts against the plan's daily API quota. The public beta key is limited per IP. A
self-hosted instance accepts any key, or none. **Body:** JSON, up to 8 MB. Every field is optional.

### Request

| Field | Type | Description |
|---|---|---|
| `messages` | array | OpenAI-style chat messages for this call, including the latest user turn. The server reads the system prompt head and the last 8 messages, clipped, for classification. Send a trimmed copy if you like, plus `metadata.input_tokens` and `prefix_tokens`. |
| `prompt` | string | A single prompt, instead of or in addition to `messages`. |
| `task` | string | A description of the workload. It counts double in classification. |
| `tools` | array | Tool definitions. Names and descriptions are enough. Their presence requires tool-calling models. |
| `response_format` | object | Structured output requested. |
| `incumbent` | string \| `{model, provider}` | The model that served the session's last call. Its prompt cache may be warm. Market id `vendor/model`. |
| `default_model` | string | The agent's configured model. It is the baseline for `savings.vs_default`, and the incumbent when `incumbent` is missing (first call of a session). |
| `metadata` | object | See below. |
| `constraints` | object | See below. |
| `weights` | object | Factor weights, normalised: `performance`, `savings` (alias `cost`), `latency`, `reliability`, `context`, `recency`. Dimension names (`coding`, `agentic`, `reasoning`, `math`, `chat`, `multimodal`, `enterprise`) at the top level set the performance mix. Omitted: automatic, by task complexity. |
| `performance` | object | An explicit benchmark mix, e.g. `{"coding": 0.7, "reasoning": 0.3}`. It overrides the classifier's mix. |
| `options` | object | `min_switch_gain` (default 2), `mid_turn_switch_gain` (default 8), `alternatives` (0–10, default 3), `explain` (default true), `horizon_turns`. |
| `agent` | string \| object | Client identification, e.g. `{"name": "hermes", "version": "0.19.0"}`. Used for analytics only. |

`metadata`:

| Field | Description |
|---|---|
| `input_tokens` | Prompt tokens of the whole request (system + tools + history + new turn). Default: estimated from `messages`. |
| `prefix_tokens` | The part of `input_tokens` already sent on earlier turns, which can be served from a prompt cache. |
| `cached_tokens` | Tokens the incumbent's provider holds in cache, usually the last call's prompt size. |
| `seconds_since_last_request` | Age of that cache. The cache counts as warm while this is below the provider's TTL (300 s for most, 3600 s for DeepSeek). |
| `cache_provider` | The upstream that served the last call. Its cache does not transfer to other hosts. |
| `expected_output_tokens` | Default: by task and complexity (300–3000). |
| `max_output_tokens` | The request's `max_tokens`. It caps the output estimate. |
| `api_call_index` | 1 for the first model call of a user turn, 2+ inside the tool loop. Values of 2+ raise the switch bar. |
| `session_spend_usd` | Spent so far this session. Used with `constraints.session_budget_usd`. |
| `expected_turns`, `tokens_per_turn` | Horizon for the stay-or-switch comparison. |
| `session_id`, `platform` | Informational. |

`constraints`:

| Field | Description |
|---|---|
| `providers` | Providers the agent can call, e.g. `["openrouter"]`, `["nous"]`, `["anthropic"]`. Only offers sold through them are priced, and the decision's `provider` is one of them. Aliases accepted (`nous-portal`, `gemini`, `x-ai`, …). |
| `countries` / `exclude_countries` / `include_unknown_country` | The model maker's country, ISO alpha-2. |
| `models` / `exclude_models` | Allowlist / denylist of market model ids. |
| `vendors` / `exclude_vendors` | Model makers. |
| `open_weights`, `reasoning`, `require_tools`, `require_vision`, `free` | Booleans. Tools and vision are also inferred from the request. |
| `min_context` | Tokens. Default: input + output when over 8k. |
| `max_cost_per_request` | USD, expected cost of this call. |
| `max_input_cost`, `max_output_cost`, `max_blended_cost` | $/M tokens. |
| `session_budget_usd` | The remaining budget (`budget - metadata.session_spend_usd`) caps this call's expected cost. |
| `min_performance`, `min_reliability` | 0–100 floors. |
| `max_age_days` | Release-age cap. |

### Response

```json
{
  "object": "model.selection",
  "id": "sel_303d9f7ee5980e26",
  "decision": "switch",
  "model": "qwen/qwen3-coder",
  "provider": "openrouter",
  "upstream": "DeepInfra",
  "request_model": "qwen/qwen3-coder",
  "score": 79.41,
  "task": {"category": "agentic", "task_type": "agentic", "label": "Agentic / tool use", "confidence": 0.924,
           "complexity": "medium", "language": "en",
           "needs": {"tools": true, "vision": false, "long_context": false, "structured_output": false}},
  "reason": "qwen/qwen3-coder scores +16.3 higher with cache costs priced in (threshold 2). Switching to it is cheaper from the first turn. …",
  "cost": {
    "expected_request_usd": 0.006407, "expected_horizon_usd": 0.02463, "horizon_turns": 5,
    "tokens": {"input": 3207, "cached": 0, "uncached": 3207, "output": 800},
    "breakdown": {"input": 0.003207, "cached_input": 0.0, "cache_write": 0.0, "output": 0.0032},
    "prices_per_m": {"input": 1.0, "output": 4.0, "cache_read": 0.1, "cache_write": null}
  },
  "incumbent": {"model": "anthropic/claude-opus-5.5", "eligible": true, "excluded_reason": null, "score": 63.12,
                "expected_request_usd": 0.021644, "expected_horizon_usd": 0.133258, "provider": "openrouter",
                "prices_per_m": {"input": 5.0, "output": 25.0, "cache_read": 0.5, "cache_write": 6.25},
                "cache": {"warm": true, "cached_tokens": 3200, "expires_in_seconds": 260}},
  "default": {"model": "anthropic/claude-opus-5.5", "expected_request_usd": 0.021644, "expected_horizon_usd": 0.133258,
              "provider": "openrouter", "prices_per_m": {"input": 5.0, "output": 25.0, "cache_read": 0.5, "cache_write": 6.25}},
  "savings": {
    "vs_incumbent": {"request_usd": 0.015237, "horizon_usd": 0.108628, "percent": 81.5},
    "vs_default":   {"request_usd": 0.015237, "horizon_usd": 0.108628, "percent": 81.5},
    "switching_cost_usd": 0.00288,
    "breakeven_turn": 1
  },
  "alternatives": [{"model": "mistralai/mistral-medium-3.5", "provider": "openrouter", "score": 78.78, "expected_request_usd": 0.003204}],
  "explanation": ["Performance 86.9 (agentic 88, coding 93, reasoning 78), #2 of 31 candidates", "…"],
  "constraints": {"providers": ["openrouter"], "candidates": 31, "excluded": {"country_filter": 40, "needs_tool_use": 12},
                  "budget_remaining_usd": null, "switch_gain_threshold": 2.0, "auto_quality_floor": null},
  "weights": {"performance": 0.6, "savings": 0.3, "latency": 0.1},
  "assumptions": {"input_tokens": 3207, "output_tokens": 800, "conversation": {"prefix_tokens": 3190, "…": "…"}},
  "market_data_at": "2026-12-04T09:30:00Z",
  "triage_cached": false,
  "took_ms": 3.25
}
```

| Field | Meaning |
|---|---|
| `decision` | `select`: no incumbent or default was given, so this is the best fit. `stay`: keep the incumbent. `switch`: use `model` instead of the incumbent. `none`: nothing passes the constraints, so keep what you have; `model` echoes the incumbent and `reason` lists the exclusions. |
| `model`, `provider` | The model, and the provider to call and pay (`openrouter`, `nous`, or a lab id such as `anthropic`). |
| `request_model` | The id to put in the request for that provider: the market id on OpenRouter and Nous Portal, a best-effort native id at a lab API. |
| `upstream` | The host behind a router that was priced cheapest, e.g. the OpenRouter endpoint provider. Use it with `pin_upstream`. |
| `cost` | The expected cost of this call and of `horizon_turns` turns, with token and USD breakdown and the $/M prices used. Cached input is priced at the provider's cache-read rate when the cache is warm. |
| `incumbent` | The incumbent priced for this call, including whether its cache is warm, and whether it passes the constraints (`eligible`, `excluded_reason`). |
| `default` | The default model priced for this call, when it differs from the incumbent or is the baseline. |
| `savings.vs_incumbent` / `vs_default` | Expected savings for this call and over the horizon: baseline minus chosen. Negative means the chosen model costs more because it is better enough to be worth it under your weights. |
| `savings.switching_cost_usd` | What leaving a warm cache costs on the first turn: the new model's cold price minus what it would cost with the same prefix cached. Already included in `cost` and the savings. |
| `savings.breakeven_turn` | The first turn at which switching is cumulatively cheaper than staying. `null` if it never is within 50 turns. |
| `alternatives` | The next best models. |

**Errors:** `400` names the bad field (`{"error": "constraints.providers: …", "field": "constraints.providers"}`). `401`:
missing or invalid key. `413`: body over 8 MB. `429`: rate limit (workspace keys: 120/min burst plus the plan's daily
quota; beta: 30/min and 1,000/day per IP). `503`: market data still loading. Clients should **fail open** on every error.

```bash
curl -s https://modelfit.ai/v1/select \
  -H "Authorization: Bearer $MODELFIT_API_KEY" -H "Content-Type: application/json" \
  -d '{"messages":[{"role":"user","content":"Summarize this thread in 5 bullets: ..."}],
       "default_model":"anthropic/claude-opus-5.5",
       "constraints":{"providers":["openrouter"],"exclude_countries":["CN"],"max_cost_per_request":0.01},
       "weights":{"quality":0.5,"cost":0.4,"speed":0.1}}'
```

---

## Cost model, switching and savings

Prices come from the market snapshot, refreshed every 30 minutes to 24 hours depending on the source (OpenRouter
endpoints, Nous Portal, LiteLLM lab list prices, and promotions). Benchmarks come from 40 benchmarks across nine evaluators; see [METHODOLOGY.md](METHODOLOGY.md).

**Per call** (convcost.py), for the cheapest offer of each model through the allowed providers:

```
cost = cached × cache_read + (input − cached) × (input_price + max(0, cache_write − input_price)) + output × output_price
```

`cached` is non-zero only for the incumbent: its warm prefix, while `seconds_since_last_request` is under the TTL and
the prefix is at least 1,024 tokens. Every other model pays full input price for the whole prompt once, plus the
cache-write premium where the provider charges one (for example Anthropic's 1.25×). It then gets cached reads on later
turns. Long-context price tiers apply when published.

**Over the horizon** (default 5 turns), each turn adds the reply and a typical user turn to the prefix. Staying and
switching are simulated turn by turn. That simulation gives `expected_horizon_usd`, `breakeven_turn` and the savings
figures.

**Switching.** The final score already includes cost with cache effects. A switch happens only when the best
alternative's score beats the incumbent's by `min_switch_gain` (default 2 points of 100). In a tool loop the bar is
`mid_turn_switch_gain` (default 8), because the cache was built seconds ago and switching models mid-task tends to
disrupt it. Raise the gains to make the router stickier, or set them to 0 to always take the top score.

**Realized savings (plugin).** After each call, Hermes reports normalized usage: fresh input, cache read, cache
write and output tokens. The plugin prices those tokens at the selected model's rates (spend), and the same tokens at
the default model's rates (baseline). `/router` shows `baseline − spend`. The baseline assumes the default model would
have had the same cache hits, which is conservative for switches made with a warm cache.

---

## Task classification (local NLP)

`modelfit/triage.py` is a multinomial naive Bayes model over unigrams and bigrams. It is trained at import time on
the seed corpus in `modelfit/triage_corpus.py` (16 task types) and combined in log space with structural signals:
code fences and syntax, stack traces, SQL, LaTeX, tool definitions and tool-call messages, translation and
summarization cues in several languages, images, and JSON or schema requests. The latest user turn and any explicit
`task` weigh more than older turns. It needs only the standard library, takes a few milliseconds on a typical window,
and its results are cached by window hash. That matters because an agent resends the same turn on every tool-loop step.

The task posterior is mapped onto seven benchmark dimensions, which weight each model's category scores.
Complexity is low, medium or high, from cue words, constraints, length and the share of hard task types. It sets the
automatic weights and an automatic quality floor (60/75/85% of the best candidate's performance), so a near-useless
model cannot win on price alone.

**Improving it.** Add examples to `triage_corpus.py`. The model retrains on startup. The highest-value data would be
real, anonymized Hermes request windows labeled with a task type, and ideally with the model that handled each one
acceptably and its cost. With a few thousand of those, the classifier and the per-task quality floors can be fitted to
agent traffic rather than seed examples.

---

## Privacy: what leaves the agent

For each call, the plugin sends:

* the first system or developer message, clipped to 2,000 characters, and the last 8 messages, each clipped to
  6,000 characters (head and tail);
* images as placeholders only (`{"type": "image_url"}`, no data);
* tool names and the first 300 characters of their descriptions, never parameters or schemas;
* token counts, the session id, the incumbent and default model ids, the cache age, the session spend, and your
  constraints and weights.

It never sends API keys, provider credentials or tool results beyond the clipped message window. The server keeps no
request content. It logs one analytics event per call (decision, model, task category, expected and saved USD). To
send less, set `options.explain: false` (already the plugin default). You can also fork `client.trim_messages` and
send only `task` plus token counts; classification degrades gracefully.

---

## Limits and known constraints

* **In-place switching needs a router provider.** Hermes builds one client per provider, and the middleware can only
  change the request's kwargs. On OpenRouter and Nous Portal every model shares the same API, key and id scheme, so
  the plugin rewrites `model`. With `providers` that include a lab (for example `anthropic`), decisions for other
  providers are **advisory**: logged, never applied. Native Anthropic, Responses and Bedrock payloads are also
  advisory.
* **Hermes still budgets by its configured model.** Context compression and `max_tokens` follow
  `agent.model`. The router only picks models whose context fits the request (input + output), but it does not
  enlarge Hermes' budget when it switches to a bigger-context model.
* **Reasoning formats.** Switching between reasoning models mid-conversation can drop provider-specific reasoning
  fields from earlier turns. Hermes re-applies the echo for the provider, but not per model. Use
  `route_every_call: false` or a high `mid_turn_switch_gain` if a model pair misbehaves.
* **Estimates.** Token counts are a characters/4 estimate (CJK aware), about ±15% against real tokenizers. Latency
  is measured for popular models and estimated for the rest (labelled in the ranking API).
* **One call per LLM call.** In a 30-step tool loop that is 30 selection calls. Each one costs a few ms of server time
  plus a network round trip, and counts against the API quota. `route_every_call: false` makes one call per user turn.

---

## Other agents (OpenClaw)

The plugin is split so that only `__init__.py` is Hermes-specific:

| File | Role | Reusable |
|---|---|---|
| `client.py` | Config, payload building (trimming, token counts), the keep-alive HTTP client with circuit breaker, session state, the savings ledger, `apply_decision()` | yes, stdlib only |
| `__init__.py` | Hermes registration: `llm_request` middleware, `post_api_request` hook, `/router`, skill | no |
| `skills/model-router/SKILL.md` | Agent-facing explanation | mostly |

An OpenClaw adapter needs the same three touch points: a pre-request interception that can change the model, a
post-response usage callback, and session start and end. `POST /v1/select` is agent-neutral: send
`agent: {"name": "openclaw"}` for analytics.

---

## Development

```bash
cd app
python3 -m unittest tests.test_selector tests.test_hermes_plugin
```

| Path | What |
|---|---|
| `app/modelfit/selector.py` | `/v1/select`: parsing, the triage window and cache, the provider view, the decision, the savings |
| `app/modelfit/ranker.py` | Scoring, filters, cache-aware switching (shared with `/v1/rank`); `quote()` prices one baseline model |
| `app/modelfit/convcost.py` | Per-turn cache-aware cost simulation and the turn-1 `breakdown()` |
| `app/modelfit/triage.py`, `triage_corpus.py` | The local classifier and its training examples |
| `integrations/hermes/modelfit-router/` | The Hermes plugin |
| `app/tests/test_selector.py`, `test_hermes_plugin.py` | Decisions, constraints, switching, speed (600-model market), the endpoint; plugin payloads, fail-open, savings, end to end against a local server |

To run the plugin against a local instance, start `python3 server.py` in `app/` and set
`MODELFIT_BASE_URL=http://localhost:8787` in the agent. A self-hosted instance accepts any key value and applies no rate limits.

---

## Troubleshooting

| Symptom | Fix |
|---|---|
| `/router` says the key is not set | Add `MODELFIT_API_KEY` to `~/.hermes/.env` and restart. |
| Never switches | Check `/router explain`. Decisions shown as advisory mean the provider is not OpenRouter or Nous Portal, or the chosen model is sold elsewhere. Set `providers: [openrouter]`. Many `stay` decisions with a warm cache are expected; lower `min_switch_gain` for more switching. |
| `last error: HTTP 429` | Daily quota or per-minute limit. Upgrade the plan, or set `route_every_call: false`. |
| `last error: timeout` | Raise `timeout_ms`, or self-host near the agent. Calls proceed unchanged meanwhile. |
| `decision: none` | Constraints exclude everything for this request (see `constraints.excluded`). A common cause is `max_cost_per_request` combined with a long context. |
| Plugin not loaded | `hermes plugins list`. It must appear under `plugins.enabled`, and Hermes must be 0.19+ (`hermes --version`). |
