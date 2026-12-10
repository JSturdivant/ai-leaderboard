# The Chooser algorithm (issue #41)

> How `POST /v1/choose` picks one model + provider (and reasoning level) for one LLM request. Code:
> `app/modelfit/chooser.py` (parsing, modes, reasoning, the decision), `app/modelfit/ranker.py` (filters, fit,
> sufficiency, scores, stay/switch), `app/modelfit/convcost.py` (cache-aware cost), `app/modelfit/triage.py` (request
> classification). Modes and their storage: [CHOOSER_MODES.md](CHOOSER_MODES.md).

Deterministic, local, no LLM call. Per request: classify (cached by content hash), filter, score every remaining
offer, decide stay/switch, pick the reasoning level. A few ms on the full market.

## 0. Inputs

* **Request:** messages / prompt / tools (what the agent is about to send), `incumbent` (model the session is on),
  `default_model`, `metadata` (token counts, cache age, session spend, `api_call_index`), and the caller's own
  `constraints`, `weights` / `tradeoff`, `performance`, `options`.
* **Mode** (optional): `mode` names one; `"default"` = the workspace default; `"none"` = no mode. `mode` wins over
  `profile`. Neither given → the default mode (if `default_mode` names an existing mode). A mode supplies, wherever the
  request does not set them: its performance mix (the **prior** of step 3), its tradeoff (as weights), constraints and
  options. Merge rules:

  | Field kind | Rule |
  |---|---|
  | caps: `max_cost_per_request`, `max_blended_cost`, `max_input_cost`, `max_output_cost`, `session_budget_usd`, `max_age_days` | the lower (stricter) value |
  | floors: `min_context`, `min_performance`, `min_reliability` | the higher value |
  | booleans: `require_tools`, `require_vision`, `reasoning`, `free`, `open_weights`, `include_unknown_country` | the request's when set |
  | `exclude_models`, `exclude_vendors`, `exclude_countries` | union |
  | `models`, `vendors`, `countries` | intersection when both given (empty intersection = nothing allowed) |
  | `providers` | intersection with the request's (empty = nothing allowed; `decision: none`) |
  | options `reasoning_effort`, `min_switch_gain`, `mid_turn_switch_gain`, `sufficiency` | the request's when set |
  | option `max_reasoning_effort` | the lower level |
  | `performance` | the request's explicit `performance` replaces the prior (no blending) |
  | `tradeoff` | used only when the request sends neither `weights` nor `tradeoff` |

  A `profile` (Picks alias, back-compat) is folded in the same way for the fields it has; its mix is also a prior.
* **Triage** `τ` (triage.py): request mix `r` over the seven dimensions D = {coding, agentic, reasoning, math, chat,
  multimodal, enterprise}, top task type, confidence `c ∈ [0,1]` (top task posterior; 0 for an empty request),
  complexity `low|medium|high` and score `κ ∈ [0,1]`, needs (tools, vision, long context), expected answer tokens `o`.

## 1. Hard filters

A model offer `m` (cheapest channel through the allowed providers, horizon-priced) is dropped if any holds:

* not sold through an allowed provider (provider view); allow/deny lists on models, vendors, countries; open weights;
* capabilities: tools needed (request has tools, or `require_tools`), vision needed (images), `reasoning` flag,
  context `ctx_m < min_context` (default `input + output` tokens when over 8k), release age;
* cost: `req_usd_m > max_cost_per_request` where `req_usd_m` is turn 1 **including reasoning tokens** (§4), and the
  session budget caps it: `max_cost_per_request ← min(max_cost_per_request, session_budget − session_spend)`;
  blended / input / output $/M caps; `free`;
* `min_reliability`, `min_performance`, missing benchmark data;
* **auto quality floor** (guard rail, automatic weights only): `P_m < f · P*` with `f` = 0.60 / 0.75 / 0.85 for
  low / medium / high complexity (`P*` defined in §3).

## 2–3. Mode fit and request fit

Per-dimension benchmark score `s_m,d ∈ [0,100]`. For a mix `w` over D, performance
`P_m(w) = Σ_d w_d · s_m,d` (scoring.fit_score: missing dimensions are shrunk toward a prior; coverage reported).

**Mix blending.** With a prior `p` (mode or profile mix) and request mix `r`, both normalised:

```
divergence  δ = 1 − Σ_d min(p_d, r_d)                          (total variation distance, 0 = same, 1 = disjoint)
request weight α = min(0.85, c · (0.30 + 0.60 · δ))      implicit prior (a Picks profile)
               α = min(0.25, c · 0.30)                   mode (named in the request, or the workspace default)
blended mix  b = normalise((1 − α) · p + α · r)
```

A mode is the caller's statement of the task, so the request only nudges it: it keeps ≥ 75 % of the mix and divergence
adds nothing (an agent loop full of tool output reads as "agentic" and used to outvote a Coding mode). For a profile's
implicit prior, a confident request that matches refines it a little (α ≈ 0.3·c) and one that clearly differs leads
(α up to 0.85), but the prior always keeps ≥ 15 %. Benchmark coverage (a model needs data for ≥ 50 % of the mix) is
judged on `p`, not `b`: a model is not dropped for lacking data on a dimension only the request added. Empty request (c = 0) → b = p. No prior → b = r. An explicit
request `performance` → b = that mix (`mix_basis: "request"`).

**Sufficiency target.** `P* = max_m P_m(b)` over the candidates left after §1 (before the floor). Required share `q`:

```
auto:          q = clamp(0.80 + 0.15·κ  + 0.03·[hard task] − 0.03·[easy task] + 0.02·[needs tools] + 0.05·(1 − c),
                         0.70, 0.98)
               hard = math, logic, debugging, agentic, research;  easy = conversation, translation, summarization, extraction
strictness s:  q = 0.70 + 0.30·s            (s = 1 → q = 1: always demand the best)
off:           no target
target T = round(q · P*, 1)
```

**Performance utility** (replaces raw performance in the score):

```
u(P) = T + h · (P − T)          if P ≥ T        h = 0.25   (headroom earns a quarter)
u(P) = P − k · (T − P)          if P < T        k = (1 − q) / 0.30   (shortfall slope)
```

Above the bar extra quality is cheap to give up, so a cheaper model that clears it wins. Below a lenient bar each
missing point costs `1 + k` (k = 1 at q = 0.70). At q = 1, k = 0 and every P ≤ T, so u(P) = P: **strictness 1 is
exactly `off`**. Without a target u(P) = P.

## 4. Cost and speed

**Reasoning tokens.** Level ℓ from §6 (requested level, fitted per provider); thinking tokens per turn
`θ_m = min(32k, o · t_ℓ)`, t = minimal 0.25, low 0.75, medium 2, high 4, xhigh 6; 0 for models without adjustable
reasoning or with `reasoning_effort: off`. Billed at the output rate; not added to the history.

**Per turn t** on channel `ch` (convcost.simulate), prefix `x_t`, new tokens `n_t`, answer `o`:

```
prompt_t = x_t + n_t
cached_t = min(cache_avail_t, x_t)   if ch caches and x_t ≥ 1024, else 0
cost_t   = cached_t·cr + (prompt_t − cached_t)·(in + max(0, cw − in)) + (o + θ)·out        ($/M → ÷1e6)
next:      x_{t+1} = prompt_t + o,  cache_avail_{t+1} = prompt_t,  n_{t+1} = tokens_per_turn
```

`cache_avail_1` = the warm prefix for the incumbent (its cache is warm while `seconds_since_last_request < TTL` and
the prefix ≥ 1024 tokens), 0 for every other model. So the **switching cost** — rebuilding the cache elsewhere at full
input price plus any write premium — is inside every alternative's cost. Horizon `H` = `options.horizon_turns`, else
5 for a conversation, 1 for a one-shot. `C_m = Σ_{t≤H} cost_t` on the cheapest channel (long-context tiers applied).

**Cost score** (log scale across the paid candidates, cheapest = 100, free = 100):
`S_m = 100 · (ln C_max − ln C_m) / (ln C_max − ln C_min)`.

**Speed score** (absolute, log scale; matches the market latency index for a 500-token answer):

```
τ_m = ttft_m + (o + θ_m) / tps_m          k = max(1, (o + θ_m) / 500)
V_m = clamp(100 · (ln(30k) − ln max(τ_m, 0.5k)) / (ln(30k) − ln(0.5k)), 0, 100)
```

Measured TTFT/throughput when published, else the estimate (`latency.basis`); only an index → the index.

## 5. Final score and decision

```
score_m = w_perf · u(P_m) + w_cost · S_m + w_speed · V_m + w_rel · R_m + w_ctx · X_m + w_rec · A_m
```

Missing factor values score 50. Weights (normalised to 1), first that applies:

1. request `tradeoff` {performance, cost, speed} → w_perf, w_cost, w_speed (other explicit `weights` keys kept);
2. request `weights`;
3. the mode's tradeoff;
4. automatic, by complexity: low 0.45 / 0.35 / 0.15 + reliability 0.05; medium 0.55 / 0.30 / 0.10 / 0.05;
   high 0.70 / 0.17 / 0.06 / 0.07; +0.05 reliability for agentic / tool requests.

Rank by score (ties: cheaper, then id). **Stay/switch** (hysteresis), with incumbent `i` and best alternative `a`:

```
i not eligible (fails a filter or unknown)       → switch to the top result
score_a − score_i ≥ g                            → switch, else stay
g = options.min_switch_gain (default 2); inside a tool loop (api_call_index > 1): mid_turn_switch_gain (default 8)
```

Both scores already include the warm-cache advantage of `i`. No incumbent or default → `choose` the top result.
Nothing passes → `none` (keep what you have). The response also reports the breakeven turn of switching and the
cheapest near-equivalent (performance within 2 points) for cost alone.

## 6. Reasoning level

`reasoning_effort: auto`: base = complexity (low → low, medium → medium, high → high); +1 for reasoning/maths-heavy
requests (reasoning + math ≥ 0.5 of the triage mix, or a math/logic task); −1 for low-complexity conversation,
extraction, translation, classification; −1 inside a tool loop unless high complexity. A fixed level skips the rules;
`max_reasoning_effort` caps; the level is fitted to the provider's accepted levels (ties round up); `off` = no level
and θ = 0. The same level prices the incumbent and default baselines.

## Response fields

`mode` — `null` when no mode applied, else:

| Field | Meaning |
|---|---|
| `name`, `source` | The mode, and where it comes from (`workspace`, `preset`, or `picks` when resolved from a Picks alias). |
| `is_default` | It is the workspace's default mode. |
| `selected_by` | `request` (named in `mode`) or `default` (no mode named, or `mode: "default"`). |
| `applied` | What the mode actually set, flat: `performance`, `tradeoff`, and each constraint / option key it supplied or tightened. Keys the request already set more strictly are absent. |
| `default_model` | The mode's default model object, or `null`. |

`fit`:

| Field | Meaning |
|---|---|
| `mode_mix` | The prior `p` (mode's or profile's mix), `null` without one. |
| `request_mix` | The triage's mix `r`. |
| `request_weight` | α; `null` unless blended. |
| `divergence` | δ; `null` unless blended. |
| `blended_mix` | The mix performance was scored on. |
| `mix_basis` | `blend` (prior + request), `triage` (no prior), `request` (explicit `performance`). |
| `weights_basis` | `tradeoff`, `weights`, `mode` or `auto` (§5). |
| `sufficiency.mode` | `auto`, `off`, or `fixed` (a numeric strictness). |
| `sufficiency.strictness` | s for `fixed`, else `null`. |
| `sufficiency.required_share` | q, `null` when off. |
| `sufficiency.target` | T, `null` when off or performance is not weighted. |
| `sufficiency.chosen_performance` | P of the chosen model (blended mix). |
| `sufficiency.meets_target` | `chosen_performance ≥ target`; `null` without a target. |
| `sufficiency.best_performance`, `best_performance_model` | P* and the model that has it (after the hard filters). |
| `sufficiency.savings_vs_best_usd` | Cost of the best-performance model minus the chosen one's, this request (incl. reasoning). |
| `sufficiency.horizon_savings_vs_best_usd` | The same over the horizon. |

Baselines: `incumbent.performance` and `default.performance` are `P` of those models on the blended mix `b` (the
same function and coverage rule as the candidates; `null` without the data), so a pick can be compared with the model
it replaced. The default is quoted as if it had served the session all along: its prompt cache is warm when the
session's is (`ranker.quote(..., warm=True)`), so `savings.vs_default` does not credit the Chooser with a cache
rebuild the default would never have paid. The Chooser performance report ([CHOOSER_REPORT.md](CHOOSER_REPORT.md))
is built from these fields.

Also: `cost.breakdown.reasoning` and `cost.tokens.reasoning` (thinking tokens, now part of
`cost.expected_request_usd`, ranking and cost caps); `reasoning.expected_usd` equals `cost.reasoning_usd`.

`/v1/rank` accepts the same algorithm: `performance_prior` (a mix to blend with the triage), `sufficiency` (default
`off` there), and returns `fit` (`prior_mix`, `request_mix`, `request_weight`, `divergence`, `blended_mix`,
`mix_basis`, `sufficiency` with `headroom_credit`, `shortfall_slope`, `best_request_usd`, `best_horizon_usd`) and per
result `performance.utility` / `performance.meets_target`; `contributions` use the utility.

## Worked example

Test market (`app/tests/test_chooser.py`), mode **Coding** (mix coding 0.75 / agentic 0.25; tradeoff 0.7 / 0.2 /
0.1; sufficiency auto; excludes `tiny/notools`), providers `["openrouter"]`, request
`"hey, how was your weekend? any fun plans?"`.

1. Triage: conversation, c = 0.634, κ = 0.08 (low), answer o = 150 tokens; reasoning level `minimal` → θ = 38.
2. Blend: δ = 0.861, α = 0.634 · (0.30 + 0.60 · 0.861) = 0.518; b ≈ coding 0.39, chat 0.32, agentic 0.16,
   reasoning 0.11.
3. Sufficiency: q = 0.80 + 0.15·0.08 − 0.03 (easy) + 0.05·(1 − 0.634) = 0.800; P* = 94.5 (`frontier/max`);
   T = 75.6; k = 0.667.
4. Scores (w = 0.7 / 0.2 / 0.1; all four have speed 57.5 here):

   | Model | P | u(P) | C ($) | S | score |
   |---|---|---|---|---|---|
   | `mid/general` | 74.6 | 74.6 − 0.667·1.0 = 73.9 | 0.000383 | 61.0 | **69.68** |
   | `coder/pro` | 80.2 | 75.6 + 0.25·4.6 = 76.8 | 0.000767 | 44.3 | 68.37 |
   | `frontier/max` | 94.5 | 75.6 + 0.25·18.9 = 80.3 | 0.004775 | 0 | 61.96 |
   | `chatty/lite` | 58.5 | 58.5 − 0.667·17.1 = 47.1 | 0.000077 | 100 | 58.72 |

5. Decision `choose` → `mid/general` via OpenRouter, $0.000383 incl. $0.000076 reasoning;
   `fit.sufficiency.savings_vs_best_usd` = 0.004392. With `sufficiency: "off"` (or 1) the utility is the raw P and
   the quality-first tradeoff buys `frontier/max`.
