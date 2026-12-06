// Marketing pages: live highlights, pricing cards and table, sign-in / sign-up.
(function () {
    "use strict";
    const $ = (s, el = document) => el.querySelector(s);
    const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
    const icon = (n) => `<svg class="i"><use href="/assets/icons.svg#${n}"/></svg>`;
    const getJSON = (u) => fetch(u, { credentials: "same-origin" }).then((r) => (r.ok ? r.json() : Promise.reject(r)));
    const post = (u, body) => fetch(u, { method: "POST", credentials: "same-origin", headers: { "Content-Type": "application/json", "X-Requested-With": "modelfit" }, body: JSON.stringify(body) })
        .then(async (r) => { const j = await r.json().catch(() => ({})); if (!r.ok) throw Object.assign(new Error(j.error || r.statusText), { status: r.status }); return j; });
    const usd = (x) => (x === 0 ? "Free" : x < 0.01 ? "$" + x.toFixed(4) : x < 1 ? "$" + x.toFixed(3) : "$" + x.toFixed(2));
    const ago = (iso) => { const s = (Date.now() - Date.parse(iso)) / 1000; return s < 90 ? "just now" : s < 5400 ? Math.round(s / 60) + " min ago" : s < 129600 ? Math.round(s / 3600) + " h ago" : Math.round(s / 86400) + " d ago"; };

    // contact links follow the deployment's configured address
    getJSON("/api/config").then((c) => {
        if (!c.contact_email) return;
        document.querySelectorAll("[data-contact]").forEach((a) => { a.href = "mailto:" + c.contact_email; });
        document.querySelectorAll("[data-contact-text]").forEach((el) => { el.textContent = c.contact_email; });
    }).catch(() => {});

    const nav = $("#siteNav");
    if (nav) { const f = () => nav.classList.toggle("scrolled", window.scrollY > 8); window.addEventListener("scroll", f, { passive: true }); f(); }

    // ── landing: live numbers and today's picks ──
    if ($("#ppRows")) {
        getJSON("/api/public/highlights").then((h) => {
            if (!h.ready) { $("#ppUpdated").textContent = "collecting data…"; return; }
            const set = (k, v) => { const el = document.querySelector(`[data-stat="${k}"]`); if (el) el.textContent = v; };
            set("models", h.models); set("benchmarks", h.benchmarks); set("sources", h.sources);
            $("#ppUpdated").textContent = "updated " + ago(h.generated_at);
            $("#ppRows").innerHTML = h.picks.map((p) => `<div class="pp-row"><span class="pp-alias">${esc(p.alias)}</span>
                <div style="min-width:0"><div class="pp-model" title="${esc(p.model)}">${esc(p.name)}</div><div class="pp-sub">${usd(p.cost)}/M · via ${esc(p.provider.replace(/ \(.*\)$/, ""))}</div><div class="fitbar"><b style="width:${p.fit}%"></b></div></div>
                <div class="pp-fit"><b>${p.fit.toFixed(1)}</b><span>fit</span></div></div>`).join("");
            const coding = h.picks.find((p) => p.alias === "Coding");
            if (coding && $("#apiModel")) $("#apiModel").textContent = `"${coding.model}"`;
        }).catch(() => { $("#ppUpdated").textContent = "offline"; });
    }

    // ── pricing cards (landing + pricing page) ──
    let PLANS = null, ME = null;
    function planCard(key, p, interval) {
        const price = p.price[interval], monthly = interval === "year" ? Math.round(price / 12) : price;
        const cta = key === "free" ? (ME && ME.authenticated ? ["Open the app", "/app", "btn"] : ["Start free", "/signup", "btn"])
            : [ME && ME.authenticated ? `Upgrade to ${p.label}` : `Start with ${p.label}`, `#checkout:${key}`, p.popular ? "btn btn-primary" : "btn"];
        return `<div class="card plan ${p.popular ? "popular" : ""}">${p.popular ? '<span class="pill grad">Most popular</span>' : ""}
            <div><h3>${esc(p.label)}</h3><div class="tag-line">${esc(p.tagline)}</div></div>
            <div class="price"><b>$${monthly}</b><span>${price ? "/ month" + (interval === "year" ? ", billed yearly" : "") : "forever"}</span></div>
            ${p.per_seat_note ? `<div class="muted" style="font-size:.84rem;margin-top:-10px">${esc(p.per_seat_note)}</div>` : ""}
            <ul>${p.highlights.map((h) => `<li>${icon("check")}<span>${esc(h)}</span></li>`).join("")}</ul>
            <a class="${cta[2]} btn-block" href="${cta[1]}" data-plan="${key}">${esc(cta[0])}</a></div>`;
    }
    function renderPlans() {
        const box = $("#plans");
        if (!box || !PLANS) return;
        const interval = box.dataset.interval || "month";
        box.innerHTML = ["free", "pro", "team"].filter((k) => PLANS.plans[k]).map((k) => planCard(k, PLANS.plans[k], interval)).join("");
        renderCompare();
    }
    function renderCompare() {
        const t = $("#compare");
        if (!t || !PLANS) return;
        const keys = ["free", "pro", "team"], P = PLANS.plans;
        const fmt = (v) => (v === null ? "Unlimited" : typeof v === "number" ? v.toLocaleString() : v);
        const limits = [["aliases", "Model aliases"], ["fallbacks", "Fallback models per alias"], ["api_requests_per_day", "API requests / day"], ["api_keys", "API keys"], ["members", "Seats"], ["history_days", "Pick history (days)"]];
        const yes = `<td class="yes">${icon("check")}<span class="sr-only">Included</span></td>`, no = '<td class="no">—<span class="sr-only">Not included</span></td>';
        const group = (label) => `<tr class="group"><th scope="rowgroup" colspan="${keys.length + 1}">${label}</th></tr>`;
        const rows = [group("Included in every plan"), `<tr><th scope="row">Chooser API for agents (Hermes plugin) &amp; stable alias routes</th>${keys.map(() => yes).join("")}</tr>`,
            `<tr><th scope="row">Live matrix, leaderboard &amp; methodology</th>${keys.map(() => yes).join("")}</tr>`, group("Limits")]
            .concat(limits.map(([k, l]) => `<tr><th scope="row">${l}</th>${keys.map((p) => `<td>${fmt(P[p].limits[k])}</td>`).join("")}</tr>`))
            .concat([group("Features")])
            .concat(Object.entries(PLANS.features).map(([k, l]) => `<tr><th scope="row">${esc(l)}</th>${keys.map((p) => (P[p].features[k] ? yes : no)).join("")}</tr>`));
        const price = (k) => (P[k].price && P[k].price.month ? `$${P[k].price.month}<small> / month</small>` : "Free");
        t.innerHTML = `<caption class="sr-only">Plan comparison</caption><thead><tr><th scope="col">Compare plans</th>${keys.map((k) => `<th scope="col">${esc(P[k].label)}<div class="th-price">${price(k)}</div></th>`).join("")}</tr></thead><tbody>${rows.join("")}</tbody>`;
    }
    if ($("#plans")) {
        Promise.all([getJSON("/api/plans"), getJSON("/api/me").catch(() => ({}))]).then(([p, me]) => { PLANS = p; ME = me; renderPlans(); });
        document.addEventListener("click", (e) => {
            const tg = e.target.closest("[data-interval-set]");
            if (tg) {
                $("#plans").dataset.interval = tg.dataset.intervalSet;
                document.querySelectorAll("[data-interval-set]").forEach((b) => b.classList.toggle("on", b === tg));
                renderPlans();
            }
            const a = e.target.closest('a[href^="#checkout:"]');
            if (a) {
                e.preventDefault();
                const plan = a.dataset.plan, interval = $("#plans").dataset.interval || "month";
                if (!ME || !ME.authenticated) { location.href = `/signup?plan=${plan}&interval=${interval}`; return; }
                a.classList.add("disabled"); a.textContent = "Opening checkout…";
                post("/api/billing/checkout", { plan, interval }).then((r) => { location.href = r.url; })
                    .catch((err) => { renderPlans(); const n = document.createElement("div"); n.className = "form-error"; n.setAttribute("role", "alert"); n.textContent = err.message; $("#plans").after(n); setTimeout(() => n.remove(), 8000); });
            }
        });
    }

    // ── sign in / sign up / forgot / reset / verify / invite ──
    const form = $("#authForm");
    if (form) {
        const qs = new URLSearchParams(location.search), token = qs.get("token") || "";
        const mode = location.pathname.replace(/^\/+|\/+$/g, "") || "login";
        const err = $("#authError"), ok = $("#authOk"), btn = $("#authSubmit");
        const show = (el, on) => { el.hidden = !on; };
        const fail = (x) => { err.textContent = x.message || String(x); err.hidden = false; btn.disabled = false; };
        const success = (html) => { ok.innerHTML = html; ok.hidden = false; err.hidden = true; };
        let invite = null;
        const setup = (o) => {
            document.title = o.title + " — League of Models";
            $("#authTitle").textContent = o.title; $("#authSub").textContent = o.sub || "";
            show($("#nameField"), !!o.name); show($("#emailField"), o.email !== false); show($("#passwordField"), o.password !== false);
            show($("#forgotLink"), !!o.forgot); show($("#termsNote"), !!o.terms);
            btn.textContent = o.button; show(btn, !!o.button);
            $("#authAlt").innerHTML = o.alt || "";
            $("#password").autocomplete = o.newPassword ? "new-password" : "current-password";
            $("#password").placeholder = o.newPassword ? "At least 8 characters" : "Your password";
        };
        const SIGNUP = { title: "Create your workspace", sub: "Free forever: 5 aliases and 1,000 API requests a day. No credit card.", name: true, terms: true, newPassword: true,
            button: "Create free account", alt: 'Already have an account? <a href="/login">Sign in</a>' };
        const LOGIN = { title: "Welcome back", sub: "Sign in to your League of Models workspace.", forgot: true, button: "Sign in",
            alt: 'New to League of Models? <a href="/signup">Create a free account</a>' };
        const MODES = {
            signup: SIGNUP, login: LOGIN,
            forgot: { title: "Reset your password", sub: "Enter your account's email and we'll send you a link to choose a new password.", password: false,
                button: "Send reset link", alt: '<a href="/login">Back to sign in</a>' },
            reset: { title: "Choose a new password", sub: "Signing in with the new password signs you out everywhere else.", email: false, newPassword: true,
                button: "Save password and sign in", alt: '<a href="/login">Back to sign in</a>' },
            verify: { title: "Confirming your email…", email: false, password: false, button: "" },
            invite: { title: "Checking your invitation…", email: false, password: false, button: "" },
        };
        setup(MODES[mode] || LOGIN);
        $("#pwToggle").addEventListener("click", (e) => {
            const pw = $("#password"), on = pw.type === "password";
            pw.type = on ? "text" : "password"; e.currentTarget.textContent = on ? "Hide" : "Show";
            e.currentTarget.setAttribute("aria-pressed", String(on)); e.currentTarget.setAttribute("aria-label", on ? "Hide password" : "Show password");
        });
        if (qs.get("email")) $("#email").value = qs.get("email");

        if (mode === "verify") {
            post("/api/auth/verify", { token }).then((r) => {
                setup({ title: "Email confirmed", sub: "Thanks. Your workspace is fully set up.", email: false, password: false, button: "" });
                $("#authAlt").innerHTML = `<a class="btn btn-primary" href="${esc(r.next || "/app")}">Continue to the app</a>`;
            }).catch((x) => { setup({ title: "That link didn't work", email: false, password: false, button: "", alt: '<a href="/app">Open the app</a> to send a new link.' }); fail(x); });
        }
        if (mode === "invite") {
            getJSON("/api/invites/lookup?token=" + encodeURIComponent(token)).then((inv) => {
                invite = inv;
                const who = inv.invited_by ? `${inv.invited_by} invited you` : "You're invited";
                const sub = `${who} to join ${inv.workspace} as ${inv.role === "admin" ? "an admin" : "a " + inv.role}.`;
                if (inv.signed_in_as && inv.signed_in_as === inv.email) {
                    setup({ title: `Join ${inv.workspace}`, sub, email: false, password: false, button: "Accept invitation" });
                } else if (inv.signed_in_as) {
                    setup({ title: `Join ${inv.workspace}`, sub, email: false, password: false, button: "" });
                    fail(new Error(`This invitation is for ${inv.email}, but you're signed in as ${inv.signed_in_as}.`));
                    $("#authAlt").innerHTML = '<a href="#" id="switchAcct">Sign out and use the invited address</a>';
                    $("#switchAcct").addEventListener("click", (e) => { e.preventDefault(); post("/api/auth/logout", {}).then(() => location.reload()); });
                } else {
                    setup(inv.has_account ? { ...LOGIN, title: `Join ${inv.workspace}`, sub, alt: "" } : { ...SIGNUP, title: `Join ${inv.workspace}`, sub, button: "Create account and join", alt: "" });
                    $("#email").value = inv.email; $("#email").readOnly = true;
                }
            }).catch(() => { setup({ title: "Invitation not found", sub: "It may have expired, been revoked or already been used. Ask the person who invited you for a new one.", email: false, password: false, button: "", alt: '<a href="/login">Sign in</a>' }); });
        }

        form.addEventListener("submit", (e) => {
            e.preventDefault();
            err.hidden = true; btn.disabled = true;
            const email = $("#email").value, password = $("#password").value;
            let job;
            if (mode === "forgot") {
                job = post("/api/auth/forgot", { email }).then(() => {
                    success(`If an account exists for <b>${esc(email)}</b>, a reset link is on its way. It works for 1 hour.`);
                    btn.disabled = false; btn.textContent = "Send again";
                });
            } else if (mode === "reset") {
                job = post("/api/auth/reset", { token, password }).then((r) => { location.href = r.next || "/app"; });
            } else if (mode === "invite" && invite) {
                const accept = () => post("/api/invites/accept", { token }).then((r) => { location.href = r.next || "/app"; });
                if (invite.signed_in_as) job = accept();
                else if (invite.has_account) job = post("/api/auth/login", { email, password }).then(accept);
                else job = post("/api/auth/signup", { email, password, name: $("#name").value, invite: token }).then((r) => { location.href = r.next || "/app"; });
            } else {
                const signup = mode === "signup";
                const body = { email, password };
                if (signup) body.name = $("#name").value;
                job = post(signup ? "/api/auth/signup" : "/api/auth/login", body).then((r) => {
                    const plan = qs.get("plan");
                    if (signup && (plan === "pro" || plan === "team")) {
                        return post("/api/billing/checkout", { plan, interval: qs.get("interval") || "month" }).then((c) => { location.href = c.url; })
                            .catch(() => { location.href = r.next; });
                    }
                    location.href = qs.get("next") && qs.get("next").startsWith("/") && !qs.get("next").startsWith("//") ? qs.get("next") : (r.next || "/app");
                });
            }
            job.catch(fail);
        });
    }
})();
