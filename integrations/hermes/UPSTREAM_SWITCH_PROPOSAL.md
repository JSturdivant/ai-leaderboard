# Proposal for Hermes Agent: let a plugin switch the session's model

**Status:** draft for the Hermes maintainers. The modelfit-chooser plugin already feature-detects the API below and
uses it as soon as it exists (`_native_switch` in `modelfit-chooser/__init__.py`).

## Problem

Routing plugins (the League of Models Chooser, cost/latency routers, fallback policies) decide the model per call in
`llm_request` middleware. By then `AIAgent` has already built the request for `agent.model`, and no hook receives the
agent. A plugin can only rewrite `api_kwargs["model"]`, which skips everything `AIAgent.switch_model` does:

| `/model` does | In-place rewrite |
|---|---|
| `anthropic_prompt_cache_policy` for the new model (cache breakpoints for Claude/Kimi on OpenRouter and Nous, Qwen on Nous) | breakpoints follow `agent.model`: a call moved onto Claude goes out unmarked and pays full input every turn (the plugin now adds them itself) |
| `context_compressor.update_model(...)` with the new window | compression follows the configured model's window |
| `resolve_reasoning_config(cfg, new_model)` | the plugin sets `extra_body.reasoning` per call |
| `_cached_system_prompt = None` (the prompt names the model) | the prompt names the configured model |
| `_primary_runtime`, fallback chain, credential pool, session DB updated | not updated |
| `context_switch_guard` preflight compression warning | none |

## Proposed API

### 1. `PluginContext.switch_model`

```python
def switch_model(self, session_id: str, model: str, provider: str | None = None,
                 scope: str = "session") -> bool:
    """Switch the live agent of `session_id` the way `/model <provider>:<model> --session` does.

    Resolves credentials and base URL with hermes_cli.model_switch.switch_model(), then calls
    AIAgent.switch_model(). Never persists to config.yaml (scope "session"; "turn" restores the previous runtime at
    the end of the current turn, like `/model --once`). Returns False, without raising, when the session has no live
    agent, the model cannot be resolved, or a switch is already in progress. Safe to call from llm_request middleware:
    the swap applies from the next API call; the call in flight keeps its already-built kwargs.
    """
```

It needs a session-id → agent lookup that works in the CLI (`_cli_ref.agent`), the gateway (its per-session agent
cache) and the TUI gateway. The CLI and gateway `/model` handlers already have that lookup.

### 2. Optional: a middleware result that rebuilds the call

Let `llm_request` middleware return `{"switch_model": {"model": ..., "provider": ..., "scope": "session"}}`. The
conversation loop then calls the same switch and **rebuilds `api_kwargs`** for this call with
`agent._build_api_kwargs(api_messages)` (re-running cache-control and the reasoning echo), instead of the plugin's
rewritten copy. The current call then gets correct breakpoints and reasoning fields too.

## Semantics worth keeping

* **Do not treat a plugin switch as a user switch.** No model-switch note prepended to the next user message (a
  router may switch every few calls, and each note becomes permanent history), no persistence, no UI noise beyond a
  debug log line.
* **Keep the system prompt stable across switches**, or at least byte-identical when switching back. A router that
  returns to the previous model expects that model's prompt cache to still match; a rebuilt prompt that differs (a
  timestamp, a reordered section) turns every return into a full re-send.
* **Expose the outcome**: pass `switched_by="plugin:<name>"` to `post_api_request`, so observers can tell routed
  calls from configured ones.

## Plugin side (already shipped)

```python
fn = getattr(ctx, "switch_model", None)
if callable(fn):
    fn(session_id=session_id, model=target, provider=provider, scope="session")
```

The plugin also rewrites the in-flight call, keeps the configured model as its savings baseline, and falls back to
in-place rewriting with its own cache breakpoints when the API is missing or returns False.
