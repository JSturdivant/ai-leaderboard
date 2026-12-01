"""Hugging Face Open LLM Leaderboard (v2): open-weights models evaluated on one standardised harness
(IFEval, BBH, MATH Lvl 5, GPQA, MuSR, MMLU-Pro; scores normalised so random guessing is 0).

https://huggingface.co/spaces/open-llm-leaderboard/open_llm_leaderboard   data: open-llm-leaderboard/contents
Read through the datasets-server `rows` endpoint (100 rows per call). The leaderboard stopped taking submissions in
2025, so the data changes rarely and the source refreshes weekly.

Rows are matched to purchasable models by their exact Hugging Face repository id (OpenRouter publishes one for
open-weight models), never by name: thousands of fine-tunes and merges share their base model's name.
"""

import concurrent.futures as cf
import time
import urllib.parse

from ..util import fetch_json, log, num

NAME = "hf_openllm"
LABEL = "Hugging Face Open LLM Leaderboard"
URL = "https://huggingface.co/spaces/open-llm-leaderboard/open_llm_leaderboard"
ROWS = "https://datasets-server.huggingface.co/rows"
DATASET = "open-llm-leaderboard/contents"

# metric key -> column
COLUMNS = {
    "hf_openllm": "Average ⬆️",
    "hf_ifeval": "IFEval",
    "hf_mmlu_pro": "MMLU-PRO",
}


def _page(offset):
    q = urllib.parse.urlencode({"dataset": DATASET, "config": "default", "split": "train", "offset": offset, "length": 100})
    return fetch_json(f"{ROWS}?{q}", timeout=60, retries=6, backoff=2.5)


def parse(rows):
    """Dataset rows -> records keyed by `hf_id` (lower-cased repository id)."""
    records = []
    for r in rows:
        repo = (r.get("fullname") or "").strip()
        if not repo or r.get("Flagged"):
            continue
        for metric, col in COLUMNS.items():
            v = num(r.get(col))
            if v is None:
                continue
            records.append({"metric": metric, "hf_id": repo.lower(), "name": repo, "value": round(v, 3),
                            "precision": r.get("Precision"), "official": bool(r.get("Official Providers")),
                            "date": r.get("Submission Date")})
    return records


def fetch(cfg, prev=None):
    first = _page(0)
    total = int(first.get("num_rows_total", 0))
    rows = [x["row"] for x in first.get("rows", [])]
    with cf.ThreadPoolExecutor(3) as pool:
        for page in pool.map(_page, range(100, total, 100)):
            rows.extend(x["row"] for x in page.get("rows", []))
    records = parse(rows)
    log.info("hf_openllm: %d rows, %d records", len(rows), len(records))
    return {"fetched_at": time.time(), "records": records}


def count(raw):
    return len(raw.get("records", []))
