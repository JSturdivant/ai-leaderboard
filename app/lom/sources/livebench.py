"""LiveBench 2.0: contamination-limited, long-horizon benchmark. Tasks are refreshed each release; models do real
work (bug fixes, apps, browsing, data analysis, research reports) and the result is graded, against ground truth
where one exists (research reports are graded against a rubric).

livebench.ai is a static site. Its bundle lists the 2.0 release ids ("20261106"); each release publishes
  data/<release>/table.csv          one row per model, one column per suite (0-100)
  data/<release>/categories.json    {suite: [column]} plus `_overall_weights` ({suite: weight}, default 1)
The overall score follows the site: the weighted mean of the suites a model has.
Credit "LiveBench" (https://livebench.ai).
"""

import csv
import io
import json
import re
import statistics
import time

from ..names import suffix_mode_label
from ..util import fetch as http_get, log, num

NAME = "livebench"
LABEL = "LiveBench"
URL = "https://livebench.ai/"

# LiveBench suite -> metric key
SUITE_METRICS = {
    "long agentic": "livebench_long_agentic",
    "browser": "livebench_browser",
    "coding": "livebench_coding",
    "design": "livebench_design",
    "reasoning": "livebench_reasoning",
    "research": "livebench_research",
    "data analysis": "livebench_data_analysis",
}
_BUNDLE = re.compile(r'src="\.?/?(static/js/main\.[0-9a-f]+\.js)"')
_RELEASES = re.compile(r'\[((?:"\d{8}",?){1,60})\]')


def latest_release(bundle_js):
    """Newest 2.0 release id listed in the site's bundle (arrays of 'YYYYMMDD' strings)."""
    ids = set()
    for group in _RELEASES.findall(bundle_js):
        ids.update(re.findall(r"\d{8}", group))
    ids = {i for i in ids if i.startswith("20")}
    if not ids:
        raise ValueError("no LiveBench release ids found in the site bundle")
    return max(ids)


def parse(table_csv, categories, release):
    """CSV text + categories JSON -> records (one per suite, plus the weighted overall)."""
    cats = dict(categories or {})
    weights = {k: w for k, w in (cats.pop("_overall_weights", None) or {}).items() if num(w) and num(w) > 0}
    suites = {}
    for suite, cols in cats.items():
        if isinstance(cols, list) and cols:
            suites[suite] = (SUITE_METRICS.get(suite.strip().lower()), cols)
    date = f"{release[:4]}-{release[4:6]}-{release[6:8]}"
    records = []
    for row in csv.DictReader(io.StringIO(table_csv)):
        raw_name = (row.get("model") or "").strip()
        if not raw_name:
            continue
        label = suffix_mode_label(raw_name)
        scores = {}
        for suite, (metric, cols) in suites.items():
            vals = [num(row.get(c)) for c in cols]
            if all(v is not None for v in vals):
                scores[suite] = statistics.fmean(vals)
                if metric:
                    records.append({"metric": metric, "name": label, "value": round(scores[suite], 3), "date": date, "agent": None})
        if scores:
            tw = sum(float(weights.get(s, 1)) for s in scores)
            overall = sum(v * float(weights.get(s, 1)) for s, v in scores.items()) / tw
            records.append({"metric": "livebench_global", "name": label, "value": round(overall, 3), "date": date,
                            "agent": None, "suites": len(scores), "of": len(suites)})
    return records


def fetch(cfg, prev=None):
    index = http_get(URL, timeout=60).decode("utf-8", "replace")
    m = _BUNDLE.search(index)
    if not m:
        raise ValueError("LiveBench bundle not found in index.html")
    release = latest_release(http_get(URL + m.group(1), timeout=60).decode("utf-8", "replace"))
    base = f"{URL}data/{release}"
    table = http_get(f"{base}/table.csv", timeout=60).decode("utf-8-sig")
    categories = json.loads(http_get(f"{base}/categories.json", timeout=60).decode("utf-8"))
    records = parse(table, categories, release)
    log.info("livebench: release %s, %d records", release, len(records))
    date = f"{release[:4]}-{release[4:6]}-{release[6:8]}"
    return {"fetched_at": time.time(), "release": release, "records": records,
            "published": {r["metric"]: date for r in records}}


def count(raw):
    return len(raw.get("records", []))
