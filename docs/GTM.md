# Go-to-market: freemium

## Positioning

**League of Models tells every model slot in your product which LLM to use, keeps that answer current, and tells
your agents which model to call for every request, without touching their traffic or keys.**

* **For:** engineers and AI platform teams running LLMs in production (routers, gateways, agent frameworks) who
  maintain several "model slots" (a cheap classifier, a daily chat model, a coding agent, a reasoning planner).
* **Pain:** new models ship weekly, prices move daily, and benchmarks live in five places with five scales. Teams
  over-pay on habit or spend hours re-evaluating by hand.
* **Alternative today:** spreadsheets, Artificial Analysis / LMArena tabs, OpenRouter's catalogue, gut feel.
* **Why us:** one honest, explained score per slot (no fuzzy matching, missing data never counted as zero),
  live prices across every channel, and an API + webhook so routing follows the data automatically.

## Funnel

| Stage | Surface | Goal / metric |
|---|---|---|
| Discover | public landing page with live "today's top picks", SEO, shared matrix links, HN/Reddit/X launches | visits |
| Try (no account) | `/app` as a guest: full matrix, leaderboard, methodology, preview tuning | guest → signup rate |
| Activate | sign up → 3 starter aliases (Daily, Cheap, Coding) → API key → Hermes plugin or `/v1/routes` | **activation = first successful `/v1/choose` (or `/v1/routes`) call within 24 h** |
| Depend | agents ask the Chooser before each call, or resolve aliases instead of model ids | Chooser requests per workspace per week |
| Habit | verdict line ("3 options are cheaper and better, 88% cheaper"), pick history | weekly active workspaces |
| Convert | gates at moments of intent (below) | free → paid ≥ 3–5% |
| Expand | Team seats, more API volume, Enterprise | net revenue retention |

## Plans

| | Free | Pro $19/mo ($190/yr) | Team $79/mo ($790/yr, 5 seats) | Enterprise |
|---|---|---|---|---|
| Matrix, leaderboard, methodology | ✓ | ✓ | ✓ | ✓ |
| Aliases | 4 | 25 | 100 | custom |
| Fallback models per alias | 1 | 3 | 5 | custom |
| Pinned routes & switch thresholds | — | ✓ | ✓ | ✓ |
| Custom fit weights (save) | preview only | ✓ | ✓ | ✓ |
| Webhooks on #1 change | — | ✓ | ✓ | ✓ |
| API + Chooser requests / day | 200 | 10,000 | 100,000 | custom |
| API keys | 1 | 5 | 25 | custom |
| CSV export | — | ✓ | ✓ | ✓ |
| Pick history | 7 days | 90 days | 1 year | custom |
| Shared workspace, roles | — | — | ✓ | ✓ + SSO, audit |

Limits live in `app/lom/plans.py`; prices map to Stripe price ids in the environment.

**The Chooser is the retention engine.** Once agents ask `/v1/choose` before every call (or resolve aliases instead
of model ids), League of Models is in the decision path: switching away means re-pinning every service. Chooser volume is
also the clearest value metric, so it is what the plans meter, and the Chooser log shows the savings behind it. We
never proxy traffic or hold provider keys: no token resale, no COGS, no credit risk, no credentials to leak.

**Rationale.** The free tier is generous with *insight* (everyone sees the full market and their top picks) and
meters *automation and customisation*, which is where business value and willingness to pay sit. $19 is an
impulse, card-on-file price for an individual engineer; one switched alias typically saves more than that in a
week of traffic, which is the core pricing-page claim. Team is priced on shared model policy, not per-seat
extraction (5 seats included).

## Upgrade moments (built into the product)

1. **Chooser quota** → 429 with `upgrade: pro` the day an agent goes to production.
2. **Pinning a route or changing the switch threshold, a 2nd fallback** → Pro.
3. **Dragging a weight slider on Free** → instant preview, "saving custom weights is a Pro feature" → upgrade dialog.
4. **Adding a 5th alias** → 402 → upgrade dialog with Pro recommended.
5. **Webhook / CSV / second API key** → lock notes with an inline Upgrade button.
6. **API 429** at the daily limit → response carries `upgrade: pro`.
7. **Team features** (adding a member) → Team recommended.

Every gate is enforced server-side (HTTP 402 with `upgrade` and `feature`) and drawn client-side from
`/api/plans`, so the UI can never drift from what the server allows.

## Product-qualified leads

Flag a workspace as a PQL when any of: ≥ 3 aliases with a current model set; API key used on ≥ 3 days in a week;
≥ 150 API calls/day on Free; ≥ 2 sign-ins from the same company domain. The `events` and `usage` tables carry
everything needed; pipe them to the CRM weekly.

## Developer API (beta)

The Model Ranking API (`/v1/rank`) is the top of the developer funnel: anyone can call it with the public beta key
`mf_beta_public` (1,000 requests/day per IP) straight from the `/developers` playground or their own code, with no
sign-up. It turns "which model should I use for this?" into one request. Conversion path: beta key → hitting the
per-IP limit or wanting usage tracking → free account with a personal key → aliases, the Chooser and Pro. During
the beta, ranking calls on workspace keys count against the normal API quota; price it separately (or fold it into
Pro) once usage data shows how developers call it.

## Channels

* **Content/SEO:** weekly "model market report" generated from pick history (what changed, who got cheaper);
  per-model and per-use-case pages ("best coding model under $1/M").
* **Developer:** API docs, copy-paste router snippets (LiteLLM, OpenRouter, Vercel AI SDK), a GitHub Action that
  fails CI when a pinned model is dominated.
* **Community:** share links to matrix views; launch on HN / Product Hunt; data-source attribution kept visible.
* **Self-host:** the open single-user mode builds trust and is the top of funnel for teams who later want hosted
  sharing, webhooks and SLAs.

## Metrics to watch

Visitor → signup, signup → activation (24 h), weekly active workspaces, free → paid, time-to-upgrade, API calls
per paid workspace, logo churn, NRR. Track via `events` (`signup`, `login`, `alias.added`, `key.created`,
`checkout.started`, `plan.changed`, `webhook.sent`).

## Open decisions

* Open-source the self-host mode (trust, distribution) or keep it source-available?
* Usage-based overage for API volume vs. hard daily caps.
* Data licensing: Epoch and LMArena data are CC-BY 4.0 (attribution shown everywhere). **BenchLM is CC BY-NC 4.0:
  commercial use needs a licence from BenchLM** (until then, add `benchlm` to `refresh.disabled_sources` in the
  cloud deployment). Artificial Analysis's free API has its own terms; Vellum permits commercial reuse of its
  compilation. Confirm commercial terms for each source before launch, and add an "about our data" page.
* Domain and trademark search for the name "League of Models".
