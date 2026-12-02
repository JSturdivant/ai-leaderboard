"""Showdown: standard prompts given to many models, with every model's result shown side by side.

Artifacts live on disk in SHOWDOWN_DIR (default app/showdown/, override with MODELFIT_SHOWDOWN_DIR), filled by a
separate agent. Layout, documented for that agent in app/showdown/README.md:

  prompts/<prompt-id>/prompt.json            {"title", "kind": "text"|"html", "order", "summary"?}
  prompts/<prompt-id>/prompt.md              the exact prompt text sent to every model
  prompts/<prompt-id>/results/<result-id>/meta.json   {"model", "label", "vendor"?, "generated_at"?, ...}
  prompts/<prompt-id>/results/<result-id>/output.md | output.txt | index.html

Text results render inline. index.html results are untrusted, model-written web apps: they are served from
/league/showdown/run/<prompt>/<result>/ under a sandbox CSP (opaque origin, no network, no cookies) and shown in a
sandboxed iframe that loads only when the viewer clicks Run.

`python3 -m modelfit.showdown` checks the folder and lists every problem.
"""

import json
import os
import re
import sys
from html import escape as esc
from pathlib import Path

from modelfit import ROOT
from modelfit.league import SHOWDOWN, shell

SHOWDOWN_DIR = Path(os.environ.get("MODELFIT_SHOWDOWN_DIR") or ROOT / "showdown")
ID_RX = re.compile(r"^[a-z0-9][a-z0-9._-]{0,95}$")
KINDS = ("text", "html")
KIND_LABEL = {"text": "Writing", "html": "Web app"}
TEXT_FILES = ("output.md", "output.txt")
APP_FILE = "index.html"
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


def _result(rdir):
    meta = _json(rdir / "meta.json")
    if meta is None or not ID_RX.match(rdir.name):
        return None
    if (rdir / APP_FILE).is_file():
        kind, file = "html", APP_FILE
    else:
        file = next((f for f in TEXT_FILES if (rdir / f).is_file()), None)
        if not file:
            return None
        kind = "text"
    label = str(meta.get("label") or meta.get("model") or rdir.name)
    return {"id": rdir.name, "kind": kind, "file": file, "label": label, "model": str(meta.get("model") or ""),
            "vendor": str(meta.get("vendor") or ""), "generated_at": str(meta.get("generated_at") or ""),
            "order": meta.get("order") if isinstance(meta.get("order"), (int, float)) else 1e9, "notes": str(meta.get("notes") or ""),
            "path": rdir / file}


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
        results.sort(key=lambda r: (r["order"], r["label"].lower()))
        kind = meta.get("kind") if meta.get("kind") in KINDS else "text"
        out.append({"id": d.name, "title": str(meta.get("title") or d.name), "kind": kind, "summary": str(meta.get("summary") or ""),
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
            elif not rm.get("model"):
                problems.append(f"{rw}/meta.json: \"model\" is required")
            files = [f for f in (APP_FILE,) + TEXT_FILES if (r / f).is_file()]
            if not files:
                problems.append(f"{rw}: needs one of {APP_FILE}, {', '.join(TEXT_FILES)}")
            elif len(files) > 1:
                problems.append(f"{rw}: has {', '.join(files)}; keep exactly one output file")
            if (r / APP_FILE).is_file() and (r / APP_FILE).stat().st_size > MAX_APP:
                problems.append(f"{rw}/{APP_FILE}: larger than {MAX_APP // 1_000_000} MB")
    return problems


# ── serving apps ────────────────────────────────────────────────────────────────────────
def app_html(res):
    """The app's bytes with the storage shim injected at the top of <head> (keeping the doctype first)."""
    html = _read(res["path"], MAX_APP) or ""
    m = re.search(r"<head\b[^>]*>", html, re.I) or re.search(r"<html\b[^>]*>", html, re.I) or re.search(r"<!doctype[^>]*>", html, re.I)
    i = m.end() if m else 0
    return (html[:i] + STORAGE_SHIM + html[i:]).encode("utf-8")


def source_text(res):
    return (_read(res["path"], MAX_APP) or "").encode("utf-8")


# ── pages ───────────────────────────────────────────────────────────────────────────────
def _text(s):
    """Plain or Markdown text, shown as typed: paragraphs and line breaks kept, nothing interpreted."""
    paras = [p.strip("\n") for p in re.split(r"\n\s*\n", s.replace("\r\n", "\n")) if p.strip()]
    return "".join(f"<p>{esc(p)}</p>" for p in paras) or "<p class=\"muted\">(empty response)</p>"


def _slide(p, r, i, n):
    sub = " · ".join(esc(x) for x in (r["vendor"], r["generated_at"][:10]) if x)
    head = (f'<div class="slide-head"><div><b>{esc(r["label"])}</b>{f"<span>{sub}</span>" if sub else ""}</div>'
            f'<span class="slide-count">{i} / {n}</span></div>')
    if r["kind"] == "text":
        body = f'<div class="slide-text">{_text(_read(r["path"], MAX_TEXT) or "")}</div>'
    else:
        run = f"{SHOWDOWN}/run/{p['id']}/{r['id']}/"
        body = (f'<div class="slide-app" data-src="{esc(run)}" data-sandbox="{IFRAME_SANDBOX}" data-title="{esc(r["label"])}">'
                f'<button class="btn btn-primary" type="button" data-run>Run {esc(r["label"])}\'s app</button>'
                f'<p class="muted">Runs sandboxed: no network, no cookies. Click inside it to give it the keyboard.</p></div>'
                f'<div class="slide-links"><a href="{esc(run)}" target="_blank" rel="noopener">Open full screen</a>'
                f'<a href="{SHOWDOWN}/source/{esc(p["id"])}/{esc(r["id"])}" target="_blank" rel="noopener">View source</a></div>')
    notes = f'<p class="slide-notes">{esc(r["notes"])}</p>' if r["notes"] else ""
    return f'<div class="slide" role="group" aria-roledescription="slide" aria-label="{i} of {n}: {esc(r["label"])}">{head}{body}{notes}</div>'


def _prompt_section(p):
    n = len(p["results"])
    long = len(p["prompt"]) > 400
    prompt = (f'<details class="prompt-box"{"" if long else " open"}><summary>{"Show the full prompt" if long else "Prompt"}</summary>'
              f'<pre>{esc(p["prompt"])}</pre></details>')
    if n:
        on = ' class="on"'
        dots = "".join(f'<button type="button" data-go="{i}" aria-label="Show {esc(r["label"])}"{"" if i else on}></button>'
                       for i, r in enumerate(p["results"]))
        models = "".join(f'<button type="button" class="chip" data-go="{i}">{esc(r["label"])}</button>' for i, r in enumerate(p["results"]))
        carousel = (f'<div class="carousel" data-carousel aria-roledescription="carousel" aria-label="Results for {esc(p["title"])}">'
                    f'<div class="carousel-models">{models}</div>'
                    f'<div class="carousel-track" tabindex="0">{"".join(_slide(p, r, i, n) for i, r in enumerate(p["results"], 1))}</div>'
                    f'<div class="carousel-nav"><button type="button" class="btn btn-ghost" data-prev aria-label="Previous result">←</button>'
                    f'<div class="carousel-dots">{dots}</div><button type="button" class="btn btn-ghost" data-next aria-label="Next result">→</button></div></div>')
    else:
        carousel = '<div class="card empty-results">No results yet. Model responses are being collected.</div>'
    summary = f'<p class="muted">{esc(p["summary"])}</p>' if p["summary"] else ""
    return (f'<section class="showdown-prompt" id="{esc(p["id"])}"><div class="sp-head"><span class="pill">{KIND_LABEL[p["kind"]]}</span>'
            f'<span class="muted">{n} result{"s" if n != 1 else ""}</span></div><h2><a href="#{esc(p["id"])}">{esc(p["title"])}</a></h2>'
            f"{summary}{prompt}{carousel}</section>")


def index_page():
    prompts = load()
    head = ('<section class="blog-head"><span class="eyebrow">Showdown</span><h1>Same prompt. Every model.</h1>'
            '<p class="lead">Each model gets the identical prompt with no retries or edits. Swipe through the results and judge for yourself.</p></section>')
    body = "".join(_prompt_section(p) for p in prompts) or '<div class="card empty-results">No prompts yet.</div>'
    return shell("Showdown", "Standard prompts given to many LLMs, with every model's answer side by side.", head + body, SHOWDOWN, "showdown")


if __name__ == "__main__":
    probs = check(Path(sys.argv[1]) if len(sys.argv) > 1 else None)
    prompts = load(Path(sys.argv[1]) if len(sys.argv) > 1 else None)
    for p in prompts:
        print(f"{p['id']}: {len(p['results'])} result(s) [{', '.join(r['id'] for r in p['results'])}]")
    print("\n".join(probs) if probs else "OK: no problems found")
    sys.exit(1 if probs else 0)
