# modelfit-chooser: League of Models Chooser for Hermes Agent

Before **every** LLM call Hermes makes, the Chooser recommends the best model, provider and reasoning level. It
bases the choice on the task, your preferences, benchmarks, live prices and prompt-cache state. It reports expected
and realized savings, and it fails open. It only recommends: Hermes still calls the provider itself with its own
keys, and League of Models never stores provider keys.

**One line** (installs into one Hermes profile only, writes the key to its `.env`, enables the plugin there):

```bash
curl -fsSL https://<your-server>/install/hermes | sh -s -- --key mf_live_...
```

The profile: `--profile NAME` (`default` is `~/.hermes`), else the one Hermes is running in (`HERMES_HOME`), else the
sticky one (`hermes profile use`), else the default. Other options: `--code CODE` (a one-time code from the app instead
of a key), `--create`, `--mode NAME` (default Chooser mode), `--hermes-home DIR`, `--base-url URL`, `--no-auto-update`,
`--disable` / `--enable`, `--uninstall [--purge]`. It verifies the download's sha256, replaces the plugin atomically,
never duplicates `.env` lines, and is safe to re-run.

**From a gateway chat** (Telegram, Discord, Slack...): in the app, *Chooser → Connect Hermes → Get a chat install
message*. Paste the message into the chat and approve the command. The agent installs the plugin into its own profile
with a one-time code, so your API key never goes into the chat. Then send `/restart`. To remove it later from the chat:
`/chooser disable` or `/chooser uninstall confirm`.

Manual install, if you prefer:

```bash
hermes plugins install JSturdivant/ai-leaderboard/integrations/hermes/modelfit-chooser
echo 'MODELFIT_API_KEY=mf_live_...' >> ~/.hermes/.env
hermes plugins enable modelfit-chooser
```

Then in a session: `/chooser explain`. Every request and answer is listed under **Chooser** in the League of
Models app.

* Requires Hermes Agent **0.19+** (`llm_request` middleware). On **OpenRouter** and **Nous Portal** the model and
  reasoning level are switched in place. With other providers the plugin is advisory.
* Standard library only, no dependencies.
* **Mode switches move the model** (new in 1.6): `/chooser coding` (or `mode coding`, `default`, or the tool's `mode`
  action) also moves the session to that mode's default model on its next call. The plugin sends
  `metadata.mode_changed` once; the Chooser takes the mode's default model outright when it passes the request's
  constraints, otherwise the usual rules decide and the log says why. See `docs/HERMES.md`, "Switching modes moves
  the model".
* **Cache-aware switching** (new in 1.5): the plugin remembers how much of the conversation each model holds in its
  prompt cache and sends it as `metadata.model_caches`, so going back to a model the session left a moment ago re-sends
  only what was added since. A call moved onto a model that caches only with `cache_control` breakpoints (Claude and
  Kimi on OpenRouter / Nous Portal, Qwen on Nous) gets Hermes's own breakpoints even when Hermes's configured model
  does not use them. When Hermes offers plugins its `/model` switch (`ctx.switch_model`), the plugin uses it; Hermes
  0.19 does not, so each call is rewritten in place (see `docs/HERMES.md`, "Switching through /model").
* **Modes** (new in 1.2): the workspace's Chooser modes are synced from `GET /v1/choose/modes` in a background thread
  (every `poll_seconds`, ETag, cached in `.cache/modes.json` for offline starts). Do nothing and the server applies the
  workspace default mode. In a chat: `/chooser coding` or `/chooser mode coding`, `/chooser modes` (list), `/chooser
  default` (back), `/chooser tradeoff 50/30/20` (soft performance / cost / latency priorities; `cost=60`, presets,
  `auto`, `reset`, `--save` to keep it in the mode), `/chooser set key=value ...` and `/chooser save <name> [note] [--overwrite]` (saves your
  session's settings as a new mode and switches to it). The agent has the same through the `chooser_preferences` tool.
  Subcommands (`explain`, `show`, `set`, ...) always win over a mode with the same name.
* **Updates:** once a day the plugin checks `GET /v1/choose/client`. With `auto_update` (the installer's default) a
  newer, sha256-verified version is swapped in and loads on the next start; otherwise `/chooser status` says
  "update available".
* Extra keys: `mode_default` / `MODELFIT_CHOOSER_DEFAULT_MODE` (send this mode when the user picked none),
  `auto_update` / `MODELFIT_CHOOSER_AUTO_UPDATE`, `tradeoff: {performance, cost, speed}`.
* Settings: `plugins.entries.modelfit-chooser` in `~/.hermes/config.yaml` (the *default* profile), or
  `MODELFIT_CHOOSER_*` env vars. `profile:` can name a Chooser mode (or Picks alias) or a local profile under `profiles:`.
  `/chooser mode <name>` (alias: `profile`) and `/chooser set key=value` override them for the current session only.
* Upgrading from `modelfit-router` 1.0: the old config entry and `MODELFIT_ROUTER_*` variables are still read, and
  mode `route` means `apply`.

Full documentation (configuration, profiles, the `/v1/choose` API, the cost model, privacy, limits):
[docs/HERMES.md](../../../docs/HERMES.md).

| File | Purpose |
|---|---|
| `plugin.yaml` | Hermes manifest |
| `__init__.py` | Hermes glue: `llm_request` middleware, `post_api_request` / session hooks, `/chooser`, the `chooser_preferences` tool, skill registration |
| `client.py` | Agent-agnostic core (preferences, payload, HTTP client with circuit breaker, session ledger, modes sync, updater). Reused by the OpenClaw adapter later. |
| `skills/model-chooser/SKILL.md` | Lets the agent explain the Chooser to the user |
