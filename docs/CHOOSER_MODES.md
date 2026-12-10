# Chooser Modes: reference

> Reference for Chooser Modes (issue #41): what a mode stores, the mode object every API returns, the endpoints, and
> the request and response fields that use modes. The algorithm each mode feeds is in
> [CHOOSER_ALGORITHM.md](CHOOSER_ALGORITHM.md); the Hermes side is in [HERMES.md](HERMES.md). If a shape changes,
> update this file.

## Concepts

* **Chooser Mode** = an alias of the workspace (the old "Alias Picker" cards on the Picks tab) plus Chooser settings.
  The alias part (already stored in `alias_defs`, edited by the existing tuning endpoints) supplies the **mode fit**:
  performance mix (`weights` → `performance`), `max_cost` (→ `constraints.max_blended_cost`), `min_context`,
  `require` (`free`, `tools`, `reasoning`). The Chooser part (new, stored under `chooser.modes[<alias>]`) supplies:
  * `tradeoff`: `{performance, cost, speed}`, non-negative, normalised to sum 1; `null` = automatic (by complexity).
    Soft priorities: they weigh the models that pass the hard limits. `constraints.max_blended_cost` (the price cap) is
    a filter that is never exceeded. A request's `tradeoff: "auto"` ignores the mode's tradeoff for that request.
  * `constraints`: `models` (whitelist), `exclude_models` (blacklist), `vendors`, `exclude_vendors`, `countries`,
    `exclude_countries`, `max_cost_per_request` (USD), `providers` (subset of the workspace's approved providers).
  * `options`: `reasoning_effort` (`auto`|`off`|level), `max_reasoning_effort`, `min_switch_gain`, `sufficiency`
    (`auto` | `off` | number 0–1 strictness; see the algorithm doc).
* **Default model** of a mode = its **best fit model**: the alias's route primary, which always follows the #1 pick (the
  model the Modes card shows as Best fit model; there is no switch threshold), or the pinned model. It is what a Hermes
  model alias resolves to, and what an agent uses when it does not ask the Chooser.
* **Default mode**: `chooser.default_mode` (a mode name) applies to every `/v1/choose` call that names no mode.
  Built-in preset **`Default`** (new in `config.json` `aliases`, first in `starter_aliases`): a balanced
  coding / reasoning / chat mix. A workspace without a `Default` alias still lists the preset (`source: "preset"`);
  saving settings for it adds the alias.

## Storage (`ws_settings.data`)

```json
"chooser": {
  "default_mode": "Default",
  "modes": {
    "Coding": {"tradeoff": {"performance": 0.7, "cost": 0.2, "speed": 0.1},
               "constraints": {"exclude_models": ["vendor/model"], "max_cost_per_request": 0.05},
               "options": {"reasoning_effort": "auto", "sufficiency": "auto"}}
  }
}
```

Preset defaults for `tradeoff` live in `config.json` (`aliases.<name>.tradeoff`). Removing an alias drops its mode;
if it was the default mode, `default_mode` falls back to `Default`.

**Best fit uses the tradeoff too.** A mode's best fit model (the hero of its card, `/v1/recommendations`, the
Auto-Alias route and the Auto-Chooser's default model for the mode) is chosen in two steps:

1. **Price limit, a binary filter.** Models over the price limit (`max_cost`), under the floor, or missing a
   requirement are never ranked.
2. **Priorities, the best mix.** Each model left gets a best-fit score:
   `performance × fit + cost × cost points + speed × latency points`, with the tradeoff's weights. *Fit* is the
   0–100 score from the mode's performance tuning weights; *cost points* put blended $/M on a fixed log scale
   ($0.01/M or free = 100, $50/M = 0, ~27 points per 10× cheaper); *latency points* are the model's latency index
   (measured where possible, otherwise estimated; 50 if unknown). Equal scores go to the cheaper model. A `null`
   (automatic) tradeoff scores a typical request: the Auto-Chooser's medium-complexity weights, performance 0.55,
   cost 0.30, latency 0.10 (normalised).

There is no switch threshold: an unpinned alias serves the #1 as soon as it changes. Saving a tradeoff re-ranks the
workspace at once, so a best fit model (and its alias) can move.

## Mode object (as every API returns it)

```json
{
  "name": "Coding", "note": "Software engineering…", "source": "workspace",   // or "preset" (or "picks", see below)
  "is_default": false,
  "performance": {"coding": 0.75, "agentic": 0.25},
  "tradeoff": {"performance": 0.7, "cost": 0.2, "speed": 0.1},              // or null (automatic)
  "constraints": {"max_blended_cost": null, "min_context": 128000, "require_tools": true, "reasoning": null,
                  "free": null, "models": [], "exclude_models": [], "vendors": [], "exclude_vendors": [],
                  "countries": [], "exclude_countries": [], "max_cost_per_request": null, "providers": null},
  "options": {"reasoning_effort": "auto", "max_reasoning_effort": null, "min_switch_gain": null, "sufficiency": "auto"},
  "default_model": {"model": "qwen/qwen3-coder", "provider": "openrouter", "request_model": "qwen/qwen3-coder",
                    "pinned": false}                                          // or null
}
```

`source` is `workspace` (a mode saved in the workspace), `preset` (a built-in preset such as `Default`), or `picks`
(a Picks alias, used as a mode when a request names it as `profile`).

### The `mode` summary in `POST /v1/choose`

Each `/v1/choose` response carries a `mode` summary of the mode that applied, or `null` with `mode: "none"`:

| Field | Meaning |
|---|---|
| `name`, `source` | The mode and where it comes from (`workspace`, `preset`, `picks`). |
| `is_default` | The mode is the workspace's default mode. |
| `selected_by` | `"request"` when the request named it in `mode` (or `profile`), `"default"` when it applied because the request named no mode, or sent `mode: "default"`. |
| `applied` | What the mode set, flat: `performance`, `tradeoff`, and each constraint or option it supplied or tightened. |
| `default_model` | The mode's default model object, or `null`. |

## Endpoints

| Method + path | Auth | Purpose |
|---|---|---|
| `GET /v1/choose/modes` | API key (beta key: presets only) | `{"object":"list","default_mode":"Default","data":[mode…],"poll_seconds":900,"client":{"latest_version":"x.y.z","manifest_url":"/v1/choose/client"}}`. Sends `ETag`; answers `304` to a matching `If-None-Match`. |
| `POST /v1/choose/modes` | workspace API key (`403` for the beta key) | Save a mode from an agent: `{name, note?, base?, performance?, tradeoff?, constraints?, options?, overwrite?}`. `base` copies an existing mode first. Creates the alias if new (plan limits apply), `409` if it exists and `overwrite` is not true. Returns `201` + mode object. |
| `GET /v1/choose/profiles` | API key | Unchanged (back-compat). |
| `GET /v1/choose/client` | none | Plugin manifest: `{"name":"lom-chooser","version":"…","min_hermes":"0.19","tarball":{"url":"/downloads/lom-chooser.tar.gz","sha256":"…"},"files":[{"path":"__init__.py","sha256":"…"}]}` |
| `GET /downloads/lom-chooser.tar.gz` | none | Deterministic tarball of `integrations/hermes/lom-chooser/` (top dir `lom-chooser/`). |
| `GET /install/hermes` | none | The installer (`app/web/downloads/install-hermes.sh`) with `__LOM_BASE_URL__` replaced by this server's public base URL. `text/x-shellscript`. |
| `GET /api/chooser/modes` | session | Same body as `GET /v1/choose/modes`, for the web UI. |
| `PUT /api/workspace/chooser` | session, `user` | `{"default_mode"?: name, "modes"?: {name: {tradeoff?, constraints?, options?}}}`. Per mode, the given groups replace the stored ones. Validated (400 names the field). Returns the mode list body. |

`GET /api/workspace` additionally returns `chooser` (stored form, top level next to `alias_defs`; cleaned: `{default_mode, modes}`). The plugin source is copied into the
Docker image so the server can serve it (`integrations/` → `/srv/integrations/`; path resolved relative to the repo
in development).

## `POST /v1/choose` changes

* New top-level `mode` (string): a mode name (any case), `"default"` = the workspace's default mode, `"none"` = no
  mode. `profile` keeps working (`profile: "default"` still means no profile/mode). `mode` wins over `profile`.
* **Neither given → the workspace's default mode applies** (beta key / no workspace: the preset `Default`).
* A mode's performance mix is the prior the request's own mix is blended with. A mode the request names keeps ≥ 75 %
  of it; the workspace default mode, which applies to every call that names none, is an implicit prior: a call that
  clearly differs from it leads (α up to 0.85). See [CHOOSER_ALGORITHM.md](CHOOSER_ALGORITHM.md) §2–3.
* New top-level `tradeoff` (`{performance, cost, speed}`): sugar for `weights.performance / savings / latency`.
* A mode supplies, wherever the request does not set them itself: `performance`, its tradeoff as `weights`,
  constraints (scalar caps: the stricter of the two; `exclude_*` lists: union; allow lists: intersection when both
  given), and options.
* Response adds `"mode": {"name","source","is_default","applied":{…},"default_model":{…}|null}` (`null` with
  `mode: "none"`), and `"fit"` (see [CHOOSER_ALGORITHM.md](CHOOSER_ALGORITHM.md)). `profile` stays in the response.

## Hermes plugin (`lom-chooser` 1.2)

* **One-line install:** `curl -fsSL <base>/install/hermes | sh -s -- --key mf_live_… [--profile NAME] [--mode NAME] [--no-auto-update]`, and `--uninstall` to remove it.
  Installs into `$HERMES_HOME/plugins/lom-chooser` (`HERMES_HOME` defaults to `~/.hermes`; `--profile NAME`
  targets `~/.hermes/profiles/NAME`), writes `LOM_API_KEY` / `LOM_BASE_URL` to that home's `.env`,
  enables the plugin (`hermes plugins enable`, or edits `config.yaml` when `hermes` is not on PATH). Idempotent;
  POSIX `sh`; needs only `curl` (or `wget`) and `tar`; verifies the tarball sha256 from the manifest.
* **Thin:** modes, defaults and templates come from `GET /v1/choose/modes`, polled in a background thread every
  `poll_seconds` (ETag), cached to disk for offline starts. Code updates: manifest checked daily; with
  `auto_update: true` (installer default) a newer verified version is staged and loaded on the next start.
* **Modes in chat:** each switch replies with a card (tuning, cost vs. performance vs. latency, constraints). No command → server default mode. `/chooser <mode>` (e.g. `/chooser coding`) or
  `/chooser mode <name>`; `/chooser modes` lists them; `/chooser default` goes back. Switching also moves the session to
  the new mode's `default_model` on its next call (the plugin sends `metadata.mode_changed`; the Chooser picks that
  model outright if it passes the request's constraints: `docs/CHOOSER_ALGORITHM.md`, "A mode switch").
  Custom criteria: `/chooser set …` as today; `/chooser save <name> [note…]` saves the session's effective settings
  as a new mode (`POST /v1/choose/modes`) and switches to it.
