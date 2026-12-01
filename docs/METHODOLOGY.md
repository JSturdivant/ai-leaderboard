# Methodology

How Modelfit collects market data and turns it into scores, fits and picks. The same rules run in the
build (Python), in the per-workspace re-scoring (`app/modelfit/picks.py`) and in the browser (`app/web/app.js`),
with the same exactly-rounded arithmetic, so all three agree to the last decimal.

## Where the data comes from

| Need | Source | Key? |
|---|---|---|
| Cost, OpenRouter | `openrouter.ai/api/v1/models` + each model's `/endpoints` (every provider's own price, uptime, quantization) | none |
| Cost, Nous Portal | `inference-api.nousresearch.com/v1/models` (live prices, `:free` tier, promos) | none |
| Cost, primary providers | the model lab's own endpoint on OpenRouter, plus [LiteLLM's price table](https://github.com/BerriAI/litellm) filtered to first-party providers | none |
| Human preference | Arena (LMArena) text, coding, hard prompts, instruction-following, multi-turn, WebDev, agent and vision leaderboards, from its Hugging Face dataset | none |
| Aggregate intelligence + speed | [Artificial Analysis](https://artificialanalysis.ai) Data API (`/api/v2/language/models/free`): intelligence, coding and agentic indices plus measured tokens/s and time to first token. Without a key, the indices come from OpenRouter's republication | optional `ARTIFICIALANALYSIS_API_KEY` (free) |
| Contamination-limited tasks | [LiveBench 2.0](https://livebench.ai): long agentic, browser, coding, design, reasoning, research and data-analysis suites, newest release | none |
| Verified frontier evals | Epoch AI Benchmarking Hub (ECI, SWE-bench Verified, Terminal-Bench, GPQA Diamond, HLE, ARC-AGI-2, FrontierMath, APEX-Agents, …) | none |
| Open-weights harness | [Hugging Face Open LLM Leaderboard](https://huggingface.co/spaces/open-llm-leaderboard/open_llm_leaderboard) v2 (average, IFEval, MMLU-Pro), matched by exact Hugging Face repository id | none |
| Meta-aggregators | [BenchLM](https://benchlm.ai) `data/models.json`, **verified scores only** (self-reported and generated rows excluded); [Vellum leaderboard](https://www.vellum.ai/llm-leaderboard) Agent Index (served from llmleaderboard.com) | none |
| Transparent academic suite | [Stanford HELM](https://crfm.stanford.edu/helm/) Capabilities and Safety (incl. BBQ bias), newest release from HELM's public bucket | none |

Licences and credit: Epoch AI and the Arena dataset are CC-BY-4.0; BenchLM is CC BY-NC 4.0 ("Data from BenchLM.ai"),
so a commercial deployment needs BenchLM's licence or `benchlm` in `refresh.disabled_sources`; HELM results are
published openly by Stanford CRFM (credit HELM);
Vellum permits reuse of its compilation; Artificial Analysis data is subject to its API terms.

### How the sources are weighted

Every source feeds the same four categories (weights in `config.json` → `categories`, tunable per alias):

* **Direct evaluators carry the most weight** (Artificial Analysis, Epoch, Arena, LiveBench). LiveBench suites take
  ×0.5–1.5 in coding (coding, design), agentic (long agentic, browser) and reasoning (reasoning, research).
* **Meta-aggregators get modest weights** (×0.5–1.5), because they re-publish results that partly appear here already:
  BenchLM's verified coding / agentic / reasoning / instruction-following scores, and Vellum's Agent Index.
* **HELM Capabilities** counts ×1 in reasoning; the **Open LLM Leaderboard** average ×0.5 (it closed in 2025, so only
  older open models have it).
* **Tracked at weight 0** (shown on every model, normalised, and available on the per-alias sliders, but not scored
  by default): HELM Safety and BBQ (bias), Arena vision, LiveBench overall and data analysis, BenchLM's overall
  verified score, and the Open LLM Leaderboard's IFEval and MMLU-Pro. Raise them for aliases in regulated or
  vision-heavy settings.
* **Latency** uses measured data: OpenRouter's endpoint measurements first, then Artificial Analysis's measured
  throughput and time to first token, and only then an estimate (`latency.basis` says which).

A source can be switched off for a deployment with `refresh.disabled_sources` (e.g. `["benchlm"]`): it is no longer
fetched, and its cached data is ignored by the build.

**Lowest available cost** = the cheapest of: primary-provider list price, OpenRouter's cheapest healthy
endpoint, and Nous Portal. To keep the comparison honest, it ignores batch pricing, priority/flex tiers,
unhealthy endpoints (status ≠ OK or <80% uptime) and *third-party* 4-bit endpoints (benchmarks were run on
full-precision serving). A lab's own endpoint is never excluded. All of that is in `config.json`.

**Approved providers** limit where models may be bought. Every price carries `via`, the provider you would pay:
`openrouter` for any OpenRouter endpoint (the lab's own serving there included), `nous` for Nous Portal, the lab id
(`anthropic`, `openai`, `google`, …) for a direct list price. The provider catalogue and the LiteLLM keys each lab id
maps to are in `app/modelfit/providers.py`; add or relabel entries with `provider_catalog` in `config.json`.

Two levels:

* **Deployment** (`config.json` → `approved_providers`): which providers the instance offers at all. The market
  snapshot is built from these; models with no offer from them leave it. Leave the key out (or include `"*"`) to offer
  everything.
* **Workspace** (Settings → Approved providers, owners and admins; members read it): the providers that workspace buys
  through. Its picks, matrix, leaderboard, ranking API (with its key) and gateway all use its slice of the snapshot
  (`modelfit/view.py`): the other offers are removed, the lowest price, $/100 pts and efficiency frontier recomputed,
  and models left with no approved offer dropped. Benchmark scores and fits keep the scale of the whole offered
  market, so a score means the same thing in every workspace. Saving applies at once; **Reset to default** approves
  everything the deployment offers again.

## Keeping it fresh

Each source has its own interval (`config.json` → `refresh.intervals_minutes`): OpenRouter and Nous every
30 min, LiteLLM every 6 h, Arena, Artificial Analysis, LiveBench, BenchLM and Vellum every 12 h, Epoch and HELM daily,
the Open LLM Leaderboard weekly. While `server.py` runs, anything past its
interval is refreshed automatically, and the **Refresh** button fetches everything now (heavy sources are
skipped if fetched within `min_force_minutes`).

A failed source never blanks the page: the last good copy in `data/raw/` is kept and the status dot turns
red with the error. Edits to `config.json` are picked up within a minute.

No server? Use the CLI from cron/launchd/Task Scheduler:

```bash
python3 refresh.py                 # fetch whatever is past its interval, rebuild app/data/latest.json
python3 refresh.py --force         # fetch everything now
python3 refresh.py --build-only    # no network: rebuild from cached data after editing config.json
python3 refresh.py --report        # print the self-hosted workspace's top 3 per alias
python3 refresh.py --loop          # keep refreshing on the intervals, no web UI
```

Example crontab (daily at 06:10): `10 6 * * * cd /path/to/ai-leaderboard/app && python3 refresh.py`

`app/data/latest.json` is the global market snapshot: every model with its channel prices, benchmark values,
category scores, $/intelligence and the fits of the preset aliases. It is served at `/api/snapshot`; workspaces
re-score from it (see [ARCHITECTURE.md](ARCHITECTURE.md)). Source caches live in `data/raw/`, refresh status in `data/status.json`. Everything under
`data/` is disposable: delete it and the next run rebuilds it.

## How scores are built

1. Each metric is rescaled to 0–100 between its 5th and 99th percentile across currently purchasable
   models, so Elo, % and index scales can be averaged.
2. A category score is the weighted mean of the category's metrics, only if the model has ones carrying
   ≥35% of that category's weight. Below 60% it is flagged *thin*. A metric the model wasn't tested on
   counts at the category's **market prior** (the median category score over distinct purchasable models),
   so `score = coverage × mean of tested metrics + (1 − coverage) × prior`. Skipping untested metrics instead
   would flatter thinly tested models: elite-only benchmarks (FrontierMath, ARC-AGI-2, HLE) are scaled against
   mostly frontier models, so a mid-tier model tested on them scores low there while one never tested on
   them simply avoids it. Set `"impute_missing": false` under `scoring` in config.json for the old behaviour.
3. Alias fit = weighted mean of the category scores, using the alias's weights (the workspace's alias definition plus its tuning).
   A missing score is never counted as 0: a missing category counts at its market prior,
   and the model needs ≥60% of the alias's weight (`min_share`, 40% for Free) to be ranked at all.
   A category whose benchmarks an alias has all set to 0 is off for that alias (not filled with the prior).
   The fit dialog shows this exactly, including the points each benchmark adds to a model's fit.
   The browser recomputes fits for custom slider weights with the same rules and the same exactly-rounded
   arithmetic (`math.fsum`), so it matches what the build would produce for the same weights.
4. Benchmarks are joined to models by exact normalized name, then by model family (snapshot date
   stripped; flagged *family* in the detail view). There is no fuzzy matching.
5. Reasoning-effort variants of one model collapse to the best score; Terminal-Bench uses the median
   across agent harnesses so one heavily tuned harness can't inflate a model.

## Cost caps and floors

An alias ranks purely by fit; cost only limits which models are eligible. `max_cost` is the cap and `min_cost`
the floor (blended $/M). Caps alone nest (Cheap ⊂ Daily ⊂ Big ⊂ Jumbo), so whenever the cheapest strong model
has the top fit every capped alias collapses onto it. A floor gives a premium alias its own band: the Big
preset is $0.25–$1, so it can never just repeat Daily's pick. Workspaces override floors per alias like caps
(`floors` in `PUT /api/workspace/tuning`, null = no floor).

## Limitations

- **Price is per token, not per task.** Reasoning models spend more output tokens, so they cost more than
  their $/M suggests. Treat the leaderboard as a shortlist generator, then check real task cost.
- Artificial Analysis' own API now needs a key (its legacy endpoints were retired Nov 2026), so only the
  indices OpenRouter republishes are used. Speed/latency aren't shown: OpenRouter returns them only to
  authenticated requests.
- Many cheap and free models have little benchmark data; they show *thin* or *no data* rather than a guess.
- LiteLLM is a community-maintained table and can lag a new model by days; OpenRouter's first-party
  endpoint covers most of that gap.
