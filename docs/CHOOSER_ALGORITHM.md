# The Chooser algorithm (issue #41)

> How `POST /v1/choose` picks one model + provider (and reasoning level) for one LLM request. Code:
> `app/lom/chooser.py` (parsing, modes, reasoning, the decision), `app/lom/ranker.py` (filters, fit,
> sufficiency, scores, stay/switch), `app/lom/convcost.py` (cache-aware cost), `app/lom/triage.py` (request
> classification). Modes and their storage: [CHOOSER_MODES.md](CHOOSER_MODES.md).

Deterministic, local, no LLM call. Per request: classify (cached by content hash), filter, score every remaining
offer, decide stay/switch, pick the reasoning level. A few ms on the full market.

## 0. Inputs

* **Request:** messages / prompt / tools (what the agent is about to send), `incumbent` (model the session is on),
  `default_model`, `metadata` (token counts, cache age, session spend, `api_call_index`, `composition`: what the
  call is made of, below, and `last_call`: the usage of the previous call, §4 "Calibration"), and the caller's own
  `constraints`, `weights` / `tradeoff`, `performance`, `options`.
* **Composition** (context.py). A call is the system prompt, the tool schemas, the history, the ask and the current
  turn's tool results, plus what the model writes (answer and thinking): the categories an agent's context view shows.
  The client measures them over the whole request (`metadata.composition`: `system`, `tools`, `history`, `ask`,
  `tool_results` in tokens, `tools_count`, `tools_called` (names only), `images`, `added_tokens` = what this call
  added to the last one, `added_tokens_avg` = its running average); the Hermes plugin sends it from 1.7. Otherwise the
  Chooser estimates it from the messages it was sent, topping the history up to `metadata.input_tokens` (a trimmed
  conversation is missing older history). A client composition is scaled to `input_tokens` when its total is more than
  5 % off. The parts are priced in the response's `context` block.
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
  multimodal, enterprise}, top task type, confidence `c ∈ [0,1]` (below; 0 for an empty request), complexity
  `low|medium|high` and score `κ ∈ [0,1]`, needs (tools, vision, long context, structured output), expected answer
  tokens `o`.

  **Complexity.** A second naive-Bayes model (`triage.CX_MODEL`, trained on `triage_corpus.COMPLEXITY_EXAMPLES`:
  labelled low / medium / high asks) gives an expected difficulty `E[level] ∈ [0,1]`, shrunk toward 0.2 when the ask
  has few known words (weight `k / (k + 4)`). With the features blended as above (`ask + d·context + 0.3·tool loop`,
  the conversation's part capped: 400 words, 1 cue, 1 term, 2 constraints, so a long hard session does not make a
  simple follow-up hard):

  ```
  κ = max(0, 0.65·E[level] + 0.12·cues + 0.15·terms + 0.03·constraints + 0.15·words/400 + 0.15·hard
             + 0.05·code + 0.03·breadth − 0.12·easy)
  low < 0.22 ≤ medium < 0.5 ≤ high
  ```

  `cues` are difficulty phrases ("step by step", "trade-offs", "prove"), `terms` the hard-domain lexicon
  (`triage.HARD_TERMS`: lock-free, race, deadlock, consensus, borrow checker, formal verification, GDPR, …),
  `constraints` modal words ("must", "should", "without breaking") and bullets that start with an imperative verb (a
  bulleted list of plain items is not a list of constraints), `hard` the posterior share of hard task types (maths,
  logic, debugging, research), `easy` that of conversation, translation, summarization and extraction, `breadth` the
  number of joined requirements (commas, "and", "with", "including", capped at 5). Retry escalation and a large tool
  set add to κ afterwards. `options.min_complexity` (`low|medium|high`) raises the level and κ to at least that
  level's floor and the answer estimate with it (`complexity_drivers.min_complexity`): an agent that knows its task
  is hard can say so. `complexity_drivers` reports each feature, plus `hard_terms` and `difficulty`.

  **Confidence** is the top task posterior sharpened at temperature 0.65 and capped at 0.9, × 0.8 for a non-English
  ask (the corpus is English). On the labelled eval set (below) its expected calibration error is 0.05.

  **Structured output.** `needs.structured_output` is true when the request has a `response_format`, or the ask
  asks for JSON or YAML ("respond in JSON", "return a JSON object with …", "match the schema"). A `response_format`
  drops models whose source says they lack structured outputs (`needs_structured_output`); an ask that only wants
  JSON costs such models 2 points (`adjust.format`, "JSON mode"). Models whose source does not say are not penalised.
  `assumptions.structured_output` = `required | preferred | null`.

  **Eval set.** `app/tests/triage_eval.py` holds 109 labelled asks (accepted task types, complexity, loop tool), run
  bare, behind an agent system prompt, after a compaction and inside a tool loop. `python3 -m tests.triage_eval -v`
  (from `app/`) prints task accuracy, complexity accuracy (exact and ±1), confidence and its calibration error;
  `tests/test_triage_eval.py` fails CI below the floors. Today: task 0.74, complexity 0.60 (±1 0.98; 6 high asks read
  as low out of 375 runs, no low read as high), ECE 0.06.

  **Ask first** (`triage.classify_call`). The ask is `prompt`, else the latest run of user messages. Before anything
  else the triage decides how much the earlier conversation matters to *this* ask, from cues in the ask itself:

  | Cue in the ask | Δ dependence |
  |---|---|
  | refers back ("that", "the error above", "as before", "it") | +0.45 … +0.8 |
  | continues ("now", "also", "next", "and then") / acts on something earlier ("fix it", "rename that") | +0.45 each |
  | names a definite or numbered artifact ("the function", "step 3") | +0.2 |
  | shares identifiers with the conversation (file names, symbols) | +0.35 … +0.6 |
  | word overlap with the conversation (ratio r) | +0.25·r |
  | very short (≤ 3 / ≤ 7 words) | +0.4 / +0.15 |
  | changes the subject ("unrelated:", "new question") | −0.7 |
  | a new self-contained thing ("write a …", ≥ 5 words) | −0.35 |
  | brings its own code, or ≥ 120 words | −0.25 |
  | a greeting | −0.2 |

  Starting at 0.2, the score maps to a **context weight** `d`: *independent* (< 0.25) → 0–0.1, *related* → 0.1–0.7,
  *dependent* (≥ 0.6) → 1 (equal to the ask). Evidence is weighed per part of the call: the ask at full weight (at
  most 60 units), the earlier conversation up to `d · max(ask units, 20)` (so `d = 1` is "as much as the ask", with a
  floor so that "fix it" can still inherit the session), the current turn's tool loop up to 0.6 × 60, then
  renormalised to 60. Signals (code, traces, tools) are scaled by their part's weight, and the complexity features
  blend `ask + d·context + 0.3·tool loop`.

  **Standing instructions.** The system prompt and the tools on offer say what the agent is for, not what this call
  asks, and they are the same on every call. They never count as conversation: they don't decide the ask's
  dependence (a first call is `no_context`, `d = 0`) and their words are not evidence for the ask. They are classified
  on their own (cached by content) into a prior over task types that is mixed into the posterior at a fixed 15 %
  (`triage.STANDING_WEIGHT`), however short the ask. Without this, an agent's tool-heavy system prompt read every
  "hi" as an agentic task with confidence 1.0 ([CHOOSER_REVIEW.md](CHOOSER_REVIEW.md) #1). So
  "write a loop that lists every year since 100 AD" in the middle of a hard refactor triages as a *low*-complexity
  code task, and "fix it" inherits the session's difficulty. `triage.scope` in the response shows the ask, `d`, the
  label and the reasons. `/v1/rank` keeps the whole-text classification.

  **Tools.** A tool's name says what kind of work it does (`triage.TOOL_KINDS`: code, browser, research, data,
  workplace, delegate, vision, math). The tools on offer add to the standing prior (half weight); the tools *called*
  in the current turn boost their task types (full weight; earlier calls × `d`), capped at 2.5 per type, and the
  generic "tool loop = agentic" boost halves (1.5) when the called tools' kinds are known: a loop of `web_search` is
  research, not agentic coding. Tool arguments are never read: clients send names only and the Chooser drops anything
  else. More than 20 / 50 tools on offer is a harder agent setup: complexity +0.05 / +0.1, required share +0.01 / +0.02,
  reliability weight +0.03 (`needs.tool_count`, `complexity_drivers.tools_on_offer`).

  **Retry escalation.** An ask that says the last answer failed ("still failing", "that didn't work", "try again",
  "same error", "wrong") counts as a retry, and so does each consecutive earlier user message that said the same;
  two or more failed tool results in the current turn (errors, tracebacks, non-zero exits) count once. Level
  `ℓ_e = min(2, retries + [failures ≥ 2])` raises complexity by `0.15·ℓ_e`, the required share by `0.03·ℓ_e`, and
  halves the switch bar for a move to a *better* model (`triage.escalation`, `complexity_drivers.escalation`; the
  reason says "The last answer did not work …").

## 1. Hard filters

A model offer `m` (cheapest channel through the allowed providers, horizon-priced) is dropped if any holds:

* not sold through an allowed provider (provider view); allow/deny lists on models, vendors, countries; open weights;
* capabilities: tools needed (request has tools, or `require_tools`), vision needed (images), `reasoning` flag,
  context `ctx_m < min_context` (default `input + output` tokens when over 8k), release age; and the window must hold
  this call: `prompt + o + θ_m + reserve > ctx_m` drops it (`context_too_small`; reserve = max(1024, 5 % of the
  prompt), the token estimate's error);
* cost: `req_usd_m > max_cost_per_request` where `req_usd_m` is turn 1 **including reasoning tokens** (§4), and the
  session budget caps it: `max_cost_per_request ← min(max_cost_per_request, session_budget − session_spend)`;
  blended / input / output $/M caps; `free`. The blended cap (`max_blended_cost`) holds on **this call's own cache
  state** as well as on the workspace's cost basis: the call's blended price puts its uncached share at the input
  price, so a learned basis that is mostly cache reads cannot let a $3/M model into a $1.5/M mode on a call where
  that model would be cold (`cost.call_blended_per_m`);
* `recent_failure`: the model's last call in this session failed (session memory, below);
* `min_reliability`, `min_performance`, missing benchmark data;
* **auto quality floor**: `P_m < f · P*` with `f` = 0.60 / 0.75 / 0.85 for low / medium / high complexity (`P*`
  defined in §3). The Chooser applies it under any weights (`quality_gate`), so a cost-heavy mode can never switch to a
  model that is plainly not up to the ask; the incumbent is exempt, so staying is always possible. `/v1/rank` applies
  it with automatic weights only.

## 2–3. Mode fit and request fit

Per-dimension benchmark score `s_m,d ∈ [0,100]`. For a mix `w` over D, performance
`P_m(w) = Σ_d w_d · s_m,d` (scoring.fit_score: missing dimensions are shrunk toward a prior; coverage reported).

**Mix blending.** With a prior `p` (mode or profile mix) and request mix `r`, both normalised:

```
divergence  δ = 1 − Σ_d min(p_d, r_d)                          (total variation distance, 0 = same, 1 = disjoint)
request weight α = min(0.85, c · (0.30 + 0.60 · δ))      implicit prior (the workspace default mode, a Picks profile)
               α = min(0.25, c · 0.30)                   explicit prior (a mode named in the request)
blended mix  b = normalise((1 − α) · p + α · r)
```

A mode the request names is the caller's statement of the task, so the request only nudges it: it keeps ≥ 75 % of the
mix and divergence adds nothing (an agent loop full of tool output reads as "agentic" and used to outvote a Coding
mode). The workspace default mode applies to every call that names none, so it says what the workspace usually does,
not what this call is: like a profile it is an implicit prior ([CHOOSER_REVIEW.md](CHOOSER_REVIEW.md) #13). For an
implicit prior, a confident request that matches refines it a little (α ≈ 0.3·c) and one that clearly differs leads
(α up to 0.85), but the prior always keeps ≥ 15 %. Benchmark coverage (a model needs data for ≥ 50 % of the mix) is
judged on `p`, not `b`: a model is not dropped for lacking data on a dimension only the request added. Empty request (c = 0) → b = p. No prior → b = r. An explicit
request `performance` → b = that mix (`mix_basis: "request"`).

**Sufficiency target.** `P* = max_m P_m(b)` over the candidates left after §1 (before the floor), leaving out a
model that passes `max_blended_cost` only because its cache is warm (a premium incumbent kept warm would otherwise
set a bar no model in the mode's price class reaches, and never be left). Required share `q`:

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

```
θ_base = B_ℓ · T_task · (0.6 + 0.8·κ) + 0.5·o
θ_m    = min(32k, θ_base · R_m)
```

B = minimal 192, low 768, medium 2048, high 6144, xhigh 12288; T by top task type (maths 1.6, logic 1.5, debugging
1.3, research 1.2, code generation and data analysis 1.1, … conversation and translation 0.4); `R_m` the model's
reasoning factor (below, 1 until measured). 0 for models without adjustable reasoning or with
`reasoning_effort: off`. Billed at the output rate; not added to the history. `reasoning.expected_tokens_base` is
θ_base, `reasoning.calibration` = {`factor`, `observations`}.

**Tokenizer factor.** Token counts are the client's estimate (about 4 characters a token); vendors' tokenizers count
the same text differently. Each candidate's prompt, new tokens, growth per call and answer are scaled by its vendor's
factor `F_v` before pricing and before the window check; warm cache sizes (the provider's own counts) and θ are not.
Prior: 1.15 for Anthropic, 1 otherwise, until measured. `cost.tokenizer_factor`, `context.tokenizer_factor` and
`assumptions.tokenizer_factors` ({vendor: {`factor`, `observations`}}) report it; `context` counts the categories in
the chosen model's tokens.

**Calibration** (calibration.py, [CHOOSER_REVIEW.md](CHOOSER_REVIEW.md) #11, #12). The client reports the usage of
its previous call with the next request: `metadata.last_call` = {`model`, `estimated_input_tokens` (its own estimate
of that request), `prompt_tokens`, `output_tokens`, `reasoning_tokens`, `predicted_reasoning_tokens` (the decision's
`expected_tokens_base`, when that decision's model served the call), `reasoning_effort`}; token counts and the model
id only. Each workspace learns two ratios from its own agents' calls (the public beta key learns nothing):

| Ratio | Key | Observation | Used for |
|---|---|---|---|
| tokenizer | vendor (the id's prefix) | `prompt_tokens / estimated_input_tokens`, calls ≥ 200 estimated tokens, clamped 0.5–2 | `F_v` |
| reasoning | model (base id) | `reasoning_tokens / predicted_reasoning_tokens`, predictions ≥ 64, clamped 0.1–10 | `R_m` |
| output | complexity | visible answer (`output_tokens − reasoning_tokens`) / the triage's suggested length for that call (remembered per session until its usage arrives), clamped 0.05–20 | the answer `o` |

Each is a running geometric mean (the newest call weighs `1 / min(n, 50)`), blended with the prior by its count:
`exp((n·ln ratio + 10·ln prior) / (n + 10))`, so a measurement outweighs the prior after 10 calls.

**Answer length** `o` (workload.answer_estimate, [COST_BASIS.md](COST_BASIS.md)): without
`metadata.expected_output_tokens`, the triage's suggestion × the workspace's output factor for the complexity, then
blended in log space with the session's own typical billed answer `s` over its `n` calls:
`o = exp((n·ln s + 4·ln base) / (n + 4))`, capped by `max_output_tokens`. `assumptions.output_estimate` shows it.
The calls also teach the workspace its **cost basis** (the token mix its blended prices use outside the Chooser).

**Per turn t** on channel `ch` (convcost.simulate), prefix `x_t`, new tokens `n_t`, answer `o`:

```
prompt_t = x_t + n_t
cached_t = min(cache_avail_t, x_t)   if ch caches and x_t ≥ 1024, else 0
cost_t   = cached_t·cr + (prompt_t − cached_t)·(in + max(0, cw − in)) + (o + θ)·out        ($/M → ÷1e6)
next:      x_{t+1} = prompt_t + o,  cache_avail_{t+1} = prompt_t,  n_{t+1} = tokens_per_turn
```

**Growth per call** (`tokens_per_turn`): `metadata.tokens_per_turn`, else the client's measured
`composition.added_tokens_avg`, else estimated from the conversation. New tokens `n_1` are the trailing user
message(s), or in a tool loop the tool results after the assistant's last call (neither was in the last prompt, so
neither is cached); inside a loop the growth is at least `n_1`.

**Context reset.** When the agent compacts its history the prompt shrinks and every cache except the fixed prefix
(system prompt and tools) goes cold. The client says so with `metadata.context_reset: true` and `cached_tokens` = that
fixed prefix; the Chooser also infers a reset when the client measured the conversation (`prefix_tokens`) smaller
than the cache it reports (`cached_tokens > 1.5 · prefix_tokens`: the two are counted by different tokenizers,
while a compaction shrinks the prompt far more). Then the prefix is not raised to the cached
size, the incumbent's warm prefix is `cached_tokens` only when it fits in the new prefix (else 0), caches other models
held of the longer conversation are ignored, and the switch bar is `min_switch_gain` even mid tool loop.
(`assumptions.conversation.context_reset`; the reason says "Context was compacted …".)

`cache_avail_1` = the warm prefix for the incumbent (its cache is warm while `seconds_since_last_request < TTL` and
the prefix ≥ 1024 tokens), and for a model listed in `metadata.model_caches` (a cache the session left there earlier)
its `cached_tokens`, capped at the prefix, while that entry's age is under the vendor's TTL
(`cache.ttl_seconds_by_vendor`, default 300 s); 0 for every other model. So the **switching cost** — rebuilding the cache elsewhere at full
input price plus any write premium — is inside every alternative's cost. Horizon `H` = `options.horizon_turns`, else
5 for a conversation, 1 for a one-shot. `C_m = Σ_{t≤H} cost_t` on the cheapest channel (long-context tiers applied).

**Cost score.** `/v1/rank` (relative): log scale across the paid candidates, cheapest = 100, free = 100,
`S_m = 100 · (ln C_max − ln C_m) / (ln C_max − ln C_min)`.

The Chooser (`cost_scale: "anchored"`) anchors it to staying, so a candidate's cost score depends only on it and the
incumbent `i`, never on which other models happen to be in the market:

```
S_m = clamp(50 − 25 · log10(ρ_m), 0, 100)          ρ_i = 1  (staying scores 50; 10× cheaper +25, 10× dearer −25)
ρ_m = min(hop_m, move_m)                            basis = whichever is smaller
hop_m  = (cost_1,m + return_m) / cost_1,i           one call there, then back
move_m = C_m / C_i                                  the session moves (context ported once, cached there after)
return_m = r · (in_i + max(0, cw_i − in_i) − cr_i)  re-syncing i afterwards; 0 if i has no cache or H = 1
r = n + o        if i's cache survives the hop (warm, and TTL − age > the hop's duration ≈ ttft + (o + θ)/tps)
r = prompt + o   otherwise (the whole conversation is re-sent)
```

With no eligible incumbent, `ρ_m = C_m / geomean(C)` over the paid candidates (`basis: "reference"`).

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

Missing factor values score 50. **Context headroom** is then subtracted: a window that fills up within the horizon
means a lossy compaction or long-context decay, so `score_m −= 8 · clamp((U_m − 0.5) / 0.5, 0, 1)` with
`U_m = (prompt + (H − 1)·(o + tokens_per_turn) + o + θ_m) / ctx_m`, the window's use at the horizon (`parts.headroom`
in `calculation.ranking`, `headroom` in the ledger). There is no long-context benchmark dimension in the data yet, so
this uses the window only. Weights (normalised to 1), first that applies:

1. request `tradeoff` {performance, cost, speed} → w_perf, w_cost, w_speed (other explicit `weights` keys kept);
2. request `weights`;
3. the mode's tradeoff;
4. automatic, by complexity: low 0.45 / 0.35 / 0.15 + reliability 0.05; medium 0.55 / 0.30 / 0.10 / 0.05;
   high 0.70 / 0.17 / 0.06 / 0.07; +0.05 reliability for agentic / tool requests.

Rank by score (ties: cheaper, then id). **Stay/switch** (hysteresis), with incumbent `i` and best alternative `a`:

```
i not eligible (fails a filter or unknown)       → switch to the top result
score_a − score_i ≥ g                            → switch, else stay
g = options.min_switch_gain (default 2); inside a tool loop (api_call_index > 1): mid_turn_switch_gain (default 8),
    except right after a context reset (caches are cold anyway): min_switch_gain;
    halved for a move to a better-performing model when the ask escalates (§0, retry escalation)
```

Both scores already include the warm-cache advantage of `i`. No incumbent or default → `choose` the top result.

**The ledger** (`switching.ledger`, and the plain-words `reason`) puts the decision in dollars, for the incumbent and
the best alternative `a`: the context priced on `i` (cached tokens × `cr_i`) against porting it to `a` (its uncached
tokens × (`in_a` + write premium), minus anything `a` still holds from earlier), each call's cost, `return_usd`, the
net per call over the horizon (`net_usd` = stay − switch, positive = switching saves), quality against the target and
floor, and the weighted parts of the score gap (`quality`, `cost`, `speed`, …) against the threshold:

> Stay on coder/pro: the 88,793-token conversation is read from its cache (88,793 tokens at $0.1/M) for ≈$0.0089;
> this call ≈$0.012. Switch to small/coder: porting the conversation costs ≈$0.0089 (88,793 tokens at $0.1/M); this
> call ≈$0.0092. Net: switching saves ≈$0.011 (78.1%) per call over 5 turns (the session moves). Quality 72.8 vs
> 89.5; this ask needs about 77.1 (floor 57.5). Weighted by the mode: quality -2.0, cost +11.6 = +9.5 vs threshold 2,
> so switch.

(`app/tests/test_chooser_switch_math.py`: an easy ask after 30 hard turns, a cost-heavy mode. The same file has the
other cases: a hard ask on a cheap incumbent moving up under a quality-heavy mode, a slightly better model that loses
to a long warm context but wins once it is cold, and a return to a model that still holds the conversation.)
Nothing passes → `none` (keep what you have). The response also reports the breakeven turn of switching and the
cheapest near-equivalent (performance within 2 points) for cost alone.

**A mode switch** (`metadata.mode_changed: true`, sent for one call when the user picks another mode) overrides the
bar: the mode's own default model (`mode.default_model`) is chosen outright when it passes the hard filters. It is a
`switch` away from any other incumbent (including one that fails a filter), `stay` when the session is already on
it, and `choose` on a first call. When the default model is missing, or fails the request's constraints, the usual
rules decide and `mode_switch.note` says why. The call after that is back to the usual rules, so the mode's own
ranking can move the session on if the default model is a poor fit for the next ask. In the response, `mode_switch`
is `{requested, mode, default_model, applied, note}` (`null` without the flag), the reason starts "Mode changed to
Coding: switching to its default model …", and `calculation.conclusion` says it was the mode and not the math,
adding what the usual math alone would have done when the ledger prices this same move. `switching` is `null`
unless it prices the same move.

### Session memory and safeguards

Lessons from a week of real decisions (docs/CHOOSER_LOG_REVIEW.md). The server keeps a small record per session
(`app/lom/sessionstate.py`, table `chooser_session_state`, pruned with the other session data after two days):

* **The user's model wins.** A change of the agent's own model in the middle of a session (`default_model`, which the
  Hermes plugin takes from Hermes's `/model`) pins the session to it; so does `metadata.pinned_model`. A pinned call
  is the pinned model whenever the allowed providers and the request's needs (tools, vision, window) let it serve the
  call: the mode's price limit, quality bar and model lists do not apply. It is `stay`/`switch`/`choose` like any
  decision; `pin` says `{model, source, applied, chooser_pick, chooser_pick_usd, pinned_usd}`. The pin ends when
  the agent goes back to the model the session started on, on a mode switch, or with `metadata.pinned_model: false`
  (`/chooser unpin`).
* **A failed model is avoided.** The same call sent again within 5 minutes without usage reported for the attempt
  (or with `metadata.retry: true`) is a retry: the model the last call went to failed. It is left out
  (`recent_failure`) for 10 minutes; when every model that fits failed, the failures are ignored. `recent_failures`
  in the response says what was avoided.
* **Housekeeping stays cheap.** The agent's own bookkeeping (`metadata.background: true`, or a user message that is
  one of Hermes's "Review the conversation above and … skill / memory" prompts) is triaged at medium complexity at
  most, reasons at `low` at most, and is never moved to a dearer model (`background`).
* **Leaving lands on the default.** When the incumbent has to be left (it fails a filter, failed, or is not in the
  market) the mode's default model is chosen unless another model beats it by 8 points (`DEFAULT_LANDING_GAIN`).

**Tokens.** A provider-reported `cached_tokens` is in the provider's tokens; it is converted to this client's count
before the plan is billed in each model's own tokens (the vendor's tokenizer factor), so the factor applies once.

## 6. Reasoning level

`reasoning_effort: auto`: base = complexity (low → low, medium → medium, high → high); +1 for reasoning/maths-heavy
requests (reasoning + math ≥ 0.5 of the triage mix, or a math/logic task); −1 for low-complexity conversation,
extraction, translation, summarization; −1 inside a tool loop unless high complexity. A fixed level skips the rules;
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

`triage` — the classification behind the decision: `scope` (`mode: "ask_first"`, `ask_preview`, `ask_chars`,
`context_weight`, `dependence` = `no_context|independent|related|dependent`, `dependence_score`, `reasons`,
`context_messages`, `turn_messages`, `in_tool_loop`, `turn_weight`, `standing` = {`system_chars`, `tools`, `weight`,
`lean`}, `evidence_share` = how much each part counted: {`ask`, `context`, `tool_loop`, `standing`}), `task_types` (top posteriors), `confidence`,
`category`, `complexity`, `complexity_score`, `complexity_drivers` (`words`, `cues`, `terms`, `constraints`, `code`,
`breadth`, `hard_task_share`, `hard_terms`, `difficulty`, and `min_complexity`, `tools_on_offer`, `escalation` when
they applied), `signals` (each with its `scope` and `weight`), `needs`, `dimensions`, `language`,
`suggested_output_tokens`, `cached`. `needs.structured_output` (§0).

`context` — what the call is made of (§0, composition), priced on the chosen model: `source` (`client` or
`estimated`), `total_tokens`, `tokenizer_factor` (§4), `composition` (per category in prompt order `system`, `tools`, `history`, `ask`,
`tool_results`: `label`, `tokens`, `share`, `cached_tokens`, `cached`, `usd`; the chosen model's warm cache covers
the categories in prompt order), `tools_count`, `tools_called`, `images`, `added_tokens`, `growth_per_call` (the
`tokens_per_turn` the horizon used), `evidence_share` (how much the ask, conversation, tool loop and standing
instructions counted in the triage), `output` {`answer_tokens`, `thinking_tokens`, `usd`} and `window`
{`context_window`, `needed_now`, `needed_at_horizon`, `reserve`, `utilization`, `utilization_at_horizon`, `free`,
`pressure_points`}. The category costs plus `output.usd` add up to `cost.expected_request_usd`. The Chooser log draws
it as a bar across the window, and the report sums it over a period ("Where the tokens go",
[CHOOSER_REPORT.md](CHOOSER_REPORT.md)). `triage.needs.long_context` is measured: the whole prompt over 32k tokens.

`calculation` — the conclusions of the calculation, present on every answer (`none` included): `decision`,
`conclusion` (plain words: "Chose X: score 66.3, 4.2 ahead of Y (62.1): cost +8.8, quality −4.6. Quality 72.8 vs the
77.1 this ask needs (below it); floor 57.5." / "Stay on X: switching to Y would cost ≈$0.162 more per call; weighted
by the mode, cost −2.8, quality +1.4 = −1.4 against the 2 a switch needs." / "Left X: it fails this request's
constraints (…)." / "No model passes the constraints (…)."), `ranking` (up to four models: the chosen or current one, the
current one, then the next best; each `model`, `role` = `chosen|stay|incumbent|alternative`, `rank`, `score`, `quality`,
`meets_target`, `call_usd`, `horizon_usd`, `cost_basis`, `vs_stay`, `speed`, `parts` = weighted points by factor),
`margin` (`over`, `points`, `parts`; only for a choice or a switch without a ledger), `weights` (`basis` and the
factors), `quality` (`target`, `required_share`, `floor`, `chosen`, `meets_target`, `best`, `best_model`) and
`filters` (`candidates`, `excluded`). The Chooser log renders it next to the triage.

`switching` — `null` without an incumbent, else `recommendation`, `decision`, `best_alternative`, `score_gain`,
`threshold`, `breakeven_turn`, `cheaper_equivalent`, `cache`, and `ledger`: `basis` (`hop|move`), `horizon_turns`,
`context_tokens`, `new_tokens`, `output_tokens`, `stay` {`model`, `cached_tokens`, `cache_read_per_m`, `input_per_m`,
`context_usd`, `call_usd`, `horizon_usd`}, `switch` {the same, plus `write_premium_per_m`, `return_usd`},
`transport_usd`, `context_delta_usd`, `stay_usd`, `switch_usd`, `net_usd`, `net_percent`, `quality` {`current`,
`alternative`, `target`, `floor`, `alternative_meets_target`}, `score` {weighted parts, `total`, `threshold`},
`summary`. Each result's `cost` adds `basis`, `vs_stay` (ρ) and `return_usd`.

Also: `cost.breakdown.reasoning` and `cost.tokens.reasoning` (thinking tokens, now part of
`cost.expected_request_usd`, ranking and cost caps); `reasoning.expected_usd` equals `cost.reasoning_usd`;
`cost.tokenizer_factor`; `reasoning.expected_tokens_base` and `reasoning.calibration` (§4).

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
