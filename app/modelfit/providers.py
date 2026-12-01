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

config.json's list is what the deployment offers: the market snapshot is built from it. Each workspace narrows it
under Settings -> Approved providers (stored in the workspace's settings, edited by its owners and admins), and every
workspace-facing view of the market (picks, matrix, ranking API, gateway) is that workspace's slice of the snapshot
(see view.py).
"""

from .util import log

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
        "offered": sorted(cat) if ids is None else sorted(i for i in ids if i in cat),
        "catalog": {pid: {"label": p.get("label", pid), "kind": p.get("kind", "lab")} for pid, p in cat.items()},
    }


# ── per workspace ────────────────────────────────────────────────────────────────────
# config.json's list is what the deployment offers (the market snapshot is built from it). Each workspace then
# narrows it to the providers it approves, stored in its settings as `approved_providers` (absent = everything offered).
def offered(cfg):
    ids = approved(cfg)
    cat = catalog(cfg)
    return sorted(cat) if ids is None else sorted(i for i in ids if i in cat)


def parse(raw, cfg):
    """Validate a workspace's list: catalogue ids the deployment offers. Returns the cleaned list."""
    if not isinstance(raw, list) or not all(isinstance(i, str) for i in raw):
        raise ValueError("approved must be a list of provider ids")
    ids = []
    for i in (x.strip().lower() for x in raw):
        if i and i not in ids:
            ids.append(i)
    unknown = [i for i in ids if i not in catalog(cfg)]
    if unknown:
        raise ValueError("unknown provider: " + ", ".join(unknown))
    off = set(offered(cfg))
    missing = [i for i in ids if i not in off]
    if missing:
        raise ValueError("not offered on this deployment: " + ", ".join(missing))
    return ids


def state(cfg, ws_ids):
    """What the Settings card shows for one workspace (ws_ids: its saved list, or None for 'everything offered')."""
    cat, off = catalog(cfg), offered(cfg)
    chosen = off if ws_ids is None else sorted(i for i in ws_ids if i in off)
    return {
        "catalog": {pid: {"label": p.get("label", pid), "kind": p.get("kind", "lab")} for pid, p in cat.items()},
        "offered": off,
        "approved": chosen,
        "overridden": ws_ids is not None,
    }
