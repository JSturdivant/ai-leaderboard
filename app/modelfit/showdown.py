"""Showdown: standard prompts given to many models, with every model's result shown side by side.

Artifacts live on disk in SHOWDOWN_DIR (default app/showdown/, override with MODELFIT_SHOWDOWN_DIR), filled by a
separate agent. Layout, documented for that agent in app/showdown/README.md:

  prompts/<prompt-id>/prompt.json            {"title", "kind": "text"|"html", "order", "summary"?, "reference"?,
                                              "max_cost_usd"?}
  prompts/<prompt-id>/prompt.md              the exact prompt text sent to every model
  prompts/<prompt-id>/results/<result-id>/meta.json   {"model", "label", "vendor"?, "generated_at"?, "usage"?,
                                                       "latency"?, "cost_usd"?, ...}
  prompts/<prompt-id>/results/<result-id>/output.md | output.txt | index.html

Text results render inline. index.html results are untrusted, model-written web apps: they are served from
/league/showdown/run/<prompt>/<result>/ under a sandbox CSP (opaque origin, no network, no cookies) and shown in a
sandboxed iframe that loads only when the viewer clicks Run.

`python3 -m modelfit.showdown` checks the folder and lists every problem.
"""

import json
import math
import os
import random
import re
import sys
from html import escape as esc
from pathlib import Path

from modelfit import ROOT, mdtext
from modelfit.league import SHOWDOWN, shell

SHOWDOWN_DIR = Path(os.environ.get("MODELFIT_SHOWDOWN_DIR") or ROOT / "showdown")
ID_RX = re.compile(r"^[a-z0-9][a-z0-9._-]{0,95}$")
KINDS = ("text", "html", "image")
LOGO_PROMPT = "ascii-league-of-models-logo"  # featured at the top of the page instead of listed with the rest
KIND_LABEL = {"text": "Writing", "html": "Web app", "image": "Image"}
TEXT_FILES = ("output.md", "output.txt")
APP_FILE = "index.html"
IMAGE_FILES = {"output.png": "image/png", "output.jpg": "image/jpeg", "output.jpeg": "image/jpeg", "output.webp": "image/webp"}
MAX_IMAGE = 10_000_000      # bytes of an image result served
MAX_TEXT = 200_000          # bytes of a text result rendered inline
MAX_APP = 5_000_000         # bytes of a web-app result served

# Model-written apps run in an opaque origin: no network, no cookies, no storage, no top navigation.
APP_CSP = ("default-src 'none'; script-src 'unsafe-inline' 'unsafe-eval' blob:; style-src 'unsafe-inline'; "
           "img-src data: blob:; media-src data: blob:; font-src data:; worker-src blob:; connect-src 'none'; "
           "frame-ancestors 'self'; base-uri 'none'; form-action 'none'; sandbox allow-scripts allow-pointer-lock")
IFRAME_SANDBOX = "allow-scripts allow-pointer-lock"
# An opaque origin makes localStorage/sessionStorage throw; apps that keep a high score would crash. Give them an
# in-memory stand-in instead (it lasts for the page view).
STORAGE_SHIM = ("<script>(function(){function mk(){var m={};return{getItem:function(k){k=String(k);return Object.prototype.hasOwnProperty.call(m,k)?m[k]:null},"
                "setItem:function(k,v){m[String(k)]=String(v)},removeItem:function(k){delete m[String(k)]},clear:function(){m={}},"
                "key:function(i){return Object.keys(m)[i]||null},get length(){return Object.keys(m).length}}}"
                "['localStorage','sessionStorage'].forEach(function(n){try{window[n].getItem('_')}catch(e){try{Object.defineProperty(window,n,{value:mk(),configurable:true})}catch(_){}}})})();</script>")


# Games need the arrow keys, Space and friends, but the browser also uses them to scroll, and a frame that cannot
# scroll hands the scroll to the page around it. This capture-phase listener cancels only that default (it never stops
# the event, so the game's own handlers still run). Typing in fields and browser shortcuts are left alone.
# Touchscreen input is not allowed in games: touch events and touch-type pointer events are swallowed before any game
# code sees them (and touch-action: none stops the browser panning or zooming from touches either).
KEY_GUARD = ("<script>(function(){var K={ArrowUp:1,ArrowDown:1,ArrowLeft:1,ArrowRight:1,' ':1,Spacebar:1,PageUp:1,PageDown:1,Home:1,End:1};"
             "function typing(t){return t&&(t.isContentEditable||/^(INPUT|TEXTAREA|SELECT)$/.test(t.tagName))}"
             "addEventListener('keydown',function(e){if(K[e.key]&&!e.ctrlKey&&!e.metaKey&&!e.altKey&&!typing(e.target))e.preventDefault()},true);"
             "['touchstart','touchmove','touchend','touchcancel'].forEach(function(t){addEventListener(t,function(e){e.preventDefault();e.stopImmediatePropagation()},{capture:true,passive:false})});"
             "['pointerdown','pointermove','pointerup','pointercancel','pointerover','pointerout','pointerenter','pointerleave','gotpointercapture','lostpointercapture'].forEach(function(t){addEventListener(t,function(e){if(e.pointerType==='touch'){e.preventDefault();e.stopImmediatePropagation()}},true)});"
             "var s=document.createElement('style');s.textContent='html,body,canvas{overscroll-behavior:none;touch-action:none}';"
             "(document.head||document.documentElement).appendChild(s)})();</script>")


# ── run stats: tokens, speed, latency, cost ────────────────────────────────────────────
USAGE_KEYS = ("input_tokens", "output_tokens", "reasoning_tokens")
LATENCY_KEYS = ("ttft_s", "total_s", "tokens_per_s")


def _num(v):
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0 else None


def stats(meta):
    """The run's numbers from meta.json, cleaned: {"input_tokens", "output_tokens", "reasoning_tokens", "ttft_s",
    "total_s", "tokens_per_s", "cost_usd"}, each a number or None. tokens_per_s is derived from output tokens over
    generation time (total minus time to first token) when the file does not give it."""
    usage = meta.get("usage") if isinstance(meta.get("usage"), dict) else {}
    lat = meta.get("latency") if isinstance(meta.get("latency"), dict) else {}
    out = {k: _num(usage.get(k)) for k in USAGE_KEYS}
    out.update({k: _num(lat.get(k)) for k in LATENCY_KEYS})
    out["cost_usd"] = _num(meta.get("cost_usd"))
    if out["tokens_per_s"] is None and out["output_tokens"] and out["total_s"]:
        gen = out["total_s"] - (out["ttft_s"] or 0)
        out["tokens_per_s"] = round(out["output_tokens"] / (gen if gen > 0 else out["total_s"]), 1)
    return out


def stats_problems(meta):
    probs = []
    for key, keys in (("usage", USAGE_KEYS), ("latency", LATENCY_KEYS)):
        v = meta.get(key)
        if v is None:
            continue
        if not isinstance(v, dict):
            probs.append(f'"{key}" must be an object')
            continue
        probs += [f'"{key}.{k}" must be a non-negative number' for k in keys if k in v and _num(v[k]) is None]
    if "cost_usd" in meta and _num(meta["cost_usd"]) is None:
        probs.append('"cost_usd" must be a non-negative number')
    return probs


# ── loading ─────────────────────────────────────────────────────────────────────────────
def _json(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _read(path, limit):
    try:
        with open(path, "rb") as f:
            return f.read(limit).decode("utf-8", "replace")
    except OSError:
        return None


def _release_key(value):
    """Sort key that puts the newest model release first; results with no release date go last."""
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})$", str(value or ""))
    return (-int(m.group(1)), -int(m.group(2)), -int(m.group(3))) if m else (1e9, 0, 0)


def _result(rdir):
    meta = _json(rdir / "meta.json")
    if meta is None or not ID_RX.match(rdir.name):
        return None
    img = next((f for f in IMAGE_FILES if (rdir / f).is_file()), None)
    if (rdir / APP_FILE).is_file():
        kind, file = "html", APP_FILE
    elif img:
        kind, file = "image", img
    else:
        file = next((f for f in TEXT_FILES if (rdir / f).is_file()), None)
        if not file:
            return None
        kind = "text"
    label = str(meta.get("label") or meta.get("model") or rdir.name)
    return {"id": rdir.name, "kind": kind, "file": file, "label": label, "model": str(meta.get("model") or ""),
            "vendor": str(meta.get("vendor") or ""), "generated_at": str(meta.get("generated_at") or ""),
            "released_at": str(meta.get("released_at") or ""),
            "order": meta.get("order") if isinstance(meta.get("order"), (int, float)) else 1e9, "notes": str(meta.get("notes") or ""),
            "stats": stats(meta),
            "path": rdir / file}


def _models(meta):
    """The prompt's own model list ("models" in prompt.json), or None when it runs on the standard set."""
    m = meta.get("models")
    return [str(x) for x in m] if isinstance(m, list) and m and all(isinstance(x, str) and x for x in m) else None


def load(base=None):
    """Every valid prompt with its results, in display order. Invalid entries are skipped (see check())."""
    root = (base or SHOWDOWN_DIR) / "prompts"
    out = []
    try:
        dirs = sorted(d for d in root.iterdir() if d.is_dir())
    except OSError:
        return out
    for d in dirs:
        meta = _json(d / "prompt.json")
        text = _read(d / "prompt.md", MAX_TEXT)
        if meta is None or text is None or not ID_RX.match(d.name):
            continue
        results = []
        try:
            rdirs = sorted(r for r in (d / "results").iterdir() if r.is_dir())
        except OSError:
            rdirs = []
        for r in rdirs:
            res = _result(r)
            if res:
                results.append(res)
        results.sort(key=lambda r: (r["order"], _release_key(r["released_at"]), r["label"].lower()))
        kind = meta.get("kind") if meta.get("kind") in KINDS else "text"
        out.append({"id": d.name, "title": str(meta.get("title") or d.name), "kind": kind, "summary": str(meta.get("summary") or ""), "reference": str(meta.get("reference") or "").strip(),
                    "max_cost_usd": _num(meta.get("max_cost_usd")), "models": _models(meta),
                    "order": meta.get("order") if isinstance(meta.get("order"), (int, float)) else 1e9, "prompt": text.strip(),
                    "results": results})
    out.sort(key=lambda p: (p["order"], p["title"].lower()))
    return out


def find(prompt_id, result_id, base=None):
    """The result dict for one prompt/result pair, or None. Ids are validated, so no path can escape the folder."""
    if not (ID_RX.match(prompt_id or "") and ID_RX.match(result_id or "")):
        return None
    rdir = (base or SHOWDOWN_DIR) / "prompts" / prompt_id / "results" / result_id
    return _result(rdir) if rdir.is_dir() else None


def check(base=None):
    """Human-readable problems with the folder (empty list = all good)."""
    root = (base or SHOWDOWN_DIR) / "prompts"
    problems = []
    if not root.is_dir():
        return [f"{root} does not exist"]
    for d in sorted(p for p in root.iterdir() if p.is_dir()):
        where = f"prompts/{d.name}"
        if not ID_RX.match(d.name):
            problems.append(f"{where}: folder name must match {ID_RX.pattern}")
        meta = _json(d / "prompt.json")
        if meta is None:
            problems.append(f"{where}/prompt.json: missing or not a JSON object")
        elif meta.get("kind") not in KINDS:
            problems.append(f"{where}/prompt.json: kind must be one of {KINDS}")
        cap = None
        if meta is not None and "max_cost_usd" in meta:
            cap = _num(meta["max_cost_usd"])
            if cap is None:
                problems.append(f'{where}/prompt.json: "max_cost_usd" must be a non-negative number')
        models = None
        if meta is not None and "models" in meta:
            models = _models(meta)
            if models is None:
                problems.append(f'{where}/prompt.json: "models" must be a non-empty list of model ids')
        if not (d / "prompt.md").is_file():
            problems.append(f"{where}/prompt.md: missing")
        rroot = d / "results"
        for r in sorted(p for p in rroot.iterdir() if p.is_dir()) if rroot.is_dir() else []:
            rw = f"{where}/results/{r.name}"
            if not ID_RX.match(r.name):
                problems.append(f"{rw}: folder name must match {ID_RX.pattern}")
            rm = _json(r / "meta.json")
            if rm is None:
                problems.append(f"{rw}/meta.json: missing or not a JSON object")
            else:
                if not rm.get("model"):
                    problems.append(f"{rw}/meta.json: \"model\" is required")
                elif models and rm["model"] not in models:
                    problems.append(f'{rw}/meta.json: model {rm["model"]} is not in the prompt\'s "models" list')
                problems += [f"{rw}/meta.json: {p}" for p in stats_problems(rm)]
                if cap is not None:
                    spent = _num(rm.get("cost_usd"))
                    if spent is None:
                        problems.append(f'{rw}/meta.json: "cost_usd" is required because this prompt has a cost cap')
                    elif spent > cap:
                        problems.append(f"{rw}/meta.json: cost_usd {spent} is over the prompt's cap of {cap}")
            files = [f for f in (APP_FILE,) + TEXT_FILES + tuple(IMAGE_FILES) if (r / f).is_file()]
            if not files:
                problems.append(f"{rw}: needs one of {APP_FILE}, {', '.join(TEXT_FILES + tuple(IMAGE_FILES))}")
            elif len(files) > 1:
                problems.append(f"{rw}: has {', '.join(files)}; keep exactly one output file")
            if (r / APP_FILE).is_file() and (r / APP_FILE).stat().st_size > MAX_APP:
                problems.append(f"{rw}/{APP_FILE}: larger than {MAX_APP // 1_000_000} MB")
            for f in IMAGE_FILES:
                if (r / f).is_file() and (r / f).stat().st_size > MAX_IMAGE:
                    problems.append(f"{rw}/{f}: larger than {MAX_IMAGE // 1_000_000} MB")
    return problems


# ── serving apps ────────────────────────────────────────────────────────────────────────
def app_html(res):
    """The app's bytes with the storage shim and key guard injected at the top of <head> (doctype stays first)."""
    html = _read(res["path"], MAX_APP) or ""
    m = re.search(r"<head\b[^>]*>", html, re.I) or re.search(r"<html\b[^>]*>", html, re.I) or re.search(r"<!doctype[^>]*>", html, re.I)
    i = m.end() if m else 0
    return (html[:i] + STORAGE_SHIM + KEY_GUARD + html[i:]).encode("utf-8")


def image_bytes(res):
    """(bytes, content type) of an image result, or None if it is too large to serve."""
    if res["path"].stat().st_size > MAX_IMAGE:
        return None
    return res["path"].read_bytes(), IMAGE_FILES[res["file"]]


def image_url(p_id, r):
    return f"{SHOWDOWN}/image/{p_id}/{r['id']}"


def source_text(res):
    return (_read(res["path"], MAX_APP) or "").encode("utf-8")


# ── pages ───────────────────────────────────────────────────────────────────────────────
def _text(s):
    """A model's reply as safe HTML: Markdown subset plus LaTeX math (see mdtext.py; math.js typesets the formulas)."""
    return mdtext.render(s)


def _count(n):
    return f"{n / 1e6:.2f}M" if n >= 1e6 else f"{n / 1e3:.1f}k" if n >= 10_000 else f"{n:,.0f}"


def _secs(s):
    return f"{s * 1000:.0f} ms" if s < 1 else f"{s:.1f} s" if s < 120 else f"{s / 60:.1f} min"


def _cost(c):
    return "$0" if c == 0 else f"${c:.5f}" if c < 0.001 else f"${c:.4f}" if c < 0.1 else f"${c:.3f}" if c < 10 else f"${c:,.2f}"


def _cap(c):
    return f"${c:,.0f}" if c == int(c) else f"${c:,.2f}"


def _stats_bar(st):
    """The footer under each result: tokens, speed, latency, cost (whatever the run recorded)."""
    items = []
    if st["input_tokens"] is not None or st["output_tokens"] is not None:
        tok = " · ".join(x for x in (f"{_count(st['input_tokens'])} in" if st["input_tokens"] is not None else "",
                                     f"{_count(st['output_tokens'])} out" if st["output_tokens"] is not None else "") if x)
        if st["reasoning_tokens"]:
            tok += f" ({_count(st['reasoning_tokens'])} reasoning)"
        items.append(("Tokens", tok))
    if st["tokens_per_s"] is not None:
        items.append(("Speed", f"{st['tokens_per_s']:,.0f} tok/s"))
    if st["ttft_s"] is not None:
        items.append(("First token", _secs(st["ttft_s"])))
    if st["total_s"] is not None:
        items.append(("Total time", _secs(st["total_s"])))
    if st["cost_usd"] is not None:
        items.append(("Cost", _cost(st["cost_usd"])))
    if not items:
        return '<div class="slide-stats empty">Run stats not recorded</div>'
    return '<dl class="slide-stats">' + "".join(f"<div><dt>{k}</dt><dd>{esc(v)}</dd></div>" for k, v in items) + "</dl>"


def _slide(p, r, i, n):
    sub = " · ".join(esc(x) for x in (r["vendor"], r["generated_at"][:10]) if x)
    head = (f'<div class="slide-head"><div><b>{esc(r["label"])}</b>{f"<span>{sub}</span>" if sub else ""}</div>'
            f'<span class="slide-count">{i} / {n}</span></div>')
    if r["kind"] == "text":
        body = f'<div class="slide-text md">{_text(_read(r["path"], MAX_TEXT) or "")}</div>'
    elif r["kind"] == "image":
        body = f'<div class="slide-image"><img src="{esc(image_url(p["id"], r))}" alt="{esc(p["title"])}, by {esc(r["label"])}" loading="lazy"></div>'
    else:
        run = f"{SHOWDOWN}/run/{p['id']}/{r['id']}/"
        body = (f'<div class="slide-app" data-src="{esc(run)}" data-sandbox="{IFRAME_SANDBOX}" data-title="{esc(r["label"])}">'
                f'<button class="btn btn-primary" type="button" data-run>Run {esc(r["label"])}\'s app</button>'
                f'<p class="muted">Runs sandboxed: no network, no cookies. Click inside it to give it the keyboard.</p></div>'
                f'<div class="slide-links"><a href="{esc(run)}" target="_blank" rel="noopener">Open full screen</a>'
                f'<a href="{SHOWDOWN}/source/{esc(p["id"])}/{esc(r["id"])}" target="_blank" rel="noopener">View source</a></div>')
    notes = f'<p class="slide-notes">{esc(r["notes"])}</p>' if r["notes"] else ""
    return (f'<div class="slide" role="group" aria-roledescription="slide" aria-label="{i} of {n}: {esc(r["label"])}">'
            f'{head}{body}{notes}{_stats_bar(r["stats"])}</div>')


# ── model picker: a chip per model, with Cost ($ to $$$$$) and Total time (stopwatch ring) beneath it ──────────
def cost_levels(costs):
    """1-5 dollar signs per cost, relative to the other models on the same prompt (None where unknown). Costs often
    differ by orders of magnitude, so the scale is logarithmic between the cheapest and the dearest run."""
    paid = [c for c in costs if c]  # a free ($0) run is simply the cheapest, and stays out of the log range
    if not paid:
        return [None if c is None else 1 for c in costs]
    lo, hi = math.log(min(paid)), math.log(max(paid))
    return [None if c is None else 1 if not c or hi - lo < 1e-12 else 1 + round(4 * (math.log(c) - lo) / (hi - lo)) for c in costs]


def time_fractions(times):
    """Each run's total time as a share of the slowest run on the same prompt (None where unknown)."""
    hi = max((t for t in times if t is not None), default=0)
    return [None if t is None else (t / hi if hi > 0 else 1.0) for t in times]


def _dollars(level, cost, label, i):
    if level is None:
        return f'<button type="button" class="sd-ind sd-cost na" data-go="{i}" tabindex="-1" aria-label="Cost for {esc(label)}: not recorded">—</button>'
    tip = f"Cost {_cost(cost)}: a stack of {level} of 5, relative to the other models on this prompt"
    return (f'<button type="button" class="sd-ind sd-cost" data-go="{i}" tabindex="-1" title="{esc(tip)}" aria-label="{esc(label)}: {esc(tip)}">'
            f'{_bill_stack(level)}<span>{esc(_cost(cost))}</span></button>')


def _bill_stack(level):
    """A stack of `level` (1-5) dollar bills, bottom-aligned in a box tall enough for five, so taller = dearer."""
    bills = []
    for k in range(level):
        y = 34 - 6 * (k + 1)
        x = 4 + (1.2 if k % 2 else -0.6)  # a slightly uneven stack
        bills.append(f'<g transform="translate({x:.1f} {y})"><rect class="bill" width="28" height="5.2" rx="1"/>'
                     f'<rect class="bill-band" x="2" y="1.1" width="24" height="3" rx=".6"/>'
                     f'<ellipse class="bill-seal" cx="14" cy="2.6" rx="3.2" ry="1.6"/></g>')
    return f'<svg viewBox="0 0 36 36" aria-hidden="true" focusable="false"><line class="bill-floor" x1="2" y1="34.6" x2="34" y2="34.6"/>{"".join(bills)}</svg>'


def _stopwatch(frac, secs, label, i):
    if frac is None:
        return f'<button type="button" class="sd-ind sd-time na" data-go="{i}" tabindex="-1" aria-label="Total time for {esc(label)}: not recorded">—</button>'
    circ = 2 * math.pi * 15
    arc = max(frac, 0.03) * circ
    ang = math.radians(360 * frac - 90)
    hx, hy = 20 + 9 * math.cos(ang), 25 + 9 * math.sin(ang)
    svg = (f'<svg viewBox="0 0 40 44" aria-hidden="true" focusable="false">'
           f'<rect class="sw-crown" x="16.5" y="2" width="7" height="3.5" rx="1.2"/><rect class="sw-crown" x="18.8" y="5" width="2.4" height="4"/>'
           f'<rect class="sw-crown" x="31" y="10" width="3.2" height="2.6" rx="1" transform="rotate(45 32.6 11.3)"/>'
           f'<circle class="sw-track" cx="20" cy="25" r="15"/>'
           f'<circle class="sw-ring" cx="20" cy="25" r="15" stroke-dasharray="{arc:.2f} {circ:.2f}" transform="rotate(-90 20 25)"/>'
           f'<circle class="sw-face" cx="20" cy="25" r="11.5"/>'
           f'<line class="sw-hand" x1="20" y1="25" x2="{hx:.2f}" y2="{hy:.2f}"/><circle class="sw-pin" cx="20" cy="25" r="1.6"/></svg>')
    tip = f"Total time {_secs(secs)}: {frac:.0%} of the slowest model on this prompt"
    return (f'<button type="button" class="sd-ind sd-time" data-go="{i}" tabindex="-1" title="{esc(tip)}" aria-label="{esc(label)}: {esc(tip)}">'
            f'{svg}<span>{esc(_secs(secs))}</span></button>')


def _model_grid(results):
    levels = cost_levels([r["stats"]["cost_usd"] for r in results])
    fracs = time_fractions([r["stats"]["total_s"] for r in results])
    cols = len(results)
    chips = "".join(f'<button type="button" class="chip" data-go="{i}"'
                    f' data-cost="{"" if r["stats"]["cost_usd"] is None else r["stats"]["cost_usd"]}"'
                    f' data-time="{"" if r["stats"]["total_s"] is None else r["stats"]["total_s"]}">{esc(r["label"])}</button>'
                    for i, r in enumerate(results))
    costs = "".join(_dollars(levels[i], r["stats"]["cost_usd"], r["label"], i) for i, r in enumerate(results))
    times = "".join(_stopwatch(fracs[i], r["stats"]["total_s"], r["label"], i) for i, r in enumerate(results))
    return (f'<div class="carousel-models" style="--cols:{cols}">'
            f'<span class="sd-row-label" aria-hidden="true"></span>{chips}'
            f'<button type="button" class="sd-row-label sd-sort" data-sort="cost" title="Sort by cost">Cost<i aria-hidden="true"></i></button>{costs}'
            f'<button type="button" class="sd-row-label sd-sort" data-sort="time" title="Sort by total time">Total time<i aria-hidden="true"></i></button>{times}</div>')


def _prompt_section(p):
    n = len(p["results"])
    long = len(p["prompt"]) > 400
    prompt = (f'<details class="prompt-box"{"" if long else " open"}><summary>{"Show the full prompt" if long else "Prompt"}</summary>'
              f'<div class="md">{_text(p["prompt"])}</div></details>')
    if n:
        on = ' class="on"'
        dots = "".join(f'<button type="button" data-go="{i}" aria-label="Show {esc(r["label"])}"{"" if i else on}></button>'
                       for i, r in enumerate(p["results"]))
        models = _model_grid(p["results"])
        carousel = (f'<div class="carousel" data-carousel aria-roledescription="carousel" aria-label="Results for {esc(p["title"])}">'
                    f'{models}'
                    f'<div class="carousel-track">{"".join(_slide(p, r, i, n) for i, r in enumerate(p["results"], 1))}</div>'
                    f'<div class="carousel-nav"><button type="button" class="btn btn-ghost" data-prev aria-label="Previous result">←</button>'
                    f'<div class="carousel-dots">{dots}</div><button type="button" class="btn btn-ghost" data-next aria-label="Next result">→</button></div></div>')
    else:
        carousel = '<div class="card empty-results">No results yet. Model responses are being collected.</div>'
    summary = f'<p class="muted">{esc(p["summary"])}</p>' if p["summary"] else ""
    cap = (f'<span class="muted">Cost cap {_cap(p["max_cost_usd"])} per model</span>' if p["max_cost_usd"] is not None else "")
    if p["reference"]:  # the answer key, for judging; kept out of prompt.md so it never reaches the models
        prompt += (f'<details class="prompt-box reference"><summary>Reference answer</summary><div class="md">{_text(p["reference"])}</div></details>')
    return (f'<section class="showdown-prompt" id="{esc(p["id"])}"><div class="sp-head"><span class="pill">{KIND_LABEL[p["kind"]]}</span>'
            f'<span class="muted">{n} result{"s" if n != 1 else ""}</span>{cap}</div><h2><a href="#{esc(p["id"])}">{esc(p["title"])}</a></h2>'
            f"{summary}{prompt}{carousel}</section>")


def _logo_hero(p):
    """The League of Models logo: one model's result, chosen at random per page load, credited to that model."""
    r = random.choice(p["results"])
    if r["kind"] == "image":
        art = f'<img src="{esc(image_url(p["id"], r))}" alt="League of Models logo">'
    else:
        art = f'<div class="slide-text md">{_text(_read(r["path"], MAX_TEXT) or "")}</div>'
    return f'<figure class="logo-hero">{art}<figcaption>Logo by {esc(r["label"])}</figcaption></figure>'


def index_page():
    prompts = load()
    logo = next((p for p in prompts if p["id"] == LOGO_PROMPT and p["results"] and all(r["kind"] in ("text", "image") for r in p["results"])), None)
    hero = _logo_hero(logo) if logo else ""
    rest = [p for p in prompts if p is not logo]
    head = (hero + '<section class="blog-head" id="prompts"><span class="eyebrow">Showdown</span><h1>Same prompt. Every model.</h1>'
            '<p class="lead">Each model gets the identical prompt with no retries or edits. Swipe through the results and judge for yourself.</p></section>')
    body = "".join(_prompt_section(p) for p in rest) or '<div class="card empty-results">No prompts yet.</div>'
    return shell("Showdown", "Standard prompts given to many LLMs, with every model's answer side by side.", head + body, SHOWDOWN, "showdown", math=True)


if __name__ == "__main__":
    probs = check(Path(sys.argv[1]) if len(sys.argv) > 1 else None)
    prompts = load(Path(sys.argv[1]) if len(sys.argv) > 1 else None)
    for p in prompts:
        print(f"{p['id']}: {len(p['results'])} result(s) [{', '.join(r['id'] for r in p['results'])}]")
    print("\n".join(probs) if probs else "OK: no problems found")
    sys.exit(1 if probs else 0)
