#!/usr/bin/env python3
"""Replay a Chooser log export through today's Chooser and compare its decisions with the logged ones.

  python3 replay_log.py chooser-log.json                       market from data/latest.json (python3 refresh.py)
  python3 replay_log.py chooser-log.json --market latest.json --blend usage --out replay.json

Each logged call is decided again with the request the agent sent, in log order, with the session memory
(sessionstate.py) fed as the server would: a change of the agent's model pins the session, and the same call sent
again without usage reported marks the logged model as failed. Both picks are priced by today's code on the same
market, so the comparison is decision against decision, not old prices against new ones: the logged pick is priced by
pinning the call to it. The default model is priced warm, as the report's baseline now is.

The workspace's cost basis is not in the log. `--blend usage` derives it from the calls' own token mix (uncached
input, cached input, output), the way a workspace learns it (workload.py); `standard` uses the market's blend; or
give `input:cached:output`.

The replay cannot change history: each call keeps the incumbent, cache and conversation the logged decisions left.
"""

import argparse
import json
import os
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
PREMIUM_INPUT = 2.0    # $/M input: the price class the Daily leak let in (gemini-4-neon $3, claude-fable $5)


def _modes(entries):
    """Mode objects rebuilt from the logged responses (name -> the settings they applied)."""
    from lom import chooser
    out, default = {}, None
    for e in entries:
        m = (e.get("response") or {}).get("mode")
        if not isinstance(m, dict) or not m.get("name") or m["name"] in out:
            continue
        ap = m.get("applied") or {}
        cons_keys = set(chooser.MIN_CAPS + chooser.MAX_FLOORS + chooser.MODE_BOOLS + chooser.UNION_LISTS
                        + chooser.INTERSECT_LISTS) | {"providers"}
        out[m["name"]] = {"name": m["name"], "source": m.get("source"), "is_default": bool(m.get("is_default")),
                          "performance": ap.get("performance") or {}, "tradeoff": ap.get("tradeoff"),
                          "constraints": {k: v for k, v in ap.items() if k in cons_keys},
                          "options": {k: v for k, v in ap.items() if k in chooser.MODE_OPTIONS or k == "max_reasoning_effort"},
                          "default_model": m.get("default_model")}
        if m.get("is_default"):
            default = m["name"]
    return out, default


def usage_blend(entries):
    """{input, cached, output}: the token mix the calls billed (cached input as the agent reported it)."""
    inp = cached = out = 0
    for e in entries:
        meta = (e.get("request") or {}).get("metadata") or {}
        lc = meta.get("last_call") or {}
        if isinstance(lc.get("prompt_tokens"), int):
            p = lc["prompt_tokens"]
            c = min(p, meta.get("cached_tokens") or 0) if (meta.get("seconds_since_last_request") or 1e9) < 300 else 0
            inp, cached, out = inp + p - c, cached + c, out + int(lc.get("output_tokens") or 0)
    total = inp + cached + out
    if not total:
        return None
    return {k: round(v / total, 4) for k, v in (("input", inp), ("cached", cached), ("output", out))}


def _cost(r):
    return ((r or {}).get("cost") or {}).get("expected_request_usd")


def _input_price(r):
    return (((r or {}).get("cost") or {}).get("prices_per_m") or {}).get("input")


def replay(entries, snap, *, ws="ws_replay", progress=None):
    from lom import chooser, sessionstate
    modes, default_mode = _modes(entries)
    rows = []
    for i, e in enumerate(entries):
        body, old = e.get("request"), e.get("response") or {}
        if e.get("status") != 200 or not isinstance(body, dict) or not old.get("model"):
            continue
        try:
            req, ctx = chooser.parse(body, None, modes=modes, default_mode=default_mode)
        except chooser.ChooseError as err:
            rows.append({"id": e["id"], "error": str(err)})
            continue
        sid = ctx.get("session_id")
        fp = sessionstate.fingerprint(body)
        if sid:
            ctx["session_state"] = sessionstate.before(
                ws, sid, default_model=ctx.get("default"), fp=fp, reported_usage=ctx.get("reported_usage", False),
                retry=ctx.get("retry", False), pin=ctx.get("pin_request"), mode_changed=bool(ctx.get("mode_changed")),
                now=e["at"])
        new = chooser.choose(snap, req, ctx)
        if sid:  # the model the agent really called is the logged one: a retry blames it
            sessionstate.after(ws, sid, fp, old["model"], now=e["at"])
        req2, ctx2 = chooser.parse(body, None, modes=modes, default_mode=default_mode)
        ctx2["pin_request"] = old["model"].lower()
        then = chooser.choose(snap, req2, ctx2)       # the logged pick, priced by today's code
        then_ok = bool((then.get("pin") or {}).get("applied"))
        st = ctx.get("session_state") or {}
        rows.append({
            "id": e["id"], "at": e["at"], "session_id": sid, "call_index": e.get("call_index"),
            "old_model": old["model"], "old_decision": old.get("decision"), "new_model": new.get("model"),
            "new_decision": new.get("decision"), "old_usd": _cost(then) if then_ok else None, "new_usd": _cost(new),
            "logged_usd": _cost(old), "default_model": (new.get("default") or {}).get("model"),
            "default_usd": (new.get("default") or {}).get("expected_request_usd"),
            "incumbent_usd": (new.get("incumbent") or {}).get("expected_request_usd"),
            "old_input_price": _input_price(then) if then_ok else _input_price(old), "new_input_price": _input_price(new),
            "cap": ((old.get("mode") or {}).get("applied") or {}).get("max_blended_cost"),
            "old_free": ":free" in str(old["model"]), "new_free": ":free" in str(new.get("model") or ""),
            "pinned": bool((new.get("pin") or {}).get("applied")), "pin_source": (new.get("pin") or {}).get("source"),
            "background": bool(new.get("background")), "retry_of": st.get("retry_of"),
            "avoided": sorted((st.get("avoid") or {})), "old_complexity": (old.get("task") or {}).get("complexity"),
            "new_complexity": (new.get("task") or {}).get("complexity"),
            "old_effort": (old.get("reasoning") or {}).get("effort"), "new_effort": (new.get("reasoning") or {}).get("effort"),
            "reason": new.get("reason"),
        })
        if progress and len(rows) % 100 == 0:
            progress(len(rows))
    return rows


def summarize(rows):
    ok = [r for r in rows if "error" not in r]
    both = [r for r in ok if r["old_usd"] is not None and r["new_usd"] is not None]

    def tot(xs, k):
        return round(sum(x[k] or 0 for x in xs), 4)

    def block(xs):
        b = [x for x in xs if x["old_usd"] is not None and x["new_usd"] is not None]
        d = [x for x in b if x["default_usd"] is not None]
        return {"calls": len(xs), "priced": len(b), "logged_picks_usd": tot(b, "old_usd"), "replayed_picks_usd": tot(b, "new_usd"),
                "default_usd": tot(d, "default_usd"), "vs_default_logged_usd": round(tot(d, "default_usd") - tot(d, "old_usd"), 4),
                "vs_default_replayed_usd": round(tot(d, "default_usd") - tot(d, "new_usd"), 4)}

    retries = [r for r in ok if r["retry_of"]]
    pinned_sessions = {r["session_id"] for r in ok if r["pinned"]}
    return {
        "calls": len(ok), "errors": len(rows) - len(ok), "sessions": len({r["session_id"] for r in ok}),
        "changed_model": sum(1 for r in ok if r["old_model"] != r["new_model"]),
        "switches": {"logged": sum(1 for r in ok if r["old_decision"] == "switch"),
                     "replayed": sum(1 for r in ok if r["new_decision"] == "switch")},
        "cost": block(ok),
        "cost_unpinned": block([r for r in ok if not r["pinned"]]),
        "premium_picks": {"logged": sum(1 for r in ok if (r["old_input_price"] or 0) > PREMIUM_INPUT and r["cap"]),
                          "replayed": sum(1 for r in ok if (r["new_input_price"] or 0) > PREMIUM_INPUT and r["cap"] and not r["pinned"]),
                          "note": f"calls under a mode price limit on a model above ${PREMIUM_INPUT:g}/M input (pins excluded)"},
        "free_picks": {"logged": sum(1 for r in ok if r["old_free"]), "replayed": sum(1 for r in ok if r["new_free"])},
        "pins": {"calls": sum(1 for r in ok if r["pinned"]), "sessions": len(pinned_sessions),
                 "logged_overrides": sum(1 for r in ok if r["pinned"] and r["old_model"] != r["new_model"])},
        "background": {"calls": sum(1 for r in ok if r["background"]), **{k: v for k, v in
                       block([r for r in ok if r["background"]]).items() if k.endswith("picks_usd")}},
        "retries": {"detected": len(retries), "logged_repicked_failed": sum(1 for r in retries if r["old_model"] == r["retry_of"]),
                    "replayed_repicked_failed": sum(1 for r in retries if r["new_model"] == r["retry_of"])},
        "complexity": {k: {c: sum(1 for r in ok if r[k] == c) for c in ("low", "medium", "high")}
                       for k in ("old_complexity", "new_complexity")},
        "effort_high": {"logged": sum(1 for r in ok if r["old_effort"] in ("high", "xhigh")),
                        "replayed": sum(1 for r in ok if r["new_effort"] in ("high", "xhigh"))},
        "priced_both": len(both),
    }


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("export")
    ap.add_argument("--market", default=str(HERE / "data" / "latest.json"))
    ap.add_argument("--blend", default="usage", help="usage | standard | input:cached:output")
    ap.add_argument("--session", help="only this session")
    ap.add_argument("--limit", type=int)
    ap.add_argument("--out", help="write the summary and every row as JSON here")
    a = ap.parse_args(argv)
    tmp = tempfile.TemporaryDirectory()
    os.environ.update(LOM_DB=str(Path(tmp.name) / "replay.db"), LOM_SECRET_KEY=os.environ.get("LOM_SECRET_KEY") or "r" * 40)
    from lom import db, settings
    settings.set_current(settings.load(os.environ))
    db.run("INSERT OR IGNORE INTO workspaces (id, name, created_at) VALUES (?,?,?)", "ws_replay", "replay", time.time())

    data = json.loads(Path(a.export).read_text())
    entries = sorted(data["entries"] if isinstance(data, dict) else data, key=lambda e: (e["at"], e["id"]))
    if a.session:
        entries = [e for e in entries if e.get("session_id") == a.session]
    if a.limit:
        entries = entries[: a.limit]
    snap = json.loads(Path(a.market).read_text())
    if a.blend == "usage":
        blend = usage_blend(entries)
    elif a.blend == "standard":
        blend = None
    else:
        i, c, o = (float(x) for x in a.blend.split(":"))
        blend = {"input": i, "cached": c, "output": o}
    if blend:
        snap = {**snap, "config": {**snap["config"], "blend": blend}}
    t0 = time.time()
    rows = replay(entries, snap, progress=lambda n: print(f"  {n} calls ({time.time() - t0:.0f} s)", file=sys.stderr))
    summary = {"export": a.export, "market_generated_at": snap.get("generated_at"), "blend": snap["config"]["blend"],
               **summarize(rows)}
    print(json.dumps(summary, indent=2))
    if a.out:
        Path(a.out).write_text(json.dumps({"summary": summary, "rows": rows}, indent=1))
    tmp.cleanup()


if __name__ == "__main__":
    main()
