"""BenchLM: meta-aggregator of published benchmark results (model cards, benchmark leaderboards, independent
evaluators), with each result's provenance tracked.

https://benchlm.ai/data/models.json   (documented in https://benchlm.ai/llms.txt)

Only BenchLM's *verified* scores are used (`verifiedDisplayScore`, `verifiedDisplayCategoryScores`): the score
recomputed from substantiated, independently run results, without self-reported or generated rows. Records keep the
evidence status and how many of the model's benchmarks are verified versus generated.

Licence: CC BY-NC 4.0, credit "Data from BenchLM.ai". Commercial use requires a licence from BenchLM
(https://benchlm.ai/contact); disable the source under `refresh.disabled_sources` until one is in place.
"""

import time

from ..util import fetch_json, log, num

NAME = "benchlm"
LABEL = "BenchLM (verified scores)"
URL = "https://benchlm.ai/data/models.json"

# metric key -> verifiedDisplayCategoryScores field
CATEGORIES = {
    "benchlm_coding": "coding",
    "benchlm_agentic": "agentic",
    "benchlm_reasoning": "reasoning",
    "benchlm_math": "math",
    "benchlm_knowledge": "knowledge",
    "benchlm_multimodal": "multimodalGrounded",
    "benchlm_if": "instructionFollowing",
}


def parse(items):
    records = []
    for m in items:
        name = (m.get("model") or "").strip()
        key = (m.get("slug") or m.get("canonicalModelKey") or "").strip()
        if not (name or key):
            continue
        s = m.get("scores") or {}
        cov = m.get("coverage") or {}
        common = {"name": key or name, "aliases": [name] if name and key and name.lower() != key.lower() else [],
                  "date": m.get("releaseDate"), "evidence": m.get("evidenceStatus"),
                  "verified_benchmarks": cov.get("verifiedBenchmarkCount"), "generated_benchmarks": cov.get("generatedBenchmarkCount"),
                  "agent": None}
        overall = num(s.get("verifiedDisplayScore"))
        if overall is not None:
            records.append({"metric": "benchlm_verified", "value": overall, **common})
        cats = s.get("verifiedDisplayCategoryScores") or {}
        for metric, field in CATEGORIES.items():
            v = num(cats.get(field))
            if v is not None:
                records.append({"metric": metric, "value": v, **common})
    return records


def fetch(cfg, prev=None):
    data = fetch_json(URL, timeout=120)
    items = data.get("items") or []
    records = parse(items)
    log.info("benchlm: %d models, %d verified scores (data %s)", len(items), len(records), data.get("generatedAt"))
    return {"fetched_at": time.time(), "generated_at": data.get("generatedAt"), "license": data.get("license"),
            "records": records}


def count(raw):
    return len(raw.get("records", []))
