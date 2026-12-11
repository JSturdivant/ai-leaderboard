"""Calibration from usage (docs/CHOOSER_REVIEW.md #11, #12): what the Chooser estimates against what the providers billed.

Two ratios, learned per workspace from the usage its agents report (`metadata.last_call`, sent by the Hermes plugin
with the next request):

* **tokenizer**, per vendor: the provider's `prompt_tokens` over the client's own estimate of the same request. Vendors'
  tokenizers count the same text differently, so without it every model is priced as if it used the client's (about
  4 characters a token). Until a vendor has measurements, DEFAULT_TOKENIZER is the prior.
* **reasoning**, per model: the thinking tokens the call actually used over the Chooser's base estimate for it
  (`reasoning.expected_tokens_base` in the decision). Reasoning models differ a lot in how much they think.
* **output**, per complexity: the visible answer tokens billed over the triage's suggested answer length for that call
  (recorded by workload.py, which remembers each session's last prediction until its usage arrives).

Each ratio is a running geometric mean (the newest observation weighs 1/min(n, MAX_N)) and is blended with its prior
by n against PRIOR_N, so a few odd calls move it little. Observations are clamped to a plausible range, and each
workspace learns only from its own agents (one workspace cannot skew another's prices).
"""

import math
import time

from . import db

DEFAULT_TOKENIZER = {"anthropic": 1.15}  # rough priors vs ~4 chars/token; measurement replaces them
TOKENIZER_RANGE = (0.5, 2.0)
REASONING_RANGE = (0.1, 10.0)
OUTPUT_RANGE = (0.05, 20.0)
PRIOR_N = 10      # observations it takes for a measurement to outweigh the prior
MAX_N = 50        # the running mean keeps adapting: the newest call weighs at least 1/MAX_N
MIN_ESTIMATE = 200  # tokens: smaller calls say little about a tokenizer
FIELDS = {"model", "estimated_input_tokens", "prompt_tokens", "output_tokens", "reasoning_tokens",
          "predicted_reasoning_tokens", "reasoning_effort"}


class CalibrationError(ValueError):
    def __init__(self, field, message):
        super().__init__(f"{field}: {message}")
        self.field = field


def parse_last_call(v, field="metadata.last_call"):
    """Validate the usage of the agent's previous call. None when absent."""
    if v is None:
        return None
    if not isinstance(v, dict):
        raise CalibrationError(field, "must be an object")
    for k in v:
        if k not in FIELDS:
            raise CalibrationError(f"{field}.{k}", f"unknown field (expected one of: {', '.join(sorted(FIELDS))})")
    model = v.get("model")
    if not isinstance(model, str) or not 0 < len(model) <= 200:
        raise CalibrationError(f"{field}.model", "must be the model id that served the call")
    out = {"model": model, "reasoning_effort": v.get("reasoning_effort") if isinstance(v.get("reasoning_effort"), str) else None}
    for k in FIELDS - {"model", "reasoning_effort"}:
        x = v.get(k)
        if x is not None and (isinstance(x, bool) or not isinstance(x, (int, float)) or not 0 <= x <= 100_000_000):
            raise CalibrationError(f"{field}.{k}", "must be a number of tokens from 0 to 100000000")
        out[k] = int(x) if x is not None else None
    return out


def vendor_of(model_id):
    return model_id.split("/", 1)[0].lower() if "/" in model_id else None


def base_of(model_id):
    return model_id.split(":", 1)[0]


def observations(obs):
    """[(kind, key, ratio)] the call supports: the tokenizer ratio when the client estimated a call of some size, the
    reasoning ratio when the Chooser had predicted thinking for that model and the provider reported it."""
    out = []
    est, billed = obs.get("estimated_input_tokens"), obs.get("prompt_tokens")
    v = vendor_of(obs["model"])
    if v and est and billed and est >= MIN_ESTIMATE:
        out.append(("tokenizer", v, min(max(billed / est, TOKENIZER_RANGE[0]), TOKENIZER_RANGE[1])))
    pred, used = obs.get("predicted_reasoning_tokens"), obs.get("reasoning_tokens")
    if pred and used is not None and pred >= 64:
        out.append(("reasoning", base_of(obs["model"]), min(max(max(used, 1) / pred, REASONING_RANGE[0]), REASONING_RANGE[1])))
    return out


def _update(old_ratio, n, x):
    w = 1.0 / min(n + 1, MAX_N)
    return math.exp((1 - w) * math.log(old_ratio) + w * math.log(x)) if n else x


def record(c, wsid, kind, key, x, now):
    """Fold one observed ratio `x` into (kind, key) on the open transaction `c`."""
    row = c.execute("SELECT n, ratio FROM chooser_calibration WHERE workspace_id=? AND kind=? AND key=?",
                    (wsid, kind, key)).fetchone()
    n, r = (row["n"], row["ratio"]) if row else (0, 1.0)
    r = _update(r, n, x)
    c.execute("INSERT INTO chooser_calibration (workspace_id, kind, key, n, ratio, updated_at) VALUES (?,?,?,?,?,?) "
              "ON CONFLICT(workspace_id, kind, key) DO UPDATE SET n=excluded.n, ratio=excluded.ratio, "
              "updated_at=excluded.updated_at", (wsid, kind, key[:200], n + 1, r, now))


def observe(wsid, obs, now=None):
    """Fold one call's usage into the workspace's ratios. Returns the observations recorded."""
    if not wsid or not obs:
        return []
    now = time.time() if now is None else now
    done = []
    with db.tx() as c:
        for kind, key, x in observations(obs):
            record(c, wsid, kind, key, x, now)
            done.append((kind, key, round(x, 4)))
    return done


def load(wsid):
    """The workspace's learned ratios: {"tokenizer": {vendor: (ratio, n)}, "reasoning": {model: (ratio, n)},
    "output": {complexity: (ratio, n)}} (output: billed answer length over the triage's suggestion, workload.py)."""
    out = {"tokenizer": {}, "reasoning": {}, "output": {}}
    if not wsid:
        return out
    for row in db.all_("SELECT kind, key, n, ratio FROM chooser_calibration WHERE workspace_id=?", wsid):
        if row["kind"] in out:
            out[row["kind"]][row["key"]] = (row["ratio"], row["n"])
    return out


def _blend(prior, learned):
    if not learned:
        return prior, 0
    ratio, n = learned
    return math.exp((n * math.log(ratio) + PRIOR_N * math.log(prior)) / (n + PRIOR_N)), n


def tokenizer_factor(cal, vendor):
    """(factor, observations): billed tokens per token of the client's estimate, for a vendor."""
    prior = DEFAULT_TOKENIZER.get((vendor or "").lower(), 1.0)
    f, n = _blend(prior, ((cal or {}).get("tokenizer") or {}).get((vendor or "").lower()))
    return round(f, 4), n


def output_factor(cal, complexity):
    """(factor, observations): visible answer tokens billed per token of the triage's suggested length, per complexity."""
    f, n = _blend(1.0, ((cal or {}).get("output") or {}).get(complexity or ""))
    return round(f, 4), n


def reasoning_factor(cal, model_id):
    """(factor, observations): thinking tokens used per token of the Chooser's base estimate, for a model."""
    f, n = _blend(1.0, ((cal or {}).get("reasoning") or {}).get(base_of(model_id or "")))
    return round(f, 4), n
