# League of Models (L.O.M.)

> Public brand: **League of Models**. Code, package, env vars, headers and API identifiers keep the internal name `modelfit`.

**The right LLM for every job, at the right price.** League of Models joins live prices from every major provider with
forty independent benchmarks from nine evaluators, picks the best model for each model slot ("alias") in your product, and routes
your agents' requests to it through one OpenAI-compatible endpoint, keeping the answer current as the market moves.

* **Routing:** point any OpenAI SDK at `/v1` and use an alias as `model`. Each alias has a stable route (switches
  only when a model is clearly better, or pin one), ordered fallbacks that respect tool calls and context length,
  and a request log. Bring your own OpenRouter key: provider prices, no markup. Or resolve routes yourself with
  `GET /v1/routes/{alias}`.
* **Model Ranking API (beta):** `POST /v1/rank` with an optional prompt, conversation or task description, weights
  (performance per dimension, savings, latency, reliability, context, recency), cost limits and filters (country, open
  weights, tools, vision, context…) returns every purchasable model ranked, scored and explained. Requests are
  classified by a built-in NLP triage. Mid-conversation, pass `current_model`: costs are simulated over the next
  turns with prompt caching priced per provider (warm cache on the current model, cold elsewhere), and a
  `switching` block says stay or switch, with break-even turn. Free public beta key `mf_beta_public`; docs and
  playground at `/developers`.
* **Agent router (Hermes Agent):** `POST /v1/select` returns one model + provider for each LLM call. Its inputs are
  the call's prompt and conversation, token counts, constraints (providers, countries, allow/deny lists, cost caps, a
  session budget), weights, and the session's incumbent model. The answer includes the expected cost and the savings
  against the incumbent and the default model, with prompt-cache switching costs priced in. It is decided locally
  (NLP triage plus a cost model, no LLM) in a few ms. The `modelfit-router` plugin for Hermes Agent 0.19+
  (`integrations/hermes/`) calls it before every model call and switches models in place on OpenRouter and Nous
  Portal. Docs: [docs/HERMES.md](docs/HERMES.md).
* **Picks:** for each alias (budget + requirements + what matters), the top three fits, always current.
* **Matrix:** every purchasable model on one cost × capability chart with the efficiency frontier.
* **Leaderboard:** $ per 100 points of capability, per use case.
* **Blog & Showdown:** `/league`, public and free, both linked from the main nav. **Blog** (`/league/blog`): live-generated posts on current
  rankings, model economics, use-case guides and per-model spotlights. **Showdown** (`/league/showdown`): standard
  prompts given to many models, each with a carousel of results (text, or web apps run in a sandboxed iframe).
  Results are files under `app/showdown/` (format in `app/showdown/README.md`; check with `python3 -m modelfit.showdown`).
* **Deals:** promotions, discounts and price cuts on models from every approved provider (Nous Portal promo prices,
  OpenRouter endpoint discounts, price cuts found in the price history, and lab offers announced under `deals.offers` in
  `app/config.json`). Picks and routes are priced at the deal, so a new deal that brings a better model under an alias's
  cap changes the pick (and the route) at the next refresh, and it reverts when the deal ends. The Deals tab and
  `GET /v1/deals` show every deal and which picks it changes against the picks at regular prices.
* **Explainable:** every fit shows its arithmetic, benchmark by benchmark.
* **Approved providers:** pick the routers and lab APIs a workspace may buy through (OpenRouter, Nous Portal,
  Anthropic, OpenAI, Google, xAI, DeepSeek, Mistral…) under Settings → Approved providers (owners and admins).
  Only their prices count, and only models sold through them are ranked, picked or routed for that workspace.
  `approved_providers` in `app/config.json` sets which providers the deployment offers at all.
* **Alias config & MCP:** `GET /v1/aliases/config` downloads every alias's current model and fallbacks (JSON, or
  dotenv with `?format=env`; ETag for cheap polling). Agents can get the same through MCP: the hosted endpoint
  `POST /mcp` (Streamable HTTP, API key as bearer token) or the stdlib stdio bridge served at
  `/downloads/modelfit_mcp.py`, with tools `list_aliases`, `get_alias_model` and `get_alias_config`.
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
MODELFIT_MODE=cloud python3 server.py
# landing page at /, pricing at /pricing, sign up at /signup, the app at /app
```

**Production** (Docker, behind any TLS proxy):

```bash
cp .env.example .env      # fill in MODELFIT_SECRET_KEY, MODELFIT_BASE_URL and the Stripe keys
docker build -t modelfit .
docker run -p 8787:8787 --env-file .env -v modelfit-data:/data modelfit
```

## Repository

| Path | What |
|---|---|
| `app/server.py` | web server: marketing pages, the app, `/api/*`, public `/v1/*` |
| `app/refresh.py` | CLI: refresh market data, rebuild, print picks (`--report`) |
| `app/modelfit/` | data pipeline, scoring, and the SaaS layer (auth, plans, billing, tenants) |
| `app/web/` | landing, pricing, sign-in, API docs, and the app (vanilla JS + vendored Chart.js) |
| `app/config.json` | data sources, approved providers, benchmark weights, alias presets (no secrets) |
| `app/modelfit/providers.py`, `view.py` | the provider catalogue, and a workspace's slice of the market by approved provider |
| `app/modelfit/deals.py` | deals: promos, price cuts (price history), announced offers, and the picks they change |
| `app/modelfit/ranker.py`, `triage.py` | the ranking API and the request classifier |
| `app/modelfit/selector.py` | the Model Selection API for agents (`POST /v1/select`) |
| `integrations/hermes/modelfit-router/` | Hermes Agent plugin: routes every LLM call through `/v1/select` ([docs](docs/HERMES.md)) |
| `app/modelfit/aliasconfig.py`, `mcp.py` | the alias config download and the MCP server |
| `app/web/downloads/modelfit_mcp.py` | stdio MCP bridge for desktop agents (standalone, stdlib only) |
| `docs/` | [architecture](docs/ARCHITECTURE.md), [go-to-market](docs/GTM.md), [brand](docs/BRAND.md), [methodology](docs/METHODOLOGY.md), [Hermes router](docs/HERMES.md) |

Public API reference: `/docs` on any running instance.

## Plans

Free (4 aliases, 100 gateway requests/day, 1 fallback, preview tuning) · Pro $19/mo (25 aliases, 25k gateway
requests/day, pinning and switch thresholds, 3 fallbacks, custom weights, webhooks, CSV) · Team $79/mo (shared
workspace, 5 seats, 250k gateway requests/day, 5 fallbacks). Limits live in
`app/modelfit/plans.py`. Rationale and funnel: [docs/GTM.md](docs/GTM.md).

## Upgrading from the single-user leaderboard

* The app moved from `local/` to `app/` and the package from `leaderboard` to `modelfit`.
* Your tuning is imported automatically on first run: a `weights.json` in `app/`, `local/` or the repository root is
  read into the self-hosted workspace (stored in `app/var/modelfit.db`). Recommendations are now served at
  `http://localhost:8787/v1/recommendations` (no key needed locally) instead of being written into `weights.json`.
  Self-hosted agents can route through `http://localhost:8787/v1/chat/completions` with `OPENROUTER_API_KEY` set.
* The webhook token is no longer stored in `config.json`. Set `MODELFIT_WEBHOOK_URL` and `MODELFIT_WEBHOOK_SECRET`
  (your old token) before the first run, or set the URL under *Settings → Webhook*. Self-hosted deliveries still
  send `X-Sync-Token` when seeded from a token, plus the new `X-Modelfit-Signature`.
* `current_models` from `config.json` seed the self-hosted workspace; afterwards set them per alias under *Tune*.

## Development

```bash
cd app
python3 -m unittest discover -s tests -t .
```

Data: Artificial Analysis, Epoch AI (CC-BY 4.0), LMArena (CC-BY 4.0), LiveBench, Hugging Face Open LLM Leaderboard, Data from BenchLM.ai (CC BY-NC 4.0), Vellum, Stanford HELM; prices from OpenRouter,
Nous Portal and LiteLLM. Chart.js (MIT) is vendored in `app/web/vendor/`; Inter (OFL) in `app/web/assets/fonts/`.
