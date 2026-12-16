# The Chooser for Hermes Agent

> League of Models: the Chooser API (`POST /v1/choose`) and the `lom-chooser` Hermes Agent plugin.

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
* [Chooser Modes and session preferences](#chooser-modes-and-session-preferences)
* [API reference: `POST /v1/choose`](#api-reference-post-v1choose)
* [Modes and plugin manifest endpoints](#modes-and-plugin-manifest-endpoints)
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
Hermes agent loop                    lom-chooser plugin                League of Models server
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
2. The server **classifies the ask first**: the latest user message, then only as much of the earlier conversation
   as the ask depends on. An ask that refers back ("fix it", "the error above") weighs the conversation equally; a
   self-contained one ("write a loop that lists every year since 100 AD") is judged almost on its own, so an easy
   call in a hard session is seen as easy. The result is a task type (code generation, debugging, agentic/tool use,
   math, summarization, translation, …), a mix of seven benchmark dimensions, complexity, language and needs (tools,
   vision, long context, structured output).
3. It **filters** the market to models that are sold through the providers the agent can call, meet your
   constraints, support what the request needs (tool calling, vision), and have a context window large enough for
   the input plus output.
4. It **scores** each candidate 0–100 on performance (benchmarks weighted by the task mix), savings (cache-aware cost
   of this call and the next few turns), latency and reliability. It combines the scores with your weights, or with
   automatic weights that buy quality on hard tasks and price and speed on easy ones.
5. It **decides** against the **incumbent**, the model that served the session's last call and holds its prompt
   cache. The core arithmetic is cache reads on the incumbent against full input on the alternative: porting a long
   conversation can cost more than a slightly better model is worth. An alternative is priced as one call there and
   back (re-syncing the incumbent's cache afterwards) or as the session moving there, whichever is cheaper; a model
   that still holds the conversation from earlier in the session is priced warm. A switch must beat staying by
   `min_switch_gain` points; inside a tool loop the bar rises to `mid_turn_switch_gain`. A model below the quality
   floor for the ask is never switched to. An incumbent that breaks a constraint is always left.
6. It picks a **reasoning level** for models that support one (see [Reasoning levels](#reasoning-levels)) and
   prices the thinking tokens into the cost.
7. The plugin **applies** the decision by rewriting `request["model"]` and `extra_body.reasoning` when the current
   provider sells the model (OpenRouter, Nous Portal), adding the prompt-cache breakpoints the new model needs. When
   Hermes offers plugins its `/model` switch, the plugin uses it instead (see
   [Switching through /model](#switching-through-model)). Otherwise the decision is advisory and only logged. After
   the call, real token usage is recorded, so `/chooser` reports realized spend and savings, and the plugin remembers
   which models hold how much of the conversation in cache, for a later return.

**Fail-open.** On timeout (default 1.5 s), an HTTP error or no network, the request goes out unchanged. If the
Chooser had moved the session to another model within the last two minutes, the plugin keeps that model so the
prompt cache survives; an older choice is a decision made by a server that is no longer reachable, so the call goes
back to the agent's own model rather than staying parked on it (a session once kept hammering a rate-limited free
SKU for hours while the server was down).
After 3 consecutive failures, a circuit breaker stops asking for 60 s. After a 401 or 403 it stops for 10 minutes.

---

## Quickstart (Hermes)

Requirements: Hermes Agent **0.19 or later** (needs `llm_request` middleware), using OpenRouter or Nous Portal as the
provider so the plugin can switch models in place.

**1. Get an API key.** Create a workspace key under *Settings → API keys* (`mf_live_…`). For a quick trial, use the
public beta key `mf_beta_public`. It is rate-limited per IP: 30 requests a minute, 1,000 a day.

**2. Install the plugin.** One line. The installer downloads the plugin from your League of Models server, checks its
sha256, installs it into **one Hermes profile**, writes the key to that profile's `.env`, and enables the plugin there.
Your other profiles are not touched:

```bash
curl -fsSL https://<your instance>/install/hermes | sh -s -- --key mf_live_…
```

It picks the profile the way Hermes does, and prints which one it used:

1. `--profile NAME` (`default` means the root, `~/.hermes`);
2. else the profile Hermes is running in, when `HERMES_HOME` points at `<root>/profiles/NAME`. This is the case when
   your agent runs the installer for you (see *From a chat* below);
3. else the sticky profile set with `hermes profile use NAME` (`<root>/active_profile`);
4. else the default profile.

The root is `~/.hermes`, or `HERMES_HOME` when that is a custom root (Docker: `/opt/data`, with profiles under
`/opt/data/profiles/`). When `hermes` is on `PATH`, the enable runs as `hermes -p NAME plugins enable lom-chooser`,
so the sticky profile never redirects it.

| Option | Effect |
|---|---|
| `--key KEY` | Your API key. Or set `LOM_API_KEY`; with neither, the installer asks for it. |
| `--key-file FILE` | Read the key from a key file downloaded from the app (`.txt` or `.csv`), e.g. one uploaded to a gateway chat. |
| `--code CODE` | A one-time install code from the app, used instead of `--key`. The installer trades it for a new API key (see *From a chat*). |
| `--profile NAME` | Install into this Hermes profile; it must exist (`hermes profile create NAME`), or add `--create`. |
| `--mode NAME` | Default Chooser mode for this profile (`LOM_CHOOSER_DEFAULT_MODE`). |
| `--no-auto-update` | Do not let the plugin update itself. By default it checks once a day. |
| `--disable` | Turn the plugin off in this profile. The files and the key stay. Undo it with `--enable`. |
| `--enable` | Turn an installed plugin back on in this profile. |
| `--uninstall` | Disable the plugin and delete its files from this profile. Add `--purge` to also remove the `LOM_*` lines (the key) from the profile's `.env`. |
| `--hermes-home DIR`, `--base-url URL` | Exactly this Hermes home (no profile logic), or another server (default: the server the script came from). |

`--disable`, `--enable` and `--uninstall` take the same profile options. Each one needs a restart of Hermes to take
effect. Without the `hermes` CLI, the installer edits `config.yaml` instead. A disable leaves `plugins.enabled: []`
rather than an empty key, because Hermes fills an empty key with every installed plugin.

**From a chat (Telegram, Discord, Slack, any Hermes gateway).** You can install it without a terminal of your own:

1. In the app, open **Chooser → Connect Hermes → Get a chat install message**. You get a message to paste into the
   chat. It holds a **one-time install code** (`mfi_…`, single use, valid 15 minutes), not your API key, so no key
   ends up in the chat's history. Self-hosted instances need no key, so their message just uses `--key local`.
2. Paste it into the chat of the profile you want. The agent runs the installer with its terminal tool. Hermes asks
   you to approve it, because it pipes a download to `sh`. The installer inherits the gateway's `HERMES_HOME`, so
   it installs into that profile only.
3. When it is done, send `/restart`. This gateway command restarts the gateway and loads the plugin.

Redeeming the code (`POST /v1/choose/install`) creates an API key with the `read` and `choose` scopes, named
`Hermes · <profile> · <host>`, which you can revoke in *Settings → API keys*. Only owners and admins can create codes,
and the codes count against the plan's API key limit. A code is spent only after the download has passed its sha256
check.

**Or send a key file through the chat.** When you create a key in *Settings → API keys*, you can download it as a
`.txt` or `.csv` file. Upload that file to the gateway chat with the message the dialog gives you; the agent runs the
installer with `--key-file <path of the uploaded file>`, which reads the first `mf_live_` key in the file. The key never
appears in a command line or a chat message, and the installer echoes only its prefix. The file itself stays in the
chat's history until you delete it, so delete the upload (and your local copy) afterwards; the one-time code above
keeps every secret out of the chat.

**Turn it off or remove it from a chat.** `/chooser disable` stops choosing at once and takes the plugin out of this
profile's `plugins.enabled`, so it does not load after the next restart. The files and key stay.
`/chooser uninstall` explains what would happen; `/chooser uninstall confirm` disables the plugin and deletes its
directory from this profile. `/chooser uninstall confirm purge` also removes the `LOM_*` lines from the profile's
`.env`. Both stop the background sync and auto-update right away. They take effect for good after `/restart`. Once the
plugin is disabled it is not loaded, so `/chooser` is gone too: turn it back on in a terminal with
`hermes -p NAME plugins enable lom-chooser`, or with the install line plus `--enable`.

The installer is safe to run again: it replaces the plugin atomically and never duplicates `.env` lines.

Alternatives, if you prefer not to pipe a script to `sh`. Install from the repository:

```bash
hermes plugins install JSturdivant/ai-leaderboard/integrations/hermes/lom-chooser
echo 'LOM_API_KEY=mf_live_...' >> ~/.hermes/.env      # for a named profile: ~/.hermes/profiles/NAME/.env
hermes plugins enable lom-chooser                    # for a named profile: hermes -p NAME plugins enable ...
```

Or copy the directory into your Hermes home by hand, then set the key and enable the plugin as above:

```bash
cp -r integrations/hermes/lom-chooser ~/.hermes/plugins/lom-chooser
```

**3. Restart Hermes**, or start a new session. The plugin loads on start.

**4. Check it.** Start a session, ask for something, then run:

```
/chooser explain
/chooser modes
```

```
League of Models Chooser v1.9.0  mode=apply  profile=default  api=https://modelfit.ai
last API latency: 38.2 ms
session 20261204_101500_ab12 (current): 6 calls (6 chosen, 1 switches), spent $0.0213, saved $0.0874 (80.4%) vs default; model qwen/qwen3-coder; profile default
  last: stay -> qwen/qwen3-coder via openrouter, reasoning medium [Debugging, medium] expected $0.0031. The best alternative scores only +0.8 …
```

Every request and answer also appears under **Chooser** in the League of Models app. To watch decisions in the
Hermes log, set `LOM_CHOOSER_VERBOSE=1` and run `hermes logs`.

**Upgrading from `lom-router` 1.0:** install `lom-chooser` and enable it in place of the old plugin. The
old `plugins.entries.lom-router` block, the `LOM_ROUTER_*` variables and `mode: route` (now `apply`) are
still read. The server still answers `POST /v1/select`.

---

## Plugin configuration

Settings come from three places. Later ones win: built-in defaults, then `plugins.entries.lom-chooser` in
`~/.hermes/config.yaml`, then environment variables. Together they are the **default** profile. A named profile and
the session's own overrides apply on top (next section).

```yaml
plugins:
  enabled: [lom-chooser]
  entries:
    lom-chooser:
      mode: apply                  # apply (switch models in place) | advise (log only) | off
      base_url: https://modelfit.ai
      timeout_ms: 1500             # the Chooser's time budget per call; on timeout the call proceeds unchanged
      choose_every_call: true      # false: one decision per user turn, reused inside the tool loop
      providers: [openrouter]      # providers the agent may use (default: Hermes' current provider)
      pin_upstream: false          # OpenRouter only: prefer the cheapest upstream host the Chooser priced
      profile: default             # default | a Chooser mode or Picks alias (e.g. Coding, Cheap) | a local profile
      mode_default: null           # Chooser mode sent when no profile is picked (null: the workspace default mode)
      auto_update: true            # check daily for a newer plugin; a verified one loads on the next start
      tradeoff:                    # optional: performance / cost / speed for every request (replaces automatic weights)
        performance: 0.7
        cost: 0.2
        speed: 0.1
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
| `LOM_API_KEY` | `api_key` (**required**) | `mf_live_…` |
| `LOM_BASE_URL` | `base_url` | `http://localhost:8787` (self-hosted) |
| `LOM_CHOOSER_MODE` | `mode` | `advise` |
| `LOM_CHOOSER_PROFILE` | `profile` | `Cheap` |
| `LOM_CHOOSER_REASONING` | `options.reasoning_effort` | `low` |
| `LOM_CHOOSER_TIMEOUT_MS` | `timeout_ms` | `800` |
| `LOM_CHOOSER_EVERY_CALL` | `choose_every_call` | `false` |
| `LOM_CHOOSER_PROVIDERS` | `providers` | `openrouter,nous` |
| `LOM_CHOOSER_PIN_UPSTREAM` | `pin_upstream` | `true` |
| `LOM_CHOOSER_ALLOW_MODELS` / `_DENY_MODELS` | `constraints.models` / `exclude_models` | `qwen/qwen3-coder,openai/gpt-6.2-sol` |
| `LOM_CHOOSER_COUNTRIES` / `_EXCLUDE_COUNTRIES` | `constraints.countries` / `exclude_countries` | `CN,RU` |
| `LOM_CHOOSER_MAX_REQUEST_USD` | `constraints.max_cost_per_request` | `0.05` |
| `LOM_CHOOSER_SESSION_BUDGET_USD` | `constraints.session_budget_usd` | `2` |
| `LOM_CHOOSER_DEFAULT_MODE` | `mode_default` | `Coding` |
| `LOM_CHOOSER_AUTO_UPDATE` | `auto_update` | `false` |
| `LOM_CHOOSER_VERBOSE` | `verbose` | `1` |

The 1.0 names (`LOM_ROUTER_*`) are read when the new ones are not set. `tradeoff` has no environment variable:
set it in `config.yaml`, or per session with `/chooser tradeoff 50/30/20`.

**Modes sync.** The plugin keeps the workspace's Chooser modes locally. A background thread fetches
`GET /v1/choose/modes` at start and then every `poll_seconds` (the server says 900; the plugin keeps the value between 60
and 86400). It sends the stored `ETag`, so an unchanged workspace answers `304 Not Modified`. The last good answer is
cached in `plugins/lom-chooser/.cache/modes.json`, so a session can start offline with the last known modes. The
model-call path never waits for this sync.

**Updates.** Once a day the plugin reads `GET /v1/choose/client` and compares versions. With `auto_update` on (the
installer's default), a newer version is downloaded, its sha256 is checked against the manifest, and it is staged and
swapped in; it loads on the next start. With `auto_update` off, `/chooser status` reports "update available" and does
nothing else. A bad hash or tarball is discarded and the installed version stays.

**Slash command:** `/chooser` shows status and savings. `/chooser explain` shows the last decision with its reason.
`/chooser apply|advise|off` changes the mode for the running process, and `/chooser reset` clears the stats and the
session preferences. `/chooser disable` and `/chooser uninstall confirm [purge]` turn the plugin off in this profile
for good, or remove it (see *Turn it off or remove it from a chat* above). The profile and preference subcommands are
in the next section.

**Skill:** the plugin ships the skill `lom-chooser:model-chooser`. It explains the Chooser to the agent, so
Hermes can answer questions like "why did the model change?" or "how much have we saved?"

---

## Chooser Modes and session preferences

### Chooser Modes

A **Chooser Mode** is a named way of choosing for one model slot (an "alias"). It combines the alias's benchmark mix and
constraints with the Chooser settings. Edit modes in the web app's **Modes** tab. A mode has:

* **Benchmark mix:** which task dimensions matter (coding, agentic, reasoning, chat, and so on).
* **Tradeoff:** how much performance, cost and speed each count, or automatic (by task complexity).
* **Constraints:** model, vendor and country lists, cost caps, and the providers the mode may use.
* **Options:** reasoning level, sufficiency (how much performance is enough; see [CHOOSER_ALGORITHM.md](CHOOSER_ALGORITHM.md)),
  and the minimum gain for a switch.
* **Default model:** the mode's best fit model: the alias's route primary, which always follows its #1 pick (or the
  pinned model). A Hermes model alias resolves to it, and an agent that does not ask the Chooser uses it.
* **Default mode (star):** the mode that applies when a request names none.

The server applies the **default mode** (`chooser.default_mode`) to every `/v1/choose` call that names no `mode` or
`profile`, so an agent with no configuration already gets one. A workspace without a default mode gets the built-in
preset **Default**, a balanced coding, reasoning and chat mix. A request can turn modes off for one call with
`"mode": "none"`.

In a Hermes session (the same works through the `chooser_preferences` tool):

| Command | Effect |
|---|---|
| `/chooser <mode>` or `/chooser mode <name>` | Use a workspace mode for this session, e.g. `/chooser coding`. The session also moves to that mode's default model on its next call (see [Switching modes](#switching-modes-moves-the-model)). |
| `/chooser modes` | List the workspace's modes, with the default marked. |
| `/chooser default` | Go back to the workspace default mode, and to its default model. |
| `/chooser save <name> [note] [--overwrite]` | Save this session's effective settings as a new mode (`POST /v1/choose/modes`) and switch to it. An existing name is refused unless `--overwrite` is given. |
| `/chooser tradeoff [50/30/20 \| cost=60 \| quality\|balanced\|thrifty\|fast \| auto \| reset] [--save]` | Show or set the soft performance / cost / latency priorities (aliases `priorities`, `priority`). Three numbers set all three; `cost=60` sets one and rebalances the others in proportion; presets are 80/10/10, 50/30/20, 25/65/10 and 30/20/50; `auto` leans by request difficulty; `reset` drops the session's override. `--save` stores it in the active mode for every session. Different from the price cap (`constraints.max_blended_cost`), which is never exceeded. |
| `/chooser set tradeoff.cost=0.6 options.sufficiency=0.5` | Change the tradeoff or sufficiency for this session. Sufficiency is `auto`, `off`, or a number from 0 to 1 (1 always asks for the best model). |

Subcommands (`show`, `set`, `explain`, and so on) always win over a mode with the same name.

#### The mode card

Every mode switch (`/chooser coding`, `/chooser mode [coding]`, `/chooser default`, the tool's `mode` action) ends its
reply with a short card describing the mode, in three parts:

```
Mode Coding (workspace): Software engineering
Tuning
  benchmark mix: coding 75% · agentic 25%
  options: reasoning effort auto · sufficiency auto
Cost vs. performance vs. latency
  priorities: performance 70% · cost 20% · latency 10% [from mode Coding]; soft, they weigh the models that pass the hard limits
  price cap: <= $0.5/M tokens (blended); never exceeded
  default model: qwen/qwen3-coder
Constraints
  context >= 128k · tool calling required
```

*Tuning* is the mode's benchmark mix and options; *Cost vs. performance vs. latency* shows the soft priorities (and
whether a `/chooser tradeoff` of this session overrides them), the hard price cap and the default model the session
moves to; *Constraints* lists the hard limits (context, tools, reasoning, free, model/vendor/country/provider lists).
The default model line is left out when the mode has none or the Chooser is `off`. Brackets around the name are
accepted, so `/chooser mode [coding]` works as typed in the docs. A local `config.yaml` profile has no card.

#### Switching modes moves the model

Picking a Chooser mode (`/chooser coding`, `/chooser mode coding`, `/chooser default`, or the tool's `mode` action)
also moves the session to **that mode's default model** (the `default model` column of `/chooser modes`: the mode's
best fit model, i.e. the route's primary, or the pinned model, else the preset's top pick). The command reports which model, and the plugin sends
`metadata.mode_changed: true` with the next call, once. The Chooser then chooses the default model outright, skipping
the switch bar and the cache-cost math, because the user asked for it, provided it passes that request's hard filters
(context window, tools, caps, provider, country). If it does not, or the mode has no default model, the usual rules
decide and the Chooser log says why (`mode_switch.note`). The call after that is back to the usual rules, so the
mode's ranking can still move the session on when the default model is a poor fit for the next ask. A local
`config.yaml` profile has no default model and moves nothing.

The switch happens on the next model call, not at the command, because Hermes 0.19 gives plugins no way to change the
model outside a request (see [Switching through /model](#switching-through-model)) and because that is where the
Chooser can check the filters. In `advise` mode the model is recommended, not switched; with the Chooser `off`
nothing is sent. The flag survives an unreachable Chooser until a decision arrives. A mode picked before the first
call of a session applies to that session's first call.

The agent has the same actions in the `chooser_preferences` tool: `mode` (with `mode`), `modes`, `save_mode` (with
`name`, `note`, `overwrite`), and `profile`, `profiles`, `set`, `unset`, `show`, `clear`.

### Profiles

Each request's settings are built in three layers. Later layers win, key by key:

1. **default**: the plugin configuration above.
2. **profile**: a **local profile** from `profiles:` in the config, or a **Picks alias** of your workspace (`Free`,
   `Cheap`, `Daily`, `Big`, `Jumbo`, `Thinking`, `Coding`, `Task` and any you created), sent by name
   (`"profile": "Cheap"`). A Picks alias applies that alias's performance mix, cost cap (`max_blended_cost`) and
   requirements (free, tool use, reasoning, minimum context), and always matches the Picks tab, edits included. A local
   profile with the same name as a mode is applied locally and the mode is not sent. Your config's constraints still
   apply on top.
3. **custom**: overrides for **the current session only**. They are kept in memory and dropped when the session
   ends or resets.

| Command | Effect |
|---|---|
| `/chooser profiles` | List `default`, your local profiles and your Picks aliases (with their caps and requirements). |
| `/chooser profile Coding` | Use a profile for this session. `/chooser profile default` goes back. |
| `/chooser set weights.cost=0.7 options.reasoning_effort=low` | Override single settings for this session. Any request field works: `constraints.*`, `weights.*`, `performance.*`, `options.*`, plus `task`, `mode`, `every_call`. Lists are comma-separated (`constraints.exclude_countries=CN,RU`). Bare names resolve when unambiguous (`cost=0.7`, `providers=openrouter`, `budget=2`, `effort=high`). |
| `/chooser unset weights.cost` | Drop one session override: the setting goes back to what `config.yaml` or the profile says. A group name (`constraints`, `weights`, `options`) drops all of this session's overrides in it. |
| `/chooser unset constraints.countries constraints.exclude_countries` | Remove the country limits for this session, including one set in `config.yaml`, a `LOM_CHOOSER_*` env var or the profile. Constraints are hard limits, so unlike other settings they are lifted outright, not reverted. `/chooser clear` brings the config values back. The reply lists the constraints the next request sends. |
| `/chooser show` | What applies now, with session overrides marked `*`. |
| `/chooser clear` | Drop all of this session's overrides. |
| `/chooser unpin` | After a `/model` switch the Chooser keeps the session on that model; this lets it pick again from the next call (1.9). Switching back to the model the session started on unpins too. |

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
| `mode` | string | A Chooser mode name (any case), `"default"` for the workspace's default mode, or `"none"` for no mode. Wins over `profile`. With neither `mode` nor `profile`, the default mode applies. A mode supplies its performance mix, tradeoff, constraints and options wherever the request does not set them. See [CHOOSER_MODES.md](CHOOSER_MODES.md). |
| `tradeoff` | object | `{"performance", "cost", "speed"}`, non-negative, normalised. Sets the weights of performance, savings and latency and replaces them over `weights`; other `weights` keys are kept. Omitted: the mode's tradeoff, or automatic by task complexity. |
| `profile` | string | `default`, or the name of a Picks alias (any case). The alias supplies `performance`, `constraints.max_blended_cost`, `min_context`, `free`, `require_tools` and `reasoning` wherever the request does not set them itself. `GET /v1/choose/profiles` lists them. |
| `options` | object | `min_switch_gain` (default 2), `mid_turn_switch_gain` (default 8), `alternatives` (0–10, default 3), `explain` (default true), `horizon_turns`, `reasoning_effort` (`auto` default, `off`, or a level), `max_reasoning_effort` (a level), `min_complexity` (`low`, `medium` or `high`: the complexity is at least this, for an agent that knows its task is hard). |
| `options.sufficiency` | `auto` (default), `off`, or a number from 0 to 1. How much performance is enough before cost decides: 1 always asks for the best model, `off` ranks on raw performance. See [CHOOSER_ALGORITHM.md](CHOOSER_ALGORITHM.md). |
| `agent` | string \| object | Client identification, e.g. `{"name": "hermes", "version": "0.19.0"}`. Used for analytics only. |

`metadata`:

| Field | Description |
|---|---|
| `input_tokens` | Prompt tokens of the whole request (system + tools + history + new turn). Default: estimated from `messages`. |
| `prefix_tokens` | The part of `input_tokens` already sent on earlier turns, which can be served from a prompt cache. |
| `cached_tokens` | Tokens the incumbent's provider holds in cache, usually the last call's prompt size. |
| `seconds_since_last_request` | Age of that cache. The cache counts as warm while this is below the provider's TTL (300 s for most, 3600 s for DeepSeek). |
| `cache_provider` | The upstream that served the last call. Its cache does not transfer to other hosts. |
| `model_caches` | Caches the session built on *other* models earlier: up to 16 `{"model", "cached_tokens", "seconds_since_last_request", "provider"}`. Each is priced warm while its age is under the vendor's TTL, so returning to a model re-sends only what was added since. The plugin fills it in. |
| `mode_changed` | `true` on the one call after the user switched modes: the mode's default model is chosen outright if it passes the constraints (no switch bar). The plugin sets it; see [Switching modes](#switching-modes-moves-the-model). |
| `context_reset` | `true` on the call after the agent compacted its history (the prompt shrank). Send `cached_tokens` = the fixed prefix (system prompt + tool schemas), the only part any cache can still serve. The prefix is then not raised to an older cache size, other models' caches of the longer conversation are ignored, and the switch bar is `min_switch_gain` even mid tool loop. Inferred when `cached_tokens` exceeds 1.5 × `prefix_tokens` (the provider's count against the client's estimate, so the margin is wide). The plugin sets it. |
| `composition` | What the whole request is made of, measured by the client (the server only sees a trimmed window): `system`, `tools`, `history`, `ask`, `tool_results` (tokens), `tools_count`, `tools_called` (names of the tools called this turn, at most 50; never arguments), `images`, `added_tokens` (what this call added to the last one), `added_tokens_avg` (running average: the growth per call over the horizon). Missing categories are estimated; a total more than 5 % off `input_tokens` is scaled to it. The response's `context` block prices each part. The plugin sends it from 1.7. |
| `last_call` | The usage of the session's previous call, sent once with the next request: `model` (the id that served it), `estimated_input_tokens` (the client's own estimate of that request), `prompt_tokens`, `output_tokens`, `reasoning_tokens` (as the provider billed them), `predicted_reasoning_tokens` (the decision's `reasoning.expected_tokens_base`, when that decision's model served the call), `reasoning_effort`. Token counts and the model id only. The workspace learns from it how each vendor's tokenizer counts against the estimate and how much each model thinks against the prediction ([CHOOSER_ALGORITHM.md](CHOOSER_ALGORITHM.md) §4, "Calibration"); the public beta key learns nothing. The plugin sends it from 1.7. |
| `last_choice` | The agent's own time on its previous Chooser call, sent once with the next request: `id` (the answer's `id`; absent when that call got no answer: a timeout, a dropped connection, an HTTP error other than `400`) and `ms` (wall time: building the request and the round trip, 0–600,000). It goes on that call's log row (`client_ms`), or, without an id, on this one (`failed_ms`), and feeds the report's [time tax](CHOOSER_REPORT.md#the-time-tax). Send it only to a server whose answers carry `server_ms`: older servers reject the field. The plugin sends it from 1.8. |
| `expected_output_tokens` | Default: by task and complexity (300–3000). |
| `max_output_tokens` | The request's `max_tokens`. It caps the output estimate. |
| `api_call_index` | 1 for the first model call of a user turn, 2+ inside the tool loop. Values of 2+ raise the switch bar. |
| `session_spend_usd` | Spent so far this session. Used with `constraints.session_budget_usd`. |
| `expected_turns`, `tokens_per_turn` | Horizon for the stay-or-switch comparison. `tokens_per_turn` defaults to `composition.added_tokens_avg`, else an estimate; inside a tool loop it is at least the new tool results. |
| `session_id`, `platform` | `session_id` keys the session memory (the user's pin, models that just failed; [CHOOSER_ALGORITHM.md](CHOOSER_ALGORITHM.md) "Session memory and safeguards"). `platform` is informational. |
| `pinned_model` | A model id: keep this session on it (the mode's price limit and quality bar do not apply; providers and the request's needs do). `false`: drop the session's pin. Without it, a change of `default_model` in the middle of a session pins the session to the new model until it goes back to the one it started on. The plugin sends `false` on `/chooser unpin` (1.9). |
| `retry` | `true` when this call repeats one that got no answer: the model that call went to is avoided for 10 minutes. Without it, the same request sent again within 5 minutes with no `last_call` in between counts as a retry. The plugin sends it from 1.9. |
| `background` | `true` for the agent's own bookkeeping (no one waits on it): medium complexity at most, `low` reasoning at most, never moved to a dearer model. Inferred for Hermes's "Review the conversation above and …" skill and memory prompts. |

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
                "source": "auto", "reason": "medium complexity; inside a tool loop", "expected_tokens": 1150,
                "expected_tokens_base": 1150, "calibration": {"factor": 1.0, "observations": 0},
                "expected_usd": 0.0046, "parameters": {"reasoning": {"effort": "low"}}},
  "incumbent": {"model": "anthropic/claude-opus-5.5", "eligible": true, "excluded_reason": null, "score": 63.12, "performance": 92.4,
                "expected_request_usd": 0.021644, "expected_horizon_usd": 0.133258, "reasoning_effort": "low", "provider": "openrouter",
                "prices_per_m": {"input": 5.0, "output": 25.0, "cache_read": 0.5, "cache_write": 6.25},
                "cache": {"warm": true, "cached_tokens": 3200, "expires_in_seconds": 260}},
  "default": {"model": "anthropic/claude-opus-5.5", "expected_request_usd": 0.021644, "expected_horizon_usd": 0.133258, "performance": 92.4,
              "reasoning_effort": "low", "provider": "openrouter", "prices_per_m": {"input": 5.0, "output": 25.0, "cache_read": 0.5, "cache_write": 6.25}},
  "savings": {
    "vs_incumbent": {"request_usd": 0.015237, "horizon_usd": 0.108628, "percent": 81.5},
    "vs_default":   {"request_usd": 0.015237, "horizon_usd": 0.108628, "percent": 81.5},
    "switching_cost_usd": 0.00288,
    "breakeven_turn": 1
  },
  "alternatives": [{"model": "mistralai/mistral-medium-3.5", "provider": "openrouter", "score": 78.78, "expected_request_usd": 0.003204}],
  "explanation": ["Performance 86.9 (agentic 88, coding 93, reasoning 78), #2 of 31 candidates", "…"],
  "constraints": {"providers": ["openrouter"], "applied": {"exclude_countries": ["CN"], "max_blended_cost": 1.5},
                  "candidates": 31, "excluded": {"country_filter": 40, "needs_tool_use": 12},
                  "budget_remaining_usd": null, "switch_gain_threshold": 2.0, "auto_quality_floor": null},
  "profile": null,
  "mode": {"name": "Coding", "source": "workspace", "is_default": true, "selected_by": "default",
           "applied": {"performance": {"coding": 0.75, "agentic": 0.25}, "tradeoff": {"performance": 0.7, "cost": 0.2, "speed": 0.1}},
           "default_model": {"model": "qwen/qwen3-coder", "provider": "openrouter", "request_model": "qwen/qwen3-coder", "pinned": false}},
  "fit": {"mix_basis": "blend", "weights_basis": "mode",
          "sufficiency": {"mode": "auto", "strictness": null, "required_share": 0.8, "target": 70.2,
                          "chosen_performance": 74.1, "meets_target": true, "best_performance": 80.2, "savings_vs_best_usd": 0.00069},
          "…": "…"},
  "weights": {"performance": 0.6, "savings": 0.3, "latency": 0.1},
  "assumptions": {"input_tokens": 3207, "output_tokens": 800, "conversation": {"prefix_tokens": 3190, "…": "…"}},
  "market_data_at": "2026-12-04T09:30:00Z",
  "triage_cached": false,
  "took_ms": 3.25,
  "server_ms": 4.1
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
| `incumbent` | The incumbent priced for this call, including whether its cache is warm, and whether it passes the constraints (`eligible`, `excluded_reason`). `performance` is its benchmark score on this request's mix, on the same scale as `fit.sufficiency.chosen_performance` (`null` without the data). |
| `default` | The default model priced for this call, as if it had served the session all along (its prompt cache is warm when the session's is), with `performance` as for `incumbent`. Baselines that reason are priced at the same level. |
| `profile` | `null`, or the profile applied: `{"name", "source": "picks", "applied": {...}}` lists what the alias set. |
| `savings.vs_incumbent` / `vs_default` | Expected savings for this call and over the horizon: baseline minus chosen. Negative means the chosen model costs more because it is better enough to be worth it under your weights. |
| `savings.switching_cost_usd` | What leaving a warm cache costs on the first turn: the new model's cold price minus what it would cost with the same prefix cached. Already included in `cost` and the savings. |
| `savings.breakeven_turn` | The first turn at which switching is cumulatively cheaper than staying. `null` if it never is within 50 turns. |
| `alternatives` | The next best models. |
| `mode_switch` | `null`, or for a call with `metadata.mode_changed`: `{requested, mode, default_model, applied, note}`. `applied` is false (and `note` says why) when the mode has no default model or it fails this request's constraints; the usual rules then decided. |
| `mode` | The mode that applied, or `null`: `name`, `source` (`workspace`, `preset` or `picks`), `is_default`, `selected_by` (`request` when named, `default` when the default mode applied), `applied` (what the mode set) and `default_model`. |
| `triage` | The classification behind the decision: `scope` (the ask that was read, `context_weight`, `dependence`, `reasons`, tool-loop state, `standing` instructions, `evidence_share`), `task_types`, `complexity` with `complexity_drivers` (including `escalation` and `tools_on_offer`), `escalation` (`level`, `retries`, `tool_failures`: the last answer did not work), `signals` (each with the scope it came from), `needs` (`tool_count`, measured `long_context`), `dimensions`. |
| `context` | What the call is made of, priced on the chosen model: per part (system prompt, tool schemas, history, ask, tool results) its tokens, share, cached tokens and cost; the answer and thinking; the chosen model's window (`utilization` now and at the horizon, `free`, `pressure_points` lost for a window that fills up); `growth_per_call`; and `evidence_share`, how much the ask, the conversation, the tool loop and the standing instructions counted in the triage. `source` says whether the client measured it (`metadata.composition`) or the Chooser estimated it. |
| `calculation` | What the math came to, for every decision (also `none`): `conclusion` in plain words (why this model won and by how much, or why staying beats switching, or why nothing passed), `ranking` (the models compared: chosen, current, next best, each with its score, quality, cost of this call, cost relative to staying and its weighted points by factor), `margin` (over the runner-up, with the points by factor; for choices), `weights` (and their basis), `quality` (the bar for this ask, the floor, what was chosen) and `filters` (candidates scored, what was excluded and why). |
| `switching` | `null` without an incumbent. Otherwise the stay-vs-switch decision with its `ledger` in dollars: context cost staying (cache reads) vs porting (`transport_usd`), each call's cost, `return_usd`, `net_usd`, quality vs target and floor, and the weighted score parts against the threshold; `ledger.summary` is the same in words (also in `reason`). |
| `id`, `took_ms`, `server_ms` | The answer's id (`cho_…`, for `metadata.last_choice`), the decision's own time and the server's whole time on the request, in milliseconds. `server_ms` also tells a client that the server takes `metadata.last_choice`. |
| `fit` | How the performance mix and the sufficiency bar were set: `mix_basis` (`blend`, `triage` or `request`), `weights_basis` (`tradeoff`, `weights`, `mode` or `auto`), and `sufficiency` (`required_share`, `target`, `chosen_performance`, `meets_target`, `best_performance`, `savings_vs_best_usd`). The formulas are in [CHOOSER_ALGORITHM.md](CHOOSER_ALGORITHM.md). |

**Errors:** `400` names the bad field, including an unknown `profile` (`{"error": "constraints.providers: …", "field": "constraints.providers"}`). `401`:
missing or invalid key. `413`: body over 8 MB. `429`: rate limit (workspace keys: 120/min burst plus the plan's daily
quota; beta: 30/min and 1,000/day per IP). `503`: market data still loading. Clients should **fail open** on every error.

```bash
curl -s https://modelfit.ai/v1/choose \
  -H "Authorization: Bearer $LOM_API_KEY" -H "Content-Type: application/json" \
  -d '{"messages":[{"role":"user","content":"Summarize this thread in 5 bullets: ..."}],
       "default_model":"anthropic/claude-opus-5.5",
       "constraints":{"providers":["openrouter"],"exclude_countries":["CN"],"max_cost_per_request":0.01},
       "weights":{"quality":0.5,"cost":0.4,"speed":0.1}}'
```

`GET /v1/choose/profiles` returns `{"object": "list", "data": [...]}`: `default` first, then each Picks alias with
`max_blended_cost`, `min_context`, `free`, `require_tools`, `reasoning`, `performance` and its note.

---

## Modes and plugin manifest endpoints

| Endpoint | Auth | Purpose |
|---|---|---|
| `GET /v1/choose/modes` | API key (the beta key sees the presets only) | The workspace's modes and default mode: `{"object": "list", "default_mode", "data": [mode…], "poll_seconds": 900, "client": {…}}`. Sends an `ETag`; answers `304` to a matching `If-None-Match`. The plugin polls it. |
| `POST /v1/choose/modes` | Workspace key (the beta key gets `403`) | Save a mode from an agent: `{"name", "note"?, "base"?, "performance"?, "tradeoff"?, "constraints"?, "options"?, "overwrite"?}`. `base` copies an existing mode first. Creates the alias if it is new (plan limits apply). Returns `201` and the mode. `409` when the name exists and `overwrite` is not true. |
| `GET /v1/choose/report` | Workspace key (the beta key gets `403`) | The Chooser performance report for the workspace: savings against the agents' default models, upgrades and their cost, benchmark performance against the baseline. `?days=1..30`, optional `mode`, `agent`, `session`. See [CHOOSER_REPORT.md](CHOOSER_REPORT.md). |
| `GET /v1/choose/client` | None | The plugin manifest: `{"name", "version", "min_hermes", "tarball": {"url", "sha256"}, "files": [{"path", "sha256"}]}`. The installer and the auto-update read it. |

`GET /install/hermes` serves the one-line installer with this server's address filled in. The tarball of the plugin
is at `GET /downloads/lom-chooser.tar.gz`. Full field reference: [CHOOSER_MODES.md](CHOOSER_MODES.md).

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

**Cost.** Thinking tokens are estimated from the level, the task type and the complexity, plus half the expected
answer: a base of 192 / 768 / 2,048 / 6,144 / 12,288 tokens (minimal … xhigh), × 1.6 for maths down to × 0.4 for
conversation, × 0.6–1.4 by complexity, capped at 32k. Each model's estimate is then scaled by how much it actually
thought on this workspace's earlier calls (`metadata.last_call`; `reasoning.calibration` shows the factor and the
number of calls behind it). They are priced at the output rate and added to `cost` (and to the
incumbent and default at the same level, so the savings compare like with like). Thinking tokens are part of ranking
too: they count in each model's expected cost, in the `max_cost_per_request` and session-budget caps, in the speed
score, and in the stay-or-switch decision.

**In Hermes.** In `apply` mode on OpenRouter or Nous Portal, the plugin sets `extra_body.reasoning` to
`{"enabled": true, "effort": <level>}` (the same field Hermes' own `reasoning_effort` setting uses), even when the
model stays the same. Set `options.reasoning_effort: off` to leave Hermes' own setting alone.

---

## The Chooser log

Every `/v1/choose` call made with a workspace key, a signed-in session or on a self-hosted instance is written to
that workspace's Chooser log. The log stores the request body as received, the full answer, the status (errors
included), the agent, session id and profile, and summary columns (decision, model, provider, reasoning level, task,
expected and saved USD, decision time, the server's and the agent's time on the call (the agent's arrives with its next
request, `metadata.last_choice`) and the call's place in its turn, the triage's task type, confidence, complexity score, context dependence and
weight, and the switch ledger's transport cost and net), plus the mode the call ran under and the constraints that
were enforced after the mode merge; the table shows both as their own columns. Each expanded row shows the ask that was triaged, its task
types and complexity drivers, how much the conversation counted and why, and then the conclusions of the calculation
for every decision, whatever its type: one sentence on what it came to, the models compared with their scores and
weighted points, the stay-vs-switch table in dollars (conversation on each side, this call, coming back, quality, the
weighted gap against the threshold), and the weights, quality bar and filters that applied. The decision column also
shows what switching would net per call. Rows logged before this existed show the older reason and ledger lines, and "none" under constraints. Open the app's **Chooser** tab to filter it by decision or session and expand
any row to see the payload and the recommendation side by side.

* **Retention:** the newest 5,000 entries per workspace, and nothing older than 30 days.
* **Size:** request bodies over 128 KB are stored trimmed to the window the Chooser reads (system head plus the
  last 8 messages, clipped) and flagged as trimmed. The Hermes plugin's payloads are already well under that.
* **Clearing:** workspace owners and admins can clear the log from Auto-Chooser → Reporting (`DELETE /api/chooser/log`).
* **Export:** the **Export** button on Auto-Chooser → Reporting downloads a `chooser-log-<timestamp>.json` file (up to the newest
  5,000 matching entries, oldest first, honoring the decision/session filters) with each full request and answer plus a
  header explaining the fields, so the file can be handed to Claude Code for analysis
  (`GET /api/chooser/log/export?session=&decision=&limit=`, signed-in).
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

`cached` is non-zero for the incumbent (its warm prefix, while `seconds_since_last_request` is under the TTL and the
prefix is at least 1,024 tokens) and for models listed in `metadata.model_caches` whose cache is still alive. Every other model pays full input price for the whole prompt once, plus the
cache-write premium where the provider charges one (for example Anthropic's 1.25×). It then gets cached reads on later
turns. Long-context price tiers apply when published.

**Over the horizon** (default 5 turns), each turn adds the reply and a typical user turn to the prefix. Staying and
switching are simulated turn by turn. That simulation gives `expected_horizon_usd`, `breakeven_turn` and the savings
figures.

**Switching.** The final score already includes cost with cache effects. The cost score is anchored to staying (50 =
the incumbent's cost; each 10× cheaper adds 25 points, each 10× dearer takes 25), so how a switch scores depends only
on the two models, not on what else is in the market. An alternative is priced as a *hop* (this call there, plus
re-sending to the incumbent afterwards what this call adds — or the whole conversation if its cache would expire
meanwhile) or a *move* (the horizon there against the horizon on the incumbent), whichever is cheaper. The response's
`switching.ledger` and `reason` spell it out in dollars (see
[CHOOSER_ALGORITHM.md §4–5](CHOOSER_ALGORITHM.md#4-cost-and-speed)). A switch happens only when the best
alternative's score beats the incumbent's by `min_switch_gain` (default 2 points of 100). In a tool loop the bar is
`mid_turn_switch_gain` (default 8), because the cache was built seconds ago and switching models mid-task tends to
disrupt it, except right after a compaction (`metadata.context_reset`), when every cache is cold anyway. Raise the gains to make the Chooser stickier, or set them to 0 to always take the top score.

**Realized savings (plugin).** After each call, Hermes reports normalized usage: fresh input, cache read, cache
write and output tokens (thinking tokens are billed as output). The plugin prices those tokens at the chosen model's
rates (spend), and the same tokens at the default model's rates (baseline). `/chooser` shows `baseline − spend`. The baseline assumes the default model would
have had the same cache hits, which is conservative for switches made with a warm cache.

---

## Task classification (local NLP)

`lom/triage.py` is a multinomial naive Bayes model over unigrams and bigrams. The Chooser runs it **ask first**:
it scores how much the latest user message depends on the conversation (references back, continuations, shared
identifiers, overlap, length; a change of subject or a new self-contained request counts against) and weights the
earlier conversation from about 0 (independent) to 1 (equal to the ask). The response's `triage.scope` shows the ask,
the weight and the reasons, and the Chooser log shows them on every row. It is trained at import time on
the seed corpus in `lom/triage_corpus.py` (16 task types) and combined in log space with structural signals:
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
* for the assistant's tool calls in that window, the tool's name only (1.7+), never its arguments;
* token counts, including the composition (tokens per part of the request, the number of tools, the names of the
  tools called this turn, the image count; 1.7+), the previous call's billed token counts (`last_call`, 1.7+) and the
  previous Chooser call's id and wall time (`last_choice`, 1.8+),
  the session id, the incumbent and default model ids, the cache age, the session spend, and your
  preferences (constraints, weights, profile name, options).

It never sends provider API keys or credentials, model responses, or tool results beyond the clipped message window.
League of Models stores no provider or router keys. **The server keeps what it receives in the Chooser log** (see
above) so the workspace can audit every decision: the clipped window, tool digests, metadata and the answer, for up
to 30 days, visible only to members of the workspace, and erasable by its admins. To send less, fork
`client.trim_messages` and send only `task` plus token counts; classification degrades gracefully.

---

## Limits and known constraints

* **Hermes 0.19 has no plugin API for `/model`.** The plugin rewrites each call in place; see
  [Switching through /model](#switching-through-model).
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

## Switching through /model

Hermes's `/model` command does more than change the id: `AIAgent.switch_model` swaps the client, re-decides prompt
caching for the new model (`cache_control` breakpoints for Claude and Kimi on OpenRouter and Nous Portal, Qwen on Nous
Portal), resizes the context compressor to the new window, re-resolves the reasoning config and rebuilds the system
prompt. The conversation itself goes with any switch: Hermes re-sends the whole history on every call.

In Hermes 0.19 a plugin cannot call it (so a [mode switch](#switching-modes-moves-the-model) takes effect on the
next call). Middleware sees the request after Hermes has built it, and no hook receives
the agent. So the plugin:

* **rewrites the call in place** on OpenRouter and Nous Portal, and **adds the cache breakpoints** (Hermes's own
  `system_and_3` layout, via its `apply_anthropic_cache_control` when importable) whenever the new model needs them
  and Hermes left them off because its configured model does not. Without them a Claude call re-bills the whole
  conversation every turn, which is exactly the cost the switch math assumes away;
* **uses Hermes's switch when it exists**: if the plugin context has `switch_model`, the plugin calls
  `ctx.switch_model(session_id=…, model=…, provider=…, scope="session")` on each actual switch, so the following
  requests are built for the new model by Hermes itself. The current call is still rewritten, because its request is
  already built. Savings keep using the configured model as the baseline.

The upstream change this needs is drafted in
[integrations/hermes/UPSTREAM_SWITCH_PROPOSAL.md](../integrations/hermes/UPSTREAM_SWITCH_PROPOSAL.md).

Until then, in-place switching keeps two gaps: Hermes compresses context at its configured model's window (the
Chooser only picks models whose window fits the request), and the system prompt's `Model:` line names the configured
model.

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
| `app/lom/chooser.py` | `/v1/choose`: parsing, profiles, the triage window and cache, the provider view, the decision, reasoning levels, the savings |
| `app/lom/chooserlog.py` | The Chooser log: storage, trimming, retention, listing |
| `app/lom/ranker.py` | Scoring, filters, cache-aware switching (shared with `/v1/rank`); `quote()` prices one baseline model |
| `app/lom/convcost.py` | Per-turn cache-aware cost simulation and the turn-1 `breakdown()` |
| `app/lom/triage.py`, `triage_corpus.py` | The local classifier and its training examples |
| `integrations/hermes/lom-chooser/` | The Hermes plugin |
| `app/tests/test_chooser.py`, `test_hermes_plugin.py` | Decisions, constraints, switching, reasoning, profiles, speed (600-model market), the endpoint and its log; plugin payloads, preferences, the tool, fail-open, savings, end to end against a local server |

To run the plugin against a local instance, start `python3 server.py` in `app/` and set
`LOM_BASE_URL=http://localhost:8787` in the agent. A self-hosted instance accepts any key value and applies no rate limits.

---

## Troubleshooting

| Symptom | Fix |
|---|---|
| `/chooser` says the key is not set | Add `LOM_API_KEY` to `~/.hermes/.env` and restart. |
| Never switches | Check `/chooser explain` and `/chooser show`. Decisions shown as advisory mean the provider is not OpenRouter or Nous Portal, or the chosen model is sold elsewhere. Set `providers: [openrouter]`. Many `stay` decisions with a warm cache are expected; lower `min_switch_gain` for more switching. |
| `last error: HTTP 429` | Daily quota or per-minute limit. Upgrade the plan, or set `choose_every_call: false`. |
| `last error: HTTP 400 … profile` | The configured `profile` is not a local profile or a Picks alias of the key's workspace (`/chooser profiles`). |
| The reasoning level is not applied | It is applied only in `apply` mode on OpenRouter or Nous Portal, and only for models with adjustable reasoning. Check `options.reasoning_effort` is not `off`. |
| `last error: timeout` | Raise `timeout_ms`, or self-host near the agent. Calls proceed unchanged meanwhile. |
| You asked the agent to remove constraints and they are still sent | Read the tool's reply: it ends with "Constraints the next request sends: …". The agent can remove only what the session set. A limit from `config.yaml`, an env var or a local profile is reported as `STILL IN EFFECT`: send `/chooser unset <name>` yourself, or edit `config.yaml`. A Chooser mode can also carry country lists; they apply on the server and show in `/chooser show`, so switch or edit the mode. Plugins before 1.6.2 rejected `none`/empty values and refused to lift config limits without saying so. |
| A session preference (e.g. `countries=US`) shows in `/chooser show` but decisions ignore it | Check the decision's `constraints.applied`: it lists every constraint the Chooser enforced. If the preference is missing there, the request went out without it. Plugins before 1.6.1 lost session preferences when Hermes loaded the plugin again in a running process; update the plugin. For a constraint that must always hold, put it in `config.yaml` (`constraints:`) or a Chooser mode instead. |
| `decision: none` | Constraints exclude everything for this request (see `constraints.excluded`). A common cause is `max_cost_per_request` combined with a long context. |
| Plugin not loaded | `hermes plugins list`. It must appear under `plugins.enabled`, and Hermes must be 0.19+ (`hermes --version`). |
