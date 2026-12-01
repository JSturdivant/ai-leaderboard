"""The public blog: rankings, model spotlights, economics and use-case guides, rendered from the live snapshot.

Posts are generated, not stored: each one is a function of the current market snapshot, so the numbers are always
today's. Everything is public (no account, no plan gate) and served in both self-hosted and cloud modes.
"""

import datetime as dt
from html import escape as esc

SITE = "Modelfit"
MODEL_PREFIX = "spotlight-"
SPOTLIGHTS = 12          # how many top models get their own page
MIN_COV = 0.5            # ignore category scores built on less than this share of the benchmarks

NAV = ('<a href="/#features">Product</a><a href="/#how">How it works</a><a href="/pricing">Pricing</a>'
       '<a href="/blog">Blog</a><a href="/developers">Developers</a><a href="/app">Live matrix</a>')
MARK = ('<span class="brand-mark"><svg viewBox="0 0 24 24"><path d="M4 18h4v-4h4v-4h3" fill="none" stroke="#fff" stroke-width="2.4" '
        'stroke-linecap="round" stroke-linejoin="round"/><circle cx="18" cy="6.5" r="2.4" fill="#fff"/></svg></span>'
        '<span class="brand-word">model<b>fit</b></span>')


# ── data helpers ────────────────────────────────────────────────────────────────────────
def usd(x):
    return "Free" if not x else f"${x:.4f}" if x < 0.01 else f"${x:.3f}" if x < 1 else f"${x:.2f}"


def short(m):
    return m["name"].split(": ", 1)[-1]


def price(m):
    return m["cost"]["lowest"]["blended"]


def cats(snap):
    return snap["config"]["categories"]


def score(m, cat):
    s = m["scores"].get(cat)
    return s["s"] if s and s.get("cov", 1) >= MIN_COV else None


def overall(m, snap):
    vals = [v for v in (score(m, c) for c in cats(snap)) if v is not None]
    return round(sum(vals) / len(vals), 1) if len(vals) >= max(1, len(cats(snap)) - 1) else None


def ranked(snap, key, reverse=True):
    out = [(key(m), m) for m in snap["models"]]
    return [m for v, m in sorted(((v, m) for v, m in out if v is not None), key=lambda t: t[0], reverse=reverse)]


def slug_of(m):
    return MODEL_PREFIX + m["id"].replace("/", "--").replace(":", "-").replace(".", "_")


def link(m):
    return f'<a href="/blog/{esc(slug_of(m))}">{esc(short(m))}</a>'


def table(head, rows, text=1):
    """text: how many leading columns are left-aligned labels; the rest are numbers."""
    num = lambda i: ' class="num"' if i >= text else ""
    th = "".join(f"<th{num(i)}>{esc(h)}</th>" for i, h in enumerate(head))
    body = "".join("<tr>" + "".join(f"<td{num(i)}>{c}</td>" for i, c in enumerate(r)) + "</tr>" for r in rows)
    return f'<div class="card blog-table"><table><thead><tr>{th}</tr></thead><tbody>{body}</tbody></table></div>'


def fmt(v, nd=1):
    return "–" if v is None else f"{v:.{nd}f}"


def updated(snap):
    try:
        return dt.datetime.fromisoformat(snap["generated_at"]).strftime("%b %-d, %Y")
    except (ValueError, KeyError):
        return ""


def cta(text="Open the live matrix"):
    return f'<p class="blog-cta"><a class="btn btn-primary" href="/app">{esc(text)}</a></p>'


# ── posts ───────────────────────────────────────────────────────────────────────────────
def p_rankings(snap):
    cs = cats(snap)
    top = ranked(snap, lambda m: overall(m, snap))[:10]
    rows = [[f"{i}", link(m), esc(m["vendor"])] + [fmt(score(m, c)) for c in cs] + [fmt(overall(m, snap)), usd(price(m))]
            for i, m in enumerate(top, 1)]
    html = [f"<p>The ten strongest purchasable models right now, by average score across {len(cs)} capability areas "
            f"({', '.join(esc(c['short']) for c in cs.values())}). Scores are 0–100 relative to today's market, built from "
            f"{sum(1 for m in snap['metrics'].values() if m.get('scale'))} independent benchmarks. Price is the cheapest blended "
            "$ per million tokens from any approved provider.</p>",
            table(["#", "Model", "Vendor"] + [c["short"] for c in cs.values()] + ["Overall", "$/M"], rows, text=3)]
    for key, c in cs.items():
        best = ranked(snap, lambda m, k=key: score(m, k))[:5]
        html.append(f"<h2>Best at {esc(c['short'].lower())}</h2>" + (f"<p>{esc(c['explain'])}</p>" if c["explain"] else ""))
        html.append(table(["Model", "Score", "$/M"], [[link(m), fmt(score(m, key)), usd(price(m))] for m in best]))
    new = sorted((m for m in snap["models"] if m.get("age_days") is not None and overall(m, snap) is not None), key=lambda m: m["age_days"])[:5]
    if new:
        html.append("<h2>Newest entries</h2>" + table(["Model", "Released", "Overall", "$/M"],
                    [[link(m), esc(m["released"] or "–"), fmt(overall(m, snap)), usd(price(m))] for m in new]))
    return "".join(html) + cta()


def p_economics(snap):
    html = ["<p>Capability is not priced linearly. The cheapest model that clears a quality bar is often a fraction of the cost of the "
            "market leader, and the frontier (no model is both cheaper and better) is where the rational choices live.</p>"]
    for key, c in cats(snap).items():
        scored = [m for m in snap["models"] if score(m, key) is not None]
        if len(scored) < 3:
            continue
        front = sorted((m for m in scored if m["frontier"].get(key)), key=lambda m: price(m))
        value = ranked(snap, lambda m, k=key: m["usd_per_100"].get(k) if score(m, k) is not None and score(m, k) >= 50 else None, reverse=False)[:5]
        html.append(f"<h2>{esc(c['short'])}: the cost frontier</h2>")
        html.append(table(["Model", "Score", "$/M"], [[link(m), fmt(score(m, key)), usd(price(m))] for m in front]))
        if value:
            html.append(f"<h3>Cheapest points of {esc(c['short'].lower())} (score ≥ 50)</h3>" + table(
                ["Model", "$ per 100 pts", "Score", "$/M"], [[link(m), usd(m["usd_per_100"][key]), fmt(score(m, key)), usd(price(m))] for m in value]))
    top_q = [m for m in ranked(snap, lambda m: overall(m, snap))[: max(4, len(snap["models"]) // 4)] if price(m) > 0]
    if len(top_q) >= 2:
        lo, hi = min(top_q, key=price), max(top_q, key=price)
        html.append(f"<h2>The price spread inside the top quartile</h2><p>Among the strongest {len(top_q)} paid models, {link(lo)} costs "
                    f"{usd(price(lo))}/M and {link(hi)} costs {usd(price(hi))}/M, a {price(hi) / price(lo):.0f}× gap for "
                    f"{fmt(overall(hi, snap) - overall(lo, snap))} points of overall score.</p>")
    html.append("<h2>Caveats</h2><p>Per-token price is not task cost: reasoning models spend more output tokens, and prompt caching changes "
                "the arithmetic for long conversations. Treat this as a shortlist, then measure on your own traffic. "
                "The <a href=\"/developers\">ranking API</a> simulates multi-turn cost with cache pricing.</p>")
    return "".join(html) + cta()


def _pick_post(intro, aliases, snap, extra=""):
    html = [f"<p>{intro}</p>"]
    for name in aliases:
        p = snap["alias_picks"].get(name)
        defn = snap["config"]["aliases"].get(name)
        if not p or not defn or not p["shortlist"]:
            continue
        by = {m["id"]: m for m in snap["models"]}
        rows = [[link(by[i]), fmt(by[i]["fit"].get(name)), usd(price(by[i])), esc(by[i]["cost"]["lowest"]["provider"].split(" (")[0])]
                for i in p["shortlist"][:3] if i in by]
        html.append(f"<h2>{esc(name)}</h2><p>{esc(defn.get('note', ''))}</p>" + table(["Model", "Fit", "$/M", "Cheapest via"], rows))
    return "".join(html) + extra + cta("See picks for your own budget")


def p_coding(snap):
    return _pick_post("Coding work rewards patching real repositories, tool use and long context, and it is where the gap between "
                      "a good and a great model is most visible. These are today's top fits.", ["Coding", "Task"], snap,
                      "<p>Agent loops multiply token use, so also check the <a href=\"/blog/model-economics\">economics</a> before standardising on the top pick.</p>")


def p_reasoning(snap):
    return _pick_post("Hard reasoning and planning need models with native reasoning support. Cost caps are lifted here, "
                      "because for this work the cheapest model that is wrong is the most expensive.", ["Thinking", "Jumbo"], snap)


def p_budget(snap):
    return _pick_post("High-volume work (summaries, routing, classification, sub-agents) lives or dies on unit cost. "
                      "The best picks under each price ceiling, today.", ["Free", "Cheap", "Daily", "Big"], snap)


def p_open(snap):
    html = ["<p>Open-weight models can be self-hosted, fine-tuned and bought from many providers, which keeps prices honest. "
            "The strongest ones right now:</p>"]
    top = ranked(snap, lambda m: overall(m, snap) if m.get("open_weights") else None)[:8]
    html.append(table(["Model", "Vendor", "Overall", "$/M"], text=2, rows=[[link(m), esc(m["vendor"]), fmt(overall(m, snap)), usd(price(m))] for m in top])
                if top else "<p>No open-weight models are scored yet.</p>")
    return "".join(html) + cta()


def model_page(m, snap):
    cs = cats(snap)
    c = m["cost"]["lowest"]
    rows = [[esc(cs[k]["short"]), fmt(score(m, k)), f"#{1 + sum(1 for o in snap['models'] if (score(o, k) or -1) > score(m, k))}"]
            for k in cs if score(m, k) is not None]
    facts = [("Vendor", m["vendor"]), ("Released", m["released"] or "–"), ("Context", f"{m['ctx']:,} tokens" if m.get("ctx") else "–"),
             ("Tool use", "yes" if m.get("tools") else "no"), ("Reasoning", "yes" if m.get("reasoning") else "no"),
             ("Vision", "yes" if m.get("vision") else "no"), ("Open weights", "yes" if m.get("open_weights") else "no"),
             ("Price (in / out)", f"{usd(c['in'])} / {usd(c['out'])} per M via {c['provider'].split(' (')[0]}"), ("Blended", usd(c["blended"]) + " per M")]
    fr = [cs[k]["short"] for k in cs if m["frontier"].get(k)]
    best = max(((score(m, k), k) for k in cs if score(m, k) is not None), default=None)
    html = []
    if best:
        html.append(f"<p>{esc(short(m))} is strongest at <b>{esc(cs[best[1]]['short'].lower())}</b> ({fmt(best[0])}/100) and costs "
                    f"{usd(c['blended'])} per million tokens at its cheapest provider.")
        if fr:
            html.append(f" It sits on the cost-efficiency frontier for {esc(', '.join(f.lower() for f in fr))}: nothing in the market is both cheaper and better there.")
        html.append("</p>")
    html.append("<h2>Scores</h2>" + table(["Capability", "Score", "Rank"], rows) if rows else "")
    html.append("<h2>Facts</h2>" + table(["Fact", "Value"], [[esc(k), esc(v)] for k, v in facts], text=2))
    fits = sorted(((v, k) for k, v in m["fit"].items() if v is not None), reverse=True)[:3]
    if fits:
        html.append("<h2>Best fit for</h2><p>" + ", ".join(f"<b>{esc(k)}</b> ({v:.1f})" for v, k in fits) + ".</p>")
    return "".join(html) + cta("Compare it on the live matrix")


POSTS = [
    {"slug": "model-rankings", "cat": "Rankings", "title": "Model rankings: who leads right now", "build": p_rankings,
     "desc": "The strongest purchasable LLMs overall and in each capability area, with today's prices."},
    {"slug": "model-economics", "cat": "Economics", "title": "Model economics: what capability actually costs", "build": p_economics,
     "desc": "The cost frontier, the cheapest points of capability and the price spread among top models."},
    {"slug": "best-models-for-coding", "cat": "Use cases", "title": "Best models for coding and agents", "build": p_coding,
     "desc": "Top fits for software engineering and autonomous multi-step tasks."},
    {"slug": "best-models-for-reasoning", "cat": "Use cases", "title": "Best models for reasoning and hard problems", "build": p_reasoning,
     "desc": "Top fits for planning and deep reasoning work."},
    {"slug": "best-budget-models", "cat": "Use cases", "title": "Best budget models, from free to $1/M", "build": p_budget,
     "desc": "The best model under each price ceiling for high-volume, everyday work."},
    {"slug": "best-open-weight-models", "cat": "Use cases", "title": "Best open-weight models", "build": p_open,
     "desc": "The strongest models you can self-host or buy from many providers."},
]


# ── pages ───────────────────────────────────────────────────────────────────────────────
def shell(title, desc, body, path):
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{esc(title)} — {SITE} Blog</title><meta name="description" content="{esc(desc)}">
<link rel="icon" href="/assets/favicon.svg" type="image/svg+xml"><link rel="canonical" href="{esc(path)}">
<link rel="preload" href="/assets/fonts/inter-var-latin.woff2" as="font" type="font/woff2" crossorigin>
<link rel="stylesheet" href="/assets/brand.css"><link rel="stylesheet" href="/assets/site.css"><link rel="stylesheet" href="/assets/blog.css">
<script src="/assets/theme.js"></script></head><body>
<header class="site-nav" id="siteNav"><div class="wrap"><a class="brand" href="/" aria-label="{SITE} home">{MARK}</a>
<nav class="nav-links">{NAV}</nav><div class="nav-right">
<button class="btn btn-ghost btn-icon" data-theme-toggle aria-label="Toggle theme"><svg class="i icon-sun"><use href="/assets/icons.svg#sun"/></svg><svg class="i icon-moon"><use href="/assets/icons.svg#moon"/></svg></button>
<a class="btn btn-ghost hide-sm" href="/login">Sign in</a><a class="btn btn-primary" href="/signup">Start free</a></div></div></header>
<main class="wrap blog">{body}</main>
<footer class="site-footer"><div class="wrap"><div><a class="brand" href="/">{MARK}</a>
<p class="fine">Benchmark data: Artificial Analysis, Epoch AI (CC-BY 4.0), LMArena (CC-BY 4.0), LiveBench, Hugging Face Open LLM Leaderboard, Data from BenchLM.ai (CC BY-NC 4.0), Vellum, Stanford HELM. Prices: OpenRouter, Nous Portal, LiteLLM.</p></div>
<div><h4>Product</h4><ul><li><a href="/app">Live matrix</a></li><li><a href="/pricing">Pricing</a></li><li><a href="/developers">Developers</a></li><li><a href="/docs">API reference</a></li></ul></div>
<div><h4>Blog</h4><ul><li><a href="/blog">All posts</a></li><li><a href="/blog/model-rankings">Rankings</a></li><li><a href="/blog/model-economics">Economics</a></li></ul></div>
</div></footer><script src="/assets/site.js"></script></body></html>"""


def spotlights(snap):
    return ranked(snap, lambda m: overall(m, snap))[:SPOTLIGHTS]


def index_page(snap):
    if not snap:
        return shell("Blog", "Model rankings, economics and use-case guides.", '<section class="blog-head"><h1>Blog</h1><p class="lead">Market data is still loading. Check back in a minute.</p></section>', "/blog")
    card = lambda href, cat, title, desc: (f'<a class="card post-card" href="{esc(href)}"><span class="pill">{esc(cat)}</span>'
                                           f"<h3>{esc(title)}</h3><p>{esc(desc)}</p></a>")
    html = ['<section class="blog-head"><span class="eyebrow">Blog</span><h1>Model rankings, economics &amp; fit</h1>'
            f'<p class="lead">Free for everyone, always current: every post is generated from the live market data (updated {esc(updated(snap))}).</p></section>',
            '<div class="post-grid">' + "".join(card(f"/blog/{p['slug']}", p["cat"], p["title"], p["desc"]) for p in POSTS) + "</div>",
            '<h2 class="blog-sub">Model spotlights</h2><div class="post-grid">' + "".join(
                card(f"/blog/{slug_of(m)}", "Model", short(m), f"{m['vendor']} · overall {fmt(overall(m, snap))} · {usd(price(m))}/M") for m in spotlights(snap)) + "</div>"]
    return shell("Blog", "Model rankings, model spotlights, economics and use-case guides, always current.", "".join(html), "/blog")


def page(slug, snap):
    """HTML for /blog/<slug>, or None if there is no such post."""
    if not snap:
        return None
    post = next((p for p in POSTS if p["slug"] == slug), None)
    if post:
        title, desc, cat, inner = post["title"], post["desc"], post["cat"], post["build"](snap)
    elif slug.startswith(MODEL_PREFIX):
        m = next((m for m in spotlights(snap) if slug_of(m) == slug), None)
        if not m:
            return None
        title, cat, inner = f"{short(m)}: scores, price and fit", "Model", model_page(m, snap)
        desc = f"{short(m)} benchmark scores, cheapest price and best-fit use cases."
    else:
        return None
    body = (f'<article class="post"><p class="crumbs"><a href="/blog">Blog</a> / {esc(cat)}</p><h1>{esc(title)}</h1>'
            f'<p class="meta">Updated {esc(updated(snap))} from live data</p>{inner}</article>')
    return shell(title, desc, body, f"/blog/{slug}")
