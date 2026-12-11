# Architecture

League of Models is one Python codebase (standard library only) that runs in two modes:

| Mode | Who | Auth | Plans | Storage |
|---|---|---|---|---|
| `selfhost` (default) | one person on their own machine | none: localhost / allowed hosts only | `selfhost` (every feature, no limits) | SQLite in `app/var/` |
| `cloud` | the hosted SaaS | email + password sessions, API keys | Free / Pro / Team via Stripe | SQLite now, Postgres later |

## The key split: global market data vs. per-workspace scoring

The single-user version rebuilt everything (fetch → join → score → picks) per user and wrote the result into
`weights.json`. That cannot scale to many customers, so the pipeline is now split in two:

```
                 every 30 min – 24 h, once for everyone
 sources/*  ──►  build.py  ──►  app/data/latest.json  (market snapshot: prices, benchmark scores, preset fits)
 (OpenRouter,                         │
  Nous, LiteLLM,                      │  ON_SNAPSHOT hook
  Arena, Epoch, AA,                   │
  LiveBench, HF,                      │
  BenchLM, Vellum,                    │
  HELM)                               ▼
                               tenants.on_snapshot ──► for each workspace: picks.score_workspace()
                                                         └─► ws_recommendations, pick_history, webhook
                 on every save (cheap, milliseconds)
 PUT /api/workspace/tuning ──► tenants.save_tuning ──► picks.score_workspace() for that workspace
```

* **Market snapshot** (`build.py`): expensive (network, name matching, normalisation). Runs once per refresh
  for the whole service. Contains no customer data.
* **Workspace scoring** (`picks.py`): pure arithmetic over the snapshot with the workspace's alias definitions
  and tuning. Milliseconds per workspace, so it runs synchronously on save and for every workspace after each
  new snapshot. The build uses the same function for the preset aliases, and `app.js` mirrors it exactly
  (same `fsum` and Python-style rounding), so the browser preview, the API and the build always agree.

## Deals

```
sources (Nous `pricing.original`, OpenRouter endpoint `discount`) ─► promo ┐
config.json deals.offers (announced lab promotions, dated)          ─► offer ├─► candidate priced at the deal, keeps reg_in/reg_out + deal
data/price_history.json (price segments per model|via|provider)     ─► price_cut ┘   (build.py; history updated after each write)
snapshot: cost.lowest (deal price), cost.regular (lowest without deals), deals[] (collect)
deals.impact(view, alias defs, picks) ─► re-score at regular prices (view.regular) ─► per alias: changed, driven picks
   used by tenants.recompute (route reason, recommendations, webhook notes), /api/deals and /v1/deals (report)
```

* Picks are always priced at the deal, so a deal changes a pick exactly when it brings a model under an alias's cap
  (or below its floor) or breaks a fit tie; the routes follow (unless pinned) and revert when it ends.
* `_minimal` keeps an offer a deal beats today unless the deal also beats it at regular prices, so the regular-price
  market is exact. A workspace's view filters deals by approved provider like every other price.

## Model routing

Agents rely on a *route*, not a ranking, so routing is a separate layer on top of the picks (`router.py`, state in
`ws_routes`). A route is the mode's best fit model (the #1 pick, what the Modes card shows) unless pinned, and the same
model is the mode's `default_model` for the Auto-Chooser (`tenants._default_model`):

```
picks (ranked, re-scored per workspace) ──► router.update ──► route per alias: model + ordered fallbacks + reason
                                              │  auto: the top pick (highest best-fit score), switching as soon as the
                                              │        #1 changes (no switch threshold; routes stored with the retired
                                              │        min_gain are recomputed before they are served: router.needs_update)
                                              │  pinned: one model, still scored
                                              └► pick_history(kind='route'), webhook route.changed

GET /v1/routes/{alias}?tools=1&context=N ──► serving_chain(route, needs): route → fallbacks → spares that serve
                                              the request (tool calls, context); the customer calls the model
GET /v1/aliases/config[?format=env]       ──► every route as one downloadable document (aliasconfig.py), ETag'd
POST /mcp (JSON-RPC, Bearer key)          ──► MCP tools/resources over the same config (mcp.py); stdio clients use
                                              web/downloads/lom_mcp.py, a stdlib bridge to this endpoint
```

* **No proxying, no provider keys.** League of Models recommends; customers call models with their own keys, pay
  providers directly, and League of Models carries no token cost, credit risk or credential. The OpenAI-compatible gateway
  that forwarded requests with a stored OpenRouter key is retired: `POST /v1/chat/completions` answers 410
  `gateway_retired`, and migration 3 deletes every stored provider key.
* **Hot path cost:** one SQLite read of the route row + the snapshot already in memory; no scoring per request.

## The Chooser (`/v1/choose`)

A per-call decision for agents (`chooser.py`; `/v1/select` is the original name). The Hermes plugin
(`integrations/hermes/lom-chooser/`) asks before every LLM call and applies the answer itself.

```
POST /v1/choose {messages, tools, tokens, incumbent, constraints, weights | profile, options}
  ├► profile: a Picks alias folded in (performance mix, cost cap, requirements)
  ├► triage on the last few messages (cached) ──► task mix, complexity
  ├► ranker on the workspace's snapshot view ──► best model + provider; stay vs switch with cache costs priced in
  ├► reasoning level: auto from complexity/task, fitted to the provider's levels, thinking tokens priced in
  └► chooser_log row (request as received, trimmed if huge; full answer)
```

* **Recommend only:** the plugin rewrites the model and reasoning field on the agent's own request.
* **Audit:** `chooserlog.py` keeps the newest 5,000 rows per workspace for up to 30 days; the app's Auto-Chooser → Reporting page lists
  them with the payload and recommendation side by side. Beta-key calls have no workspace and are not logged.

## Model Ranking API (`/v1/rank`)

A stateless developer API on the same snapshot: no workspace needed.

```
body (prompt? messages? task? weights? limits? filters?)
  └─► triage.classify ──► task types, dimension mix, complexity, language, tokens, needs (tools, vision, long context)
  └─► ranker.rank ─────► hard filters + cost limits ─► factor scores 0-100 ─► weighted mean ─► ranked, explained results
                          (country, open weights,      performance  category scores × mix (leaderboard data)
                           vendors, capabilities,      savings      est. $ for this request, log-scaled across candidates
                           context, age, $ limits)     latency      measured if published, else estimated (modelmeta.py)
                                                       reliability  endpoint uptime + provider count
                                                       context / recency
```

* **Triage (NLP)** is standard-library only: multinomial naive Bayes over unigrams + bigrams trained at import on a
  labelled seed corpus (`triage_corpus.py`), plus structural signals (code, stack traces, SQL, LaTeX, tool calls,
  translation/summary cues, a few non-English cues) and source weighting (task description ×2, latest user turn
  highest). Swap in an embedding classifier later behind the same `classify()` contract.
* **Model facts** (`modelmeta.py`, computed in the build): developer country (`config.json → vendors`), open
  weights (OpenRouter's Hugging Face id, else known open families), vision, reliability, latency estimate.
  OpenRouter only returns measured latency/throughput to authenticated callers, so latency is an estimate today
  (labelled `basis: "estimated"`); the collector already captures the measured fields for when a key is configured.
* **Auth:** a workspace API key (metered on the plan's API quota), a signed-in session, or the shared public beta key
  (`LOM_BETA_KEY`, default `mf_beta_public`): 30/min and `LOM_BETA_DAILY` (1,000)/day per IP, counted in
  `usage` under `beta:<ip>`. `LOM_BETA=0` turns it off. Self-hosted: no key from allowed hosts.
* **Cache-aware switching** (`convcost.py`): every channel now carries cached-read / cache-write prices and long-context
  tiers from the provider's published pricing (OpenRouter endpoints, LiteLLM). With `current_model` + a conversation,
  each candidate is simulated turn by turn over `cache.expected_turns`: the current model reads its warm prefix
  (warm while `seconds_since_last_request` < the provider TTL in `config.json → cache`), every other model pays full
  input plus any write premium on the first turn, then cached reads. The savings factor uses that horizon cost, and
  `switching` compares stay vs switch (first-turn penalty, horizon totals, break-even turn over 50 turns, score gain
  vs `min_switch_gain`, a cost-only "cheaper equivalent"). Channel pruning keeps endpoints that win on cache price.
* **Cost:** a ranking is a pass over ~350 snapshot rows (1–3 ms; ~90 ms with a 30k-token conversation to tokenise);
  no network, no database writes besides metering.

## Modules (`app/lom/`)

| Module | Responsibility |
|---|---|
| `sources/`, `names.py`, `metrics.py`, `build.py`, `scoring.py`, `scheduler.py`, `store.py` | market data pipeline (unchanged in spirit from the single-user tool) |
| `picks.py` | alias fit and top-3 picks from a snapshot |
| `recommend.py` | the recommendations payload (`/v1/recommendations`, webhooks) and change detection |
| `weights.py` | validation of tuning overlays and alias definitions; reads a legacy `weights.json` once |
| `settings.py` | environment configuration; refuses insecure settings when `LOM_ENV=production` |
| `db.py` | SQLite (WAL), append-only migrations, usage metering, audit/events |
| `auth.py` | scrypt passwords, HMAC'd session tokens and API keys, expired-session purge |
| `secretbox.py` | authenticated encryption at rest (webhook secrets, Chooser log bodies) under `LOM_SECRET_KEY` |
| `redact.py` | credential scrubbing for the Chooser log (API keys, tokens, passwords, private keys) |
| `housekeeping.py` | retention sweeps: Chooser log age limit, expired sessions and one-time tokens |
| `plans.py` | **the** source of truth for plans, limits and feature flags |
| `tenants.py` | workspace settings, re-scoring, pick history, signed webhooks (SSRF-guarded), the self-host workspace |
| `triage.py`, `triage_corpus.py` | NLP request classifier for the ranking API |
| `convcost.py` | cache-aware multi-turn cost simulation, best channel, break-even |
| `deals.py` | promos, announced offers, price cuts from the price history; the deal list and which picks deals change |
| `ranker.py` | `/v1/rank`: validation, filters, factor scoring, explanations, options |
| `modelmeta.py` | country, open weights, latency estimate, reliability per model |
| `router.py` | routes per alias (the best fit model or a pin, fallbacks), the serving chain for a request's needs |
| `chooser.py` | `/v1/choose`: per-call model, provider and reasoning level, profiles, cost and savings |
| `chooserlog.py` | the Chooser log: storage, trimming, retention, listing, stats |
| `aliasconfig.py` | the alias config document (`/v1/aliases/config`, JSON or dotenv) built from live routes |
| `mcp.py` | MCP server (JSON-RPC 2.0, transport-agnostic): `list_aliases`, `get_alias_model`, `get_alias_config`, two resources |
| `billing.py` | Stripe Checkout, customer portal, webhook verification and idempotent plan sync |
| `ratelimit.py` | in-process token buckets (sign-in, API bursts, writes) |

`app/server.py` is a small router on `ThreadingHTTPServer`: pages, `/api/*` (the app), `/v1/*` (public API), `/mcp` (MCP, Streamable HTTP, stateless).

## Data model

```
users ─┬─< members >─┬─ workspaces ── ws_settings (alias_defs, weights, caps, floors, current_models, webhook; version)
       │             │              ├─ ws_recommendations (latest picks JSON)
       └─< sessions ─┘              ├─< pick_history (alias, from, to, at)
                                    ├─< api_keys (hashed, prefix, last_used)
                                    ├─< usage (day, metric, count)
                                    ├── ws_routes (route per alias JSON; version)
                                    ├─< chooser_log (every /v1/choose request and answer, 30 days / 5,000 rows)
                                    └─< route_log, provider_keys (retired gateway; provider_keys emptied)
events (audit + product analytics)   billing_events (Stripe idempotency)
```

Settings are JSON in one row per workspace with a monotonically increasing `version`; the UI polls the version
(every 4 s) so teammates and other tabs see each other's changes without websockets.

## Security

* Sessions: 256-bit tokens, HttpOnly + SameSite=Lax (+ Secure behind https); only an HMAC is stored.
* CSRF: every write needs `X-Requested-With: lom` (cross-site forms cannot send it) and an allowed `Origin`.
* DNS rebinding: requests must carry an allowed `Host`.
* CSP `default-src 'self'` (fonts are self-hosted; Google Tag Manager's hosts only when analytics is on, see
  `tracking.py`), `frame-ancestors 'none'`, HSTS on https.
* One-time links (`/reset`, `/verify`, `/invite`, `?token=`): their pages send `Referrer-Policy: no-referrer`, analytics
  never loads on a URL (or after a referrer) carrying a token, and outside local development mail bodies are never
  written to the log.
* Webhooks: HMAC-SHA256 signed with a per-workspace secret (sealed at rest); in the cloud only to public https
  addresses (`is_global`, IPv4-in-IPv6 judged as IPv4), connected to the address that was vetted (no DNS rebinding),
  and redirects are never followed.
* Stripe: signature + timestamp tolerance, idempotent by event id; the webhook is the only thing that changes plans.
* Login: constant-work password check for unknown emails, per-IP rate limit. The client IP behind the proxy is the
  `X-Forwarded-For` entry `LOM_PROXY_HOPS` from the right (default 1), never the client-written leftmost one.
* No secrets in `config.json`: everything sensitive comes from the environment (`.env.example`).

### Sensitive data at rest

| Data | Where | Protection |
|---|---|---|
| Passwords | `users.pw_hash` | scrypt (N=2^14, r=8, p=1), per-user salt |
| Session tokens, API keys, one-time tokens | `sessions`, `api_keys`, `auth_tokens` | only an HMAC-SHA256 under `LOM_SECRET_KEY` |
| Webhook signing secrets | `ws_settings.data` | sealed (`secretbox.py`: SHAKE-256 stream + HMAC-SHA256, encrypt-then-MAC) |
| Chooser log request / response bodies (agents' conversations) | `chooser_log` | credentials scrubbed (`redact.py`), then sealed |
| Emails, names, IPs, user agents, audit events | `users`, `sessions`, `events` | plaintext: rely on volume encryption |
| The whole database (and `-wal` / `-shm`), the generated `secret_key` | the state directory | files `0600`, directory `0700` when we create it |

Keep `LOM_SECRET_KEY` out of the database's backups and snapshots: with it, sealed values can be opened. Rotating it
signs everyone out, revokes every API key and makes sealed values unreadable (rotate webhook secrets afterwards).
Retention is enforced by `housekeeping.py` (hourly, from the scheduler): Chooser log rows past 30 days in every
workspace, expired sessions, and single-use tokens 30 days after expiry.

## Running in production

Today (one instance, fine to thousands of workspaces):

```
Internet ─► Caddy / Fly / Render (TLS) ─► docker: python3 server.py (LOM_MODE=cloud) ─► /data volume (SQLite, snapshot)
```

`docker build -t lom . && docker run -p 8787:8787 --env-file .env -v lom-data:/data lom`

The scheduler runs in-process; `/healthz` checks the database and snapshot.

## Scaling path (in order, when needed)

1. **Postgres** instead of SQLite (the SQL is portable; swap `db.py`'s connection and `ON CONFLICT` stays valid).
2. **Separate the refresher**: run `refresh.py --loop` as one worker (or a cron job) and publish the snapshot to
   object storage (S3/R2); web instances read it from there. Start web instances with `--no-schedule`.
3. **Stateless web tier** behind a load balancer: move `ratelimit.py` buckets to Redis.
4. **Queue workspace re-scoring** after each snapshot (it is embarrassingly parallel) once workspace count makes
   the in-process loop slow; also queue webhook deliveries with retries.
5. **CDN** for `/assets`, `/vendor` and the marketing pages.
6. Observability: structured logs, request metrics, Sentry; the `events` table feeds product analytics.

## Not built yet (roadmap)

Email verification, password reset and team invitations by email (need an email provider such as Postmark/SES);
SSO/SAML for Enterprise; per-workspace cost basis; pick-change email alerts; audit-log export; a public, SEO-indexed
per-model page; usage-based overage billing for the API.
