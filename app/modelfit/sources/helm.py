"""Stanford CRFM HELM: academic evaluation suites with fully published methodology, prompts and per-instance outputs.

Two leaderboards are read from HELM's public release bucket (the same files crfm.stanford.edu/helm renders):
  capabilities   mean of MMLU-Pro, GPQA, IFEval, WildBench and Omni-MATH
  safety         mean of HarmBench, SimpleSafetyTests, BBQ (social bias), Anthropic Red Team and XSTest; plus BBQ alone
The newest release of each is found by listing the bucket; `schema.json` maps display names to HELM model ids
(e.g. 'anthropic/claude-3-5-haiku-20241022'), which are what gets matched. Credit "Stanford CRFM HELM".
"""

import re
import time
import urllib.parse

from ..names import suffix_mode_label
from ..util import fetch_json, log, num

NAME = "helm"
LABEL = "Stanford HELM"
URL = "https://crfm.stanford.edu/helm/"
BUCKET = "crfm-helm-public"
LIST = "https://storage.googleapis.com/storage/v1/b/" + BUCKET + "/o"
FILES = "https://storage.googleapis.com/" + BUCKET

# leaderboard -> (group file, {metric: header column})
BOARDS = {
    "capabilities": ("core_scenarios", {"helm_capabilities": "Mean score"}),
    "safety": ("safety_scenarios", {"helm_safety": "Mean score", "helm_bbq": "BBQ - BBQ accuracy"}),
}


def _version_key(v):
    return tuple(int(x) for x in re.findall(r"\d+", v))


def latest_release(board):
    q = urllib.parse.urlencode({"prefix": f"{board}/benchmark_output/releases/", "delimiter": "/"})
    prefixes = fetch_json(f"{LIST}?{q}", timeout=60).get("prefixes") or []
    versions = [p.rstrip("/").rsplit("/", 1)[-1] for p in prefixes]
    versions = [v for v in versions if re.fullmatch(r"v\d+(\.\d+)*", v)]
    if not versions:
        raise ValueError(f"no HELM {board} releases found")
    return max(versions, key=_version_key)


def parse(tables, schema, columns, release):
    """The 'Accuracy' table of a HELM group file -> records named by HELM model id."""
    ids = {m.get("display_name"): m.get("name") for m in (schema or {}).get("models") or []}
    dates = {m.get("name"): m.get("release_date") for m in (schema or {}).get("models") or []}
    table = next((t for t in tables or [] if t.get("title") == "Accuracy"), None)
    if not table:
        return []
    header = [h.get("value") for h in table.get("header") or []]
    cols = {metric: header.index(col) for metric, col in columns.items() if col in header}
    records = []
    for row in table.get("rows") or []:
        display = (row[0] or {}).get("value") if row else None
        mid = ids.get(display) or display
        if not mid:
            continue
        for metric, i in cols.items():
            v = num((row[i] or {}).get("value")) if i < len(row) else None
            if v is None:
                continue
            records.append({"metric": metric, "name": suffix_mode_label(mid), "display": display, "value": round(v * 100, 2),
                            "date": dates.get(mid), "release": release, "agent": None})
    return records


def fetch(cfg, prev=None):
    records, published = [], {}
    for board, (group, columns) in BOARDS.items():
        rel = latest_release(board)
        base = f"{FILES}/{board}/benchmark_output/releases/{rel}"
        schema = fetch_json(f"{base}/schema.json", timeout=90)
        tables = fetch_json(f"{base}/groups/{group}.json", timeout=120)
        summary = fetch_json(f"{base}/summary.json", timeout=60)
        got = parse(tables, schema, columns, rel)
        records.extend(got)
        for metric in columns:
            published[metric] = summary.get("date")
        log.info("helm: %s %s, %d records", board, rel, len(got))
    return {"fetched_at": time.time(), "records": records, "published": published}


def count(raw):
    return len(raw.get("records", []))
