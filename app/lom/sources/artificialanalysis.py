"""Artificial Analysis Data API (free tier), read directly rather than through OpenRouter's republication.

https://artificialanalysis.ai/data-api/docs     GET /api/v2/language/models/free   (header x-api-key)

Carries the AA Intelligence / Coding / Agentic indices for every model AA has evaluated (OpenRouter only republishes
them for some), plus AA's own measured throughput and time to first token, which feed the latency signal when
OpenRouter has no measured endpoint data. The free key allows 100 requests a day, so the source refreshes every
12 h by default and reads a handful of pages each time.

Needs ARTIFICIALANALYSIS_API_KEY (or AA_API_KEY). Without one the source is skipped (no request is made) and the AA
indices keep coming from OpenRouter's catalogue. Attribution: "Artificial Analysis" (https://artificialanalysis.ai).
"""

import os
import time
import urllib.parse

from ..util import fetch_json, log, num

NAME = "aa"
LABEL = "Artificial Analysis"
URL = "https://artificialanalysis.ai/api/v2/language/models/free"
MAX_PAGES = 25

# metric key -> evaluations field
INDICES = {
    "aa_intelligence": "artificial_analysis_intelligence_index",
    "aa_coding": "artificial_analysis_coding_index",
    "aa_agentic": "artificial_analysis_agentic_index",
}


def api_key(env=None):
    e = os.environ if env is None else env
    return (e.get("ARTIFICIALANALYSIS_API_KEY") or e.get("AA_API_KEY") or "").strip()


def _perf(m):
    """(tokens/s, ttft seconds) from performance_v3, else the deprecated median `performance` block."""
    v3 = m.get("performance_v3") or {}
    old = m.get("performance") or {}
    tps = num(v3.get("mean_output_tokens_per_second")) or num(old.get("median_output_tokens_per_second"))
    ttft = num(v3.get("mean_time_to_first_token_seconds")) or num(old.get("median_time_to_first_token_seconds"))
    return tps, ttft


def parse(models):
    """API model objects -> (records, perf). Records are name-matched like Arena/Epoch rows."""
    records, perf = [], []
    for m in models:
        slug_ = (m.get("slug") or "").strip()
        name = (m.get("name") or "").strip()
        if not slug_ and not name:
            continue
        ev = m.get("evaluations") or {}
        names = [slug_ or name] + ([name] if name and slug_ and name.lower() != slug_.lower() else [])
        for metric, field in INDICES.items():
            v = num(ev.get(field))
            if v is None:
                continue
            records.append({"metric": metric, "name": names[0], "aliases": names[1:], "value": v,
                            "date": m.get("release_date"), "agent": None})
        tps, ttft = _perf(m)
        if tps or ttft:
            perf.append({"name": names[0], "aliases": names[1:], "tokens_per_s": tps, "ttft_s": ttft})
    return records, perf


def fetch(cfg, prev=None, env=None):
    key = api_key(env)
    if not key:
        return {"fetched_at": time.time(), "records": [], "perf": [],
                "note": "skipped: set ARTIFICIALANALYSIS_API_KEY (free at artificialanalysis.ai) to read AA directly; "
                        "AA indices still arrive via OpenRouter"}
    models, page = [], 1
    while page <= MAX_PAGES:
        data = fetch_json(f"{URL}?{urllib.parse.urlencode({'page': page})}", headers={"x-api-key": key},
                          timeout=60, retries=2)
        models.extend(data.get("data") or [])
        pag = data.get("pagination") or {}
        if not pag.get("has_more"):
            break
        page += 1
    records, perf = parse(models)
    log.info("aa: %d models, %d index values, %d with performance", len(models), len(records), len(perf))
    return {"fetched_at": time.time(), "records": records, "perf": perf}


def count(raw):
    return len(raw.get("records", []))
