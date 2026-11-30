"""Approved providers: the routers and lab APIs a deployment is allowed to buy models through.

config.json:

  "provider_catalog":   {"openrouter": {"label": "OpenRouter", "kind": "router"},
                         "anthropic":  {"label": "Anthropic", "kind": "lab", "litellm": ["anthropic"]}, ...}
  "approved_providers": ["openrouter", "nous", "anthropic", "openai", "google"]

Every price candidate carries `via`, the provider you would pay: "openrouter" for any OpenRouter endpoint (the lab's
own serving on OpenRouter included), "nous" for Nous Portal, and the catalogue id of the lab for a direct list price
(mapped from LiteLLM's provider key). The build drops candidates whose `via` is not approved, and models left with
no approved price drop out of the snapshot, so picks, the matrix, the leaderboard, the ranking API and the gateway
only ever see models you can buy through an approved provider.

`approved_providers` missing, null or containing "*" approves everything (the behaviour before this setting existed).
An empty list approves nothing.

The Settings page edits the list at runtime. That choice is stored in an override file next to the database
(approved_providers.json) and wins over config.json until it is reset, so config.json stays the committed default
and nothing in the working tree changes. store.load_config() merges the override in.
"""

import json
import time

from .util import log, write_json_atomic

OPENROUTER, NOUS = "openrouter", "nous"

DEFAULT_CATALOG = {
    "openrouter": {"label": "OpenRouter", "kind": "router"},
    "nous": {"label": "Nous Portal", "kind": "router"},
    "openai": {"label": "OpenAI", "kind": "lab", "litellm": ["openai"]},
    "anthropic": {"label": "Anthropic", "kind": "lab", "litellm": ["anthropic"]},
    "google": {"label": "Google (Gemini API)", "kind": "lab", "litellm": ["gemini"]},
    "xai": {"label": "xAI", "kind": "lab", "litellm": ["xai"]},
    "deepseek": {"label": "DeepSeek", "kind": "lab", "litellm": ["deepseek"]},
    "mistral": {"label": "Mistral", "kind": "lab", "litellm": ["mistral"]},
    "moonshot": {"label": "Moonshot", "kind": "lab", "litellm": ["moonshot"]},
    "zai": {"label": "Z.ai", "kind": "lab", "litellm": ["zai"]},
    "minimax": {"label": "MiniMax", "kind": "lab", "litellm": ["minimax"]},
    "alibaba": {"label": "Alibaba Cloud (DashScope)", "kind": "lab", "litellm": ["dashscope"]},
    "meta": {"label": "Meta (Llama API)", "kind": "lab", "litellm": ["meta_llama"]},
    "tencent": {"label": "Tencent", "kind": "lab", "litellm": ["tencent"]},
    "xiaomi": {"label": "Xiaomi MiMo", "kind": "lab", "litellm": ["xiaomi_mimo"]},
    "cohere": {"label": "Cohere", "kind": "lab", "litellm": ["cohere_chat"]},
}


def catalog(cfg):
    return {**DEFAULT_CATALOG, **(cfg.get("provider_catalog") or {})}


def approved(cfg):
    """The set of approved provider ids, or None when every provider is approved."""
    raw = cfg.get("approved_providers")
    if raw is None:
        return None
    if isinstance(raw, str):
        raw = [raw]
    ids = {str(p).strip().lower() for p in raw if str(p).strip()}
    return None if "*" in ids else ids


def allows(approved_ids, via):
    return approved_ids is None or via in approved_ids


def litellm_via(cfg, litellm_provider):
    """Catalogue id for a LiteLLM provider key (the key itself when the catalogue does not map it)."""
    for pid, p in catalog(cfg).items():
        if litellm_provider in (p.get("litellm") or []):
            return pid
    return litellm_provider


def describe(cfg):
    """What the snapshot echoes: the catalogue, and which providers are approved."""
    cat, ids = catalog(cfg), approved(cfg)
    if ids is not None:
        unknown = sorted(ids - set(cat))
        if unknown:
            log.warning("approved_providers: not in the provider catalogue (only LiteLLM keys match these): %s", ", ".join(unknown))
    return {
        "all": ids is None,
        "approved": sorted(cat) if ids is None else sorted(ids),
        "catalog": {pid: {"label": p.get("label", pid), "kind": p.get("kind", "lab")} for pid, p in cat.items()},
    }


# ── runtime override (edited from the Settings page) ─────────────────────────────────
OVERRIDE_FILE = "approved_providers.json"


def override_path():
    from . import settings
    return settings.get().db_path.parent / OVERRIDE_FILE


def load_override():
    """The saved list ([...] or ["*"]), or None when the config.json default is in force."""
    try:
        raw = json.loads(override_path().read_text())
        ids = raw.get("approved")
    except (OSError, ValueError, AttributeError):
        return None
    return [str(i) for i in ids] if isinstance(ids, list) else None


def apply_override(cfg):
    """cfg with the saved override (if any) in place of config.json's approved_providers."""
    ids = load_override()
    if ids is not None:
        cfg["approved_providers"] = ids
    return cfg


def parse(raw, cfg):
    """Validate a list from the UI/API: catalogue ids only (or "*" for everything). Returns the cleaned list."""
    if not isinstance(raw, list) or not all(isinstance(i, str) for i in raw):
        raise ValueError("approved must be a list of provider ids")
    ids = []
    for i in (x.strip().lower() for x in raw):
        if i and i not in ids:
            ids.append(i)
    if "*" in ids:
        return ["*"]
    unknown = [i for i in ids if i not in catalog(cfg)]
    if unknown:
        raise ValueError("unknown provider: " + ", ".join(unknown))
    return ids


def save_override(ids):
    path = override_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    write_json_atomic(path, {"approved": ids, "updated_at": time.time()})


def clear_override():
    try:
        override_path().unlink()
    except FileNotFoundError:
        pass


def state(cfg):
    """What the Settings page shows: the catalogue, what is approved, the committed default, and whether it is overridden."""
    cat = catalog(cfg)
    ids = approved(cfg)
    default = approved({"approved_providers": _file_default(cfg)})
    return {
        "catalog": {pid: {"label": p.get("label", pid), "kind": p.get("kind", "lab")} for pid, p in cat.items()},
        "approved": sorted(cat) if ids is None else sorted(i for i in ids if i in cat),
        "all": ids is None,
        "default": sorted(cat) if default is None else sorted(i for i in default if i in cat),
        "overridden": load_override() is not None,
    }


def _file_default(cfg):
    """config.json's own value, ignoring the runtime override."""
    from . import CONFIG_PATH
    from .util import read_json
    return (read_json(CONFIG_PATH) or {}).get("approved_providers")
