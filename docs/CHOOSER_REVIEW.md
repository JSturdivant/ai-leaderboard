# Chooser review: triage, categorization and decision logic (Dec 2026)

> A review of `POST /v1/choose`: `app/lom/triage.py`, `chooser.py`, `ranker.py`, `convcost.py` and the Hermes plugin
> (`integrations/hermes/lom-chooser/`). The starting point is Claude Code's `/context` view. It splits one model call
> into categories (system prompt, system tools, MCP tools, skills, MCP instructions, agents, messages), shows free space
> and a reserved autocompact buffer, and lists what was added since the last update and which tools are deferred (not
> loaded). The Chooser gets the same request but treats it as one blob of text plus a prefix/new token split. Most of
> the gaps below come from that difference.
>
> Every number here can be reproduced with the snippets in [Reproducing](#reproducing). They use the test market
> (`tests/test_chooser.py`) and a short agent system prompt of the kind Hermes sends: persona, tool list, skills and
> safety rules.

## Summary

| # | Finding | Severity | Effect |
|---|---|---|---|
| 1 | The agent's system prompt takes over the triage | **P0** | "hi" and "What's the capital of France?" triage as *agentic, medium, confidence 1.00* and cost **~39× more** (coder/pro at medium reasoning instead of hermes-5 at minimal) |
| 2 | After context compaction the Chooser still uses the old cache size | **P0** | A 20k-token prompt is priced as 150k tokens with a warm cache, so the ledger and savings are wrong exactly when a switch is free |
| 3 | Complexity measures length and keywords, not difficulty | P1 | "Design a lock-free MPMC queue in C++" → *low*; "rename these 12 files" (as a bulleted list) → *high* |
| 4 | The context-window check ignores growth, thinking tokens and headroom | P1 | A model is picked that overflows in a turn or two, and `needs.long_context` is never used (and can't fire) |
| 5 | Growth per turn is estimated from user-message size | P1 | In a tool loop the prompt grows by tool output, so horizon cost and context pressure are underestimated |
| 6 | The names of called tools are thrown away | P1 | The clearest signal of the work (terminal, patch, browser, search, email) never reaches the triage |
| 7 | A retry or a failure doesn't escalate | P1 | "That's wrong, still fails, try again" is triaged like any other follow-up |
| 8–14 | Signal false positives, overconfident posteriors, unused triage outputs, the reasoning-token model, one tokenizer for every vendor, the default mode treated as explicit, dead code | P2 | See [below](#p2-findings) |

**Recommendation:** split each call into categories, as Claude Code does, and use that split in four places: (a) the
triage reads each category with its own weight, so the system prompt can no longer take over; (b) the cost model
treats the fixed prefix, the growing history and new tool output differently; (c) the context-window fit uses a
used / free / reserve budget; (d) the Chooser log shows the split, so a misclassification like #1 is visible at a
glance. A proposed shape is in [Proposal](#proposal-a-context-composition-block).

## What Claude Code's breakdown does, and what it means for the Chooser

| In Claude Code's breakdown | What it means for the Chooser | Status today |
|---|---|---|
| **Split by source, not by role:** system prompt, system tools, MCP tools, skills, instructions and messages are separate buckets | The system prompt is a fixed, long, generic text. It isn't what *this call* asks for, so it shouldn't count as conversation | The system prompt is treated as conversation and weighted by the ask's dependence (finding #1) |
| **Fixed overhead vs. growing conversation:** tools and system prompt are fixed; messages grow | The fixed prefix is cached across calls and sessions, the history grows and is cached incrementally, and new tool output is uncached. Each has its own cost profile | Everything before the ask is one cacheable blob (#2, #5) |
| **Capacity:** used / total, free space, autocompact buffer | Pick models by how the need fits the window: now, over the horizon, and with a reserve. Full windows degrade quality and trigger lossy compaction | Only `in + out ≤ ctx` (#4) |
| **Added since update** | Tokens added since the last call are the uncached part of this call and the best measure of growth per call | Not sent; growth is guessed from user messages (#5) |
| **Loaded vs. deferred tools**, counted per server | The number of tools available and the tools actually called are two different signals: one is a selection difficulty, the other is the nature of the work | Tools count only as present/absent; call names are discarded (#6) |
| **Drill-down with per-item counts** | Show how much each part of the call counted, both in the classification and in the cost | The log shows reasons and signals but not their weights, so #1 stayed hidden |

## P0 findings

### 1. The agent's system prompt takes over the triage

**Evidence** (`triage.classify_call`, the same ask with and without a ~400-character agent system prompt, three tools available):

| Ask | No system prompt | With agent system prompt |
|---|---|---|
| hi | conversation · low · conf 0.35 | **agentic · medium · conf 1.00** |
| What's the capital of France? | conversation · low · conf 0.54 | **agentic · medium · conf 1.00** |
| Prove that there are infinitely many primes. | math · medium · conf 0.93 | **agentic (0.98)** · medium |
| Summarize this: *(~1,100 pasted words)* | summarization | **agentic 0.69**, summarization 0.24 |
| Is P = NP? | — | **agentic · conf 1.00**, dependence *dependent* (d = 1) on the first message |

The cost of the decision on the test market:

| Ask | No system prompt | With agent system prompt |
|---|---|---|
| hi | nous/hermes-5 · minimal · $0.00025 | coder/pro · medium · $0.0098 (**39×**) |
| What's the capital of France? | nous/hermes-5 · minimal · $0.00025 | coder/pro · medium · $0.0098 (**39×**) |

The plugin always sends the system prompt (clipped to 2,000 characters), so in production most calls are probably
read this way. The Chooser report's `by_category` would then show almost everything as *agentic*, which also hides the
problem. Existing tests didn't catch it: the fixture system prompt is "You are Hermes, a coding agent."

**Causes** (four, and they compound):

1. **The system prompt counts as conversation when there is none.** `classify_call` runs
   `context_dependence(ask, before_text if before_text.strip() else sys_text)`, so on the first call the ask's
   "dependence" is judged against the system prompt, and the system prompt is then read at weight `d`.
2. **"Very short" counts as "dependent" even with no conversation.** At most 3 words adds +0.4 to the 0.2 base, which
   gives 0.6 and *dependent* (d = 1). So "Is P = NP?" and "thanks!" on a first call give the system prompt full
   weight.
3. **The evidence cap is absolute, not relative to the ask.** Context evidence is capped at `EVIDENCE_CAP · d` = 60·d
   units. The ask is capped at 60 but never scaled *up*. A short ask has very little evidence: "What's the capital of
   France?" carries 7.5 units, against 16.3 units of system prompt at d = 0.27 (*related*) and 60 at d = 1. The docs
   say d = 1 means "equal to the ask"; for short asks the context actually gets 2× to 8× the ask's weight.
4. **Tool-instruction boilerplate fires the `agent` signal, and the naive Bayes is overconfident.** Words such as
   *tool, terminal, browser, execute, agent* fire the `agent` regex (scope `context`). On top of that, a fixed +1.0
   *agentic* logit is added whenever tools are present. The softmax posterior then saturates at 1.00, which gives the
   largest request weight α and removes the low-confidence bump in q.

**Fix:**

* Make the system prompt (and tool schemas) its own category, **standing instructions**. Classify it once per content
  hash into a *session prior* and blend it in at a small fixed share, e.g. ≤ 0.2 of the ask's evidence. Never use it
  in `context_dependence` (no conversation → `no_context`, d = 0).
* Cap context evidence relative to the ask: `cap_ctx = d · max(ask_evidence, MIN_ASK_EVIDENCE)`. That matches the
  documented "d = 1 → equal to the ask".
* Count the very-short rule only when there is an earlier conversation.
* Don't run the `agent` / `code_syntax` regexes on standing instructions, or run them at the prior's weight.
* Add regression tests with a realistic agent system prompt (several KB, tool and skill lists). Cover first-call
  chit-chat, factual Q&A, math, a pasted document and a tool loop.

### 2. After context compaction the Chooser still uses the old cache size

When Hermes compresses the history, the next request is smaller than the last one. The plugin sees this
(`Session.note_cache` clears the *other* models' caches) but still sends
`metadata.cached_tokens = last_prompt_tokens`, the pre-compaction size. On the server,
`conversation_plan` sets `prefix = max(prefix, cached_tokens)` and marks the incumbent warm for all of it.

**Evidence:** a 20k-token prompt after compaction, with the plugin reporting the old 150k:

| Cache signal | Context priced | Stay | Switch |
|---|---|---|---|
| Correct (only system + tools survive, 3k) | 20,000 | $0.0076 | $0.0008 |
| As sent today (150k) | **150,000** | $0.0175 | $0.0045 |

In this case the decision didn't flip, but every dollar in the ledger, the savings and the report is 2–6× off. With
a quality-heavy mode the inflated porting cost does keep the session on the incumbent. A compaction makes every cache
cold except the fixed prefix, so switching is cheapest at exactly that moment.

**Fix:**

* Plugin: on a shrink, send `metadata.context_reset: true` and `cached_tokens` = the fixed prefix (system + tools), or
  leave `cached_tokens` out.
* Server: when `cached_tokens > prefix · 1.05`, treat it as a reset; don't inflate the prefix. On a reset, use
  `min_switch_gain` even mid-loop, and say "context was compacted; caches are cold" in the reason.

## P1 findings

### 3. Complexity measures length and keywords, not difficulty

`cscore = 0.15·cues + 0.04·constraints + 0.25·words/600 + 0.35·hard_share + 0.1·code`:

| Ask | Complexity | What drove it |
|---|---|---|
| Design a lock-free MPMC queue in C++. | **low** (0.29) | short; no cue words; top task *code_review* at confidence 0.20 |
| Why does my Rust borrow checker reject this self-referential struct? | **low** (0.07) | short |
| Find the minimum of f(x)=x^x for x>0. | **low** (0.20) | top task *debugging* |
| Rename these files: *(12 bullet lines)* | **high** (0.69) | every bullet counts as a "constraint" |

Complexity drives q (the sufficiency bar), the auto weights, the quality floor, the reasoning level and the answer
length. So this error shows up in every part of the decision.

**Fix:**

* Add a difficulty lexicon per domain (concurrency, lock-free, distributed, proof/derive/optimal, borrow checker,
  race, invariant, asymptotic, adversarial…).
* Label complexity in the corpus and train a second small NB over low/medium/high, combined with the current
  features.
* Count bullets as constraints only when the lines are imperative (*must, ensure, don't*), not data.
* Add a `min_complexity` hint for callers (a mode or `task` can say "hard").

### 4. The context-window check ignores growth, thinking tokens and headroom

`min_ctx = in_tok + out_tok` (only above 8k). This leaves out:

* the thinking tokens θ, which count toward the window on most APIs;
* the growth over the horizon (prefix + H·(growth + out));
* a compaction reserve (Claude Code keeps 33k of 400k free);
* the long-context quality falloff (models degrade well before their advertised limit).

`triage.needs.long_context` is computed but never used. It also can't fire inside the Chooser: the triage reads a
window of 8 messages × 6,000 characters plus 2,000 characters of system prompt, about 14k tokens at most, below its
32k threshold.

**Fix:**

* Hard filter: `prefix + out + θ + reserve ≤ ctx`, where reserve is `max(4k, 10 %)`.
* Soft factor: **context pressure** `u = (prefix + H·growth + out + θ) / ctx`, scored 100 below 0.5 and falling to 0 at
  1.0. Raise the performance demand on long-context benchmarks when the prefix is past ~64k.
* Report each candidate's free space and utilization.
* Base `long_context` on the measured `prefix_tokens`, not on the triage window.

### 5. Growth per turn is estimated from user-message size

`tokens_per_turn` defaults to the average user message. In an agent loop, each call adds the previous answer plus the
tool results, often thousands of tokens. Clients that don't send `cached_tokens` have a second problem: in a tool loop
the last message is a `tool` message, so `new = 0` and the fresh tool output counts as *cached* on the incumbent.

**Fix:** the plugin already knows the previous prompt size. It should send `metadata.added_tokens` (since the last
call) and a moving average of it. The server would use `added_tokens` as the uncached new tokens and the average as
`tokens_per_turn`. Server-side, without the metadata, count everything after the last assistant message as new.

### 6. The names of called tools are thrown away

Both `chooser._window` and the plugin's `trim_messages` reduce `tool_calls` to `[{"type": "function"}]`. Which tools a
session calls is the most direct evidence of the work. Claude Code even groups tools by server.

**Fix:** keep the names (not the arguments, which may be sensitive) and map them with a small taxonomy:

| Tool name pattern | Task type |
|---|---|
| `terminal`, `shell`, `exec`, `patch`, `write_file`, `git_*` | coding / agentic |
| `browser_*`, `click`, `screenshot` | computer use (agentic + multimodal) |
| `web_search`, `fetch` | research |
| `sql`, `query`, `db_*` | data analysis |
| `email`, `calendar`, `slack`, `crm_*` | enterprise |

Also send `tools_count`. Accuracy at choosing the right tool drops as the tool list grows, so more than about 20
tools should raise the agentic weight, q and the reliability weight. `tool_digest` already sends the names of the
*available* tools; the triage could classify them once per hash, like the system prompt.

### 7. A retry or a failure doesn't escalate

"That's wrong, it still accepts 2023-13-45. Try again." only raises *dependence* ("still", "try again"). The
difficulty stays the same, so the Chooser can keep the model that just failed. Two signals are missing:

* failure cues in the ask (*wrong, still fails, doesn't work, same error, try again, not what I asked*);
* failures in the turn: a tool result with a non-zero exit code, or a traceback after a patch.

**Fix:** a `retry` signal that raises complexity by one band and q by about 0.05. It should also lower the bar for an
*upgrade* switch (a higher-quality alternative), not for a downgrade. It could be made stronger from the session's own
log: two retries in a row → escalate.

## P2 findings

8. **The stack-trace signal fires on ordinary text.** `Exception|Error:` matches any tool output that mentions an
   exception class: an `ls` listing with `class ValidationError(Exception)` fires `stack_trace` (+2.5 debugging ×
   0.6). Require structure: a `Traceback` header, or frames such as `at …(file:line)` or `line N, in`, or `Error:` at
   the start of a line.
9. **The confidence is the raw NB posterior.** It is overconfident (1.00 for "thanks!"), yet α and q both depend on
   it. Calibrate it, e.g. temperature by evidence mass, or use the top-2 margin, and cap it at about 0.9.
10. **Some triage outputs are unused.**
    * `needs.structured_output`: could filter or favour models with JSON or structured-output support.
    * `language`: a non-English ask could add a multilingual dimension or weight multilingual benchmarks.
    * `needs.long_context`: see #4.
11. **The reasoning-token estimate grows with the answer, not with the difficulty.** θ = o · t(level): a short proof
    gets 800 × 4 = 3,200 thinking tokens, while reasoning models often spend 5–20k on one. Base θ on complexity and
    task type, and calibrate it per model from the `reasoning_tokens` the plugin already sees in `usage`.
12. **Every model uses one tokenizer** (characters / 4). Vendors' tokenizers count the same text differently, and
    code and JSON differ again. That biases cost comparisons across vendors. Add a tokens-per-character factor per
    vendor and calibrate it from the plugin's actual `prompt_tokens` against its own estimate.
13. **The workspace default mode counts as an explicit choice** (`performance_prior_explicit` for
    `selected_by: "default"`), so α ≤ 0.25. If a workspace's default is *Coding*, every chat ask is scored at least
    75 % on coding benchmarks. A mode named in the request is explicit; a default should act like an implicit prior
    (α up to 0.85).
14. **Dead branch:** `auto_effort` tests for a `"classification"` task type, which doesn't exist in `TASKS`
    (extraction covers it).

## Proposal: a context composition block

**Request** (`metadata.composition`). The plugin has the full request and the real usage, so it measures it; the
server derives a rough version when it's absent:

```json
"composition": {
  "system": 5200, "tools": 13800, "tools_count": 42, "tools_called": ["terminal", "patch", "read_file"],
  "history": 61000, "tool_results": 8200, "ask": 140, "images": 0,
  "added_tokens": 8400, "added_tokens_avg": 6100, "context_reset": false
}
```

**Response** (`context`, next to `triage`):

```json
"context": {
  "composition": {"system": {"tokens": 5200, "share": 0.059, "cached": true, "usd": 0.0005}, "...": "..."},
  "window": {"needed_now": 88340, "needed_at_horizon": 131000, "reserve": 20000, "chosen_ctx": 200000,
             "utilization": 0.66, "free": 68660},
  "evidence_share": {"ask": 0.71, "history": 0.18, "tool_loop": 0.08, "standing_instructions": 0.03}
}
```

**Chooser log rendering** (the `/context` idea applied to one decision):

```
Context   88.3k / 200k tokens (44%)  ▕██▓▓▓▓▓▓▓░░░░░░░░░░░▏  at horizon 131k (66%) · reserve 20k
  ■ System prompt       5.2k    5.9%   cached   $0.0005
  ■ Tool schemas       13.8k   15.6%   cached   $0.0014   42 tools · 3 called this session
  ■ History            61.0k   69.1%   cached   $0.0061
  ■ Tool results        8.2k    9.3%   new      $0.0082   (+8.4k since the last call)
  ■ Ask                 0.1k    0.2%   new
  ■ Answer + thinking   0.8k + 3.2k             $0.0100
Triage evidence: ask 71% · history 18% · tool loop 8% · standing instructions 3%
```

The evidence line alone would have shown finding #1: today it would read *standing instructions 69 %, ask 31 %* for
"What's the capital of France?".

**Performance report:** a "where the tokens go" section, input spend by category across the workspace, with the
levers. For example: tool schemas are 16 % of input and 35 of 42 tools were never called, so deferring them saves
$X/month. Another: history is 69 % and compaction would happen at Y turns on the default model.

## Roadmap

1. **Bugs (small, no API change):** #1 (standing-instructions scope, relative evidence cap, short-ask rule), #2
   (reset handling in the plugin and on the server), #8, #14. Add regression tests with a realistic agent system
   prompt and a compaction case.
2. **Composition:**
   * Plugin 1.7: `composition`, `added_tokens`, tool names and count.
   * Server: growth (#5), context budget and pressure (#4), the tool taxonomy (#6), retry escalation (#7).
   * The `context` response block, plus the bar in the Chooser log.
3. **Calibration from usage and the log:**
   * per-vendor tokenizer factors (#12) and reasoning tokens per model (#11), from the plugin's usage;
   * a complexity-labelled corpus and confidence calibration (#3, #9);
   * a triage eval set (a few hundred asks: with and without agent system prompts, in tool loops, after a
     compaction) run in CI, tracking classification accuracy *and* the cost of the resulting picks.

## Status (implemented in PR #59)

| # | Status | Where |
|---|---|---|
| 1 | Done: the system prompt and tools are standing instructions (a 15 % prior, never conversation); relative evidence cap; short-ask rule. "hi" behind an agent prompt is conversation / low. | Phase 1 |
| 2 | Done: `metadata.context_reset` from the plugin, and inferred on the server when `cached_tokens > 1.5 · prefix_tokens`. | Phase 1 |
| 3 | Done: a complexity-labelled corpus (86 asks) and NB difficulty model, a hard-terms lexicon, imperative-only bullets, a breadth feature, capped context features, `options.min_complexity`. Eval: complexity 0.41 → 0.60 exact, 0.87 → 0.98 within one level, high read as low 48 → 6 of 375 runs. | Phase 3 |
| 4 | Done: the window must hold prompt + answer + thinking + reserve (`context_too_small`), and a window that fills within the horizon costs up to 8 points (`adjust.headroom`). | Phase 2 |
| 5 | Done: growth per call from the plugin's measured `added_tokens_avg`; in a tool loop at least the new tool results. | Phase 2 |
| 6 | Done: tool names reach the triage (`TOOL_KINDS`), never arguments. | Phase 2 |
| 7 | Done: retry escalation (complexity, required share, a lower bar for moving up). | Phase 2 |
| 8 | Done: the stack-trace signal needs structure. | Phase 1 |
| 9 | Done: confidence sharpened at T = 0.65, capped at 0.9, × 0.8 for a non-English ask; ECE 0.098 → 0.056. | Phase 3 |
| 10 | `structured_output`: done (a `response_format` requires JSON mode, an ask that wants JSON favours it). `language`: partial: there is no multilingual benchmark in the market data to weight, so a non-English ask only lowers the confidence. `long_context`: measured on the whole prompt and reported; the window check (#4) does the work, as there is no long-context benchmark either. | Phase 3 |
| 11 | Done: θ from the level, task type and complexity (plus half the answer), scaled per model by the thinking it actually used (`metadata.last_call`). | Phase 3 |
| 12 | Done: a per-vendor tokenizer factor (prior 1.15 for Anthropic) scales each model's tokens before pricing and the window check, learned per workspace from `prompt_tokens` against the plugin's estimate. | Phase 3 |
| 13 | Done: the workspace default mode is an implicit prior (α up to 0.85); a mode named in the request stays explicit. | Phase 3 |
| 14 | Done: dead branch removed. | Phase 1 |

The eval set (`app/tests/triage_eval.py`, 109 asks in up to 4 variants, 375 runs) runs in CI with floors per variant and a check on
the cost of the resulting picks by labelled complexity (median $0.0009 low, $0.003 medium, $0.06 high on the test
market). Known gaps: the corpus is English; code made of repeated assignments (`x = 1`) can read as maths.

## Reproducing

```bash
cd app
python3 - <<'EOF'
from lom import triage as T
from tests.test_chooser import market, run
SYS = ("You are Hermes, an autonomous agent. You have access to tools: terminal (run shell commands), write_file, "
       "read_file, patch, browser_navigate, browser_click, web_search, send_message, memory. Use the terminal tool to "
       "execute code. Always verify your work. Skills: github-pr, deploy, data-analysis. When you need to browse the "
       "web, use browser tools. Never run destructive commands without confirmation.")
TOOLS = [{"type": "function", "function": {"name": n, "description": n}} for n in ("terminal", "write_file", "web_search")]
snap = market()
for ask in ("hi", "What's the capital of France?"):
    for sysp in (False, True):
        msgs = ([{"role": "system", "content": SYS}] if sysp else []) + [{"role": "user", "content": ask}]
        t = T.classify_call(messages=msgs, tools=TOOLS)
        r = run(snap, {"messages": msgs, "tools": TOOLS})
        print(ask, "| system prompt" if sysp else "| none", "|", t["task_types"][0]["type"], t["confidence"],
              t["complexity"], "|", r["model"], r["reasoning"]["effort"], r["cost"]["expected_request_usd"])
EOF
```
