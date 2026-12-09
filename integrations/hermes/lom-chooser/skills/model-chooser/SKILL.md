---
name: model-chooser
description: Explains the League of Models Chooser plugin that picks the model and reasoning level for each of your LLM calls, and how the user can check savings or change its preferences. Load when the user asks which model is answering, why the model changed, how much it saved, or wants cheaper/faster/smarter models, a different mode or profile, or to restrict models, providers, countries or cost.
---

# League of Models Chooser

A plugin (`lom-chooser`) chooses the model for every LLM call this agent makes. Before each call it sends a
compact summary of the request (trimmed conversation, tool names, token counts, the session's current model) to the
League of Models Chooser API. The API classifies the task locally (no LLM involved) and scores every model the
current provider sells against benchmarks, live prices and the user's preferences. It returns one model and, for
models that support it, a reasoning level. When the provider can serve that model (OpenRouter, Nous Portal), the
plugin swaps the model and reasoning level into the request. Otherwise it only logs the advice. The Chooser only
recommends: requests still go from this agent to the provider with the agent's own keys.

It is sticky by design. A model holding a warm prompt cache is kept unless a switch clearly pays off, and the bar is
higher in the middle of a tool loop. If the API is slow or unreachable, the request goes out unchanged.

## What to tell the user

- **Which model answered / why it changed:** run `/chooser explain`. It shows the last decision, the task category
  and complexity it detected, the reasoning level, the expected cost and the reason.
- **Savings:** `/chooser` shows calls, switches, realized spend, and savings against the configured default model
  (the same token counts priced at the default model's rates). Every request and answer is also in the Chooser
  log in the League of Models app.
- **Modes:** the workspace defines named Chooser modes (a performance mix, a cost/speed tradeoff, caps and
  exclusions). With nothing chosen, the workspace's default mode applies. `/chooser modes` lists them with their
  default model, `/chooser coding` (or `/chooser mode Coding`) switches this session, `/chooser default` goes back. Switching also
  moves the session to the new mode's default model on the next call (when it fits that request).
  `/chooser save <name> [note]` saves this session's current settings as a new mode (add `--overwrite` to replace one)
  and switches to it.
- **Priorities:** `/chooser tradeoff` shows how performance, cost and latency are weighed; `/chooser tradeoff 50/30/20`,
  `/chooser tradeoff cost=60` (the others rebalance), a preset (`quality`, `balanced`, `thrifty`, `fast`), `auto` or
  `reset` change it for this session; `--save` stores it in the active mode. These are soft; the price cap
  (`constraints.max_blended_cost`) is a hard limit and is never exceeded. With the tool: action=tradeoff.
- **Preferences for this session only:** `/chooser set tradeoff.cost=0.6 options.reasoning_effort=low` changes single
  settings (`weights.*`, `constraints.*`, `options.*`, `tradeoff.*`), `/chooser show` shows what applies and why, and
  `/chooser clear` drops the session's overrides. They end with the session.
- **When the user asks you in plain words** ("use cheaper models for the rest of this chat", "only European
  models", "think harder"), call the `chooser_preferences` tool, for example with
  `{"action": "set", "settings": {"weights.cost": 0.7}}`, `{"action": "mode", "mode": "Coding"}`, `{"action": "modes"}` (list them),
  `{"action": "save_mode", "name": "Mine", "note": "..."}` (only when the user asks to keep these settings as a mode) or
  `{"action": "set", "settings": {"options.reasoning_effort": "high"}}`. It changes this session only and cannot
  loosen the caps and exclusions in config.yaml. Only use it when the user asks.
- **Removing a setting** ("drop the country limits", "no more US-only"): `{"action": "unset", "keys": ["constraints.countries",
  "constraints.exclude_countries"]}` (or `"constraints"` for all of this session's constraints; `{"action": "clear"}` for
  everything). Then read the reply: it ends with "Constraints the next request sends: …". If it says `STILL IN EFFECT`,
  that limit comes from config.yaml, an env var or a profile and you cannot lift it: tell the user it is still on and that
  they can send `/chooser unset <name>` for this session or edit config.yaml. Never tell the user a limit is removed
  unless the reply's list no longer contains it.
- **Turn it off or advisory-only:** `/chooser off`, `/chooser advise` (recommend, never switch), `/chooser apply`.
  These last for the running process. For a permanent change, set `mode` in config.
- **Turn it off for good, or remove it (this Hermes profile only):** tell the user to send `/chooser disable` (stops it now
  and it does not load after a restart; files and key stay) or `/chooser uninstall confirm` (also deletes the plugin;
  add `purge` to remove the key from `.env`), then `/restart` in a gateway chat. To install it in another profile, they
  can get a chat install message in the League of Models app (Chooser → Connect Hermes).
- **Updates:** the plugin syncs modes in the background and checks once a day for a newer version; `/chooser status`
  shows "update available" when auto-update is off.
- **Permanent defaults:** `plugins.entries.lom-chooser` in `~/.hermes/config.yaml`:

```yaml
plugins:
  enabled: [lom-chooser]
  entries:
    lom-chooser:
      mode: apply                 # apply | advise | off
      mode_default: Coding        # optional: a mode to send when the user picked none (else the workspace default)
      auto_update: true           # fetch newer plugin versions (checked daily)
      profile: default            # default, a Chooser mode (e.g. Cheap), or a name under profiles:
      providers: [openrouter]     # providers the agent may use
      weights: {performance: 0.6, cost: 0.3, latency: 0.1}
      constraints:
        exclude_countries: [CN]
        max_cost_per_request: 0.05
        session_budget_usd: 2.00
      options: {reasoning_effort: auto, max_reasoning_effort: high}
      profiles:
        frugal: {weights: {cost: 0.8, performance: 0.2}, options: {max_reasoning_effort: low}}
```

Do not edit the user's config unless they ask. Never print the value of `LOM_API_KEY`.
