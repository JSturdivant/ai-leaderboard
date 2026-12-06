"""League of Models: the public, free section holding the Blog and the Showdown.

Routes (all public, both self-hosted and cloud):
  /league                      overview
  /league/blog[/<slug>]        live-generated posts (blog.py)
  /league/showdown             standard prompts, each with a carousel of model results (showdown.py)
  /blog[/<slug>]               old blog URLs, redirected here
"""

from html import escape as esc

from modelfit.tracking import GOOGLE_TAG

SITE = "League of Models"  # UI brand only; the backend stays Modelfit
TITLE = SITE
BASE = "/league"
BLOG = BASE + "/blog"
SHOWDOWN = BASE + "/showdown"

NAV = ('<a href="/#features">Product</a><a href="/#how">How it works</a><a href="/pricing">Pricing</a>'
       f'<a href="{BLOG}">Blog</a><a href="{SHOWDOWN}">Showdown</a><a href="/developers">Developers</a><a href="/app">Live matrix</a>')
MARK = ('<span class="brand-mark"><svg viewBox="0 0 24 24"><path d="M12 1.3L12.76 3.35L14.95 3.44L13.24 4.8L13.82 6.91L12 5.7L10.18 6.91'
        'L10.76 4.8L9.05 3.44L11.24 3.35Z" fill="#fff"/><rect x="9.25" y="9" width="5.5" height="12" rx="1.2" fill="#fff"/>'
        '<rect x="3" y="13" width="5.5" height="8" rx="1.2" fill="#fff" fill-opacity=".72"/>'
        '<rect x="15.5" y="15.5" width="5.5" height="5.5" rx="1.2" fill="#fff" fill-opacity=".72"/></svg></span>'
        '<span class="brand-word">League of <b>Models</b></span>')
SECTIONS = {"blog": BLOG, "showdown": SHOWDOWN}  # main-nav links marked current on their pages


def shell(title, desc, body, path, tab="overview", math=False):
    """A full League page: site nav (Blog / Showdown marked current), body, footer."""
    nav = NAV
    if tab in SECTIONS:
        href = f'<a href="{SECTIONS[tab]}">'
        nav = nav.replace(href, href[:-1] + ' class="on" aria-current="page">')
    katex_css = '<link rel="stylesheet" href="/vendor/katex/katex.min.css">' if math else ""
    katex_js = '<script src="/vendor/katex/katex.min.js"></script><script src="/assets/math.js"></script>' if math else ""
    full = SITE if title == TITLE else f"{title} — {SITE}"
    return f"""<!DOCTYPE html>
<html lang="en"><head>{GOOGLE_TAG}<meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{esc(full)}</title><meta name="description" content="{esc(desc)}">
<link rel="icon" href="/assets/favicon.svg" type="image/svg+xml"><link rel="canonical" href="{esc(path)}">
<link rel="preload" href="/assets/fonts/inter-var-latin.woff2" as="font" type="font/woff2" crossorigin>
<link rel="stylesheet" href="/assets/brand.css"><link rel="stylesheet" href="/assets/site.css"><link rel="stylesheet" href="/assets/blog.css">{katex_css}
<script src="/assets/theme.js"></script></head><body>
<header class="site-nav" id="siteNav"><div class="wrap"><a class="brand" href="/" aria-label="{SITE} home">{MARK}</a>
<nav class="nav-links">{nav}</nav><div class="nav-right">
<button class="btn btn-ghost btn-icon" data-theme-toggle aria-label="Toggle theme"><svg class="i icon-sun"><use href="/assets/icons.svg#sun"/></svg><svg class="i icon-moon"><use href="/assets/icons.svg#moon"/></svg></button>
<a class="btn btn-ghost hide-sm" href="/login">Sign in</a><a class="btn btn-primary" href="/signup">Start free</a></div></div></header>
<main class="wrap blog">{body}</main>
<footer class="site-footer"><div class="wrap"><div><a class="brand" href="/">{MARK}</a>
<p class="fine">Benchmark data: Artificial Analysis, Epoch AI (CC-BY 4.0), LMArena (CC-BY 4.0), LiveBench, Hugging Face Open LLM Leaderboard, Data from BenchLM.ai (CC BY-NC 4.0), Vellum, Stanford HELM. Prices: OpenRouter, Nous Portal, LiteLLM.</p></div>
<div><h4>Product</h4><ul><li><a href="/app">Live matrix</a></li><li><a href="/pricing">Pricing</a></li><li><a href="/developers">Developers</a></li><li><a href="/docs">API reference</a></li></ul></div>
<div><h4>Explore</h4><ul><li><a href="{BLOG}">Blog</a></li><li><a href="{SHOWDOWN}">Showdown</a></li><li><a href="{BLOG}/model-rankings">Rankings</a></li><li><a href="{BLOG}/model-economics">Economics</a></li></ul></div>
<div><h4>Developers</h4><ul><li><a href="/docs#webhooks">Webhooks</a></li><li><a href="/docs#limits">Rate limits</a></li></ul></div>
<div><h4>Company</h4><ul><li><a href="/security">Security</a></li><li><a href="/status">Status</a></li><li><a href="/terms">Terms</a></li><li><a href="/privacy">Privacy</a></li><li><a data-contact href="mailto:sales@modelfit.ai">Contact</a></li></ul></div>
</div></footer><script src="/assets/site.js"></script><script src="/assets/league.js"></script>{katex_js}</body></html>"""


def card(href, pill, title, desc):
    return (f'<a class="card post-card" href="{esc(href)}"><span class="pill">{esc(pill)}</span>'
            f"<h3>{esc(title)}</h3><p>{esc(desc)}</p></a>")


def index_page(snap):
    from modelfit import blog, showdown  # imported here: both modules use shell() from this one
    prompts = showdown.load()
    n_results = sum(len(p["results"]) for p in prompts)
    html = [f'<section class="blog-head"><span class="eyebrow">Free for everyone</span><h1>Blog &amp; Showdown</h1>'
            '<p class="lead">Who leads, what it costs, and how models compare when they face the exact same task.</p></section>',
            '<div class="league-split">',
            f'<a class="card league-door" href="{BLOG}"><span class="pill">Blog</span><h2>Rankings, economics &amp; fit</h2>'
            f'<p>{len(blog.POSTS)} posts and {blog.SPOTLIGHTS} model spotlights, regenerated from live market data.</p><span class="more">Read the blog →</span></a>',
            f'<a class="card league-door" href="{SHOWDOWN}"><span class="pill">Showdown</span><h2>Same prompt, every model</h2>'
            f'<p>{len(prompts)} standard prompt{"s" if len(prompts) != 1 else ""}, {n_results} result{"s" if n_results != 1 else ""} so far: '
            'haiku, persuasion and full web apps, side by side.</p><span class="more">Enter the showdown →</span></a>',
            "</div>"]
    if snap:
        html.append('<h2 class="blog-sub">Latest from the blog</h2><div class="post-grid">'
                    + "".join(card(f"{BLOG}/{p['slug']}", p["cat"], p["title"], p["desc"]) for p in blog.POSTS[:3]) + "</div>")
    if prompts:
        html.append('<h2 class="blog-sub">Showdown prompts</h2><div class="post-grid">' + "".join(
            card(f"{SHOWDOWN}#{p['id']}", showdown.KIND_LABEL.get(p["kind"], "Prompt"), p["title"],
                 f"{len(p['results'])} model result{'s' if len(p['results']) != 1 else ''}") for p in prompts) + "</div>")
    return shell("Blog & Showdown", "Free model rankings, economics and use-case guides, plus side-by-side model showdowns.",
                 "".join(html), BASE)
