# Chooser log review, Dec 8–15 2026

One workspace's Chooser log export: 1,667 requests (1,665 decided), 50 Hermes sessions, the Daily mode ($1.5/M blended
cap, default `deepseek/deepseek-v4.1-flash-1017`). The question was whether the Chooser adds value. As logged, it did
not. The fixes below change that; `app/replay_log.py` measures it.

## What the log showed

| Finding | Evidence | Cause |
|---|---|---|
| Savings were overstated | $90.93 reported against the default. $87.38 of it came from one session after the user switched it to Opus with `/model`: the Chooser overrode the user on the next call and claimed the gap. Against the incumbent the total was −$1.10. | Nothing remembered the user's choice. The default was priced **cold** (`quote()` passed the incumbent's cache provider, which never matches another vendor's channels), so it looked 4–25× dearer than it was. |
| Phantom uncached tokens | 41% of the cost of 721 warm calls ($1.31 of $3.21) | A provider-reported `cached_tokens` (provider units) raised the plan's prefix, which was then scaled by the vendor's tokenizer factor again |
| The price limit leaked | From Dec 13, gemini-4-neon ($3/M input) and claude-fable passed the $1.5/M cap: 31 calls (2%), $5.48 of the $9.08 spend. Meets-target fell from 83–100% to 0–5%. | The learned cost basis is 98% cache reads, so a $3/M model with cheap reads blended under $1.5 even on calls where it was cold. A warm premium incumbent then set the quality bar (`P*`) so high that nothing in the price class passed the floor: "No other model passes your filters". |
| Free SKUs hurt | `meta/muse-ember-1.1:free`: 201 picks, 141 rate-limit errors in a day, dead turns | Fixed before this review (free is explicit-only, d81ee35) |
| Retries re-picked the failed model | 82 retry groups (181 extra calls); 24 groups re-picked the free SKU | The server could not tell a retry from a new call |
| Housekeeping went premium | 13 of neon's 31 calls were Hermes's "Review the conversation above and … skill / memory" prompts | Their long, instruction-heavy prompts triage as hard agentic work |
| Missing defaults landed high | A cron job whose default (`gemini-2.5-flash`) was not in the market data went to neon | "Switch to the best fit" when the incumbent fails a filter |
| Triage reads hard | 85% agentic, 68% high complexity, reasoning `high` on 69% of calls | Short follow-ups ("test", "hello") inherit the whole session as context; see follow-ups |

## Fixes

| Fix | Where |
|---|---|
| **The user's model wins.** A mid-session change of `default_model` (Hermes `/model`) pins the session; `metadata.pinned_model` too; `/chooser unpin` or going back ends it. Pinned calls ignore the mode's price limit and quality bar, not the providers or the request's needs. | `lom/sessionstate.py`, `chooser.choose`, migration 11 |
| **Failed models are avoided.** The same call again within 5 min without usage (or `metadata.retry`) marks the last model failed; it is skipped for 10 min. | `sessionstate.py`, `ranker.rank` (`recent_failure`), plugin 1.9 |
| **The price limit holds per call.** `max_blended_cost` is also checked at this call's own cache share. A model within the limit only while warm does not set `P*`. | `ranker.rank`, `_call_blended` |
| **The tokenizer applies once** to provider-reported caches. | `ranker.conversation_plan` |
| **The default is priced warm** in its own channels. | `ranker.quote` |
| **Housekeeping stays cheap**: medium complexity, `low` reasoning at most, never moved to a dearer model. | `chooser.background_call` |
| **Leaving lands on the mode's default** unless another model beats it by 8 points. | `chooser.default_landing` |
| **The report** does not count savings against a model the user switched to (`requests.overridden`), and adds `cost.vs_incumbent_usd`. | `lom/chooserreport.py` |
| The export streams oldest first, as its header says. | `lom/chooserlog.py` |

## Replay

`python3 app/replay_log.py <export.json>` re-decides each logged call with today's code and market data
(`refresh.py`, Dec 15), the cost basis taken from the calls' own token mix, and the session memory fed as the server
would. The logged pick is priced by the same code (by pinning the call to it), so the comparison is decision against
decision. The replay keeps history: each call has the incumbent and cache the logged decisions left, so a replayed
"switch" is often a move off where the old decision parked the session (369 replayed switches against 68 logged).

| 1,533 unpinned calls | Logged picks | Replayed picks | Default (warm) |
|---|---|---|---|
| Expected cost | $6.63 | **$3.23** | $3.95 |
| Against the default | −$1.86 | **+$0.74 (19%)** | |

| | Logged | Replayed |
|---|---|---|
| Calls under the $1.5/M cap on a model above $2/M input | 31 | 0 |
| Free SKU picks | 201 | 0 |
| Retries that re-picked the model that just failed (47 detected) | 47 | 0 |
| Housekeeping calls (183 unpinned) | $1.09 | $0.19 |
| High complexity / reasoning `high` | 1,141 / 1,142 | 750 / 750 |

The 132 pinned calls (2 sessions) cost what the user chose: about $55 on Opus at a warm cache, which the log
"saved" by overriding them for $2.73. The replay prices them at $94 only because the logged history kept the session
off Opus, so its cache is cold there.

## Follow-ups

* **Triage calibration.** A very short follow-up takes the session's context at full weight, so "test" after a tool
  session reads as hard agentic work. The background cap and the price limit contain the cost. Retuning needs labelled
  asks, not guesses.
* **Replay with the history it creates.** Today each call keeps the logged incumbent; simulating the cache the new
  decisions would build needs the conversations in full (the log windows them).
* **Pins and Hermes's own fallback.** If Hermes falls back to another model on errors, that also changes
  `default_model` and pins the session. `/chooser unpin` clears it. Telling the two apart needs a flag from Hermes.
