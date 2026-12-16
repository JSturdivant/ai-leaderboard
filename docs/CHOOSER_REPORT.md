# The Chooser performance report

> What the Chooser's decisions saved, what they bought, and how the models it picked compare with the ones your
> agents would otherwise have called. Code: `app/lom/chooserreport.py`. In the app: the **Performance report**
> card at the top of Auto-Chooser → Reporting.

## Where it comes from

Every `POST /v1/choose` call made with a workspace key is in the workspace's Chooser log, with the full answer
(`app/lom/chooserlog.py`). The report reads that log, so it covers what the log keeps: 30 days, the newest 5,000
requests per workspace. Nothing extra is collected.

## The baseline

Each decision is compared with the **baseline**: the model the agent would have called without the Chooser.

1. The request's `default_model` (the Hermes plugin always sends the model Hermes is configured with). It is priced as
   if it had served the session all along, so its prompt cache is warm whenever the session's is, held by any of its
   own providers. (Until Dec 2026 it was priced with the incumbent's cache provider, which never matched another
   vendor's channels, so the default was priced cold and savings against it were overstated 4–25×.)
2. Otherwise the session's `incumbent` (staying on the current model for this call).
3. Neither: the decision is counted in the totals but not compared.

`baseline_kinds` in the report says how many of each there were.

**Overrides are not savings.** When the user switches the session to another model part-way (a new `default_model`
in the same session) and the Chooser still moves the call to a cheaper model, the "saving" is against the user's own
choice. Such calls get no outcome: `requests.overridden` counts them and `cost.overridden_claimed_usd` says what
they would have claimed (a call it moved to a dearer model stays counted: that cost is real). Since the session
memory the Chooser keeps the user's model (`requests.pinned`), and those calls are `kept`.

**Against staying.** `cost.vs_incumbent_usd` adds up each decision's saving against the session's current model
(`savings.vs_incumbent`): what moving actually bought, as opposed to what the agent's default would have cost.

## Outcomes

| Outcome | When | What it shows |
|---|---|---|
| `cheaper` | a different model that costs less than the baseline | money saved. `traded_down` counts those that also scored lower on the request's benchmark mix; `as_good` the rest |
| `upgraded` | a different model that costs more and scores higher | capability bought for a harder task, and its price |
| `kept` | the baseline model itself | the default was already the right call |
| `other` | a different model at the same cost, or a pricier one that does not score higher | usually the baseline failed a constraint (tools, context, an excluded model, the budget) |

Costs within 0.01 % of each other are "the same cost"; performance within 0.5 points is "as good".

## Numbers

All USD figures are the Chooser's **estimates at decision time**: expected answer and thinking tokens, prompt cache
priced per provider. They are not billed amounts, and an agent in advise mode may not have applied every pick.

| Field | Meaning |
|---|---|
| `cost.baseline_usd`, `cost.chooser_usd` | Sum of the baseline's and the pick's expected cost, over compared decisions |
| `cost.net_saved_usd`, `net_saved_pct` | `baseline_usd − chooser_usd` and its share of `baseline_usd` |
| `cost.gross_saved_usd` | Savings from `cheaper` decisions alone |
| `cost.upgrade_cost_usd` | Extra spend on `upgraded` decisions |
| `cost.projected_30d_usd` | Net savings per day over the days with data, × 30 |
| `outcomes.upgraded.avg_performance_gain`, `usd_per_point` | Points gained per upgrade, and dollars per point gained |
| `performance.avg_delta` | Mean of (pick's score − baseline's score) on each request's blended mix |
| `performance.as_good_or_better_share` | Share of compared decisions where the pick scored at least as well (within 0.5 points) |
| `performance.chooser_met_target_share`, `baseline_met_target_share` | Share that reached the request's sufficiency target (`fit.sufficiency.target`). With `sufficiency: auto` the target sits close to the best eligible model, so both are often low |
| `performance.rescued` | The baseline fell short of the target and the pick reached it |
| `performance.right_sized` | The baseline reached the target, and a cheaper pick reached it too |

Breakdowns: `by_complexity` (low / medium / high, from the triage), `by_category`, `by_mode`, `by_agent`, `by_day` (every
day of the window), `moves` (the most frequent baseline → pick pairs), `models` (the picks), and `examples` (the five
largest savings and upgrades, with log ids).

**Where the tokens go** (`tokens`, `null` for a period logged before decisions carried a `context` block): every
decided call's parts (system prompt, tool schemas, history, ask, tool results, answer + thinking) summed over the
period, each with `tokens`, `token_share`, `usd`, `usd_share` (on the chosen model) and `cached_share` (read from a
prompt cache); plus `requests`, `measured` (calls whose client measured the composition, e.g. the Hermes plugin
1.7+; the rest are estimated), `avg_tokens_per_call`, `avg_window_use_at_horizon` and `window_pressured` (calls
whose chosen model's window was more than half full at the horizon). A history that dominates the spend while
mostly uncached points at compaction or cache settings; tool schemas that are a large share of every call point at
tools the agent could drop.

### The time tax

What asking the Chooser costs in time (`time_tax`), over **every** logged call in the period, rejected ones and
`none` included:

| Field | Meaning |
|---|---|
| `total_ms`, `total_seconds` | Wall time agents spent asking the Chooser |
| `avg_ms_per_call`, `p50_ms`, `p95_ms`, `max_ms` | Per call |
| `turns`, `avg_ms_per_turn`, `calls_per_turn` | Per user turn. A call with `metadata.api_call_index` 1 (or none) starts a turn; calls inside the tool loop (index > 1) add to it. The Hermes plugin asks once per turn by default, so the two match unless `every_call` is on |
| `sessions`, `avg_ms_per_session` | Per agent session (a task, start to finish) |
| `measured_by_agent`, `agent_share` | Calls timed by the agent itself (Hermes plugin 1.8+) |
| `avg_server_ms`, `avg_network_ms` | The server's own time per call, and what the agent waited on top of it (network, request building) |
| `failed_calls`, `failed_ms` | Calls that got no answer (timeouts, dropped connections) and the time lost to them |
| `by_day` | Every day of the window: `calls`, `failed_calls`, `turns`, `total_ms`, `avg_ms_per_call`, `avg_ms_per_turn` |

Each call counts the agent's own time when it reported it (`client_ms`: building the request and the round trip,
sent as `metadata.last_choice` with the next request), else the server's (`server_ms`: from the request reaching the
handler to the answer), else the decision's (`took_ms`, rows logged before either). Server time leaves out the network,
so an agent without the 1.8 plugin shows a lower tax than it pays. The agent reports a call that got no answer without
an id; its time counts on the day it was reported, and that call's turn is not counted. The CSV carries `time_ms`
and `time_source` (`agent` or `server`) per decision.

### Performance is benchmark capability, not answer quality

The score is the one the Chooser ranks by: the model's benchmark scores weighted by the request's blended mix
([CHOOSER_ALGORITHM.md](CHOOSER_ALGORITHM.md) §2–3). It says how capable the picked model is for that kind of
request compared with the default; it does not grade the answer the agent got. Decisions logged before answers carried
`incumbent.performance` / `default.performance` have the baseline's score recomputed from today's benchmarks with the
logged mix (`performance.sources.recomputed`); a baseline without benchmark data is left out of the comparison
(`sources.missing`), not guessed.

## Endpoints

| Endpoint | Auth | Returns |
|---|---|---|
| `GET /api/chooser/report` | signed-in session | The report (JSON). Query: `days` (1–30, default 30), `mode`, `agent`, `session`. |
| `GET /api/chooser/report.csv` | signed-in session | One row per decision: baseline and pick, both costs and scores, the saving, the outcome. |
| `GET /v1/choose/report` | workspace API key (`403` for the public beta key) | The same JSON, for scripts and agents. |

`headline` is one plain sentence summing the period up, e.g.
*"In the last 30 days the Chooser made 585 decisions and saved $17.91 (62.8%) against the models your agents would
otherwise have called. 473 went to cheaper models ($20.16 saved); 97 were upgraded for harder tasks ($2.26, +22
points). Benchmark performance per request: +4.8 points on average. Time tax: 1.9 min in all, 102 ms per call, 190 ms
per turn."*
