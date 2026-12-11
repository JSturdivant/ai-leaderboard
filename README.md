# League of Models (L.O.M.)

> **League of Models** (short name **LOM**). The package, env vars, headers and API identifiers use the short name `lom`.

**The right LLM for every job, at the right price.** League of Models joins live prices from every major provider with
forty independent benchmarks from nine evaluators, picks the best model for each model slot ("alias") in your product, and tells
your agents which model to call, keeping the answer current as the market moves. It never proxies model traffic and
never holds your provider keys.

**Two products, one set of Modes.** A **mode** is one set of criteria (a benchmark mix, a price limit, must-haves,
a performance/cost/speed tradeoff). The **Auto-Chooser** (a plugin for agents) applies a mode to every LLM call;
**Auto-Alias** (a subscription) serves each mode's **best fit model** (its #1 fit, the model the Modes card shows) behind
a stable alias, and the Auto-Chooser uses that same model as the mode's default.
The app's nav follows that split:

| Nav | What it holds |
|---|---|
| **Modes** | define modes once (price limit, priorities, best fit model, performance tuning); tags show which product uses each setting (Both / Auto-Chooser) |
| **Auto-Chooser** | **Controls** (install the plugin, pick the default mode) and **Reporting** (savings report, request log) |
| **Auto-Alias** | every alias's best fit model, fallbacks and pinning (follow best fit or pin), how to subscribe (webhook, config file, REST, MCP), and the history of switches |
| **The League** | Deals, Matrix and Leaderboard: the market data both products run on |
| **Methodology** | animated explainers of how the Auto-Chooser and Auto-Alias decide, then how scores are built, sources and glossary |

* **Auto-Alias (alias routes):** each alias routes to its mode's best fit model (switching as soon as the #1 fit changes, or pinned) with ordered
  fallbacks that respect tool calls and context length. Resolve it with `GET /v1/routes/{alias}`, download every
  route with `GET /v1/aliases/config`, or read it over MCP, then call the model with your own provider.
* **Model Ranking API (beta):** `POST /v1/rank` with an optional prompt, conversation or task description, weights
  (performance per dimension, savings, latency, reliability, context, recency), cost limits and filters (country, open
  weights, tools, vision, context…) returns every purchasable model ranked, scored and explained. Requests are
  classified by a built-in NLP triage. Mid-conversation, pass `current_model`: costs are simulated over the next
  turns with prompt caching priced per provider (warm cache on the current model, cold elsewhere), and a
  `switching` block says stay or switch, with break-even turn. Free public beta key `mf_beta_public`; docs and
  playground at `/developers`.
* **The Auto-Chooser (Hermes Agent):** `POST /v1/choose` returns one model, provider and reasoning level for each LLM call.
  Its inputs are the call's prompt and conversation, token counts, constraints (providers, countries, allow/deny
  lists, cost caps, a session budget), weights or a profile (any Picks alias), and the session's incumbent model. The
  answer includes the expected cost (thinking tokens included) and the savings against the incumbent and the default
  model, with prompt-cache switching costs priced in. It is decided locally (NLP triage plus a cost model, no LLM) in
  a few ms, and every request and answer is kept in the workspace's Auto-Chooser log in the app. The **performance
  report** on Auto-Chooser → Reporting (and `GET /v1/choose/report`) shows what that saved against the agents' default models,
  how often it upgraded to a more capable model for harder tasks and at what cost, and the benchmark performance of
  its picks against the defaults, by day, task difficulty, mode and model move ([docs](docs/CHOOSER_REPORT.md)). **Modes** (the
  Modes tab) are named setups shared by both products: a benchmark mix, a performance/cost/speed tradeoff, constraints, and a
  sufficiency bar (how much performance is enough before cost decides). One mode is the workspace default, and it applies
  when a request names none. The `lom-chooser` plugin for Hermes Agent 0.19+ (`integrations/hermes/`) asks it before
  every model call, applies the choice in place on OpenRouter and Nous Portal, and takes per-session preferences
  (`/chooser coding`, `/chooser save`, `/chooser set tradeoff.cost=0.6`). Install it with one line:
  `curl -fsSL https://<your instance>/install/hermes | sh -s -- --key mf_live_…`. Docs: [docs/HERMES.md](docs/HERMES.md).
  **How the Auto-Chooser works** is an animated six-step explainer of one decision (ask, triage, filter, weigh, stay
  or switch, direct call) on the landing page and Methodology; **How Auto-Alias works** (define a mode, the market
  moves, rank, the best fit takes over, publish, apps follow) sits beside it on Methodology. Both run on the dependency-free
  engine in `app/web/assets/chooser-flow.js` and `.css` (`ChooserFlow.register(name, def)`); the Auto-Alias flow is
  `alias-flow.js` and `.css`. They mount into any `<div data-chooser-flow>` / `<div data-alias-flow>`, play only
  while on screen and honour reduced motion.
* **Picks:** for each mode (price limit + requirements + performance tuning), the top three fits, always current. The
  #1 is the mode's **best fit model**: its alias's route (unless pinned) and the Auto-Chooser's default model for the mode.
* **Matrix:** every purchasable model on one cost × capability chart with the efficiency frontier.
* **Leaderboard:** $ per 100 points of capability, per use case.
* **Blog & Showdown:** `/league`, public and free, both linked from the main nav. **Blog** (`/league/blog`): live-generated posts on current
  rankings, model economics, use-case guides and per-model spotlights. **Showdown** (`/league/showdown`): standard
  prompts given to many models, each with a carousel of results (text, or web apps run in a sandboxed iframe).
  Results are files under `app/showdown/` (format in `app/showdown/README.md`; check with `python3 -m lom.showdown`).
* **Deals:** promotions, discounts and price cuts on models from every approved provider (Nous Portal promo prices,
  OpenRouter endpoint discounts, price cuts found in the price history, and lab offers announced under `deals.offers` in
  `app/config.json`). Picks and routes are priced at the deal, so a new deal that brings a better model under an alias's
  cap changes the pick (and the route) at the next refresh, and it reverts when the deal ends. The League → Deals and
  `GET /v1/deals` show every deal and which picks it changes against the picks at regular prices.
* **Cost basis from usage:** every blended $/M (picks, Auto-Alias routes, price limits, Matrix, Leaderboard, Deals)
  weighs input, cached-input and output prices by the token mix the workspace's agents actually use, learned from
  their Auto-Chooser calls (cached share of input, visible answer per input token; token sums, 7-day half-life,
  shrunk toward the standard 3:1, republished only on a material change). An agent at 40:1 with most input cached is
  priced as one, so a model with cheap cache reads beats one with a cheap input price and no caching. The Chooser's
  per-call answer estimate learns from the workspace's and the session's billed answers. Settings → Cost basis,
  `GET /v1/cost-basis`, [docs/COST_BASIS.md](docs/COST_BASIS.md).
* **Explainable:** every fit shows its arithmetic, benchmark by benchmark.
* **Approved providers:** pick the routers and lab APIs a workspace may buy through (OpenRouter, Nous Portal,
  Anthropic, OpenAI, Google, xAI, DeepSeek, Mistral…) under Settings → Approved providers (owners and admins).
  Only their prices count, and only models sold through them are ranked, picked or chosen for that workspace.
  `approved_providers` in `app/config.json` sets which providers the deployment offers at all.
* **Alias config & MCP:** `GET /v1/aliases/config` downloads every alias's current model and fallbacks (JSON, or
  dotenv with `?format=env`; ETag for cheap polling). Agents can get the same through MCP: the hosted endpoint
  `POST /mcp` (Streamable HTTP, API key as bearer token) or the stdlib stdio bridge served at
  `/downloads/lom_mcp.py`, with tools `list_aliases`, `get_alias_model` and `get_alias_config`.
* **API & webhooks:** `GET /v1/recommendations`; HMAC-signed `route.changed` / `picks.changed` events.

Python 3.9+ standard library only: no `pip install`, no Node, no API keys for the data sources.

## Run it

**Self-hosted** (one user, no sign-in, every feature on):

```bash
cd app
python3 server.py --open          # http://localhost:8787 — first data pass takes ~20 s
```

**Cloud / SaaS mode locally** (accounts, workspaces, plans; upgrades switch instantly without Stripe):

```bash
cd app
LOM_MODE=cloud python3 server.py
# landing page at /, pricing at /pricing, sign up at /signup, the app at /app
```

**Production** (Docker, behind any TLS proxy):

```bash
cp .env.example .env      # fill in LOM_SECRET_KEY, LOM_BASE_URL and the Stripe keys
docker build -t lom .
docker run -p 8787:8787 --env-file .env -v lom-data:/data lom
```

## Repository

| Path | What |
|---|---|
| `app/server.py` | web server: marketing pages, the app, `/api/*`, public `/v1/*` |
| `app/refresh.py` | CLI: refresh market data, rebuild, print picks (`--report`) |
| `app/lom/` | data pipeline, scoring, and the SaaS layer (auth, plans, billing, tenants) |
| `app/web/` | landing, pricing, sign-in, API docs, and the app (vanilla JS + vendored Chart.js) |
| `app/config.json` | data sources, approved providers, benchmark weights, alias presets (no secrets) |
| `app/lom/providers.py`, `view.py` | the provider catalogue, and a workspace's slice of the market by approved provider |
| `app/lom/deals.py` | deals: promos, price cuts (price history), announced offers, and the picks they change |
| `app/lom/ranker.py`, `triage.py` | the ranking API and the request classifier |
| `app/lom/chooser.py` | the Chooser API for agents (`POST /v1/choose`, alias `/v1/select`): model, provider, reasoning level |
| `app/lom/chooserlog.py` | the Chooser log (every request and answer, per workspace) |
| `app/lom/chooserreport.py` | the Chooser performance report (savings, upgrades, performance vs the default models) |
| `app/lom/workload.py` | the cost basis learned from usage, and the Chooser's per-call answer-length estimate ([docs](docs/COST_BASIS.md)) |
| `integrations/hermes/lom-chooser/` | Hermes Agent plugin: asks `/v1/choose` before every LLM call ([docs](docs/HERMES.md)) |
| `app/lom/aliasconfig.py`, `mcp.py` | the alias config download and the MCP server |
| `app/web/downloads/lom_mcp.py` | stdio MCP bridge for desktop agents (standalone, stdlib only) |
| `docs/` | [architecture](docs/ARCHITECTURE.md), [go-to-market](docs/GTM.md), [brand](docs/BRAND.md), [methodology](docs/METHODOLOGY.md), [Hermes Chooser](docs/HERMES.md), [Chooser Modes](docs/CHOOSER_MODES.md), [Chooser algorithm](docs/CHOOSER_ALGORITHM.md), [Chooser report](docs/CHOOSER_REPORT.md), [Chooser review](docs/CHOOSER_REVIEW.md), [cost basis](docs/COST_BASIS.md) |

Public API reference: `/docs` on any running instance.

## Deploying the EC2 host

```sh
scripts/deploy-lom.sh --key ~/.ssh/<key>.pem --host ec2-user@<host>
```

It deploys `app/` **and** the plugin source `integrations/hermes/lom-chooser/`, then points
`LOM_PLUGIN_DIR` at it, restarts `lom.service` and verifies `/healthz` plus the plugin manifest.
Deploy the app on its own (`git archive <ref>:app`) and `/v1/choose/client`, `/downloads/lom-chooser.tar.gz` and the
one-line installer all answer 404 — the server serves the plugin from disk, so the plugin tree has to be there too.
The server looks for it in `$LOM_PLUGIN_DIR`, `<app>/../integrations/hermes/`, `<app>/integrations/hermes/`,
`/var/www/lom-plugin/` and `/srv/integrations/hermes/`, in that order.

## Plans

Free (unlimited aliases and API requests during the beta, 5 fallbacks) · Pro $19/mo (25 aliases, 10k API and Chooser
requests/day, pinning, 3 fallbacks, custom weights, webhooks, CSV) · Team $79/mo (shared
workspace, 5 seats, 100 aliases, 100k requests/day, 5 fallbacks). Limits live in
`app/lom/plans.py`. Rationale and funnel: [docs/GTM.md](docs/GTM.md).

## Upgrading from the single-user leaderboard

* The app moved from `local/` to `app/` and the package from `leaderboard` to `lom`.
* Your tuning is imported automatically on first run: a `weights.json` in `app/`, `local/` or the repository root is
  read into the self-hosted workspace (stored in `app/var/lom.db`). Recommendations are now served at
  `http://localhost:8787/v1/recommendations` (no key needed locally) instead of being written into `weights.json`.
  Self-hosted agents can ask `http://localhost:8787/v1/choose` which model to call. The OpenAI-compatible gateway
  (`/v1/chat/completions` with `OPENROUTER_API_KEY`) has been retired: it answers 410, and stored provider keys are
  deleted on upgrade.
* The webhook token is no longer stored in `config.json`. Set `LOM_WEBHOOK_URL` and `LOM_WEBHOOK_SECRET`
  (your old token) before the first run, or set the URL under *Settings → Webhook*. Self-hosted deliveries still
  send `X-Sync-Token` when seeded from a token, plus the new `X-LOM-Signature`.
* `current_models` from `config.json` seed the self-hosted workspace; afterwards set them per alias under *Tune*.

## Development

```bash
cd app
python3 -m unittest discover -s tests -t .
```

Data: Artificial Analysis, Epoch AI (CC-BY 4.0), LMArena (CC-BY 4.0), LiveBench, Hugging Face Open LLM Leaderboard, Data from BenchLM.ai (CC BY-NC 4.0), Vellum, Stanford HELM; prices from OpenRouter,
Nous Portal and LiteLLM. Chart.js (MIT) is vendored in `app/web/vendor/`; Inter (OFL) in `app/web/assets/fonts/`.
