# modelfit-router: League of Models router for Hermes Agent

Picks the best model and provider before **every** LLM call Hermes makes, based on the task, your constraints,
benchmarks, live prices and prompt-cache state. It reports expected and realized savings, and it fails open.

```bash
hermes plugins install JSturdivant/ai-leaderboard/integrations/hermes/modelfit-router
```

```bash
echo 'MODELFIT_API_KEY=mf_live_...' >> ~/.hermes/.env
```

```bash
hermes plugins enable modelfit-router
```

Then in a session: `/router explain`.

* Requires Hermes Agent **0.19+** (`llm_request` middleware). Models are switched in place on **OpenRouter** and
  **Nous Portal**. With other providers the plugin is advisory.
* Standard library only, no dependencies.
* Config: `plugins.entries.modelfit-router` in `~/.hermes/config.yaml`, or `MODELFIT_ROUTER_*` env vars.

Full documentation (configuration, the `/v1/select` API, the cost model, privacy, limits): [docs/HERMES.md](../../../docs/HERMES.md).

| File | Purpose |
|---|---|
| `plugin.yaml` | Hermes manifest |
| `__init__.py` | Hermes glue: `llm_request` middleware, `post_api_request` / session hooks, `/router`, skill registration |
| `client.py` | Agent-agnostic core (payload, HTTP client with circuit breaker, session ledger). Reused by the OpenClaw adapter later. |
| `skills/model-router/SKILL.md` | Lets the agent explain the router to the user |
