# The Chooser for Hermes Agent

> League of Models: the Chooser API (`POST /v1/choose`) and the `modelfit-chooser` Hermes Agent plugin.

The Chooser picks the best model, provider and reasoning level for **every LLM call** an agent makes. It takes the
call's prompt, conversation, tools and token counts, plus your constraints and weights (or a profile). It returns one
model, a reasoning level when the model has one, the expected cost of the request, and the savings against staying
where you are. The decision is made locally on the League of Models server by a classifier and a cost model, with no
LLM in the loop. It typically takes 5–20 ms of server time, and the result is the same for the same input.

**It only chooses.** The agent sends the request itself, to its own provider, with its own keys. League of Models
never forwards model traffic, never sees responses, and stores no provider or router keys. (The OpenAI-compatible
gateway that used to forward requests with a stored OpenRouter key has been retired.) Every Chooser request and its
answer are kept in the workspace's **Chooser log** in the app for audit.

* [How it works](#how-it-works)
* [Quickstart (Hermes)](#quickstart-hermes)
* [Plugin configuration](#plugin-configuration)
* [Profiles and session preferences](#profiles-and-session-preferences)
* [API reference: `POST /v1/choose`](#api-reference-post-v1choose)
* [Reasoning levels](#reasoning-levels)
* [The Chooser log](#the-chooser-log)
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
Hermes agent loop                    modelfit-chooser plugin                League of Models server
─────────────────                    ───────────────────────                ───────────────────────
build provider request ──llm_request middleware──► trim + count tokens
                                                   + preferences
                                                   + session state ──POST /v1/choose──► triage (naive Bayes, cached)
                                                                                      ► filter market by constraints
                                                                                      ► score: benchmarks × task mix,
                                                                                        cache-aware cost, latency,
                                                                                        reliability
                                                                                      ► stay / switch vs incumbent
                                                                                      ► reasoning level
                                                                                      ► write the Chooser log
                                                   ◄── model, provider, reasoning, cost, savings ─┘
rewrite request.model and
extra_body.reasoning (if the
provider sells it) ◄─────────────────────────────┘
send to OpenRouter / Nous Portal
post_api_request hook ───────────────────────────► record real usage → realized spend & savings,
                                                   incumbent + cache age for the next call
```

1. **Before every provider call**, Hermes (0.19+) runs its `llm_request` middleware chain with the exact kwargs it is
   about to send. The plugin reads the messages, tools and `max_tokens` and builds a compact Chooser request. It
   sends the system prompt head and the last 8 messages, clipped, with images reduced to placeholders and tool
   schemas reduced to names and descriptions. It also sends exact-ish token counts for the **whole** request, and
   the session's preferences: config defaults, then the active profile, then the session's own overrides.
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
6. It picks a **reasoning level** for models that support one (see [Reasoning levels](#reasoning-levels)) and
   prices the thinking tokens into the cost.
7. The plugin **applies** the decision by rewriting `request["model"]` and `extra_body.reasoning` when the current
   provider sells the model (OpenRouter, Nous Portal). Otherwise the decision is advisory and only logged. After the
   call, real token usage is recorded, so `/chooser` reports realized spend and savings.

**Fail-open.** On timeout (default 1.5 s), an HTTP error or no network, the request goes out unchanged. If the
Chooser had already moved the session to another model, the plugin keeps that model so the prompt cache survives.
After 3 consecutive failures, a circuit breaker stops asking for 60 s. After a 401 or 403 it stops for 10 minutes.

---

## Quickstart (Hermes)

Requirements: Hermes Agent **0.19 or later** (needs `llm_request` middleware), using OpenRouter or Nous Portal as the
provider so the plugin can switch models in place.

**1. Get an API key.** Create a workspace key under *Settings → API keys* (`mf_live_…`). For a quick trial, use the
public beta key `mf_beta_public`. It is rate-limited per IP: 30 requests a minute, 1,000 a day.

**2. Install the plugin.**

```bash
hermes plugins install JSturdivant/ai-leaderboard/integrations/hermes/modelfit-chooser
```

To install by hand instead, copy the directory into your Hermes home:

```bash
cp -r integrations/hermes/modelfit-chooser ~/.hermes/plugins/modelfit-chooser
```

**3. Set the key and enable the plugin.** Hermes plugins are opt-in.

```bash
echo 'MODELFIT_API_KEY=mf_live_...' >> ~/.hermes/.env
```

```bash
hermes plugins enable modelfit-chooser
```

**4. Check it.** Start a session, ask for something, then run:

```
/chooser explain
```

```
League of Models Chooser v1.1.0  mode=apply  profile=default  api=https://modelfit.ai
last API latency: 38.2 ms
session 20261204_101500_ab12 (current): 6 calls (6 chosen, 1 switches), spent $0.0213, saved $0.0874 (80.4%) vs default; model qwen/qwen3-coder; profile default
  last: stay -> qwen/qwen3-coder via openrouter, reasoning medium [Debugging, medium] expected $0.0031. The best alternative scores only +0.8 …
```

Every request and answer also appears under **Chooser** in the League of Models app. To watch decisions in the
Hermes log, set `MODELFIT_CHOOSER_VERBOSE=1` and run `hermes logs`.

**Upgrading from `modelfit-router` 1.0:** install `modelfit-chooser` and enable it in place of the old plugin. The
old `plugins.entries.modelfit-router` block, the `MODELFIT_ROUTER_*` variables and `mode: route` (now `apply`) are
still read. The server still answers `POST /v1/select`.

---

## Plugin configuration

Settings come from three places. Later ones win: built-in defaults, then `plugins.entries.modelfit-chooser` in
`~/.hermes/config.yaml`, then environment variables. Together they are the **default** profile. A named profile and
the session's own overrides apply on top (next section).

```yaml
plugins:
  enabled: [modelfit-chooser]
  entries:
    modelfit-chooser:
      mode: apply                  # apply (switch models in place) | advise (log only) | off
      base_url: https://modelfit.ai
      timeout_ms: 1500             # the Chooser's time budget per call; on timeout the call proceeds unchanged
      choose_every_call: true      # false: one decision per user turn, reused inside the tool loop
      providers: [openrouter]      # providers the agent may use (default: Hermes' current provider)
      pin_upstream: false          # OpenRouter only: prefer the cheapest upstream host the Chooser priced
      profile: default             # default | a Picks alias (e.g. Cheap, Coding) | a name under profiles:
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
      performance: {}              # optional explicit benchmark mix, e.g. {coding: 0.7, reasoning: 0.3}
      options:
        min_switch_gain: 2         # points a switch must win by (with cache costs priced in)
        mid_turn_switch_gain: 8    # the bar inside a tool loop (api_call_index > 1)
        horizon_turns: 5           # turns the cost of staying vs switching is compared over
        reasoning_effort: auto     # auto | off | minimal | low | medium | high | xhigh
        max_reasoning_effort: high # optional cap on the level
      profiles:                    # optional local profiles, same keys as above
        frugal:
          weights: {cost: 0.8, performance: 0.2}
          options: {max_reasoning_effort: low}
        deep:
          weights: {performance: 0.9, cost: 0.1}
          options: {reasoning_effort: high}
```

| Environment variable | Overrides | Example |
|---|---|---|
| `MODELFIT_API_KEY` | `api_key` (**required**) | `mf_live_…` |
| `MODELFIT_BASE_URL` | `base_url` | `http://localhost:8787` (self-hosted) |
| `MODELFIT_CHOOSER_MODE` | `mode` | `advise` |
| `MODELFIT_CHOOSER_PROFILE` | `profile` | `Cheap` |
| `MODELFIT_CHOOSER_REASONING` | `options.reasoning_effort` | `low` |
| `MODELFIT_CHOOSER_TIMEOUT_MS` | `timeout_ms` | `800` |
| `MODELFIT_CHOOSER_EVERY_CALL` | `choose_every_call` | `false` |
| `MODELFIT_CHOOSER_PROVIDERS` | `providers` | `openrouter,nous` |
| `MODELFIT_CHOOSER_PIN_UPSTREAM` | `pin_upstream` | `true` |
| `MODELFIT_CHOOSER_ALLOW_MODELS` / `_DENY_MODELS` | `constraints.models` / `exclude_models` | `qwen/qwen3-coder,openai/gpt-6.2-sol` |
| `MODELFIT_CHOOSER_COUNTRIES` / `_EXCLUDE_COUNTRIES` | `constraints.countries` / `exclude_countries` | `CN,RU` |
| `MODELFIT_CHOOSER_MAX_REQUEST_USD` | `constraints.max_cost_per_request` | `0.05` |
| `MODELFIT_CHOOSER_SESSION_BUDGET_USD` | `constraints.session_budget_usd` | `2` |
| `MODELFIT_CHOOSER_VERBOSE` | `verbose` | `1` |

The 1.0 names (`MODELFIT_ROUTER_*`) are read when the new ones are not set.

**Slash command:** `/chooser` shows status and savings. `/chooser explain` shows the last decision with its reason.
`/chooser apply|advise|off` changes the mode for the running process, and `/chooser reset` clears the stats and the
session preferences. The profile and preference subcommands are in the next section.

**Skill:** the plugin ships the skill `modelfit-chooser:model-chooser`. It explains the Chooser to the agent, so
Hermes can answer questions like "why did the model change?" or "how much have we saved?"

---

## Profiles and session preferences

Each request's settings are built in three layers. Later layers win, key by key:

1. **default**: the plugin configuration above.
2. **profile**: either a **Picks alias** of your workspace (`Free`, `Cheap`, `Daily`, `Big`, `Jumbo`, `Thinking`,
   `Coding`, `Task` and any you created), or a **local profile** from `profiles:` in the config. A Picks profile is
   sent by name (`"profile": "Cheap"`), and the server applies that alias's performance mix, cost cap
   (`max_blended_cost`) and requirements (free, tool use, reasoning, minimum context). It always matches what you
   see on the Picks tab, edits included. Your config's constraints still apply on top of it.
3. **custom**: overrides for **the current session only**. They are kept in memory and dropped when the session
   ends or resets.

| Command | Effect |
|---|---|
| `/chooser profiles` | List `default`, your local profiles and your Picks aliases (with their caps and requirements). |
| `/chooser profile Coding` | Use a profile for this session. `/chooser profile default` goes back. |
| `/chooser set weights.cost=0.7 options.reasoning_effort=low` | Override single settings for this session. Any request field works: `constraints.*`, `weights.*`, `performance.*`, `options.*`, plus `task`, `mode`, `every_call`. Lists are comma-separated (`constraints.exclude_countries=CN,RU`). Bare names resolve when unambiguous (`cost=0.7`, `providers=openrouter`, `budget=2`, `effort=high`). |
| `/chooser unset weights.cost` | Drop one override. |
| `/chooser show` | What applies now, with session overrides marked `*`. |
| `/chooser clear` | Drop all of this session's overrides. |

Settings are validated before they are stored, so a typo is reported at once and never reaches the API (which would
otherwise answer 400 on every call). Hermes does not tell slash commands which session typed them. The commands
therefore act on the session that made the most recent model call. Before the first call, they wait and apply to
the next session that starts.

**Plain-language changes.** The plugin also registers a `chooser_preferences` tool. When the user says "use cheaper
models for the rest of this chat" or "switch to the Coding profile", the agent can make the same changes with the
exact session id Hermes passes it. That also makes it the reliable path on multi-user gateways. The tool can only
**tighten** your config: cost caps are clamped to the config's values, configured exclusions are kept, allowlists
stay within the configured ones, and it cannot turn on `apply` mode when you set `advise`.

---

## API reference: `POST /v1/choose`

**Authentication:** `Authorization: Bearer <key>`. A workspace key (`mf_live_…`) chooses within that workspace's
approved providers, can name its Picks aliases as profiles, counts against the plan's daily API quota, and is
written to the workspace's Chooser log. The public beta key is limited per IP, can name the preset aliases, and is
not logged (it has no workspace). A self-hosted instance accepts any key, or none. **Body:** JSON, up to 8 MB. Every
field is optional. `POST /v1/select`, the original name, is an alias.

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
| `profile` | string | `default`, or the name of a Picks alias (any case). The alias supplies `performance`, `constraints.max_blended_cost`, `min_context`, `free`, `require_tools` and `reasoning` wherever the request does not set them itself. `GET /v1/choose/profiles` lists them. |
| `options` | object | `min_switch_gain` (default 2), `mid_turn_switch_gain` (default 8), `alternatives` (0–10, default 3), `explain` (default true), `horizon_turns`, `reasoning_effort` (`auto` default, `off`, or a level), `max_reasoning_effort` (a level). |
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
  "object": "model.choice",
  "id": "cho_303d9f7ee5980e26",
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
    "expected_request_usd": 0.007007, "expected_horizon_usd": 0.02763, "horizon_turns": 5,
    "tokens": {"input": 3207, "cached": 0, "uncached": 3207, "output": 800},
    "breakdown": {"input": 0.003207, "cached_input": 0.0, "cache_write": 0.0, "output": 0.0032, "reasoning": 0.0006},
    "reasoning_usd": 0.0006,
    "prices_per_m": {"input": 1.0, "output": 4.0, "cache_read": 0.1, "cache_write": null}
  },
  "reasoning": {"supported": true, "effort": "low", "effort_requested": "low", "levels": ["minimal", "low", "medium", "high"],
                "source": "auto", "reason": "medium complexity; inside a tool loop", "expected_tokens": 150,
                "expected_usd": 0.0006, "parameters": {"reasoning": {"effort": "low"}}},
  "incumbent": {"model": "anthropic/claude-opus-5.5", "eligible": true, "excluded_reason": null, "score": 63.12,
                "expected_request_usd": 0.021644, "expected_horizon_usd": 0.133258, "reasoning_effort": "low", "provider": "openrouter",
                "prices_per_m": {"input": 5.0, "output": 25.0, "cache_read": 0.5, "cache_write": 6.25},
                "cache": {"warm": true, "cached_tokens": 3200, "expires_in_seconds": 260}},
  "default": {"model": "anthropic/claude-opus-5.5", "expected_request_usd": 0.021644, "expected_horizon_usd": 0.133258,
              "reasoning_effort": "low", "provider": "openrouter", "prices_per_m": {"input": 5.0, "output": 25.0, "cache_read": 0.5, "cache_write": 6.25}},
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
  "profile": null,
  "weights": {"performance": 0.6, "savings": 0.3, "latency": 0.1},
  "assumptions": {"input_tokens": 3207, "output_tokens": 800, "conversation": {"prefix_tokens": 3190, "…": "…"}},
  "market_data_at": "2026-12-04T09:30:00Z",
  "triage_cached": false,
  "took_ms": 3.25
}
```

| Field | Meaning |
|---|---|
| `decision` | `choose`: no incumbent or default was given, so this is the best fit. `stay`: keep the incumbent. `switch`: use `model` instead of the incumbent. `none`: nothing passes the constraints, so keep what you have; `model` echoes the incumbent and `reason` lists the exclusions. |
| `model`, `provider` | The model, and the provider to call and pay (`openrouter`, `nous`, or a lab id such as `anthropic`). |
| `request_model` | The id to put in the request for that provider: the market id on OpenRouter and Nous Portal, a best-effort native id at a lab API. |
| `upstream` | The host behind an aggregator that was priced cheapest, e.g. the OpenRouter endpoint provider. Use it with `pin_upstream`. |
| `reasoning` | The reasoning level for this model and provider, or `{"supported": false}`. See [Reasoning levels](#reasoning-levels). |
| `cost` | The expected cost of this call and of `horizon_turns` turns, with token and USD breakdown (thinking tokens under `reasoning`) and the $/M prices used. Cached input is priced at the provider's cache-read rate when the cache is warm. |
| `incumbent` | The incumbent priced for this call, including whether its cache is warm, and whether it passes the constraints (`eligible`, `excluded_reason`). |
| `default` | The default model priced for this call, when it differs from the incumbent or is the baseline. Baselines that reason are priced at the same level. |
| `profile` | `null`, or the profile applied: `{"name", "source": "picks", "applied": {...}}` lists what the alias set. |
| `savings.vs_incumbent` / `vs_default` | Expected savings for this call and over the horizon: baseline minus chosen. Negative means the chosen model costs more because it is better enough to be worth it under your weights. |
| `savings.switching_cost_usd` | What leaving a warm cache costs on the first turn: the new model's cold price minus what it would cost with the same prefix cached. Already included in `cost` and the savings. |
| `savings.breakeven_turn` | The first turn at which switching is cumulatively cheaper than staying. `null` if it never is within 50 turns. |
| `alternatives` | The next best models. |

**Errors:** `400` names the bad field, including an unknown `profile` (`{"error": "constraints.providers: …", "field": "constraints.providers"}`). `401`:
missing or invalid key. `413`: body over 8 MB. `429`: rate limit (workspace keys: 120/min burst plus the plan's daily
quota; beta: 30/min and 1,000/day per IP). `503`: market data still loading. Clients should **fail open** on every error.

```bash
curl -s https://modelfit.ai/v1/choose \
  -H "Authorization: Bearer $MODELFIT_API_KEY" -H "Content-Type: application/json" \
  -d '{"messages":[{"role":"user","content":"Summarize this thread in 5 bullets: ..."}],
       "default_model":"anthropic/claude-opus-5.5",
       "constraints":{"providers":["openrouter"],"exclude_countries":["CN"],"max_cost_per_request":0.01},
       "weights":{"quality":0.5,"cost":0.4,"speed":0.1}}'
```

`GET /v1/choose/profiles` returns `{"object": "list", "data": [...]}`: `default` first, then each Picks alias with
`max_blended_cost`, `min_context`, `free`, `require_tools`, `reasoning`, `performance` and its note.

---

## Reasoning levels

Models with adjustable reasoning (the market's `reasoning` flag) get a level from `minimal`, `low`, `medium`,
`high`. With `options.reasoning_effort: auto`, the default, it follows the classifier:

* the base is the complexity: low → `low`, medium → `medium`, high → `high`;
* one level up for reasoning- or maths-heavy requests (`reasoning` + `math` ≥ half the mix, or a math or logic task);
* one level down for simple conversation, extraction, translation or classification;
* one level down inside a tool loop (`api_call_index > 1`) unless the task is hard. Digesting a tool result rarely
  needs deep thought.

A fixed level (`options.reasoning_effort: high`) skips the rules, `max_reasoning_effort` caps the result, and `off`
returns no level, so the provider default applies. The level is then fitted to what the provider accepts (xAI: `low`
or `high`; Google: `low`…`high`; OpenAI, OpenRouter, Nous Portal: `minimal`…`high`), rounding up on ties.
`parameters` is the exact field to add for that provider:

| Provider | `parameters` |
|---|---|
| OpenRouter, Nous Portal, other OpenAI-compatible APIs | `{"reasoning": {"effort": "medium"}}` (send in the body; with the OpenAI SDK, in `extra_body`) |
| OpenAI, Google, xAI | `{"reasoning_effort": "medium"}` |
| Anthropic | `{"thinking": {"type": "enabled", "budget_tokens": 8192}}` (minimal 1,024 · low 2,048 · medium 8,192 · high 24,576) |

**Cost.** Thinking tokens are estimated as a multiple of the expected answer: minimal 0.25×, low 0.75×, medium 2×,
high 4×, xhigh 6×, capped at 32k tokens. They are priced at the output rate and added to `cost` (and to the
incumbent and default at the same level, so the savings compare like with like). Ranking happens before this step,
so a reasoning model's thinking does not yet count against it in the score.

**In Hermes.** In `apply` mode on OpenRouter or Nous Portal, the plugin sets `extra_body.reasoning` to
`{"enabled": true, "effort": <level>}` (the same field Hermes' own `reasoning_effort` setting uses), even when the
model stays the same. Set `options.reasoning_effort: off` to leave Hermes' own setting alone.

---

## The Chooser log

Every `/v1/choose` call made with a workspace key, a signed-in session or on a self-hosted instance is written to
that workspace's Chooser log. The log stores the request body as received, the full answer, the status (errors
included), the agent, session id and profile, and summary columns (decision, model, provider, reasoning level, task,
expected and saved USD, decision time). Open the app's **Chooser** tab to filter it by decision or session and expand
any row to see the payload and the recommendation side by side.

* **Retention:** the newest 5,000 entries per workspace, and nothing older than 30 days.
* **Size:** request bodies over 128 KB are stored trimmed to the window the Chooser reads (system head plus the
  last 8 messages, clipped) and flagged as trimmed. The Hermes plugin's payloads are already well under that.
* **Clearing:** workspace owners and admins can clear the log from the Chooser tab (`DELETE /api/chooser/log`).
* **API:** `GET /api/chooser/log?limit=&before=&session=&decision=` (signed-in) lists entries with 24-hour stats.
  `GET /api/chooser/log/{id}` returns one entry with its request and response.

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
disrupt it. Raise the gains to make the Chooser stickier, or set them to 0 to always take the top score.

**Realized savings (plugin).** After each call, Hermes reports normalized usage: fresh input, cache read, cache
write and output tokens (thinking tokens are billed as output). The plugin prices those tokens at the chosen model's
rates (spend), and the same tokens at the default model's rates (baseline). `/chooser` shows `baseline − spend`. The baseline assumes the default model would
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
  preferences (constraints, weights, profile name, options).

It never sends provider API keys or credentials, model responses, or tool results beyond the clipped message window.
League of Models stores no provider or router keys. **The server keeps what it receives in the Chooser log** (see
above) so the workspace can audit every decision: the clipped window, tool digests, metadata and the answer, for up
to 30 days, visible only to members of the workspace, and erasable by its admins. To send less, fork
`client.trim_messages` and send only `task` plus token counts; classification degrades gracefully.

---

## Limits and known constraints

* **In-place switching needs an aggregator provider.** Hermes builds one client per provider, and the middleware can only
  change the request's kwargs. On OpenRouter and Nous Portal every model shares the same API, key and id scheme, so
  the plugin rewrites `model`. With `providers` that include a lab (for example `anthropic`), decisions for other
  providers are **advisory**: logged, never applied. Native Anthropic, Responses and Bedrock payloads are also
  advisory.
* **Hermes still budgets by its configured model.** Context compression and `max_tokens` follow
  `agent.model`. The Chooser only picks models whose context fits the request (input + output), but it does not
  enlarge Hermes' budget when it switches to a bigger-context model.
* **Reasoning formats.** Switching between reasoning models mid-conversation can drop provider-specific reasoning
  fields from earlier turns. Hermes re-applies the echo for the provider, but not per model. Use
  `choose_every_call: false` or a high `mid_turn_switch_gain` if a model pair misbehaves.
* **Estimates.** Token counts are a characters/4 estimate (CJK aware), about ±15% against real tokenizers. Latency
  is measured for popular models and estimated for the rest (labelled in the ranking API).
* **One call per LLM call.** In a 30-step tool loop that is 30 Chooser calls (and 30 log entries). Each one costs a
  few ms of server time plus a network round trip, and counts against the API quota. `choose_every_call: false`
  makes one call per user turn.
* **Reasoning token estimates** are multiples of the expected answer length, not measurements. Realized savings
  use real usage.

---

## Other agents (OpenClaw)

The plugin is split so that only `__init__.py` is Hermes-specific:

| File | Role | Reusable |
|---|---|---|
| `client.py` | Config, preference layers and validation, payload building (trimming, token counts), the keep-alive HTTP client with circuit breaker, session state, the savings ledger, `apply_decision()` | yes, stdlib only |
| `__init__.py` | Hermes registration: `llm_request` middleware, `post_api_request` hook, `/chooser`, the `chooser_preferences` tool, skill | no |
| `skills/model-chooser/SKILL.md` | Agent-facing explanation | mostly |

An OpenClaw adapter needs the same three touch points: a pre-request interception that can change the model, a
post-response usage callback, and session start and end. `POST /v1/choose` is agent-neutral: send
`agent: {"name": "openclaw"}` for analytics.

---

## Development

```bash
cd app
python3 -m unittest tests.test_chooser tests.test_hermes_plugin
```

| Path | What |
|---|---|
| `app/modelfit/chooser.py` | `/v1/choose`: parsing, profiles, the triage window and cache, the provider view, the decision, reasoning levels, the savings |
| `app/modelfit/chooserlog.py` | The Chooser log: storage, trimming, retention, listing |
| `app/modelfit/ranker.py` | Scoring, filters, cache-aware switching (shared with `/v1/rank`); `quote()` prices one baseline model |
| `app/modelfit/convcost.py` | Per-turn cache-aware cost simulation and the turn-1 `breakdown()` |
| `app/modelfit/triage.py`, `triage_corpus.py` | The local classifier and its training examples |
| `integrations/hermes/modelfit-chooser/` | The Hermes plugin |
| `app/tests/test_chooser.py`, `test_hermes_plugin.py` | Decisions, constraints, switching, reasoning, profiles, speed (600-model market), the endpoint and its log; plugin payloads, preferences, the tool, fail-open, savings, end to end against a local server |

To run the plugin against a local instance, start `python3 server.py` in `app/` and set
`MODELFIT_BASE_URL=http://localhost:8787` in the agent. A self-hosted instance accepts any key value and applies no rate limits.

---

## Troubleshooting

| Symptom | Fix |
|---|---|
| `/chooser` says the key is not set | Add `MODELFIT_API_KEY` to `~/.hermes/.env` and restart. |
| Never switches | Check `/chooser explain` and `/chooser show`. Decisions shown as advisory mean the provider is not OpenRouter or Nous Portal, or the chosen model is sold elsewhere. Set `providers: [openrouter]`. Many `stay` decisions with a warm cache are expected; lower `min_switch_gain` for more switching. |
| `last error: HTTP 429` | Daily quota or per-minute limit. Upgrade the plan, or set `choose_every_call: false`. |
| `last error: HTTP 400 … profile` | The configured `profile` is not a local profile or a Picks alias of the key's workspace (`/chooser profiles`). |
| The reasoning level is not applied | It is applied only in `apply` mode on OpenRouter or Nous Portal, and only for models with adjustable reasoning. Check `options.reasoning_effort` is not `off`. |
| `last error: timeout` | Raise `timeout_ms`, or self-host near the agent. Calls proceed unchanged meanwhile. |
| `decision: none` | Constraints exclude everything for this request (see `constraints.excluded`). A common cause is `max_cost_per_request` combined with a long context. |
| Plugin not loaded | `hermes plugins list`. It must appear under `plugins.enabled`, and Hermes must be 0.19+ (`hermes --version`). |
