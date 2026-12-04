# modelfit-chooser: League of Models Chooser for Hermes Agent

Before **every** LLM call Hermes makes, the Chooser recommends the best model, provider and reasoning level. It
bases the choice on the task, your preferences, benchmarks, live prices and prompt-cache state. It reports expected
and realized savings, and it fails open. It only recommends: Hermes still calls the provider itself with its own
keys, and League of Models never stores provider keys.

```bash
hermes plugins install JSturdivant/ai-leaderboard/integrations/hermes/modelfit-chooser
```

```bash
echo 'MODELFIT_API_KEY=mf_live_...' >> ~/.hermes/.env
```

```bash
hermes plugins enable modelfit-chooser
```

Then in a session: `/chooser explain`. Every request and answer is listed under **Chooser** in the League of
Models app.

* Requires Hermes Agent **0.19+** (`llm_request` middleware). On **OpenRouter** and **Nous Portal** the model and
  reasoning level are switched in place. With other providers the plugin is advisory.
* Standard library only, no dependencies.
* Settings: `plugins.entries.modelfit-chooser` in `~/.hermes/config.yaml` (the *default* profile), or
  `MODELFIT_CHOOSER_*` env vars. `profile:` can name a Picks alias or a local profile under `profiles:`.
  `/chooser profile <name>` and `/chooser set key=value` override them for the current session only.
* Upgrading from `modelfit-router` 1.0: the old config entry and `MODELFIT_ROUTER_*` variables are still read, and
  mode `route` means `apply`.

Full documentation (configuration, profiles, the `/v1/choose` API, the cost model, privacy, limits):
[docs/HERMES.md](../../../docs/HERMES.md).

| File | Purpose |
|---|---|
| `plugin.yaml` | Hermes manifest |
| `__init__.py` | Hermes glue: `llm_request` middleware, `post_api_request` / session hooks, `/chooser`, the `chooser_preferences` tool, skill registration |
| `client.py` | Agent-agnostic core (preferences, payload, HTTP client with circuit breaker, session ledger). Reused by the OpenClaw adapter later. |
| `skills/model-chooser/SKILL.md` | Lets the agent explain the Chooser to the user |
