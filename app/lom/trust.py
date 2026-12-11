"""Public trust pages: Terms, Privacy, Security and a live Status page.

Served at /terms, /privacy, /security and /status in both modes (the status JSON is /api/public/status).
The legal pages are plain-language drafts: have counsel review them, and set LOM_CONTACT_EMAIL, before relying
on them. Every claim on the Security page is a fact about this codebase; keep it that way when the code changes.
"""

import time
from html import escape as esc

from lom import LATEST, league, settings
from lom.sources import SOURCES
from lom.store import disabled_sources, interval_seconds, load_config, load_status

UPDATED = "December 11, 2026"


def _contact():
    e = settings.get().contact_email
    return f'<a data-contact href="mailto:{esc(e)}"><span data-contact-text>{esc(e)}</span></a>'


def _doc(title, lead, sections):
    toc = "".join(f'<li><a href="#{sid}">{esc(h)}</a></li>' for sid, h, _ in sections)
    body = "".join(f'<section id="{sid}"><h2>{esc(h)}</h2>{html}</section>' for sid, h, html in sections)
    return (f'<article class="post legal"><header class="post-head"><h1>{esc(title)}</h1>'
            f'<p class="lead">{lead}</p><p class="muted">Last updated {UPDATED}</p></header>'
            f'<nav class="legal-toc" aria-label="On this page"><b>On this page</b><ol>{toc}</ol></nav>{body}</article>')


def terms_page():
    c = _contact()
    sections = [
        ("service", "The service", "<p>League of Models (“we”, “us”) provides model prices, benchmark scores, model "
         "recommendations (“picks”, “routes” and Chooser answers) and the related website, app and API (the “Service”). "
         "Recommendations are information: you decide which model to call, and you call it with your own provider "
         "account. We do not proxy your model traffic.</p>"),
        ("accounts", "Accounts and workspaces", "<p>You must give accurate sign-up details and keep your password and "
         "API keys secret. You are responsible for activity in your workspace, including activity by members you add "
         "and by anyone using your API keys. Workspace owners and admins control membership, keys and settings.</p>"),
        ("use", "Acceptable use", "<p>Do not misuse the Service: no attempts to break or bypass security, rate limits or "
         "plan limits; no automated scraping beyond the documented API; no reselling the data as a competing dataset; "
         "no use that breaks the law or the licences of the underlying data sources (see Data sources below).</p>"),
        ("plans", "Plans, billing and cancellation", "<p>Paid plans are billed in advance, monthly or yearly, through our "
         "payment processor (Stripe). You can cancel at any time from Settings → Billing; the plan stays active until the "
         "end of the paid period and then falls back to Free. Nothing in your workspace is deleted on a downgrade. Fees "
         "are non-refundable except where the law requires otherwise. We will give at least 30 days' notice of a price "
         "change for an existing subscription.</p>"),
        ("data", "Your data", "<p>You keep all rights to the data you put into the Service (alias definitions, weights, "
         "Chooser requests and the like). You give us the rights we need to operate the Service for you. How we handle "
         "personal data is described in the <a href=\"/privacy\">Privacy Policy</a>.</p>"),
        ("sources", "Data sources and accuracy", "<p>Prices and benchmark results come from third parties and are cited "
         "in the app. Some sources are licensed CC BY or CC BY-NC; your use of the data must respect those licences. "
         "Data can be late, incomplete or wrong. The Service is provided “as is”, without warranties of any kind, and "
         "you should verify cost and quality on your own workloads before relying on a recommendation.</p>"),
        ("liability", "Limitation of liability", "<p>To the extent the law allows, we are not liable for indirect, "
         "incidental or consequential damages, or for lost profits, revenue or data, and our total liability for any "
         "claim is limited to the amount you paid us for the Service in the 12 months before the claim.</p>"),
        ("termination", "Suspension and termination", "<p>You can stop using the Service and delete your account at any "
         "time. We may suspend or end access for a material breach of these terms, after notice where practical.</p>"),
        ("changes", "Changes", "<p>We may update these terms. For material changes we will notify workspace owners by "
         "email or in the app at least 30 days before they take effect.</p>"),
        ("contact", "Contact", f"<p>Questions about these terms: {c}. Enterprise customers can sign an order form and "
         "data processing agreement that take precedence over these terms.</p>"),
    ]
    return league.shell("Terms of Service", "The terms for using League of Models.",
                        _doc("Terms of Service", "The plain-language terms for using League of Models.", sections), "/terms", tab="none")


def privacy_page():
    c = _contact()
    sections = [
        ("collect", "What we collect", "<ul>"
         "<li><b>Account data:</b> name, email address and a salted scrypt hash of your password (never the password).</li>"
         "<li><b>Workspace data:</b> alias definitions, weights, caps, approved providers, webhook URL, members and roles.</li>"
         "<li><b>API usage:</b> per-day request counts per workspace, and per-key metadata (name, prefix, created and last-used times). "
         "API keys are stored only as an HMAC; the full key is shown once.</li>"
         "<li><b>Chooser log:</b> the requests your agents send to the Chooser and its answers, kept for audit in your workspace. "
         "Credentials they contain (API keys, tokens, passwords, private keys) are removed before storage, and the stored "
         "requests and answers are encrypted at rest.</li>"
         "<li><b>Audit log:</b> who changed what in a workspace (members, keys, providers, webhooks, plan).</li>"
         "<li><b>Billing:</b> handled by Stripe; we keep your Stripe customer id and plan, never card numbers.</li>"
         "<li><b>Analytics:</b> on the hosted service, Google Tag Manager measures page views. Self-hosted instances send no analytics.</li>"
         "</ul>"),
        ("not", "What we never collect", "<p>We do not proxy model traffic, so we never see your model responses. We store "
         "no provider or router API keys.</p>"),
        ("use", "How we use it", "<p>To run the Service, secure it, bill for it, answer support requests and send service "
         "email (verification, password resets, invitations, quota and billing notices), and to maintain and improve the "
         "Service (for example debugging, performance, abuse prevention and the quality of recommendations). We do not "
         "use your workspace data to train models.</p>"),
        ("sharing", "No sale, licensing or marketing use", "<p>We do not sell or license your data to any third party. "
         "We do not use your data for marketing, advertising or targeting purposes. We share data only with the "
         "subprocessors listed below, as needed to run the Service, and as described under Legal protections.</p>"),
        ("retention", "Retention", "<ul><li>Chooser log: the newest 5,000 entries per workspace, and nothing older than 30 days; "
         "you can clear it at any time.</li><li>Pick history: as long as your plan's history window.</li>"
         "<li>Sessions expire after 30 days. Password-reset and verification links expire after 1 hour and 3 days.</li>"
         "<li>Account and workspace data: until you delete them, then removed from the live database within 30 days.</li></ul>"
         "<p>The periods above are operating defaults, not limits on us. We reserve the right to retain data for up to "
         "720 days to improve the Service and for other legitimate, reasonable purposes, such as security, fraud "
         "prevention, backups, dispute resolution and compliance with legal obligations. We may keep data longer where "
         "the law requires it or where it is needed for a legal claim.</p>"),
        ("processors", "Subprocessors", "<ul><li>Stripe: payments.</li><li>Google (Tag Manager / Analytics): page-view "
         "analytics on the hosted site.</li><li>Our hosting provider: compute and storage.</li><li>Our email provider: "
         "service email.</li></ul><p>Enterprise customers are told about subprocessor changes in advance.</p>"),
        ("rights", "Your rights", f"<p>You can ask us in writing to delete your data or to send you a copy of it. Most of it is editable in the "
         f"app; for anything else, or to make a GDPR or CCPA request, write to {c}. We will make best efforts to "
         f"comply within 90 days. We may need to verify your identity first, and we may decline or limit a request "
         f"where the law allows or requires it, for example where we must keep data for legal or security reasons.</p>"),
        ("legal", "Legal protections", "<p>We may access, preserve and disclose data when we believe in good faith "
         "that it is necessary to: comply with applicable law, regulation, legal process or a lawful government "
         "request; enforce our Terms; detect, prevent or address fraud, abuse, security or technical issues; protect "
         "the rights, property or safety of League of Models, our users or the public; or establish or defend legal "
         "claims. If we are involved in a merger, acquisition, financing, reorganization or sale of assets, data may "
         "be transferred as part of that transaction, subject to this policy. We may also use aggregated or "
         "de-identified data that cannot reasonably be used to identify you for any lawful purpose. Nothing in this "
         "policy limits these rights.</p>"),
        ("changes", "Changes to this policy", "<p>We reserve the right to change this policy at any time and without "
         "notice. The “Last updated” date above shows the latest revision, and continuing to use the Service means "
         "you accept the current version.</p>"),
        ("contact", "Contact", f"<p>Privacy questions: {c}.</p>"),
    ]
    return league.shell("Privacy Policy", "How League of Models handles your data.",
                        _doc("Privacy Policy", "What we collect, why, how long we keep it, and your rights.", sections), "/privacy", tab="none")


def security_page():
    c = _contact()
    cards = [
        ("shield", "No traffic, no keys", "League of Models only recommends models. Your agents call providers with their "
         "own keys: we never proxy prompts or responses and store no provider or router keys."),
        ("key", "Credentials", "Passwords are hashed with scrypt and a per-user salt and compared in constant time. "
         "Session tokens and API keys are 256-bit random values stored only as an HMAC-SHA256. API keys carry "
         "scopes (read, choose) and an optional expiry, and record when and from where they were last used."),
        ("lock", "Sessions", "HttpOnly, SameSite=Lax cookies, Secure and HSTS on HTTPS. State-changing requests need a "
         "CSRF header and a same-origin check. Sign-in and sign-up are rate-limited per IP. Users can see their "
         "active sessions and sign any of them out."),
        ("terminal", "Browser hardening", "A strict Content-Security-Policy (no inline script), X-Frame-Options DENY, nosniff "
         "and a strict referrer policy on every page. Showdown apps run in a sandboxed frame with no network."),
        ("users", "Access control", "Workspaces are isolated tenants. Roles (owner, admin, member, viewer) control who can "
         "change providers, keys, webhooks and membership; every such change is written to the workspace audit log."),
        ("zap", "Signed webhooks", "Route-change events are signed with HMAC-SHA256 over a timestamp and the body, "
         "with a per-workspace secret you can rotate. Webhooks go only to public HTTPS addresses and never follow redirects."),
        ("layers", "Data at rest", "Chooser log requests and answers and webhook signing secrets are encrypted with "
         "authenticated encryption; credentials an agent's request happens to contain are removed before it is stored. "
         "The database files are readable only by the service, and retention limits are enforced on a schedule."),
    ]
    grid = "".join(f'<div class="card trust-card"><svg class="i"><use href="/assets/icons.svg#{i}"/></svg><h3>{esc(h)}</h3><p>{esc(p)}</p></div>'
                   for i, h, p in cards)
    body = (f'<article class="post legal"><header class="post-head"><h1>Security at League of Models</h1>'
            f'<p class="lead">How we protect your workspace, and what we deliberately never touch.</p></header>'
            f'<div class="trust-grid">{grid}</div>'
            '<section><h2>Data flow</h2><p>Your agent sends a compact description of the call it is about to make (or reads an '
            'alias route). We answer with a model, provider and fallbacks. Your agent then calls the provider directly. '
            'Market data (prices and benchmarks) is fetched from public sources on a schedule.</p></section>'
            '<section><h2>Compliance</h2><p>A SOC 2 Type II audit is not complete yet. Enterprise customers can request our '
            'security questionnaire answers, data processing agreement (DPA) and subprocessor list.</p></section>'
            '<section><h2>Self-hosting</h2><p>The same codebase runs on your own infrastructure (Python standard library '
            'only, one SQLite file), with no analytics and no outbound calls except to the public data sources.</p></section>'
            f'<section><h2>Report a vulnerability</h2><p>Write to {c}. We acknowledge reports within two business days and '
            'do not take legal action against good-faith research.</p></section>'
            '<p><a href="/status">System status →</a> · <a href="/privacy">Privacy Policy</a> · <a href="/terms">Terms</a></p></article>')
    return league.shell("Security", "How League of Models protects your workspace.", body, "/security", tab="none")


def status_data(now=None):
    """Live health: the API, the market snapshot's age, and each data source's last fetch."""
    now = now or time.time()
    cfg = load_config()
    st = load_status()
    off = disabled_sources(cfg)
    sources = []
    for name in SOURCES:
        if name in off:
            continue
        e = st.get(name) or {}
        every = interval_seconds(cfg, name)
        age = now - e["fetched_at"] if e.get("fetched_at") else None
        state = "operational" if age is not None and age < 3 * every else "degraded"
        if age is None and e.get("ok") is False:
            state = "down"
        sources.append({"name": name, "state": state, "last_fetch": e.get("fetched_at"), "every_minutes": round(every / 60),
                        "ok": e.get("ok"), "records": e.get("records")})
    snap_age = now - LATEST.stat().st_mtime if LATEST.exists() else None
    market = "operational" if snap_age is not None and snap_age < 6 * 3600 else ("degraded" if snap_age is not None else "down")
    degraded = sum(s["state"] != "operational" for s in sources)
    overall = "operational" if market == "operational" and degraded <= 2 else ("down" if market == "down" else "degraded")
    return {"overall": overall, "now": now,
            "components": [{"name": "API and app", "state": "operational"},
                           {"name": "Market snapshot", "state": market, "age_seconds": snap_age}],
            "sources": sources}


def status_page():
    d = status_data()
    label = {"operational": "Operational", "degraded": "Degraded", "down": "Down"}
    head = {"operational": "All systems operational", "degraded": "Some systems degraded", "down": "Major outage"}[d["overall"]]

    def ago(ts):
        if not ts:
            return "never"
        s = d["now"] - ts
        return "just now" if s < 90 else f"{round(s / 60)} min ago" if s < 5400 else f"{round(s / 3600)} h ago" if s < 172800 else f"{round(s / 86400)} d ago"

    comp = "".join(f'<li><span>{esc(c["name"])}</span><span class="st st-{c["state"]}">{label[c["state"]]}</span></li>' for c in d["components"])
    src = "".join(f'<li><span>{esc(s["name"])}<small>refreshed {ago(s["last_fetch"])} · every {s["every_minutes"]} min</small></span>'
                  f'<span class="st st-{s["state"]}">{label[s["state"]]}</span></li>' for s in d["sources"])
    body = (f'<article class="post legal status-page"><header class="post-head"><h1>System status</h1></header>'
            f'<div class="card status-banner st-{d["overall"]}"><span class="dot"></span><b>{head}</b></div>'
            f'<h2>Service</h2><ul class="card status-list">{comp}</ul>'
            f'<h2>Data sources</h2><ul class="card status-list">{src}</ul>'
            '<p class="muted">A source shown as degraded keeps its last good data; picks are recomputed from what is '
            'available. Machine-readable: <a href="/api/public/status">/api/public/status</a>.</p></article>')
    return league.shell("Status", "Live status of League of Models.", body, "/status", tab="none")


PAGES = {"/terms": terms_page, "/privacy": privacy_page, "/security": security_page, "/status": status_page}
