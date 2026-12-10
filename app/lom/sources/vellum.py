"""Vellum LLM Leaderboard: curated index of published model evaluations. vellum.ai/llm-leaderboard now redirects to
llmleaderboard.com ("Rank"), which publishes its data as JSON (see https://llmleaderboard.com/llms.txt).

/api/rank-index   the Agent Index: seven agentic benchmark tracks (screenshot browsing, terminal, tool use, ...),
                  each min-max normalised on frozen anchors and weighted; a model is ranked only with all seven.
Only ranked rows are used, so a partial-coverage model never gets a score here.

Reuse terms (https://llmleaderboard.com/data-license): the compilation and Agent Index scores may be reused for any
purpose, attribution not required; the underlying third-party results keep their own terms.
"""

import time

from ..util import fetch_json, log, num

NAME = "vellum"
LABEL = "Vellum LLM Leaderboard (Agent Index)"
URL = "https://llmleaderboard.com/api/rank-index"


def parse(data):
    records = []
    for r in data.get("scores") or []:
        if r.get("status") != "ranked":
            continue
        v = num(r.get("score"))
        key = (r.get("modelId") or "").strip()
        name = (r.get("model") or "").strip()
        if v is None or not (key or name):
            continue
        records.append({"metric": "vellum_agent_index", "name": key or name,
                        "aliases": [name] if name and key and name.lower() != key.lower() else [],
                        "value": round(v, 3), "rank": r.get("rank"), "date": None, "agent": None})
    return records


def fetch(cfg, prev=None):
    data = fetch_json(URL, timeout=90)
    records = parse(data)
    log.info("vellum: %s, %d ranked models", data.get("version"), len(records))
    published = (data.get("calculatedAt") or "")[:10] or None
    return {"fetched_at": time.time(), "version": data.get("version"), "records": records,
            "published": {"vellum_agent_index": published} if published else {}}


def count(raw):
    return len(raw.get("records", []))
