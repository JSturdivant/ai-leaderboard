# Cost basis: blending input, cached-input and output prices from real usage

Picks, Auto-Alias routes, price limits (`max_cost`, `max_blended_cost`), the matrix, the leaderboard ($/100 pts),
the efficiency frontier and Deals all compare models on **one $/M figure**. That figure is a blend of an offer's
prices, and the blend's weights are the **cost basis**. Code: `app/lom/workload.py`, `scoring.blended`.

The Auto-Chooser does not need one: it prices every call on that call's own tokens (input, the part a warm cache
serves, the expected answer and thinking, per model and channel; `convcost.py`). The cost basis is for everything
that has no single call to price.

## Why not a fixed 3:1

3 input : 1 output is the market's convention (Artificial Analysis and others). It suits short chat. It misprices
an agent:

* **The ratio is far higher.** A coding or tool-using agent resends its whole conversation on every call and writes
  a short tool call or edit: 20–100 input tokens per output token is normal. At 3:1, output prices count about 10×
  too much.
* **Most of that input is cached.** Each call repeats the previous call's prompt, which a provider with prompt
  caching bills at its cache-read price, often a tenth of the input price. A fixed in:out blend cannot see it, so it
  ranks a model with a cheap input price and no caching above a model whose cache reads cost a tenth as much, while
  the second is several times cheaper for that agent.

## The blend

Three token classes, chosen to be **properties of the workload, not of a model**, so one mix prices every model
fairly:

| Class | What | Priced at |
|---|---|---|
| `input` | input billed at full price: new this call, or the cache had expired | the input price |
| `cached` | input this call repeats from the session's previous call while a cache would still hold it | the cache-read price; the input price for an offer without caching |
| `output` | the visible answer | the output price |

```
blended $/M = w_input · input + w_cached · (cache_read or input) + w_output · output      (weights sum to 1)
```

Thinking tokens are deliberately **not** in the mix: how much a model thinks depends on the model and its reasoning
level, not on the workload, so folding one model's thinking into everyone's output weight would overcharge models
that don't think. The Auto-Chooser prices thinking per call and per model, calibrated from usage
(`calibration.py`). The cache-write premium (e.g. 1.25× on some labs) is also left to the per-call costing.

The deployment default `{"input": 3, "output": 1}` has no cached share, so it reproduces the old figure exactly.

## Learning the mix

Every `/v1/choose` call from a workspace (never the public beta key) adds:

1. **The request:** its input tokens and its *cacheable* part: the prefix it repeats from the session's last call
   (`metadata.cached_tokens`, capped at the measured prefix), counted only if the call continues a session (it reports
   a cache or names its current model), the gap since the last call is within the cache TTL (`cache.ttl_seconds_by_vendor`,
   default 300 s) and the prefix is at least `min_cacheable_tokens` (1024). This is what a model with prompt caching
   would serve from cache if the session stays on it, which is how Auto-Alias is used.
2. **Billed usage** of the agent's previous call (`metadata.last_call`, sent by the Hermes plugin): prompt tokens and
   output tokens less reasoning tokens.
3. **The Chooser's own estimate** of this call's answer, weighted `EST_WEIGHT` = ¼ of a billed answer: it is a
   guess, used until (or alongside) billed usage.

**Sums, not averages of ratios.** Total cost is linear in tokens, so the mix that prices a workload is total tokens by
class: a 200k-token call costs what two hundred 1k-token calls cost and weighs the same. A mean of per-call ratios would
let a hundred short pings outvote the long calls that make up the bill.

**Recency.** Every sum decays with a 7-day half-life (`HALF_LIFE_DAYS`), so the basis follows a workload as it
changes (a new agent, a new task mix) within a week or two.

**Shrinkage toward the standard.** With `n` decayed calls and `N₀ = PRIOR_CALLS = 20` pseudo-calls of the default:

```
cached share of input   c = (n · Σcacheable/Σinput  +  N₀ · c₀) / (n + N₀)                      (c₀ = 0)
output per input token  ln r = (n_b · ln r_billed + ¼·n_e · ln r_estimated + N₀ · ln r₀) / (n_b + ¼·n_e + N₀)    (r₀ = ⅓)
mix = {input: (1 − c), cached: c, output: r} / (1 + r)
```

The share is averaged linearly; the ratio in log space, since ratios are multiplicative (½× and 2× are equally far
from 1×). After 20 calls the workspace's own evidence weighs as much as the default; at a steady 100 calls a day it
weighs about 98%. Each figure is clamped to a plausible range (output per input 0.001–5).

**Publishing with hysteresis.** Rankings use the *published* mix, not the live estimate:

* first published after `MIN_CALLS` = 20 calls (own evidence ≥ half);
* then republished at most hourly (`REPUBLISH_SECONDS`), and only when the cached share moved ≥ 3 points or the
  output:input ratio moved ≥ 10% (`MOVE_CACHED`, `MOVE_RATIO`).

Auto-Alias routes follow each mode's best fit, and webhooks announce every change. A basis that twitched with every
call would flap routes; a published basis that moves only on material change keeps them stable and lets workspace
views be cached. A newly published mix re-scores the workspace at once (picks, routes, recommendations, webhooks).

**History.** On a workspace's first call after this shipped, its existing Chooser log (up to 30 days) is replayed
once in the background with the same rules and timestamps (`workload.backfill`), so it doesn't start from scratch.

## Using it

* **Settings → Cost basis** (owners and admins): *Your agents' usage* (default), *Standard 3:1*, or a *custom* mix of
  token weights. It shows the published mix, the live estimate, how much of each figure is the workspace's own
  evidence, and the observed cached share and output ratio.
* The League's **Cost basis** menu adds *Your cost basis* (the default view) next to the fixed ratios. It only changes
  how the League pages show prices: Modes and Auto-Alias are always priced on the workspace's basis, so a mode card's
  Best fit model is always the model its alias serves. Open pages reload prices when the basis moves
  (`GET /api/workspace/version` returns it as `blend`).
* `GET /v1/cost-basis` (API key) and `GET`/`PUT /api/cost-basis` (app) return the same block; the workspace's
  `/api/snapshot`, `/v1/market`, `/v1/recommendations` (`cost_basis`) and `/v1/deals` are priced on it.
* Offline: `python3 -m lom.workload chooser-log-export.json` prints the mix an exported Chooser log implies.

A price limit is a limit on the blended price, so it follows the basis: under an agent's cache-heavy mix, a model
with cheap cache reads can come in under a limit it exceeded at 3:1. That is the point: the limit then caps what the
workspace actually pays per token.

## The Auto-Chooser's answer length (per call)

The per-call side is already exact on input (the agent measures it); the answer is a prediction. The triage suggests
a length from the task and its complexity (300 / 800 / 2000 tokens, adjusted by task type). Two learned refinements
now apply when the agent doesn't send `metadata.expected_output_tokens`:

1. **Workspace factor per complexity** (`calibration` kind `output`): billed visible answer over the triage's
   suggestion for that call, a running geometric mean blended with 1.0 by count (`calibration.output_factor`). The
   server remembers each session's last suggestion until the session's next call reports the usage.
2. **The session's own history**: a running geometric mean of the session's billed answers, blended in log space with
   the workspace estimate, the session counting more with every call:
   `tokens = exp((n · ln session + 4 · ln base) / (n + 4))` (after 4 calls, half its own; `SESSION_PRIOR_N`).

`max_output_tokens` still caps the result. The response's `assumptions.output_estimate` shows the figures
(`basis`: `client`, `triage` or `learned`). Sessions idle for two days are forgotten (housekeeping).

## Limits and next steps

* The mix is per workspace. Modes with very different workloads (a classifier and a coding agent) share it; a
  per-mode mix shrunk toward the workspace's is the natural next step (the Chooser log already records the mode).
* Calls that don't go through the Auto-Chooser teach nothing; Auto-Alias-only workspaces stay on the standard basis
  unless they set a custom mix.
* Output counts for reasoning models that don't report `reasoning_tokens` include thinking.
