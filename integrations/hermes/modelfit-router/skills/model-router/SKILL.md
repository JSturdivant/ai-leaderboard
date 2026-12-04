---
name: model-router
description: Explains the League of Models router plugin that picks the model for each of your LLM calls, and how the user can check savings or change its behaviour. Load when the user asks which model is answering, why the model changed, how much routing saved, or wants to restrict models, providers, countries or cost.
---

# League of Models model router

A plugin (`modelfit-router`) chooses the model for every LLM call this agent makes. Before each call it sends a
compact summary of the request (trimmed conversation, tool names, token counts, the session's current model) to the
League of Models selection API, which classifies the task locally (no LLM involved), scores every model the current
provider sells against benchmarks, live prices and the user's constraints, and returns one model. The plugin swaps
the model into the request when the provider can serve it (OpenRouter, Nous Portal). Otherwise it only logs the advice.

It is sticky by design: a model holding a warm prompt cache is kept unless a switch clearly pays off, and the bar is
higher in the middle of a tool loop. If the API is slow or unreachable, the request goes out unchanged.

## What to tell the user

- **Which model answered / why it changed:** run `/router explain`. It shows the last decision, the task category
  and complexity it detected, the expected cost and the reason.
- **Savings:** `/router` shows calls, switches, realized spend, and savings against the configured default model
  (the same token counts priced at the default model's rates).
- **Turn it off or advisory-only:** `/router off`, `/router advise` (recommend, never switch), `/router route`.
  These last for the running process. For a permanent change, set `mode` in config.
- **Constraints and preferences:** edit `plugins.entries.modelfit-router` in `~/.hermes/config.yaml`:

```yaml
plugins:
  enabled: [modelfit-router]
  entries:
    modelfit-router:
      mode: route                 # route | advise | off
      providers: [openrouter]     # providers the agent may be routed through
      weights: {performance: 0.6, cost: 0.3, latency: 0.1}
      constraints:
        exclude_countries: [CN]
        exclude_models: [vendor/model-to-avoid]
        max_cost_per_request: 0.05
        session_budget_usd: 2.00
```

Do not edit the user's config unless they ask. Never print the value of `MODELFIT_API_KEY`.
