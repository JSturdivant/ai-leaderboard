// League of Models app (short name: LOM).
// Market data comes from /api/snapshot (the global build); the workspace (aliases, weights, caps, current models)
// from /api/workspace. Scores are computed server-side; cost basis, efficiency frontier, alias fits and picks are
// recomputed here with the same arithmetic so every control feels instant. Saves go to the workspace API.
(function () {
    "use strict";

    const CHANNELS = ["primary", "openrouter", "nous"];
    const CHANNEL_NAME = { primary: "primary", openrouter: "OpenRouter", nous: "Nous Portal" };
    const providerLabel = (id) => (((DATA.config.providers || {}).catalog || {})[id] || {}).label || id;
    function approvedText() {
        const p = DATA.config.providers;
        if (!p || p.all) return "every provider";
        return p.approved.length ? p.approved.map(providerLabel).join(", ") : "no providers";
    }
    const FREE_X = 0.004; // where cost-0 models sit on the log axis
    const X_MIN = 0.003;
    const LAB_NAMES = {
        openai: "OpenAI", anthropic: "Anthropic", google: "Google", meta: "Meta", "x-ai": "xAI", mistralai: "Mistral",
        deepseek: "DeepSeek", qwen: "Qwen", "z-ai": "Z.ai", moonshotai: "Moonshot", minimax: "MiniMax", nvidia: "NVIDIA",
        xiaomi: "Xiaomi", tencent: "Tencent", amazon: "Amazon", cohere: "Cohere", other: "Other",
    };
    const LAB_COLORS = {
        openai: "#10a37f", anthropic: "#e07a45", google: "#4285f4", meta: "#8b5cf6", "x-ai": "#94a3b8", mistralai: "#f97316",
        deepseek: "#6366f1", qwen: "#ec4899", "z-ai": "#14b8a6", moonshotai: "#eab308", minimax: "#f43f5e", nvidia: "#84cc16",
        xiaomi: "#06b6d4", tencent: "#0ea5e9", amazon: "#a16207", cohere: "#c084fc", other: "#64748b",
    };
    const BLEND_LABEL = { "3:1": "blended 3:1 in:out", "1:1": "blended 1:1 in:out", "1:0": "input price", "0:1": "output price" };
    const BLENDS = ["usage", "3:1", "1:1", "1:0", "0:1"];
    const PREF_KEY = "lom-prefs-v1";
    const VIEWS = ["modes", "chooser", "chooser-report", "auto-alias", "deals", "matrix", "leaderboard", "methodology", "settings"];
    // The top nav has one entry per group: Modes, the two products (Auto-Chooser: controls + reporting; Auto-Alias),
    // The League (deals, matrix, leaderboard) and Methodology. Each grouped view keeps its own hash and a sub-nav.
    const NAV_GROUP = { modes: "modes", chooser: "chooser", "chooser-report": "chooser", "auto-alias": "alias", deals: "league", matrix: "league", leaderboard: "league", methodology: "methodology" };
    const LEAGUE = ["deals", "matrix", "leaderboard"];
    const icon = (n) => `<svg class="i"><use href="/assets/icons.svg#${n}"/></svg>`;

    const $ = (id) => document.getElementById(id);
    const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
    const clamp = (x, lo, hi) => Math.max(lo, Math.min(hi, x));

    // ── state ────────────────────────────────────────────────────────────────────────
    let DATA = null;
    let ME = { authenticated: false, mode: "selfhost" };  // /api/me
    let WS = null;                                        // /api/workspace
    let PRESETS = {};                                     // the snapshot's preset aliases (the build's own fits use these)
    let byId = {};
    let charts = [];
    let lastMtime = null;
    let selectedId = null;
    let showAllRows = false;
    let topLabs = [];

    const DEFAULTS = {
        dim: "cat:coding", blend: "usage", fade: 90, hide: 0, q: "", labsOff: [], frontier: true, caps: true, grid: false, mineOnly: false,
        minScore: 50, fEfficient: false, fFree: false, fTools: false, fConfident: false,
        sort: { key: "usd", dir: 1 }, capOverride: {}, floorOverride: {}, current: {}, weights: {}, wOpen: {}, wCatOpen: {},
    };
    const P = loadPrefs();
    // View preferences live in this browser; weights, caps and current models live in the workspace (server).
    function loadPrefs() {
        let saved = {};
        try { saved = JSON.parse(localStorage.getItem(PREF_KEY) || "{}"); } catch (e) { /* ignore */ }
        // 3:1 was the default before the workspace cost basis: a saved 3:1 is that default, not a choice, so it moves
        // to "usage" (the basis picks and routes use on the server) once; a ratio chosen after this is kept
        if (!saved.blendV2) { if (saved.blend === "3:1") saved.blend = "usage"; saved.blendV2 = true; }
        if (!BLENDS.includes(saved.blend)) delete saved.blend;
        return { ...DEFAULTS, ...saved, weights: {}, capOverride: {}, floorOverride: {}, current: {} };
    }
    function savePrefs() {
        try { const { weights, capOverride, floorOverride, current, ...rest } = P; localStorage.setItem(PREF_KEY, JSON.stringify(rest)); } catch (e) { /* private mode */ }
    }
    // ── plan helpers ────────────────────────────────────────────────────────────────
    const ent = () => (ME.workspace && ME.workspace.entitlements) || { features: {}, limits: {} };
    const can = (f) => !!ent().features[f];
    const isGuest = () => !ME.authenticated;
    const cloud = () => ME.mode === "cloud";

    // ── formatting ───────────────────────────────────────────────────────────────────
    function usd(x) {
        if (x == null) return "—";
        if (x === 0) return "Free";
        if (x < 0.01) return "$" + x.toFixed(4);
        if (x < 1) return "$" + x.toFixed(3);
        return "$" + x.toFixed(2);
    }
    const num1 = (x) => (x == null ? "—" : x.toFixed(1));
    const usdM = (x) => (x === 0 ? "Free" : usd(x) + "/M");
    function ago(sec) {
        if (sec == null) return "never";
        if (sec < 90) return Math.round(sec) + "s ago";
        if (sec < 5400) return Math.round(sec / 60) + " min ago";
        if (sec < 129600) return Math.round(sec / 3600) + " h ago";
        return Math.round(sec / 86400) + " d ago";
    }
    function toast(msg) {
        const t = $("toast");
        t.textContent = msg; t.hidden = false;
        clearTimeout(toast._t);
        toast._t = setTimeout(() => (t.hidden = true), 3500);
    }
    async function api(method, url, body) {
        const r = await fetch(url, { method, credentials: "same-origin", headers: { "Content-Type": "application/json", "X-Requested-With": "lom" }, body: body === undefined ? undefined : JSON.stringify(body) });
        const out = await r.json().catch(() => ({}));
        if (!r.ok) throw Object.assign(new Error(out.error || r.statusText), { status: r.status, body: out });
        return out;
    }
    // A 402 from the API (or a locked control) opens the upgrade dialog; anything else is a toast.
    // TEMPORARY: until billing is enabled, Free workspaces never get the upgrade popup (it would block saving); a toast instead.
    function apiFail(e) {
        if (e.status === 402 && ME.workspace && ME.workspace.effective_plan === "free") return toast(e.message || "Not available on your plan");
        if (e.status === 402) return openUpgrade(e.body && e.body.feature, e.message);
        if (e.status === 401 && cloud()) return openSignup();
        toast(e.message || "Something went wrong");
    }

    // ── derived per-model values ─────────────────────────────────────────────────────
    // The cost basis: "usage" is the workspace's own (its agents' token mix, learned by the server; the standard
    // 3:1 until it has one), the others are fixed input:output ratios. Cached input is priced at an offer's
    // cache-read price, or its input price when it has none (lom/workload.py, docs/COST_BASIS.md).
    // The workspace's cost basis: what the server prices picks, best fit models and Auto-Alias routes on.
    const workspaceBlend = () => {
        const b = (DATA && DATA.config && DATA.config.blend) || { input: 3, output: 1 };
        return { input: +b.input || 0, cached: +b.cached || 0, output: +b.output || 0 };
    };
    // The basis this browser views League prices on (the Cost basis select): the workspace's, or a fixed ratio.
    const blendObj = () => {
        if (P.blend === "usage") return workspaceBlend();
        const [i, o] = P.blend.split(":").map(Number); return { input: i, cached: 0, output: o };
    };
    const blendPrice = (c, b) => (c.in * b.input + (c.cr == null ? c.in : c.cr) * b.cached + c.out * b.output) / (b.input + b.cached + b.output);
    function describeBlend(b) {
        const c = +b.cached || 0, inp = (+b.input || 0) + c, out = +b.output || 0;
        if (!out) return "input price";
        if (!inp) return "output price";
        const r = inp / out, share = c / inp;
        return `${r >= 10 ? Math.round(r) : +r.toFixed(1)}:1 input:output${share >= 0.005 ? `, ${Math.round(share * 100)}% of input cached` : ""}`;
    }
    const basisInfo = () => {
        const cb = DATA && DATA.config && DATA.config.cost_basis;
        return cb || { source: "standard", label: describeBlend((DATA && DATA.config && DATA.config.blend) || { input: 3, output: 1 }) };
    };
    const BASIS_SOURCE = { usage: "your agents' usage", standard: "the standard ratio", custom: "your custom ratio" };
    const blendLabel = () => (P.blend === "usage" ? `${basisInfo().label}, ${BASIS_SOURCE[basisInfo().source] || "cost basis"}` : BLEND_LABEL[P.blend]);

    // The cheapest offer for a model on cost basis b: {v: blended $/M, ch: channel, c: offer}, or null.
    function cheapest(m, b) {
        let best = null;
        for (const ch of CHANNELS) {
            for (const c of m.cost.channels[ch] || []) {
                const v = blendPrice(c, b);
                if (!best || v < best.v - 1e-12) best = { v, ch, c };
            }
        }
        return best;
    }
    // _cost/_ch/_cand: the price on the viewed basis (League views: matrix, leaderboard, table, model details).
    // _wcost/_wcand: the price on the workspace's basis, which modes always use (price limits, best fit, Auto-Alias),
    // so a mode card's Best fit model is the model its alias serves whatever basis the League pages are viewed on.
    function prepare() {
        const b = blendObj(), wb = P.blend === "usage" ? null : workspaceBlend();
        byId = {};
        for (const m of DATA.models) {
            byId[m.id] = m;
            const best = cheapest(m, b), wbest = wb ? cheapest(m, wb) : best;
            m._cost = best ? best.v : null;
            m._ch = best ? best.ch : null;
            m._cand = best ? best.c : null;
            m._wcost = wbest ? wbest.v : null;
            m._wcand = wbest ? wbest.c : null;
            m._lab = labKey(m);
        }
        const counts = {};
        for (const m of DATA.models) if (Object.keys(m.scores).length) counts[m._lab] = (counts[m._lab] || 0) + 1;
        topLabs = Object.keys(counts).sort((a, b2) => counts[b2] - counts[a]).slice(0, 12);
    }
    function labKey(m) { const v = m.vendor === "meta-llama" ? "meta" : m.vendor; return v; }
    const labGroup = (m) => (topLabs.includes(m._lab) ? m._lab : "other");
    const labName = (g) => LAB_NAMES[g] || g.replace(/(^|-)(\w)/g, (_, a, c) => (a ? " " : "") + c.toUpperCase());
    function labColor(g) {
        if (LAB_COLORS[g]) return LAB_COLORS[g];
        let h = 0; for (const ch of g) h = (h * 31 + ch.charCodeAt(0)) % 360;
        return `hsl(${h} 55% 55%)`;
    }

    function dimInfo(m, dim = P.dim) {
        const [kind, key] = dim.split(":");
        if (kind === "cat") {
            const x = m.scores[key];
            return x ? { s: x.s, conf: x.confident, cov: x.cov, n: x.n } : null;
        }
        const f = fitOf(m, key), share = fitCovOf(m, key);
        return f == null ? null : { s: f, conf: (share || 0) >= 0.8, cov: share, n: null };
    }
    function dimLabel(dim = P.dim) {
        const [kind, key] = dim.split(":");
        return kind === "cat" ? DATA.config.categories[key].label : `${key} fit`;
    }
    function dimShort(dim = P.dim) { const [k, v] = dim.split(":"); return k === "cat" ? DATA.config.categories[v].short : v + " fit"; }
    const usd100 = (cost, s) => (cost === 0 ? 0 : cost / Math.max(s, DATA.config.score_floor_for_ratio) * 100);

    function pareto(points) { // points: [{id, cost, s}] -> Set(id) not beaten on both axes
        let best = -Infinity; const out = new Set();
        for (const p of [...points].sort((a, b) => a.cost - b.cost || b.s - a.s)) if (p.s > best) { out.add(p.id); best = p.s; }
        return out;
    }

    function age(m) { return m.age_days == null ? null : m.age_days; }
    function fadeOf(m) {
        const a = age(m), cfg = DATA.config.age;
        if (!P.fade || a == null) return 1;
        const span = cfg.faded_days - cfg.fresh_days;
        return 1 - (1 - cfg.min_opacity) * clamp((a - P.fade) / span, 0, 1);
    }
    const matchesQuery = (m) => P.q && (m.id + " " + m.name).toLowerCase().includes(P.q.toLowerCase());

    function visibleModels() {
        return DATA.models.filter((m) => {
            if (m._cost == null) return false;
            if (P.labsOff.includes(labGroup(m))) return false;
            if (P.hide && age(m) != null && age(m) > P.hide) return false;
            return true;
        });
    }

    // ── alias weights and fit (mirrors lom/picks.py + scoring.py) ────────────
    // Effective weights for an alias: its definition's defaults, overlaid (unless `useEdits` is false) with
    // this browser's slider edits. cats: {category: weight}; metrics: {category: {benchmark: weight}},
    // limited to benchmarks that have a usable scale. A weight of 0 switches that item off.
    function aliasWeights(name, useEdits = true) {
        const a = DATA.config.aliases[name], o = (useEdits && P.weights[name]) || {}, cats = {}, metrics = {};
        // iterate categories in the alias's own order (as the Python build does) so float sums match exactly
        const order = [...Object.keys(a.weights), ...Object.keys(DATA.config.categories).filter((c) => !(c in a.weights))];
        for (const [c, cdef] of order.map((c) => [c, DATA.config.categories[c]])) {
            cats[c] = o.cats && o.cats[c] !== undefined ? o.cats[c] : (a.weights[c] || 0);
            const cfgOver = (a.metric_weights && a.metric_weights[c]) || {};
            metrics[c] = {};
            for (const k of new Set([...Object.keys(cdef.metrics), ...Object.keys(cfgOver)])) {
                if (!(DATA.metrics[k] && DATA.metrics[k].scale)) continue;
                const ov = o.metrics && o.metrics[c] && o.metrics[c][k];
                metrics[c][k] = ov !== undefined ? ov : (cfgOver[k] !== undefined ? cfgOver[k] : cdef.metrics[k]);
            }
        }
        return { cats, metrics };
    }
    // Python-style round(x, d): correctly rounded on the stored binary value, exact ties to even.
    // (Math.round(x*10)/10 and toFixed both break ties differently and can disagree with the Python build.)
    function pyRound(x, d) {
        const s = x.toFixed(Math.min(d + 25, 100)), cut = s.indexOf(".") + 1 + d;
        if (/^50*$/.test(s.slice(cut))) {
            const trunc = s.slice(0, cut), last = Number(trunc[trunc.length - 1]);
            return last % 2 === 0 ? Number(trunc) : Number((Number(trunc) + Math.pow(10, -d)).toFixed(d));
        }
        return Number(x.toFixed(d));
    }
    const round1 = (x) => pyRound(x, 1), round2 = (x) => pyRound(x, 2);
    // Exactly-rounded sum, the same algorithm as Python's math.fsum (Shewchuk partials, half-even finish), so a fit
    // computed here equals the one the build computes to the last bit. Plain addition can differ at decimal ties.
    function fsum(xs) {
        const p = [];
        for (let x of xs) {
            let i = 0;
            for (let y of p) {
                if (Math.abs(x) < Math.abs(y)) { const t = x; x = y; y = t; }
                const hi = x + y, lo = y - (hi - x);
                if (lo) p[i++] = lo;
                x = hi;
            }
            p.length = i; p.push(x);
        }
        let n = p.length, hi = 0, lo = 0;
        if (n > 0) {
            hi = p[--n];
            while (n > 0) {
                const x = hi, y = p[--n];
                hi = x + y; lo = y - (hi - x);
                if (lo !== 0) break;
            }
            if (n > 0 && ((lo < 0 && p[n - 1] < 0) || (lo > 0 && p[n - 1] > 0))) {
                const y = lo * 2, x = hi + y;
                if (y === x - hi) hi = x;
            }
        }
        return hi;
    }
    const fitCaches = {};
    const invalidateFit = (name) => { if (name) delete fitCaches[name]; else Object.keys(fitCaches).forEach((k) => delete fitCaches[k]); };
    // The snapshot's own fits are exact when this alias is an untouched preset (same definition, no metric weights,
    // no weight edits); anything else is recomputed here with the build's exact arithmetic.
    function usesBackendFit(name) {
        const a = DATA.config.aliases[name], pre = PRESETS[name];
        if (P.weights[name] || !pre || (a.metric_weights && Object.keys(a.metric_weights).length)) return false;
        const { preset, ...def } = a;
        return stable(def) === stable(pre) && DATA.models.length && DATA.models[0].fit && name in DATA.models[0].fit;
    }
    // Market priors: each use case's median score. An untested benchmark (or a missing use case) counts at the
    // prior instead of being skipped, so thinly tested models are not flattered (same rules as scoring.py).
    const priorOf = (c) => { const p = (DATA.config.scoring || {}).priors; return p && p[c] != null ? p[c] : null; };
    // Use cases that count for an alias: weight > 0 and at least one benchmark still switched on.
    const activeCats = (w) => Object.keys(w.cats).filter((c) => w.cats[c] > 0 && Object.values(w.metrics[c] || {}).some((x) => x > 0));
    // Category scores as this alias sees them (same rules as scoring.composite).
    function computeCats(m, w) {
        const sc = DATA.config.scoring, out = {};
        for (const [c, mw] of Object.entries(w.metrics)) {
            const entries = Object.entries(mw).filter(([, x]) => x > 0), total = fsum(entries.map(([, x]) => x));
            const have = entries.filter(([k]) => m.metrics[k] && m.metrics[k].s != null);
            if (!have.length || total <= 0) continue;
            const haveW = fsum(have.map(([, x]) => x)), cov = haveW / total;
            if (cov < sc.min_coverage) continue;
            const raw = fsum(have.map(([k, x]) => x * m.metrics[k].s)) / haveW, prior = priorOf(c);
            const s = prior == null ? raw : (raw * haveW + prior * (total - haveW)) / total;
            out[c] = { s: round1(s), raw: round1(raw), cov: round2(cov), n: have.length, confident: cov >= sc.confident_coverage };
        }
        return out;
    }
    function computeFit(m, name, minShare) {
        const w = aliasWeights(name), cats = computeCats(m, w), a = DATA.config.aliases[name];
        const used = activeCats(w).map((c) => [c, w.cats[c]]), total = fsum(used.map(([, x]) => x));
        const have = used.filter(([c]) => cats[c]);
        const share = total > 0 ? fsum(have.map(([, x]) => x)) / total : 0;
        let fit = null;
        if (have.length && share >= (minShare ?? a.min_share ?? 0.6)) {
            const vals = used.map(([c, x]) => [cats[c] ? cats[c].s : priorOf(c), x]).filter(([v]) => v != null);
            fit = round1(fsum(vals.map(([v, x]) => v * x)) / fsum(vals.map(([, x]) => x)));
        }
        return { fit, share: round2(share), cats };
    }
    // {fit, share, cats} for a model under an alias's effective weights.
    function fitInfo(m, name) {
        if (usesBackendFit(name)) return { fit: m.fit[name], share: m.fit_cov[name], cats: m.scores };
        const cache = fitCaches[name] || (fitCaches[name] = {});
        return cache[m.id] || (cache[m.id] = computeFit(m, name));
    }
    const fitOf = (m, name) => fitInfo(m, name).fit;
    const fitCovOf = (m, name) => fitInfo(m, name).share;

    // ── alias picks (mirrors lom/scoring.py) ─────────────────────────────────
    function effectiveCap(name) {
        const o = P.capOverride[name];
        if (o === undefined) return DATA.config.aliases[name].max_cost;
        return o === "none" ? null : o;
    }
    function effectiveFloor(name) {
        const o = P.floorOverride[name];
        if (o === undefined) return DATA.config.aliases[name].min_cost || null;
        return o === "none" ? null : o || null;
    }
    const aliasLimits = (name) => ({ ...DATA.config.aliases[name], max_cost: effectiveCap(name), min_cost: effectiveFloor(name) });
    function eligible(m, a) {
        const c = m._wcost;
        if (c == null) return false;
        if (a.max_cost != null && c > a.max_cost + 1e-12) return false;
        if (a.min_cost && c < a.min_cost - 1e-12) return false;
        const req = a.require || [];
        if (req.includes("free") && c !== 0) return false;
        if (req.includes("tools") && !m.tools) return false;
        if (req.includes("reasoning") && !m.reasoning) return false;
        if (a.min_context && (m.ctx || 0) < a.min_context) return false;
        return true;
    }
    // ── best fit (mirrors lom/scoring.py): the price limit filters, the mode's priorities rank ─────────
    // Automatic priorities score a typical (medium-complexity) request, as the Auto-Chooser would weigh one.
    const AUTO_PRIORITIES = { performance: 0.55, cost: 0.30, speed: 0.10 }, COST_LO = 0.01, COST_HI = 50, NEUTRAL_PTS = 50;
    function normPriorities(t) {
        const v = { performance: +(t && t.performance) || 0, cost: +(t && t.cost) || 0, speed: +(t && t.speed) || 0 };
        let total = fsum(Object.values(v).filter((x) => x > 0)), src = v;
        if (total <= 0) { src = AUTO_PRIORITIES; total = fsum(Object.values(AUTO_PRIORITIES)); }
        return { performance: pyRound(Math.max(src.performance, 0) / total, 4), cost: pyRound(Math.max(src.cost, 0) / total, 4), speed: pyRound(Math.max(src.speed, 0) / total, 4) };
    }
    // The priorities a mode ranks by: the card's (live) draft, else the alias definition's; null = automatic.
    function modeTradeoff(name) {
        if (modeOf(name)) { const t = chDraft(name).tradeoff; return t ? { performance: t.performance / 100, cost: t.cost / 100, speed: t.speed / 100 } : null; }
        const t = (DATA.config.aliases[name] || {}).tradeoff;
        return t && typeof t === "object" ? t : null;
    }
    const modePriorities = (name) => normPriorities(modeTradeoff(name));
    function costPts(cost) {
        if (cost == null) return null;
        if (cost <= COST_LO) return 100;
        return Math.max(0, Math.min(100, 100 * (Math.log(COST_HI) - Math.log(cost)) / (Math.log(COST_HI) - Math.log(COST_LO))));
    }
    const speedPts = (m) => (m.latency && typeof m.latency.index === "number" ? m.latency.index : NEUTRAL_PTS);
    function bestFitScore(fit, cost, m, pri) {
        if (fit == null || cost == null) return null;
        return round1(pri.performance * fit + pri.cost * costPts(cost) + pri.speed * speedPts(m));
    }
    const rankVal = (c) => (c.score == null ? c.fit : c.score);
    const byBestFit = (x, y) => rankVal(y) - rankVal(x) || x.cost - y.cost;
    function aliasState(name) {
        const a = aliasLimits(name), pri = modePriorities(name);
        const all = [], ok = [];
        let unscored = 0;
        for (const m of DATA.models) {
            const f = fitOf(m, name);
            if (m._wcost != null && f == null && eligible(m, a)) unscored++;
            if (m._wcost == null || f == null) continue;
            const c = { id: m.id, cost: m._wcost, fit: f, score: bestFitScore(f, m._wcost, m, pri) };
            all.push(c);
            if (eligible(m, a)) ok.push(c);
        }
        // Fallback: nothing inside the limits has enough data (typical for a free-only mode), so rank the eligible
        // models on whatever data they do have rather than showing nothing (mirrors lom/picks.py).
        let fallback = false;
        if (!ok.length && unscored) {
            for (const m of DATA.models) {
                if (m._wcost == null || !eligible(m, a)) continue;
                const info = computeFit(m, name, 0);
                if (info.fit == null) continue;
                const c = { id: m.id, cost: m._wcost, fit: info.fit, score: bestFitScore(info.fit, m._wcost, m, pri) };
                all.push(c); ok.push(c); fallback = true;
            }
            if (fallback) unscored = 0;
        }
        const ranked = [...ok].sort(byBestFit);
        const out = { a, pri, auto: !modeTradeoff(name), fallback, n: ok.length, unscored, ranked, top: ranked[0] || null, current: null };
        const curId = P.current[name] !== undefined ? P.current[name] : DATA.config.current_models[name];
        if (curId) {
            const cur = all.find((c) => c.id === curId);
            if (!cur) out.current = { id: curId, status: byId[curId] ? "no_data" : "unknown" };
            else {
                const inSet = ok.find((c) => c.id === curId);
                const better = ok.filter((c) => c.id !== curId && c.cost <= cur.cost + 1e-12 && rankVal(c) > rankVal(cur)).sort(byBestFit);
                out.current = { id: curId, status: inSet ? "ok" : "ineligible", fit: cur.fit, score: cur.score, cost: cur.cost, rank: inSet ? ranked.findIndex((c) => c.id === curId) + 1 : null, better: better.slice(0, 3) };
            }
        }
        return out;
    }

    // ── status / polling ─────────────────────────────────────────────────────────────
    async function getJSON(url, opts) {
        const r = await fetch(url, opts);
        if (!r.ok) throw Object.assign(new Error(r.statusText), { status: r.status });
        return r.json();
    }
    function sourceState(name, st, interval) {
        if (!st || !st.fetched_at) return st && st.error ? "err" : "none";
        if (st.ok === false) return "err";
        return (Date.now() / 1000 - st.fetched_at) > interval * 60 * 2.5 ? "stale" : "ok";
    }
    function renderStatus(st) {
        const pill = $("statusDot"), text = $("statusText");
        const sources = (DATA && DATA.sources) || {};
        const live = st.sources || {};
        const dots = [];
        for (const [name, meta] of Object.entries(sources)) {
            const s = live[name] || meta;
            const state = sourceState(name, s, meta.interval_minutes);
            dots.push(`<span title="${esc(s.error || "")}"><i class="dot ${state === "none" ? "" : state}"></i>${esc(meta.label.replace(/ \(.*\)/, ""))}<em>${esc(ago(s.fetched_at ? st.now - s.fetched_at : null))}</em></span>`);
        }
        $("sourceDots").innerHTML = dots.join("");
        if (st.running) { pill.className = "dot busy"; text.textContent = "Refreshing… " + (st.step || ""); }
        else if (st.generated_ts) {
            const stale = Object.entries(sources).some(([n, m]) => ["err", "stale"].includes(sourceState(n, live[n] || m, m.interval_minutes)));
            pill.className = "dot " + (stale ? "stale" : "ok");
            text.innerHTML = `Live<span class="st-age"> · ${esc(ago(st.now - st.generated_ts))}</span>`;
            $("statusPill").title = `Market data built ${ago(st.now - st.generated_ts)} · click for every source`;
        } else { pill.className = "dot"; text.textContent = st.scheduler ? "Waiting for first data…" : "No data (refresh disabled)"; }
        $("refreshBtn").hidden = !st.can_refresh;
        $("refreshBtn").disabled = !!st.running;
    }
    async function poll() {
        let st;
        try { st = await getJSON("/api/status"); } catch (e) { $("statusText").textContent = "Server unreachable"; $("statusDot").className = "dot err"; return schedulePoll(10000); }
        if (lastMtime !== null && st.generated_ts && st.generated_ts !== lastMtime) {
            // never swap the page out from under a slider the user is dragging; try again shortly
            if (pointerDown || Date.now() - lastSliderInput < 2000) return schedulePoll(1000);
            // a rebuild we caused ourselves (saving weights) is not news worth a toast
            await loadData(Date.now() - lastOwnSave > 60000);
        } else if (!DATA && st.generated_ts) {
            await loadData(false);
        }
        lastMtime = st.generated_ts;
        if (!DATA) { $("emptyState").hidden = false; $("emptyDetail").textContent = st.running ? `Fetching… ${st.step || ""}` : (st.last_error || "Waiting for the first refresh to start."); }
        renderStatus(st);
        if (DATA) renderSources(st);
        schedulePoll(st.running ? 2000 : 15000);
    }
    function schedulePoll(ms) { clearTimeout(poll._t); poll._t = setTimeout(poll, ms); }

    async function loadData(announce) {
        let snap;
        try {
            snap = await getJSON("/api/snapshot");
        } catch (e) { if (e.status !== 404) console.error(e); return; }
        DATA = snap;
        PRESETS = DATA.config.aliases;
        if (!weightsReady) await initWeights(); else applyWorkspace(WS);
        if (pendingViewQs) { applyViewState(pendingViewQs); pendingViewQs = null; }
        prepare();
        $("emptyState").hidden = true; $("mainContent").hidden = false;
        renderAll();
        renderDeals();
        if (announce) toast("Market data updated");
    }
    // The workspace's alias definitions replace the snapshot's presets in everything the page computes.
    function applyWorkspace(ws) {
        if (!ws || !DATA) return;
        DATA.config.aliases = ws.alias_defs;
        ensureModeAliases();
        DATA.config.current_models = ws.current_models || {};
        if (P.dim.startsWith("alias:") && !ws.alias_defs[P.dim.slice(6)]) P.dim = "cat:coding";  // that alias is gone
    }

    // ── charts ───────────────────────────────────────────────────────────────────────
    const css = (v) => getComputedStyle(document.documentElement).getPropertyValue(v).trim();
    function withAlpha(color, a) {
        if (color.startsWith("#")) {
            const n = parseInt(color.slice(1), 16);
            return `rgba(${(n >> 16) & 255},${(n >> 8) & 255},${n & 255},${a})`;
        }
        return color.replace(")", ` / ${a})`);
    }
    function destroyCharts() { charts.forEach((c) => c.destroy()); charts = []; }

    // The model each alias runs today (set per alias in the workspace).
    const currentModelFor = (name) => (P.current[name] !== undefined ? P.current[name] : DATA.config.current_models[name]) || null;
    function currentSelection() {
        return Object.keys(DATA.config.aliases).map((alias) => { const id = currentModelFor(alias); return { alias, id, m: id ? byId[id] : null }; });
    }
    function renderMineNote() {
        const el = $("mineNote");
        if (!el) return;
        if (!P.mineOnly) { el.hidden = true; return; }
        const notSet = [], missing = [], noData = [];
        for (const { alias, id, m } of currentSelection()) {
            if (!id) notSet.push(alias);
            else if (!m) missing.push(`${alias} → ${id}`);
            else if (!dimInfo(m)) noData.push(`${alias} → ${m.name.replace(/^[^:]+: /, "")}`);
        }
        const parts = ["Showing only the models your aliases use today (set under <i>Tune → Model you use today</i> on each alias card)."];
        if (notSet.length) parts.push(`<b>Not set:</b> ${notSet.map(esc).join(", ")}.`);
        if (missing.length) parts.push(`<b>Not in the catalogue:</b> ${missing.map(esc).join("; ")}.`);
        if (noData.length) parts.push(`<b>No ${esc(dimLabel())} score:</b> ${noData.map(esc).join("; ")}.`);
        el.innerHTML = parts.join(" ");
        el.hidden = false;
    }
    // Draws each alias's name beside its point (only for datasets flagged aliasLabels).
    const aliasLabelPlugin = {
        id: "aliasLabels",
        afterDatasetsDraw(chart) {
            const ctx = chart.ctx, area = chart.chartArea, placed = [], dots = [];
            chart.data.datasets.forEach((ds, i) => { if (ds.aliasLabels) chart.getDatasetMeta(i).data.forEach((el) => dots.push(el)); });
            // a label may not overlap another label or any dot; try right, left, above, below
            const overlaps = (a, b) => a.x < b.x + b.w && a.x + a.w > b.x && a.y < b.y + b.h && a.y + a.h > b.y;
            const blocked = (r) => placed.some((p) => overlaps(r, p)) || dots.some((d) => overlaps(r, { x: d.x - 12, y: d.y - 12, w: 24, h: 24 }));
            chart.data.datasets.forEach((ds, i) => {
                if (!ds.aliasLabels) return;
                const meta = chart.getDatasetMeta(i);
                if (meta.hidden) return;
                ctx.save();
                const size = ds.labelSize || 12;
                ctx.font = `700 ${size}px ${Chart.defaults.font.family}`;
                ctx.fillStyle = ds.labelColor; ctx.textBaseline = "top"; ctx.textAlign = "left";
                meta.data.forEach((el, j) => {
                    const text = ds.data[j].label, w = ctx.measureText(text).width, h = size * 1.25;
                    const cands = [{ x: el.x + 14, y: el.y - h / 2 }, { x: el.x - 14 - w, y: el.y - h / 2 },
                        { x: el.x - w / 2, y: el.y - 14 - h }, { x: el.x - w / 2, y: el.y + 14 }].map((c) => ({ ...c, w, h }));
                    const inside = (r) => r.x >= area.left && r.x + r.w <= area.right && r.y >= area.top && r.y + r.h <= area.bottom;
                    const pick = cands.find((r) => inside(r) && !blocked(r)) || cands.find(inside) || cands[0];
                    placed.push(pick);
                    ctx.fillText(text, pick.x, pick.y + 1);
                });
                ctx.restore();
            });
        },
    };

    function buildChart(canvas, dim, mini) {
        const textColor = css("--text-secondary"), grid = css("--chart-grid");
        const vis = visibleModels();
        const rows = vis.map((m) => ({ m, di: dimInfo(m, dim) })).filter((r) => r.di);
        const front = pareto(rows.map((r) => ({ id: r.m.id, cost: r.m._cost, s: r.di.s })));
        const q = !!P.q;

        const groups = {};
        for (const r of rows) (groups[labGroup(r.m)] = groups[labGroup(r.m)] || []).push(r);
        const order = Object.keys(groups).sort((a, b) => (a === "other") - (b === "other") || groups[b].length - groups[a].length);
        const datasets = P.mineOnly ? [] : order.map((g) => {
            const base = labColor(g), list = groups[g];
            const pts = list.map((r) => ({ x: r.m._cost > 0 ? r.m._cost : FREE_X, y: r.di.s, m: r.m, di: r.di, dim }));
            const hit = list.map((r) => matchesQuery(r.m));
            const fade = list.map((r, i) => (q ? (hit[i] ? 1 : Math.min(0.18, fadeOf(r.m))) : fadeOf(r.m)));
            return {
                label: labName(g), data: pts, order: 2,
                backgroundColor: list.map((r, i) => withAlpha(base, r.di.conf ? fade[i] * 0.9 : fade[i] * 0.25)),
                borderColor: list.map((r, i) => (hit[i] ? css("--text-primary") : withAlpha(base, Math.max(0.25, fade[i])))),
                borderWidth: list.map((r, i) => (hit[i] ? 3 : 1.5)),
                pointRadius: list.map((r, i) => (hit[i] ? 9 : (mini ? 3 : 3.5) + (mini ? 2 : 3) * fade[i])),
                pointHoverRadius: 11, pointHitRadius: 8,
            };
        });

        // models the workspace runs today; aliases sharing a model share a point
        const mine = [], byModel = {};
        for (const { alias, m } of currentSelection()) {
            const di = m && dimInfo(m, dim);
            if (!m || !di || m._cost == null) continue;
            if (byModel[m.id]) { byModel[m.id].aliases.push(alias); continue; }
            byModel[m.id] = { x: m._cost > 0 ? m._cost : FREE_X, y: di.s, m, di, dim, aliases: [alias] };
            mine.push(byModel[m.id]);
        }
        mine.forEach((p) => { p.label = p.aliases.join(" / "); p.alias = p.label; });
        const scaleOn = P.mineOnly ? mine : rows;
        const maxCost = scaleOn.reduce((mx, r) => Math.max(mx, r.m._cost), P.mineOnly ? 0.5 : 1);
        const xMax = maxCost * (P.mineOnly ? 3 : 1.8);
        if (P.frontier && !P.mineOnly) {
            const line = rows.filter((r) => front.has(r.m.id)).sort((a, b) => a.m._cost - b.m._cost)
                .map((r) => ({ x: r.m._cost > 0 ? r.m._cost : FREE_X, y: r.di.s }));
            if (line.length) line.push({ x: xMax, y: line[line.length - 1].y });
            datasets.push({ label: "Efficiency frontier", data: line, showLine: true, stepped: "after", borderDash: [6, 4], borderWidth: 1.5,
                borderColor: css("--text-muted"), pointRadius: 0, pointHitRadius: 0, fill: false, order: 1 });
        }
        if (mine.length && P.mineOnly) {
            datasets.push({ label: "My aliases", data: mine, aliasLabels: true, labelColor: css("--text-primary"), labelSize: mini ? 11 : 13,
                pointStyle: "circle", pointRadius: mini ? 7 : 10, pointHoverRadius: 12, pointHitRadius: 10, borderWidth: 2.5, order: 0,
                backgroundColor: mine.map((p) => withAlpha(labColor(labGroup(p.m)), p.di.conf ? 0.9 : 0.3)),
                borderColor: mine.map((p) => labColor(labGroup(p.m))) });
        } else if (mine.length) {
            datasets.push({ label: "Your aliases", data: mine, pointStyle: "rectRot", pointRadius: 10, borderWidth: 2.5,
                backgroundColor: "rgba(0,0,0,0)", borderColor: css("--text-primary"), order: 0 });
        }

        const annotations = {};
        if (P.caps) {
            annotations.free = { type: "box", xMin: X_MIN, xMax: 0.0058, backgroundColor: withAlpha("#34d399", 0.12), borderWidth: 0,
                label: { display: !mini, content: "Free", position: "start", color: css("--text-muted"), font: { size: 10 }, backgroundColor: "transparent", rotation: 0, yAdjust: -2 } };
            const byCap = {};
            for (const name of Object.keys(DATA.config.aliases)) {
                const cap = effectiveCap(name);
                if (cap) (byCap[cap] = byCap[cap] || []).push(name);
            }
            Object.entries(byCap).forEach(([cap, names], i) => {
                annotations["cap" + i] = { type: "line", scaleID: "x", value: Number(cap), borderColor: css("--text-muted"), borderWidth: 1, borderDash: [3, 4],
                    label: { display: !mini, content: names.join(" / ") + " ≤ $" + Number(cap), position: i % 2 ? "end" : "start", rotation: 90,
                        color: css("--text-muted"), backgroundColor: "transparent", font: { size: 10 }, xAdjust: -9 } };
            });
        }

        const fs = mini ? 10 : 11;
        const chart = new Chart(canvas.getContext("2d"), {
            type: "scatter", data: { datasets },
            options: {
                responsive: true, maintainAspectRatio: false, animation: false,
                interaction: { mode: "nearest", intersect: true },
                onClick: (evt, els, ch) => {
                    if (!els.length) return;
                    const raw = ch.data.datasets[els[0].datasetIndex].data[els[0].index];
                    if (raw && raw.m) select(raw.m.id);
                },
                onHover: (evt, els) => { evt.native.target.style.cursor = els.length ? "pointer" : "default"; },
                plugins: {
                    legend: { display: !mini && !P.mineOnly, position: "top", onClick: () => {}, labels: { color: textColor, usePointStyle: true, boxWidth: 8, font: { size: 11 }, padding: 14,
                        generateLabels: (ch) => Chart.defaults.plugins.legend.labels.generateLabels(ch).map((l) => {
                            const g = order[l.datasetIndex];
                            if (g) { l.fillStyle = labColor(g); l.strokeStyle = labColor(g); }
                            else if (ch.data.datasets[l.datasetIndex].label === "Your aliases") { l.fillStyle = "rgba(0,0,0,0)"; l.strokeStyle = textColor; }
                            return l;
                        }) } },
                    title: { display: mini, text: dimLabel(dim), color: textColor, font: { size: 12, weight: "600" } },
                    annotation: { annotations },
                    tooltip: {
                        backgroundColor: css("--bg-card"), titleColor: css("--text-primary"), bodyColor: css("--text-secondary"),
                        borderColor: css("--accent"), borderWidth: 1, padding: 12, displayColors: false, cornerRadius: 8,
                        filter: (item) => item.raw && item.raw.m,
                        callbacks: {
                            title: (items) => { const m = items[0].raw.m; return m.name + (items[0].raw.alias ? `  ★ your ${items[0].raw.alias}` : ""); },
                            label: (item) => tooltipLines(item.raw),
                        },
                    },
                },
                scales: {
                    x: { type: "logarithmic", min: X_MIN, max: xMax,
                        title: { display: true, text: `Lowest available cost, $/M tokens (${blendLabel()})`, color: textColor, font: { size: fs + 1, weight: "600" } },
                        grid: { color: grid },
                        afterBuildTicks: (axis) => { const t = []; for (let e = -2; e <= 3; e++) [1, 3].forEach((k) => { let v = k * Math.pow(10, e); v = Number(v.toPrecision(2)); if (v >= 0.01 && v <= axis.max * 1.01) t.push({ value: v }); }); t.unshift({ value: FREE_X }); axis.ticks = t; },
                        ticks: { color: textColor, font: { size: fs }, callback: (v) => (v === FREE_X ? "Free" : "$" + v) } },
                    y: { min: 0, max: 100, title: { display: true, text: dimLabel(dim) + " score (0–100)", color: textColor, font: { size: fs + 1, weight: "600" } },
                        grid: { color: grid }, ticks: { color: textColor, font: { size: fs } } },
                },
            },
        });
        charts.push(chart);
    }

    function tooltipLines(raw) {
        const m = raw.m, di = raw.di, c = m._cand;
        const lines = [
            `${dimLabel(raw.dim)}: ${num1(di.s)}` + (di.n ? `  (${Math.round(di.cov * 100)}% coverage, ${di.n} metrics${di.conf ? "" : " — thin"})` : (di.conf ? "" : "  (thin coverage)")),
            `$/100 pts: ${usd(usd100(m._cost, di.s))}`,
            `Cost: ${usd(m._cost)}/M  (in ${usd(c.in)} / out ${usd(c.out)})`,
            `via ${c.provider} · ${CHANNEL_NAME[m._ch]}${c.note ? " · " + c.note : ""}`,
            m.released ? `Released ${m.released}${age(m) != null ? ` (${age(m)} days ago)` : ""}` : "",
            "Click for details",
        ];
        return lines.filter(Boolean);
    }

    let chartsStale = true;
    const currentView = () => (VIEWS.includes(P.view) ? P.view : "modes");
    // Charts only draw while the matrix is on screen (a hidden canvas has no size); otherwise they redraw on show.
    function renderCharts() { if (currentView() === "matrix" && !$("mainContent").hidden) drawCharts(); else chartsStale = true; }
    const renderChartsIfVisible = renderCharts;
    function drawCharts() {
        chartsStale = false;
        destroyCharts();
        const grid = P.grid;
        $("chartBox").hidden = grid; $("chartGrid").hidden = !grid;
        renderMineNote();
        if (!grid) { buildChart($("scatterChart"), P.dim, false); return; }
        const box = $("chartGrid"); box.innerHTML = "";
        for (const cat of Object.keys(DATA.config.categories)) {
            const d = document.createElement("div"); d.className = "mini";
            const cv = document.createElement("canvas"); d.appendChild(cv); box.appendChild(d);
            buildChart(cv, "cat:" + cat, true);
        }
    }

    // ── chooser modes: each alias card is a Chooser mode ─────────────────────────────
    // Mode fit (weights, cap, requirements) is the alias tuning above. The Chooser part (tradeoff, constraints, options)
    // is edited here and saved to PUT /api/workspace/chooser; the default mode is chosen with the star on each card.
    let MODES = null;                    // GET /api/chooser/modes: {default_mode, data: [mode]}
    const CH = {};                       // editable drafts per mode name
    const EFFORTS = ["minimal", "low", "medium", "high", "xhigh"];
    const TR_KEYS = [["performance", "Performance"], ["cost", "Cost"], ["speed", "Latency"]];
    const TR_PRESETS = [["Quality", 80, 10, 10], ["Balanced", 50, 30, 20], ["Thrifty", 20, 70, 10], ["Fast", 30, 20, 50]];
    const TR_DEFAULT = { performance: 50, cost: 30, speed: 20 };
    const modeOf = (name) => (MODES && MODES.data ? MODES.data.find((m) => m.name === name) : null);
    const chRO = () => isGuest();
    const chId = (name, k) => "ch-" + String(name).replace(/[^\w-]/g, "_") + "-" + k;
    async function loadModes() {
        try { MODES = await getJSON("/api/chooser/modes"); } catch (e) { MODES = null; }
        ensureModeAliases();
    }
    // A preset mode the workspace has not saved (the virtual Default) still gets a card, scored from the preset's definition.
    function ensureModeAliases() {
        if (!DATA || !MODES || !MODES.data) return;
        const al = DATA.config.aliases, add = {};
        for (const m of MODES.data) if (m.source === "preset" && !al[m.name] && PRESETS[m.name]) add[m.name] = PRESETS[m.name];
        if (Object.keys(add).length) DATA.config.aliases = { ...add, ...al };
    }
    function pctTriple(t) {
        const s = (t.performance || 0) + (t.cost || 0) + (t.speed || 0) || 1;
        const p = Math.round(100 * (t.performance || 0) / s), c = Math.round(100 * (t.cost || 0) / s);
        return { performance: p, cost: c, speed: Math.max(0, 100 - p - c) };
    }
    function chDraft(name) {
        if (!CH[name]) {
            const m = modeOf(name) || {}, c = m.constraints || {}, o = m.options || {}, arr = (x) => (Array.isArray(x) ? [...x] : []);
            CH[name] = {
                tradeoff: m.tradeoff ? pctTriple(m.tradeoff) : null,
                constraints: { models: arr(c.models), exclude_models: arr(c.exclude_models), vendors: arr(c.vendors), exclude_vendors: arr(c.exclude_vendors),
                    countries: arr(c.countries), exclude_countries: arr(c.exclude_countries), max_cost_per_request: c.max_cost_per_request ?? null, providers: Array.isArray(c.providers) ? [...c.providers] : null },
                options: { reasoning_effort: o.reasoning_effort || "auto", max_reasoning_effort: o.max_reasoning_effort || null, min_switch_gain: o.min_switch_gain ?? null,
                    sufficiency: o.sufficiency == null ? "auto" : o.sufficiency },
            };
        }
        return CH[name];
    }
    function chPayload(name) {
        const d = chDraft(name), t = d.tradeoff;
        return { tradeoff: t ? { performance: t.performance / 100, cost: t.cost / 100, speed: t.speed / 100 } : null, constraints: JSON.parse(JSON.stringify(d.constraints)), options: { ...d.options } };
    }
    function approvedProviderIds() {
        const p = DATA.config.providers || {};
        const cat = Object.keys((p.catalog || {}));
        return p.all || !Array.isArray(p.approved) ? cat : p.approved;
    }
    // A stacked bar for a tradeoff (null = automatic).
    function tradeoffBar(t) {
        if (!t) return `<div class="tbar-auto" title="The Auto-Chooser weighs performance, cost and speed by how hard each request looks">Automatic · by task complexity</div>`;
        const p = pctTriple(t);
        return `<div class="tbar" role="img" aria-label="Performance ${p.performance}%, cost ${p.cost}%, latency ${p.speed}%" title="Performance ${p.performance}% · Cost ${p.cost}% · Latency ${p.speed}%">
            <i class="tb-p" style="width:${p.performance}%"></i><i class="tb-c" style="width:${p.cost}%"></i><i class="tb-s" style="width:${p.speed}%"></i></div>
            <div class="tbar-legend"><span><i class="tb-p"></i>Perf ${p.performance}%</span><span><i class="tb-c"></i>Cost ${p.cost}%</span><span><i class="tb-s"></i>Latency ${p.speed}%</span></div>`;
    }
    function defaultModelText(dm) {
        if (!dm) return `<span class="muted">none yet</span>`;
        const m = byId[dm.model], nm = m ? shortName(m) : bareName(dm.model);
        return `<b data-model="${esc(dm.model)}" class="dm-name" title="${esc(dm.model)}">${esc(nm)}</b>${dm.provider ? ` <span class="muted">via ${esc(dm.provider)}</span>` : ""}${dm.pinned ? ` <span class="badge lock" title="You pinned this model for the alias">Pinned</span>` : ""}`;
    }
    function modeHead(name) {
        const m = modeOf(name);
        if (!m) return "";
        const def = m.is_default || (MODES && MODES.default_mode === name);
        return `${m.source === "preset" ? `<span class="badge lock" title="Built-in preset, not saved to your workspace yet. Changing any setting saves it.">Preset</span>` : ""}`
            + (def ? `<span class="pill good" title="The Auto-Chooser uses it when an agent names no mode">Default mode</span>` : "");
    }
    function modeStar(name) {
        const m = modeOf(name);
        if (!m) return "";
        const def = m.is_default || (MODES && MODES.default_mode === name);
        return `<button type="button" class="btn btn-ghost btn-icon defmode" data-defmode="${esc(name)}" aria-pressed="${def}" ${chRO() ? "disabled" : ""} title="${def ? "The default mode: the Auto-Chooser uses it when an agent names none" : "Make " + esc(name) + " the default mode (the Auto-Chooser uses it when an agent names none)"}" aria-label="Default mode: ${esc(name)}${def ? " (selected)" : ""}">${icon("star")}</button>`;
    }
    // which product a setting on a mode card feeds: both (the shared criteria and the best fit model), the Auto-Chooser (per call) or Auto-Alias
    const PTAG = { both: ["both", "Both", "Used by the Auto-Chooser and Auto-Alias"], ch: ["ch", "Auto-Chooser", "Used by the Auto-Chooser, per call"], al: ["al", "Auto-Alias", "Kept current by Auto-Alias"] };
    const ptag = (k) => `<span class="ptag ${PTAG[k][0]}" title="${PTAG[k][2]}">${PTAG[k][1]}</span>`;
    // Under the Best fit model: the alias that serves it (Auto-Alias and the Auto-Chooser's default model for the mode both
    // follow the #1 fit exactly), or, when the alias is pinned, the model they use instead.
    function bestFitUse(name, bestId) {
        const m = modeOf(name), dm = m && m.default_model;
        if (!dm) return "";
        if (dm.pinned && dm.model !== bestId) return `<div class="hp-pin">${icon("lock")}<span>Pinned: Auto-Alias and the Auto-Chooser use ${defaultModelText({ ...dm, pinned: false })} instead.</span><a href="#auto-alias">Change</a></div>`;
        if (m.source === "preset") return "";
        return `<div class="hp-use"><span>Auto-Alias serves it as</span><a class="ad-link" href="#auto-alias" title="${esc(name)}'s alias: its fallbacks and history">${icon("route")}<code>${esc(envName(name))}</code></a></div>`;
    }
    // — priorities: the soft 3-way tradeoff, edited on the card (the hard price limit is the cap below it) —
    function triParts(t) { return [["performance", t.performance], ["cost", t.cost], ["speed", t.speed]]; }
    function triText(t) { return `Performance ${t.performance}%, cost ${t.cost}%, latency ${t.speed}%`; }
    function triControl(name) {
        if (!modeOf(name)) return "";
        const d = chDraft(name), auto = !d.tradeoff, t = d.tradeoff || TR_DEFAULT, ro = chRO();
        const a = t.performance, b = t.performance + t.cost;
        const segs = triParts(t).map(([k, v], i) => `<i class="tri-seg tb-${k[0]}" data-triseg="${k}" style="width:${v}%"><span>${v >= 16 ? `${TR_KEYS[i][1]} ${v}%` : v >= 7 ? `${v}%` : ""}</span></i>`).join("");
        const handle = (i, pos, label, lo, hi) => `<span class="tri-h" role="slider" tabindex="${auto || ro ? -1 : 0}" data-trih="${i}" style="left:${pos}%"
            aria-label="${label}" aria-valuemin="${lo}" aria-valuemax="${hi}" aria-valuenow="${pos}" aria-valuetext="${triText(t)}" ${auto || ro ? 'aria-disabled="true"' : ""}></span>`;
        const presets = TR_PRESETS.map(([l, p, c, sp]) => `<button type="button" class="chip ${!auto && p === t.performance && c === t.cost ? "on" : ""}" data-chpreset="${esc(name)}|${p}|${c}|${sp}" title="Performance ${p}%, cost ${c}%, latency ${sp}%" ${ro ? "disabled" : ""}>${l}</button>`).join("");
        return `<div class="pri" data-pri="${esc(name)}">
            <div class="pri-head"><span class="lbl">Priorities ${ptag("both")}</span><span class="pri-hint" title="A soft preference: among the models inside the price limit, how much performance (the fit from performance tuning), price and response time count. It ranks the best fit model, which Auto-Alias serves and the Auto-Chooser starts from, and weighs each Auto-Chooser call. It never lets a model past the price limit.">soft · ranks the models within the limits</span></div>
            <div class="tri ${auto ? "is-auto" : ""} ${ro ? "is-ro" : ""}" data-tri="${esc(name)}">
                <div class="tri-track">${auto ? `<span class="tri-auto" title="The best fit model is ranked as a typical request: performance 58%, cost 32%, latency 10%">Automatic: leans to performance on hard requests, to cost and latency on easy ones</span>` : segs}</div>
                ${auto ? "" : handle(0, a, "Performance versus cost", 0, b) + handle(1, b, "Cost versus latency", a, 100)}</div>
            ${auto ? "" : `<div class="tbar-legend" data-trileg>${triParts(t).map(([k, v], i) => `<span><i class="tb-${k[0]}"></i>${TR_KEYS[i][1]} <b data-trilegv="${k}">${v}%</b></span>`).join("")}</div>`}
            <div class="chip-row tri-presets" aria-label="Priority presets">${presets}<button type="button" class="chip ${auto ? "on" : ""}" data-chautobtn="${esc(name)}" title="Let the Auto-Chooser decide per request, by how hard it looks" ${ro ? "disabled" : ""}>Auto</button></div>
        </div>`;
    }
    // The priorities rank the card's best fit: re-rank it (and an open explanation) as they move.
    function rerankAlias(name) {
        const card = aliasCardEl(name), body = card && card.querySelector("[data-body]");
        if (body) body.innerHTML = aliasBody(name);
        if (!$("fitModal").hidden && fitState.alias === name) renderFit();
    }
    // Update the control in place (no re-render), so a drag in progress is not interrupted.
    function updateTri(name) {
        rerankAlias(name);
        const box = document.querySelector(`#aliasGrid [data-tri="${CSS.escape(name)}"]`);
        if (!box) return;
        const d = chDraft(name);
        if (!d.tradeoff || box.classList.contains("is-auto")) { box.closest("[data-pri]").outerHTML = triControl(name); return; }
        const t = d.tradeoff, a = t.performance, b = t.performance + t.cost;
        triParts(t).forEach(([k, v], i) => {
            const seg = box.querySelector(`[data-triseg="${k}"]`);
            if (!seg) return;
            seg.style.width = v + "%";
            seg.firstElementChild.textContent = v >= 16 ? `${TR_KEYS[i][1]} ${v}%` : v >= 7 ? `${v}%` : "";
            const lv = box.parentElement.querySelector(`[data-trilegv="${k}"]`); if (lv) lv.textContent = v + "%";
        });
        box.querySelectorAll("[data-trih]").forEach((h) => {
            const i = +h.dataset.trih, pos = i ? b : a;
            h.style.left = pos + "%"; h.setAttribute("aria-valuenow", pos); h.setAttribute("aria-valuetext", triText(t));
            h.setAttribute("aria-valuemin", i ? a : 0); h.setAttribute("aria-valuemax", i ? 100 : b);
        });
        box.closest("[data-pri]").querySelectorAll("[data-chpreset]").forEach((c) => { const [, p, cc] = c.dataset.chpreset.split("|"); c.classList.toggle("on", +p === a && +cc === t.cost); });
    }
    // Move boundary i (0: performance|cost, 1: cost|latency) to pos (0-100).
    function setTriBoundary(name, i, pos) {
        const d = chDraft(name), t = d.tradeoff || (d.tradeoff = { ...TR_DEFAULT });
        let a = t.performance, b = t.performance + t.cost;
        pos = Math.round(Math.max(0, Math.min(100, pos)));
        if (i === 0) a = Math.min(pos, b); else b = Math.max(pos, a);
        d.tradeoff = { performance: a, cost: b - a, speed: 100 - b };
    }
    function bindTri(grid) {
        let drag = null;
        const posOf = (track, x) => { const r = track.getBoundingClientRect(); return ((x - r.left) / r.width) * 100; };
        grid.addEventListener("pointerdown", (e) => {
            const box = e.target.closest("[data-tri]");
            if (!box || box.classList.contains("is-auto") || box.classList.contains("is-ro") || e.button !== 0) return;
            const name = box.dataset.tri, t = chDraft(name).tradeoff, track = box.querySelector(".tri-track");
            const x = posOf(track, e.clientX), a = t.performance, b = t.performance + t.cost;
            const h = e.target.closest("[data-trih]");
            const i = h ? +h.dataset.trih : (a === b ? (x < a ? 0 : 1) : (Math.abs(x - a) <= Math.abs(x - b) ? 0 : 1));
            drag = { name, i, track, id: e.pointerId };
            box.setPointerCapture(e.pointerId); box.classList.add("dragging");
            const hh = box.querySelector(`[data-trih="${i}"]`); if (hh) hh.focus({ preventScroll: true });
            setTriBoundary(name, i, x); updateTri(name); lastSliderInput = Date.now();
            e.preventDefault();
        });
        grid.addEventListener("pointermove", (e) => {
            if (!drag || e.pointerId !== drag.id) return;
            setTriBoundary(drag.name, drag.i, posOf(drag.track, e.clientX)); updateTri(drag.name); lastSliderInput = Date.now();
        });
        const end = (e) => {
            if (!drag || e.pointerId !== drag.id) return;
            const box = grid.querySelector(`[data-tri="${CSS.escape(drag.name)}"]`); if (box) box.classList.remove("dragging");
            chDirty(drag.name); drag = null;
        };
        grid.addEventListener("pointerup", end); grid.addEventListener("pointercancel", end);
        grid.addEventListener("keydown", (e) => {
            const h = e.target.closest("[data-trih]");
            if (!h || h.getAttribute("aria-disabled") === "true") return;
            const name = h.closest("[data-tri]").dataset.tri, i = +h.dataset.trih, t = chDraft(name).tradeoff;
            const cur = i ? t.performance + t.cost : t.performance;
            const step = { ArrowLeft: -1, ArrowDown: -1, ArrowRight: 1, ArrowUp: 1, PageDown: -10, PageUp: 10 }[e.key];
            let next = step !== undefined ? cur + step : e.key === "Home" ? 0 : e.key === "End" ? 100 : null;
            if (next === null) return;
            e.preventDefault();
            setTriBoundary(name, i, next); updateTri(name); chDirty(name);
        });
    }
    function refreshModeMarks() {
        document.querySelectorAll("#aliasGrid .alias-card").forEach((card) => {
            const name = card.dataset.alias;
            const h = card.querySelector("[data-modehead]"), s = card.querySelector("[data-modestar]"), d = card.querySelector("[data-modedm]");
            if (h) h.innerHTML = modeHead(name);
            if (s) s.innerHTML = modeStar(name);
            if (d) d.innerHTML = bestFitUse(name, d.dataset.modedm);
            const pr = card.querySelector("[data-modepri]"); if (pr) pr.innerHTML = triControl(name);
        });
    }

    // — the Chooser section of the tune panel —
    function chipsField(name, key, label, kind, placeholder) {
        const vals = chDraft(name).constraints[key], ro = chRO();
        return `<div class="ch-field"><span class="lbl">${esc(label)}</span><div class="chips-in" data-chname="${esc(name)}" data-chkey="${esc(key)}" data-kind="${kind}">
            ${vals.map((v) => `<span class="ch-chip">${esc(v)}<button type="button" data-chdel="${esc(v)}" aria-label="Remove ${esc(v)} from ${esc(label)}" ${ro ? "disabled" : ""}>×</button></span>`).join("")}
            <input type="text" class="chip-add" ${kind === "model" ? 'list="modelList"' : ""} placeholder="${esc(placeholder)}" aria-label="${esc(label)}: add" autocomplete="off" ${ro ? "disabled" : ""}></div></div>`;
    }
    function tradeoffRows(name) {
        const d = chDraft(name), t = d.tradeoff || { performance: 50, cost: 30, speed: 20 }, auto = !d.tradeoff, ro = chRO();
        const rows = TR_KEYS.map(([k, l]) => `<div class="w-row tr-row"><label class="w-name" for="${chId(name, k)}">${l}</label>
            <input type="range" min="0" max="100" step="1" value="${t[k]}" id="${chId(name, k)}" data-chtr="${esc(name)}|${k}" aria-valuetext="${l} ${t[k]} percent" ${auto || ro ? "disabled" : ""}>
            <span class="w-val" data-chtrval="${k}">${t[k]}%</span></div>`).join("");
        const presets = TR_PRESETS.map(([l, p, c, s]) => `<button type="button" class="chip" data-chpreset="${esc(name)}|${p}|${c}|${s}" title="${l}: performance ${p}%, cost ${c}%, speed ${s}%" ${ro ? "disabled" : ""}>${l}</button>`).join("");
        return `<label class="check"><input type="checkbox" data-chauto="${esc(name)}" ${auto ? "checked" : ""} ${ro ? "disabled" : ""}> Automatic <span class="muted">(by task complexity)</span></label>
            <div data-chtrrows="${esc(name)}">${rows}</div><div class="chip-row tr-presets" aria-label="Tradeoff presets">${presets}</div>`;
    }
    function chooserPanel(name) {
        const m = modeOf(name);
        if (!m) return "";
        const d = chDraft(name), c = d.constraints, o = d.options, ro = chRO(), approved = approvedProviderIds();
        const provSel = new Set(c.providers || approved);
        const provs = approved.length ? approved.map((id) => `<label class="check prov-opt"><input type="checkbox" data-chprov="${esc(name)}|${esc(id)}" ${provSel.has(id) ? "checked" : ""} ${ro ? "disabled" : ""}><span>${esc(providerLabel(id))}</span></label>`).join("") : `<span class="muted">No approved providers.</span>`;
        const eff = (cur, withAuto, none) => `${none ? `<option value="" ${cur == null ? "selected" : ""}>${none}</option>` : ""}${withAuto ? `<option value="auto" ${cur === "auto" ? "selected" : ""}>Auto</option><option value="off" ${cur === "off" ? "selected" : ""}>Off</option>` : ""}${EFFORTS.map((e) => `<option value="${e}" ${cur === e ? "selected" : ""}>${e}</option>`).join("")}`;
        const suff = o.sufficiency, mode = typeof suff === "number" ? "custom" : suff === "off" ? "off" : "auto", sv = typeof suff === "number" ? suff : 0.5;
        return `<div class="ch-panel" data-chpanel="${esc(name)}">
            <div class="tune-head"><b>${icon("sparkle")} Constraints</b></div>
            ${ro ? `<div class="preview-note">${icon("lock")}<span>Sign up to edit Auto-Chooser settings.</span><a href="/signup">Start free</a></div>` : ""}
            <p class="w-hint">Applied by the Auto-Chooser on every call in this mode, on top of the shared criteria. They don't change the best fit model.</p>
            <fieldset class="ch-set"><legend>Constraints</legend>
                <div class="ch-grid">${chipsField(name, "models", "Only these models", "model", "model id…")}${chipsField(name, "exclude_models", "Never these models", "model", "model id…")}
                ${chipsField(name, "vendors", "Only these vendors", "vendor", "e.g. anthropic")}${chipsField(name, "exclude_vendors", "Never these vendors", "vendor", "e.g. x-ai")}
                ${chipsField(name, "countries", "Only these countries", "country", "ISO-2, e.g. US")}${chipsField(name, "exclude_countries", "Never these countries", "country", "ISO-2, e.g. CN")}</div>
                <label class="field ch-cost"><span class="lbl">Max cost per request ($)</span><input type="number" min="0" step="0.001" data-chcost="${esc(name)}" value="${c.max_cost_per_request == null ? "" : c.max_cost_per_request}" placeholder="no limit" ${ro ? "disabled" : ""}></label>
                <details class="ch-field ch-provs" ${c.providers ? "open" : ""}><summary><span class="lbl">Providers</span> <span class="muted" data-chprovsum>${c.providers ? c.providers.length + " of " + approved.length + " approved" : "any approved provider"}</span></summary><div class="prov-grid">${provs}</div></details></fieldset>
            <fieldset class="ch-set"><legend>Options</legend>
                <div class="row2"><label class="field"><span class="lbl">Reasoning effort</span><select data-chopt="${esc(name)}|reasoning_effort" ${ro ? "disabled" : ""}>${eff(o.reasoning_effort, true)}</select></label>
                <label class="field"><span class="lbl">Max reasoning effort</span><select data-chopt="${esc(name)}|max_reasoning_effort" ${ro ? "disabled" : ""}>${eff(o.max_reasoning_effort, false, "No limit")}</select></label></div>
                <div class="field"><span class="lbl">Sufficiency</span>
                    <div class="seg" role="radiogroup" aria-label="Sufficiency">${[["auto", "Auto"], ["off", "Off"], ["custom", "Strictness"]].map(([v, l]) => `<label class="tab ${mode === v ? "active" : ""}"><input type="radio" class="sr-only" name="${chId(name, "suff")}" value="${v}" data-chsuffmode="${esc(name)}" ${mode === v ? "checked" : ""} ${ro ? "disabled" : ""}>${l}</label>`).join("")}</div>
                    <div class="w-row suff-row" ${mode === "custom" ? "" : "hidden"} style="margin-top:8px"><label class="w-name" for="${chId(name, "sv")}">Strictness</label><input type="range" min="0" max="1" step="0.05" value="${sv}" id="${chId(name, "sv")}" data-chsuff="${esc(name)}" aria-valuetext="Strictness ${sv}" ${ro ? "disabled" : ""}><span class="w-val" data-chsuffval>${sv.toFixed(2)}</span></div>
                    <p class="w-hint">Prefer cheaper models that clear the bar this request needs.</p></div></fieldset>
        </div>`;
    }

    // — saving —
    let chTimer = null, chSaving = false, chRetry = 5000;
    const chPending = new Set();
    function chDirty(name) { chPending.add(name); scheduleChSave(); }
    function scheduleChSave(delay = 400) {
        if (isGuest()) return;
        clearTimeout(chTimer);
        setSaveState("saving", "Saving…");
        chTimer = setTimeout(() => chSaveNow(), delay);
    }
    async function chPut(body, keepalive = false) {
        const r = await fetch("/api/workspace/chooser", { method: "PUT", keepalive, credentials: "same-origin", headers: { "Content-Type": "application/json", "X-Requested-With": "lom" }, body: JSON.stringify(body) });
        const out = await r.json().catch(() => ({}));
        if (!r.ok) throw Object.assign(new Error(out.error || r.statusText), { status: r.status, body: out });
        return out;
    }
    async function chAdopt(out) {
        lastOwnSave = Date.now();
        if (out && Array.isArray(out.data)) { MODES = out; ensureModeAliases(); }
        refreshModeMarks();
        try { knownVersion = (await getJSON("/api/workspace/version")).version; } catch (e) { /* the watcher catches up */ }
    }
    async function chSaveNow(keepalive = false) {
        clearTimeout(chTimer);
        if (!chPending.size || isGuest()) return;
        if (chSaving) { chTimer = setTimeout(() => chSaveNow(keepalive), 150); return; }  // one request at a time
        const names = [...chPending];
        chPending.clear(); chSaving = true;
        try {
            const out = await chPut({ modes: Object.fromEntries(names.map((n) => [n, chPayload(n)])) }, keepalive);
            chRetry = 5000;
            await chAdopt(out);
            if (!chPending.size) setSaveState("saved", "Saved " + new Date().toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }));
        } catch (e) {
            if (e.status && e.status < 500) { setSaveState("error", "Not saved"); apiFail(e); return; }
            names.forEach((n) => chPending.add(n));
            setSaveState("error", `Not saved (${e.message}). Retrying…`);
            chTimer = setTimeout(() => chSaveNow(), chRetry); chRetry = Math.min(chRetry * 2, 60000);
        } finally { chSaving = false; }
    }
    async function setDefaultMode(name) {
        if (isGuest()) return;
        setSaveState("saving", "Saving…");
        try {
            await chAdopt(await chPut({ default_mode: name }));
            setSaveState("saved", "Saved " + new Date().toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }));
            toast(`${name} is now the default mode`);
        } catch (e) { setSaveState("error", "Not saved"); apiFail(e); }
    }

    // — editing —
    function setTradeoff(name, key, value) {
        const d = chDraft(name), t = d.tradeoff || (d.tradeoff = { performance: 50, cost: 30, speed: 20 });
        const others = TR_KEYS.map(([k]) => k).filter((k) => k !== key), rest = 100 - value, s = t[others[0]] + t[others[1]];
        t[key] = value;
        if (s <= 0) { t[others[0]] = Math.round(rest / 2); t[others[1]] = rest - t[others[0]]; }
        else { t[others[0]] = Math.round(t[others[0]] * rest / s); t[others[1]] = rest - t[others[0]]; }
    }
    function syncTradeoffUI(name) {
        const card = aliasCardEl(name);
        if (!card) return;
        const d = chDraft(name), t = d.tradeoff || { performance: 50, cost: 30, speed: 20 }, auto = !d.tradeoff;
        const box = card.querySelector(`[data-chtrrows]`);
        TR_KEYS.forEach(([k, l]) => {
            const inp = card.querySelector(`[data-chtr="${CSS.escape(name)}|${k}"]`), val = box && box.querySelector(`[data-chtrval="${k}"]`);
            if (inp) { inp.value = t[k]; inp.disabled = auto || chRO(); inp.setAttribute("aria-valuetext", `${l} ${t[k]} percent`); }
            if (val) val.textContent = t[k] + "%";
        });
        const a = card.querySelector("[data-chauto]"); if (a) a.checked = auto;
        const pr = card.querySelector("[data-modepri]"); if (pr) pr.innerHTML = triControl(name);
        rerankAlias(name);
    }
    function addChip(box, raw) {
        const name = box.dataset.chname, key = box.dataset.chkey, kind = box.dataset.kind;
        let v = String(raw || "").trim().replace(/,$/, "").trim();
        if (!v) return false;
        if (kind === "country") v = v.toUpperCase();
        if (kind === "vendor") v = v.toLowerCase();
        if (kind === "country" && !/^[A-Z]{2}$/.test(v)) { toast("Countries are two-letter ISO codes, e.g. US or FR"); return false; }
        const list = chDraft(name).constraints[key];
        if (list.includes(v)) return true;
        list.push(v);
        const chip = document.createElement("span");
        chip.className = "ch-chip"; chip.innerHTML = `${esc(v)}<button type="button" data-chdel="${esc(v)}" aria-label="Remove ${esc(v)}">×</button>`;
        box.insertBefore(chip, box.querySelector("input"));
        chDirty(name);
        return true;
    }
    function chInput(e) {
        const t = e.target;
        if (t.dataset.chtr) {
            const [name, key] = t.dataset.chtr.split("|");
            lastSliderInput = Date.now();
            setTradeoff(name, key, Number(t.value)); syncTradeoffUI(name); chDirty(name); return true;
        }
        if (t.dataset.chsuff) {
            const name = t.dataset.chsuff, v = Number(t.value);
            chDraft(name).options.sufficiency = v; t.setAttribute("aria-valuetext", `Strictness ${v}`);
            const val = t.parentElement.querySelector("[data-chsuffval]"); if (val) val.textContent = v.toFixed(2);
            lastSliderInput = Date.now(); chDirty(name); return true;
        }
        if (t.classList && t.classList.contains("chip-add")) {  // picking from the datalist fires input without Enter
            const ie = e.inputType;
            if ((ie === undefined || ie === "insertReplacementText") && t.value && byId[t.value] && addChip(t.closest(".chips-in"), t.value)) t.value = "";
            return true;
        }
        return false;
    }
    function chChange(e) {
        const t = e.target;
        if (t.dataset.chauto) {
            const name = t.dataset.chauto, d = chDraft(name);
            if (t.checked && d.tradeoff) d._last = { ...d.tradeoff };
            d.tradeoff = t.checked ? null : (d._last || { performance: 50, cost: 30, speed: 20 });
            syncTradeoffUI(name); chDirty(name); return true;
        }
        if (t.dataset.chprov) {
            const [name, id] = t.dataset.chprov.split("|"), c = chDraft(name).constraints, approved = approvedProviderIds();
            const sel = new Set(c.providers || approved);
            if (t.checked) sel.add(id); else sel.delete(id);
            if (!sel.size) { t.checked = true; toast("Keep at least one provider ticked"); return true; }
            c.providers = approved.every((p) => sel.has(p)) ? null : approved.filter((p) => sel.has(p));
            const sm = t.closest("details").querySelector("[data-chprovsum]"); if (sm) sm.textContent = c.providers ? `${c.providers.length} of ${approved.length} approved` : "any approved provider";
            chDirty(name); return true;
        }
        if (t.dataset.chcost !== undefined && t.dataset.chcost) {
            const name = t.dataset.chcost, v = t.value.trim(), n = Number(v);
            chDraft(name).constraints.max_cost_per_request = v === "" ? null : Number.isFinite(n) && n >= 0 ? n : null;
            if (v !== "" && !(Number.isFinite(n) && n >= 0)) t.value = "";
            chDirty(name); return true;
        }
        if (t.dataset.chopt) {
            const [name, key] = t.dataset.chopt.split("|");
            chDraft(name).options[key] = t.value === "" ? null : t.value; chDirty(name); return true;
        }
        if (t.dataset.chsuffmode) {
            const name = t.dataset.chsuffmode, o = chDraft(name).options, panel = t.closest("[data-chpanel]");
            const row = panel.querySelector(".suff-row"), sl = panel.querySelector("[data-chsuff]");
            o.sufficiency = t.value === "custom" ? Number(sl.value) : t.value;
            row.hidden = t.value !== "custom";
            panel.querySelectorAll(`input[data-chsuffmode]`).forEach((r) => r.parentElement.classList.toggle("active", r.checked));
            chDirty(name); return true;
        }
        if (t.classList && t.classList.contains("chip-add")) { if (addChip(t.closest(".chips-in"), t.value)) t.value = ""; return true; }
        return false;
    }
    function chKey(e) {
        const t = e.target;
        if (!(t.classList && t.classList.contains("chip-add"))) return;
        const box = t.closest(".chips-in");
        if (e.key === "Enter" || e.key === ",") { e.preventDefault(); if (addChip(box, t.value)) t.value = ""; }
        else if (e.key === "Backspace" && !t.value) {
            const last = box.querySelector(".ch-chip:last-of-type button[data-chdel]");
            if (last) last.click();
        }
    }
    function chClick(e) {
        const t = e.target.closest("button, .chips-in");
        if (!t) return false;
        if (t.dataset.defmode) { setDefaultMode(t.dataset.defmode); return true; }
        if (t.dataset.chdel !== undefined) {
            const box = t.closest(".chips-in"), name = box.dataset.chname, list = chDraft(name).constraints[box.dataset.chkey], i = list.indexOf(t.dataset.chdel);
            if (i >= 0) list.splice(i, 1);
            t.parentElement.remove(); chDirty(name); return true;
        }
        if (t.dataset.chautobtn) {
            const name = t.dataset.chautobtn, d = chDraft(name);
            if (d.tradeoff) { d._last = { ...d.tradeoff }; d.tradeoff = null; } else d.tradeoff = d._last || { ...TR_DEFAULT };
            syncTradeoffUI(name); chDirty(name); return true;
        }
        if (t.dataset.chpreset) {
            const [name, p, c, s] = t.dataset.chpreset.split("|");
            chDraft(name).tradeoff = { performance: +p, cost: +c, speed: +s };
            syncTradeoffUI(name); chDirty(name); return true;
        }
        if (t.classList.contains("chips-in") && e.target === t) { const i = t.querySelector("input"); if (i) i.focus(); return true; }
        return false;
    }

    // ── alias cards ──────────────────────────────────────────────────────────────────
    // The three best different models under this alias's limits, by best-fit score (equal scores go to the cheaper
    // model; a model sold two ways, paid and ':free', shows once as its cheaper row).
    function topPicks(st) {
        const seen = new Set(), picks = [];
        for (const c of st.ranked) {
            const base = byId[c.id].base;
            if (!seen.has(base)) { seen.add(base); picks.push(c); if (picks.length === 3) break; }
        }
        return picks;
    }
    function topList(st, name) {
        const picks = topPicks(st);
        if (!picks.length) return `<div class="pick-empty">No eligible model has enough benchmark data. Try ${effectiveFloor(name) ? "lowering the floor or " : ""}raising the cap.</div>`;
        const [first, ...rest] = picks, m = byId[first.id];
        const sTip = (c) => `Best-fit score ${num1(rankVal(c))}: fit ${num1(c.fit)}, cost and latency weighted by the priorities. How was it calculated?`;
        const ring = `<button class="fit-ring" style="--p:${rankVal(first)}" data-fit="${esc(name)}" data-fitmodel="${esc(m.id)}" title="${esc(sTip(first))}"><b>${num1(rankVal(first))}</b></button>`;
        const hero = `<div class="hero-pick"><div class="hp-label"><span>Best fit model <span class="ptag both" title="Auto-Alias serves it behind the mode's alias, and the Auto-Chooser uses it as the mode's default model">Both</span></span><span class="muted" style="letter-spacing:0;text-transform:none;font-weight:500">score</span></div>
            <div class="hp-main"><div style="flex:1;min-width:0"><div class="hp-name" data-model="${esc(m.id)}" title="${esc(m.name)} · ${esc(m.id)} (click for details)" tabindex="0" role="button">${esc(shortName(m))}</div>
            <div class="hp-meta">${usdM(first.cost)}${dealTag(m, true)} · via ${esc(m._wcand.provider.replace(/ \(.*\)$/, ""))} · fit ${num1(first.fit)}</div>${missing(m, name)}</div>${ring}</div>
            <div data-modedm="${esc(m.id)}">${bestFitUse(name, m.id)}</div></div>`;
        const rows = rest.map((c, i) => {
            const mm = byId[c.id];
            return `<div class="ru"><span class="rk">${i + 2}</span><span class="pick-name" data-model="${esc(mm.id)}" title="${esc(mm.name)} · ${esc(mm.id)} (click for details)" tabindex="0" role="button">${esc(shortName(mm))}</span>
                <span class="cost">${usdM(c.cost)}${dealTag(mm, true)}</span><a class="fitlink" data-fit="${esc(name)}" data-fitmodel="${esc(mm.id)}" title="${esc(sTip(c))}">${num1(rankVal(c))}</a></div>`;
        }).join("");
        return hero + (rows ? `<div class="runner-ups">${rows}</div>` : "") + rankBasis(st);
    }
    // What the picks are ranked by: under the price limit, the priorities over fit, cost and latency.
    function priText(p) { return `fit ${pct0(p.performance)} · cost ${pct0(p.cost)} · latency ${pct0(p.speed)}`; }
    function rankBasis(st) {
        return `<div class="rank-basis" title="Models over the price limit are left out. The rest are ranked by a best-fit score: the fit (from performance tuning), cost and latency weighted by the priorities${st.auto ? " (Auto: as a typical request)" : ""}.">Ranked by ${st.auto ? "Auto priorities, " : ""}${priText(st.pri)}</div>${st.fallback ? `<div class="rank-basis" title="No model within this mode's limits had enough benchmark data, so they are ranked on whatever data they do have.">Limited benchmark data: best available</div>` : ""}`;
    }
    function missing(m, name) {
        const w = aliasWeights(name).cats, have = fitInfo(m, name).cats;
        const gone = Object.keys(w).filter((c) => w[c] > 0 && !have[c]).map((c) => DATA.config.categories[c].short.toLowerCase());
        return gone.length ? `<div class="pick-sub" title="Fit is extrapolated from the dimensions it has">no ${gone.join(" / ")} data</div>` : "";
    }
    // How the model this alias runs today compares (set in the card's tune panel).
    function verdict(st) {
        const c = st.current;
        if (!c) return "";
        const m = byId[c.id], nm = m ? shortName(m) : c.id;
        if (c.status === "unknown") return `<div class="verdict bad">${icon("info")}<span><b>${esc(c.id)}</b> isn't in today's catalogue.</span></div>`;
        if (c.status === "no_data") return `<div class="verdict warn">${icon("info")}<span><b>${esc(nm)}</b> has too little benchmark data to rank.</span></div>`;
        if (c.status === "ineligible") return `<div class="verdict warn">${icon("info")}<span>You use <b>${esc(nm)}</b>: outside this alias's cap or requirements.</span></div>`;
        if (c.rank === 1) return `<div class="verdict ok">${icon("check")}<span>You already use the top pick, <b>${esc(nm)}</b>.</span></div>`;
        const better = c.better.length;
        const top = st.top && byId[st.top.id];
        const save = top && c.cost > 0 && top.id && st.top.cost < c.cost ? ` · ${Math.round((1 - st.top.cost / c.cost) * 100)}% cheaper` : "";
        return `<div class="verdict ${better ? "warn" : "ok"}">${icon(better ? "zap" : "check")}<span>You use <b>${esc(nm)}</b> (rank #${c.rank} of ${st.n}).${better ? ` ${better} option${better === 1 ? " is" : "s are"} cheaper-or-equal <i>and</i> better${save}.` : " Nothing cheaper is better."}</span></div>`;
    }
    // Cap slider: position 0 = $0 (free only), 1..99 = log scale $0.01..$50, 100 = no cap.
    const CAP_MIN = 0.01, CAP_MAX = 50, CAP_STEPS = 98;
    function capToPos(cap) {
        if (cap == null) return 100;
        if (cap <= 0) return 0;
        if (cap <= CAP_MIN) return 1;
        if (cap >= CAP_MAX) return 99;
        return Math.round(1 + CAP_STEPS * Math.log(cap / CAP_MIN) / Math.log(CAP_MAX / CAP_MIN));
    }
    function posToCap(pos) {
        if (pos >= 100) return null;
        if (pos <= 0) return 0;
        return Number((CAP_MIN * Math.pow(CAP_MAX / CAP_MIN, (pos - 1) / CAP_STEPS)).toPrecision(2));
    }

    // ── weight sliders (per alias) ───────────────────────────────────────────────────
    // One slider per dimension and per benchmark. Values are relative: the % beside each slider is that
    // item's share of the alias's fit (0 = off). Edits live in this browser; "Copy config snippet" exports them.
    const DIM_MAX = 1, DIM_STEP = 0.05, MET_MAX = 5, MET_STEP = 0.25;
    const shareText = (x) => (x > 0 ? (x < 0.005 ? "<1%" : Math.round(x * 100) + "%") : "off");
    function weightRows(name) {
        const w = aliasWeights(name), totalC = sumOf(Object.values(w.cats).filter((x) => x > 0));
        return Object.keys(DATA.config.categories).map((c) => {
            const cs = w.cats[c], dimShare = totalC > 0 && cs > 0 ? cs / totalC : 0;
            const ms = Object.entries(w.metrics[c]), totalM = sumOf(ms.map(([, x]) => x).filter((x) => x > 0));
            return { c, cs, dimShare, metrics: ms.map(([k, x]) => ({ k, x, share: totalM > 0 && x > 0 ? dimShare * x / totalM : 0 })) };
        });
    }
    function weightsPanelInner(name) {
        const cats = DATA.config.categories;
        // Each dimension row has a chevron that shows/hides its benchmark sliders (collapsed by default).
        const groups = weightRows(name).map((r) => {
            const open = !!P.wCatOpen[`${name}|${r.c}`], n = r.metrics.length;
            return `<div class="w-dim">
            <div class="w-row dim"><span class="w-lead">${n ? `<button type="button" class="w-tog" data-wcat="${esc(name)}|${esc(r.c)}" aria-expanded="${open}" title="${open ? "Hide" : "Show"} ${n} benchmark${n === 1 ? "" : "s"}" aria-label="${esc(cats[r.c].label)}: ${open ? "hide" : "show"} ${n} benchmark${n === 1 ? "" : "s"}"><span class="w-chev" aria-hidden="true">▸</span></button>` : `<span class="w-tog-gap"></span>`}<a class="w-name" data-gloss="dim-${esc(r.c)}" title="${esc(cats[r.c].label)}: ${esc(cats[r.c].explain)}">${esc(cats[r.c].short)}</a></span>
                <input type="range" min="0" max="${DIM_MAX}" step="${DIM_STEP}" value="${r.cs}" data-wdim="${esc(name)}|${esc(r.c)}" aria-label="${esc(name)}: ${esc(cats[r.c].label)} weight">
                <span class="w-val" data-wval="d|${esc(r.c)}">${shareText(r.dimShare)}</span></div>
            <div class="w-mets" data-wmets="${esc(name)}|${esc(r.c)}" ${open ? "" : "hidden"}>${r.metrics.map((m) => `<div class="w-row"><a class="w-name" data-gloss="${esc(m.k)}" title="${esc(DATA.metrics[m.k].label)} (click for the glossary entry)">${esc(metricShort(m.k))}</a>
                <input type="range" min="0" max="${MET_MAX}" step="${MET_STEP}" value="${m.x}" data-wmet="${esc(name)}|${esc(r.c)}|${esc(m.k)}" aria-label="${esc(name)}: ${esc(DATA.metrics[m.k].label)} weight">
                <span class="w-val" data-wval="m|${esc(r.c)}|${esc(m.k)}">${shareText(m.share)}</span></div>`).join("")}</div></div>`;
        }).join("");
        const lockNote = isGuest() ? `<div class="preview-note">${icon("info")}<span>Preview only.</span><a href="/signup">Sign up to save</a></div>`
            : !can("custom_weights") ? `<div class="preview-note">${icon("lock")}<span>Preview: saving custom weights is a Pro feature.</span><a data-upgrade="custom_weights">Upgrade</a></div>` : "";
        const cur = (DATA.config.current_models || {})[name] || "";
        return `<div class="tune-head"><b>${icon("chart")} Performance tuning</b>${ptag("both")}</div>${lockNote}<p class="w-hint">How much each dimension (▸ for its benchmarks) counts toward <b>${esc(name)}</b>'s fit. The % is its share; 0 turns it off. A benchmark a model wasn't tested on is never scored as 0: it counts at the market median for that dimension.</p>
            ${groups}
            <div class="w-actions"><button class="btn btn-sm" data-wreset="${esc(name)}" title="Back to this alias's default weights">Reset weights</button></div>
            <div class="cur-field"><span class="lbl">Model you use today</span><input type="text" list="modelList" data-current="${esc(name)}" value="${esc(cur)}" placeholder="e.g. openai/gpt-5.6-sol" ${isGuest() ? "disabled" : ""}></div>`;
    }
    function weightsDetails(name) {
        // collapsed by default; remembered per card
        const open = !!P.wOpen[name];
        return `<div class="tune" data-wdetails="${esc(name)}" ${open ? "" : "hidden"}><div class="w-panel" data-wpanel="${esc(name)}">${weightsPanelInner(name)}</div>${chooserPanel(name)}</div>`;
    }
    const aliasCardEl = (name) => $("aliasGrid").querySelector(`[data-alias="${CSS.escape(name)}"]`);
    function updateWeightLabels(name) {
        const card = aliasCardEl(name);
        if (!card) return;
        for (const r of weightRows(name)) {
            const d = card.querySelector(`[data-wval="d|${r.c}"]`);
            if (d) d.textContent = shareText(r.dimShare);
            for (const m of r.metrics) { const el = card.querySelector(`[data-wval="m|${r.c}|${m.k}"]`); if (el) el.textContent = shareText(m.share); }
        }
        const badge = card.querySelector("[data-wbadge]");
        if (badge) badge.hidden = !P.weights[name];
    }
    // Store only edits that differ from the defaults, so "custom" really means different.
    function setWeight(name, kind, c, k, value) {
        const def = aliasWeights(name, false), o = (P.weights[name] = P.weights[name] || {});
        const same = (a, b) => Math.abs(a - b) < 1e-9;
        if (kind === "d") {
            o.cats = o.cats || {}; o.cats[c] = value;
            if (same(value, def.cats[c])) delete o.cats[c];
            if (!Object.keys(o.cats).length) delete o.cats;
        } else {
            o.metrics = o.metrics || {}; (o.metrics[c] = o.metrics[c] || {})[k] = value;
            if (same(value, def.metrics[c][k])) delete o.metrics[c][k];
            if (!Object.keys(o.metrics[c]).length) delete o.metrics[c];
            if (!Object.keys(o.metrics).length) delete o.metrics;
        }
        if (!o.cats && !o.metrics) delete P.weights[name];
        invalidateFit(name); scheduleSave();
    }
    function onWeightInput(t) {
        lastSliderInput = Date.now();
        let name, c, k = null;
        const kind = t.dataset.wdim ? "d" : "m";
        if (kind === "d") [name, c] = t.dataset.wdim.split("|"); else [name, c, k] = t.dataset.wmet.split("|");
        setWeight(name, kind, c, k, Number(t.value));
        updateWeightLabels(name); refreshAlias(name, { skipSlider: true }); redrawViewsSoon();
    }
    function resetWeights(name) {
        delete P.weights[name]; invalidateFit(name); scheduleSave();
        const panel = aliasCardEl(name) && aliasCardEl(name).querySelector("[data-wpanel]");
        if (panel) panel.innerHTML = weightsPanelInner(name);
        updateWeightLabels(name); refreshAlias(name);
        renderCharts(); renderTable(); renderDetail();
        if (!$("fitModal").hidden && fitState.alias === name) renderFit();
    }
    // ── saving tuning to the workspace ───────────────────────────────────────────────
    // Every change is sent ~0.4 s after the last one (PUT /api/workspace/tuning). The server validates it, checks the
    // plan (custom weights are a Pro feature), stores it, re-scores the workspace and returns the new state.
    // Guests and plans without custom weights can still drag sliders: a live preview that is not saved.
    let weightsReady = false, saveTimer = null, retryTimer = null, saving = false, dirty = false, retryDelay = 5000;
    let knownVersion = null, bannerTimer = null, checkingWs = false;
    let lastOwnSave = 0, lastSliderInput = 0, pointerDown = false;
    function setSaveState(kind, text) {
        const el = $("saveState");
        if (el) { el.className = "save-state " + kind; el.textContent = text; }
    }
    const capsFromFile = (caps) => Object.fromEntries(Object.entries(caps || {}).map(([a, v]) => [a, v === null ? "none" : v]));
    const capsToFile = () => Object.fromEntries(Object.entries(P.capOverride).map(([a, v]) => [a, v === "none" ? null : v]));
    const floorsToFile = () => Object.fromEntries(Object.entries(P.floorOverride).map(([a, v]) => [a, v === "none" ? null : v]));
    function adoptWorkspace(ws) {
        WS = ws;
        knownVersion = ws.version;
        P.weights = JSON.parse(JSON.stringify(ws.weights || {}));
        P.capOverride = capsFromFile(ws.caps);
        P.floorOverride = capsFromFile(ws.floors);
        applyWorkspace(ws);
    }
    async function initWeights() {
        weightsReady = true;
        try {
            ME = await getJSON("/api/me");
        } catch (e) { ME = { authenticated: false, mode: "cloud" }; }
        try { adoptWorkspace(await getJSON("/api/workspace")); } catch (e) { adoptWorkspace({ alias_defs: PRESETS, weights: {}, caps: {}, floors: {}, current_models: {}, version: 0 }); }
        renderChrome();
        await loadModes();
        if (!isGuest()) startWorkspaceWatcher();
        if (isGuest()) setSaveState("preview", "Preview · sign up to save");
        else if (!can("custom_weights") && Object.keys(P.weights).length) setSaveState("preview", "Custom weights paused on your plan");
    }
    // What is actually sent: weights only when the plan includes them.
    const savableWeights = () => (can("custom_weights") ? JSON.parse(JSON.stringify(P.weights)) : {});
    function scheduleSave(delay = 400) {
        if (isGuest()) { setSaveState("preview", "Preview · sign up to save"); return; }
        dirty = true; clearTimeout(saveTimer); clearTimeout(retryTimer);
        setSaveState("saving", "Saving…");
        saveTimer = setTimeout(() => saveNow(), delay);
    }
    async function saveNow(keepalive = false) {
        clearTimeout(saveTimer);
        if (!dirty || isGuest()) return;
        if (saving) { saveTimer = setTimeout(() => saveNow(keepalive), 150); return; }  // one request at a time
        saving = true; dirty = false;
        const sent = { weights: savableWeights(), caps: capsToFile(), floors: floorsToFile() };
        try {
            const r = await fetch("/api/workspace/tuning", {
                method: "PUT", keepalive, credentials: "same-origin", headers: { "Content-Type": "application/json", "X-Requested-With": "lom" },
                body: JSON.stringify(sent),
            });
            const out = await r.json().catch(() => ({}));  // always read the body, or the browser keeps the request open
            if (!r.ok) throw Object.assign(new Error(out.error || r.statusText), { status: r.status, body: out });
            lastOwnSave = Date.now(); retryDelay = 5000;
            const prevRecs = WS && WS.recommendations;
            WS = { ...out }; knownVersion = out.version;
            const rc = recommendationChanges(prevRecs, out.recommendations);
            const preview = Object.keys(P.weights).length && !can("custom_weights");
            if (!dirty) setSaveState(preview ? "preview" : "saved", preview ? "Caps saved · weights are a preview" : "Saved " + new Date().toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }));
            if (rc && rc.moved.length) showBanner(describeRecommendations(rc));
        } catch (e) {
            if (e.status === 402 || e.status === 400 || e.status === 401) { setSaveState("error", "Not saved"); apiFail(e); return; }
            dirty = true;
            setSaveState("error", `Not saved (${e.message}). Retrying…`);
            retryTimer = setTimeout(() => saveNow(), retryDelay); retryDelay = Math.min(retryDelay * 2, 60000);
        } finally { saving = false; }
    }
    // ── a short banner when the picks move ───────────────────────────────────────────
    const stable = (x) => JSON.stringify(x, (k, v) => (v && typeof v === "object" && !Array.isArray(v) ? Object.fromEntries(Object.keys(v).sort().map((kk) => [kk, v[kk]])) : v));
    const bareName = (n) => String(n || "").replace(/^[^:]+: /, "");
    function showBanner(text) {
        const el = $("fileBanner");
        if (!el) return;
        el.textContent = text; el.classList.add("show");
        clearTimeout(bannerTimer); bannerTimer = setTimeout(() => el.classList.remove("show"), 3500);
    }
    // What changed in the recommendations: null if nothing but the timestamp, else which #1 picks moved.
    function recommendationChanges(old, neu) {
        if (!neu || !old) return null;
        const strip = (r) => { const { generated_at, ...rest } = r || {}; return rest; };
        if (stable(strip(old)) === stable(strip(neu))) return null;
        const moved = [];
        for (const [alias, r] of Object.entries(neu.aliases || {})) {
            const was = ((old.aliases || {})[alias] || {}).picks, now = r.picks;
            const w = was && was[0], n = now && now[0];
            if (was && (w && w.model) !== (n && n.model)) moved.push(`${alias}: ${w ? bareName(w.name) : "none"} → ${n ? bareName(n.name) : "none"}`);
        }
        return { moved };
    }
    function describeRecommendations(rc) {
        return `New #1 pick · ${rc.moved.slice(0, 2).join("; ")}${rc.moved.length > 2 ? ` (+${rc.moved.length - 2} more)` : ""}`;
    }
    // Teammates and other tabs: poll the workspace version and take their changes (never mid-drag).
    async function checkWorkspace() {
        if (!weightsReady || saving || checkingWs || document.visibilityState === "hidden" || isGuest()) return;
        checkingWs = true;
        try {
            const { version, blend } = await getJSON("/api/workspace/version");
            if (dirty || pointerDown || Date.now() - lastSliderInput < 2000) return;
            if (blend && DATA && !sameBlend(blend, DATA.config.blend)) {
                // the basis learned from the agents' usage moved: the server re-priced the modes and moved their routes
                await loadData();  // re-renders every view, Modes and Auto-Alias included
                showBanner("Prices updated to your cost basis");
            }
            if (version === knownVersion) return;
            const ws = await getJSON("/api/workspace");
            if (saving || dirty) return;
            const rc = recommendationChanges(WS && WS.recommendations, ws.recommendations);
            const provChanged = JSON.stringify((WS || {}).approved_providers) !== JSON.stringify(ws.approved_providers);
            adoptWorkspace(ws);
            await loadModes(); for (const k of Object.keys(CH)) delete CH[k];
            if (provChanged) await loadData();  // the workspace's slice of the market is different now
            invalidateFit(); rerenderViews(); renderSettings(); renderDeals(); renderChooser(); renderAutoAlias();
            showBanner(rc && rc.moved.length ? describeRecommendations(rc) : "Workspace updated from another session");
        } catch (e) { /* the next tick tries again */ } finally { checkingWs = false; }
    }
    const sameBlend = (a, b) => ["input", "cached", "output"].every((k) => Math.abs((+(a || {})[k] || 0) - (+(b || {})[k] || 0)) < 1e-9);
    let watcherStarted = false;
    function startWorkspaceWatcher() {
        if (watcherStarted) return;
        watcherStarted = true;
        setInterval(checkWorkspace, 4000);
        document.addEventListener("visibilitychange", () => { if (document.visibilityState === "visible") checkWorkspace(); });
    }
    let viewsTimer = null;
    const redrawViewsSoon = () => {
        clearTimeout(viewsTimer);
        viewsTimer = setTimeout(() => { renderCharts(); renderTable(); renderDetail(); if (!$("fitModal").hidden) renderFit(); }, 150);
    };

    function aliasBody(name) {
        const st = aliasState(name);
        return `${topList(st, name)}${verdict(st)}`;
    }
    function reqChips(a) {
        const out = [];
        for (const r of a.require || []) if (r !== "free") out.push(r === "tools" ? "Tool use" : r === "reasoning" ? "Reasoning" : r);
        if (a.min_context) out.push(`≥${Math.round(a.min_context / 1000)}k ctx`);
        return out.length ? `<div class="ac-reqs">${out.map((r) => `<span class="req">${esc(r)}</span>`).join("")}</div>` : "";
    }
    function aliasCard(name) {
        const a = DATA.config.aliases[name], cap = effectiveCap(name), floor = effectiveFloor(name), freeOnly = a.max_cost === 0 || (a.require || []).includes("free");
        const capUI = freeOnly ? `<span class="cap-free">Free only</span>`
            : `<span class="cap">≥ $<input type="number" min="0" step="0.05" data-floor="${esc(name)}" value="${floor == null ? "" : floor}" placeholder="0" title="Blended $/M floor: cheaper models are left out, so this alias never just repeats a cheaper alias's pick. Clear for no floor." aria-label="${esc(name)} cost floor"><button class="chip" data-floorreset="${esc(name)}" title="Back to this alias's default floor" ${P.floorOverride[name] === undefined ? "hidden" : ""}>↺</button>
                ≤ $<input type="number" min="0" step="0.05" data-cap="${esc(name)}" value="${cap == null ? "" : cap}" placeholder="no cap" title="Blended $/M cap. Clear for no cap." aria-label="${esc(name)} cost cap"><button class="chip" data-capreset="${esc(name)}" title="Back to this alias's default cap" ${P.capOverride[name] === undefined ? "hidden" : ""}>↺</button></span>`;
        const marks = [0.1, 1, 10].map((v) => `<span style="left:${capToPos(v)}%">$${v}</span>`).join("");
        const slider = freeOnly ? "" : `<div class="cap-slider"><input type="range" min="0" max="100" step="1" value="${capToPos(cap)}" data-capslider="${esc(name)}" aria-label="${esc(name)} cost cap">
            <div class="cap-marks"><span style="left:0">free</span>${marks}<span style="left:100%">no cap</span></div></div>`;
        const custom = P.weights[name] ? `<span class="badge${can("custom_weights") ? "" : " lock"}" data-wbadge title="${can("custom_weights") ? "Custom weights" : "Custom weights (preview)"}">custom</span>` : `<span class="badge" data-wbadge hidden>custom</span>`;
        return `<div class="card alias-card ${P.dim === "alias:" + name ? "viewing" : ""}" data-alias="${esc(name)}">
            <div class="ac-head"><div class="ac-title"><div class="alias-name">${esc(name)} ${custom}<span class="mode-badges" data-modehead>${modeHead(name)}</span></div><div class="alias-note">${esc(a.note || "")}</div>${reqChips(a)}</div><span data-modestar>${modeStar(name)}</span></div>
            <div class="alias-body" data-body="${esc(name)}">${aliasBody(name)}</div>
            <div class="ac-cost"><div class="pri-head"><span class="lbl">Price limit ${ptag("both")}</span><span class="pri-hint" title="A hard limit on the blended price per million tokens. Models outside it are never chosen, whatever the priorities say.">hard · never exceeded · blended $/M</span></div>${capUI}${slider}</div>
            <div data-modepri>${triControl(name)}</div>
            ${weightsDetails(name)}
            <div class="ac-foot"><button class="btn btn-ghost" data-tune="${esc(name)}" aria-expanded="${!!P.wOpen[name]}">${icon("sliders")}Tune</button>
                <button class="btn btn-ghost" data-view="${esc(name)}">${icon("chart")}Matrix</button>
                <button class="btn btn-ghost" data-fit="${esc(name)}">${icon("info")}Explain</button><span class="spacer"></span>
                ${isGuest() ? "" : `<button class="btn btn-ghost btn-icon" style="width:28px" data-remove="${esc(name)}" title="Remove ${esc(name)}" aria-label="Remove ${esc(name)}">${icon("trash")}</button>`}</div>
        </div>`;
    }
    function addCard() {
        const lim = ent().limits.aliases, n = Object.keys(DATA.config.aliases).length;
        const note = isGuest() ? "Sign up to build your own" : lim == null ? "From a preset or from scratch" : `${n} of ${lim} on your plan`;
        return `<button class="add-card" data-addalias><div><div class="plus">${icon("plus")}</div><b>Add a mode</b><small>${esc(note)}</small><small>Each mode is also an alias</small></div></button>`;
    }
    function renderAliases() {
        $("aliasGrid").innerHTML = Object.keys(DATA.config.aliases).map(aliasCard).join("") + addCard();
        initAliasDrag();
    }
    // Re-render one card's picks without replacing its slider (which would cancel a drag in progress).
    function refreshAlias(name, { skipSlider = false } = {}) {
        const card = $("aliasGrid").querySelector(`[data-alias="${CSS.escape(name)}"]`);
        if (!card) return;
        card.querySelector("[data-body]").innerHTML = aliasBody(name);
        const cap = effectiveCap(name), input = card.querySelector("[data-cap]"), sl = card.querySelector("[data-capslider]"), rs = card.querySelector("[data-capreset]");
        if (input && document.activeElement !== input) input.value = cap == null ? "" : cap;
        if (sl && !skipSlider) sl.value = capToPos(cap);
        if (rs) rs.hidden = P.capOverride[name] === undefined;
        const floor = effectiveFloor(name), fin = card.querySelector("[data-floor]"), frs = card.querySelector("[data-floorreset]");
        if (fin && document.activeElement !== fin) fin.value = floor == null ? "" : floor;
        if (frs) frs.hidden = P.floorOverride[name] === undefined;
    }
    let chartTimer = null;
    const redrawChartsSoon = () => { clearTimeout(chartTimer); chartTimer = setTimeout(renderCharts, 120); };

    // ── controls ─────────────────────────────────────────────────────────────────────
    function renderControls() {
        const tabs = Object.entries(DATA.config.categories).map(([k, c]) => [("cat:" + k), c.label]);
        const curAlias = P.dim.startsWith("alias:") ? [[P.dim, dimLabel(P.dim)]] : [];
        const short = (k, l) => (k.startsWith("cat:") ? DATA.config.categories[k.slice(4)].short : l);
        const tabsHtml = [...tabs, ...curAlias].map(([k, l]) => `<button class="tab ${P.dim === k ? "active" : ""}" data-dim="${esc(k)}" title="${esc(l)}">${esc(short(k, l))}</button>`).join("");
        $("dimTabs").innerHTML = tabsHtml; $("dimTabs2").innerHTML = tabsHtml;
        $("mineTabs").innerHTML = [["0", "All models"], ["1", "Models I use"]]
            .map(([v, l]) => `<button class="tab ${(P.mineOnly ? "1" : "0") === v ? "active" : ""}" data-mine="${v}">${l}</button>`).join("");
        const groups = [...topLabs, "other"];
        $("labChips").innerHTML = groups.map((g) => `<button class="chip ${P.labsOff.includes(g) ? "" : "active"}" data-lab="${esc(g)}"><i style="background:${labColor(g)}"></i>${esc(labName(g))}</button>`).join("");
        const mb = $("modesBasis");
        if (mb) mb.innerHTML = `<span>Cost basis</span>${isGuest() ? `<b>${esc(basisInfo().label)}</b>` : `<a href="#settings/cost">${esc(basisInfo().label)}</a>`}`;
        document.querySelectorAll(".blend-select").forEach((el) => { el.value = P.blend; }); $("fadeSelect").value = String(P.fade); $("hideSelect").value = String(P.hide);
        $("searchBox").value = P.q; $("minScore").value = P.minScore;
        for (const id of ["Frontier", "Caps", "Grid"]) $("opt" + id).checked = P[id.toLowerCase()];
        for (const id of ["Efficient", "Free", "Tools", "Confident"]) $("f" + id).checked = P["f" + id];
        $("modelList").innerHTML = DATA.models.map((m) => `<option value="${esc(m.id)}">${esc(m.name)}</option>`).join("");
    }

    // ── leaderboard table ────────────────────────────────────────────────────────────
    const COLS = [
        { key: "rank", label: "#", sortable: false },
        { key: "name", label: "Model" },
        { key: "age", label: "Released", num: false },
        { key: "cost", label: "Lowest $/M", num: true },
        { key: "score", label: "Score", num: true },
        { key: "usd", label: "$ / 100 pts", num: true },
    ];
    const COL_HINT = { name: "Sort by name", age: "Release date", cost: "Lowest blended price per million tokens across approved providers",
        score: "Score on the selected use case or alias (0–100)", usd: "Cost per 100 score points: lower is better value" };
    // the category being ranked on is already the Score column, so it isn't repeated
    const tableCats = () => Object.keys(DATA.config.categories).filter((c) => P.dim !== "cat:" + c);
    const catCols = () => tableCats().map((c) => ({ key: "cat:" + c, label: DATA.config.categories[c].short, num: true, title: DATA.config.categories[c].label + " score (0–100)" }));
    function tableRows() {
        const vis = visibleModels();
        const rows = vis.map((m) => ({ m, di: dimInfo(m) })).filter((r) => r.di);
        const front = pareto(rows.map((r) => ({ id: r.m.id, cost: r.m._cost, s: r.di.s })));
        for (const r of rows) { r.front = front.has(r.m.id); r.usd = usd100(r.m._cost, r.di.s); }
        let out = rows.filter((r) => r.di.s >= P.minScore && (!P.fEfficient || r.front) && (!P.fFree || r.m._cost === 0) && (!P.fTools || r.m.tools) && (!P.fConfident || r.di.conf));
        if (P.q) out = out.filter((r) => matchesQuery(r.m));
        const { key, dir } = P.sort;
        const val = (r) => key === "name" ? r.m.name.toLowerCase() : key === "age" ? (r.m.age_days ?? 1e9) : key === "cost" ? r.m._cost : key === "score" ? r.di.s
            : key === "usd" ? r.usd : key.startsWith("cat:") ? (r.m.scores[key.slice(4)] ? r.m.scores[key.slice(4)].s : null) : 0;
        out.sort((a, b) => {
            const x = val(a), y = val(b);
            if (x == null && y == null) return 0; if (x == null) return 1; if (y == null) return -1;
            const c = typeof x === "string" ? x.localeCompare(y) : x - y;
            return (c || b.di.s - a.di.s) * dir;
        });
        return out;
    }
    function renderTable() {
        $("tableHead").innerHTML = [...COLS, ...catCols()].map((c) => `<th class="${c.num ? "num" : ""} ${P.sort.key === c.key ? "sorted" : ""}" data-sort="${c.sortable === false ? "" : c.key}" ${P.sort.key === c.key ? `aria-sort="${P.sort.dir > 0 ? "ascending" : "descending"}"` : ""} title="${esc(c.title || COL_HINT[c.key] || "")}" ${c.sortable === false ? "" : 'tabindex="0" role="columnheader button"'}>${esc(c.key === "score" ? dimShort() + " score" : c.label)}${P.sort.key === c.key ? (P.sort.dir > 0 ? " ▲" : " ▼") : ""}</th>`).join("");
        const rows = tableRows();
        const shown = showAllRows ? rows : rows.slice(0, 100);
        $("dataTableBody").innerHTML = shown.map((r, i) => {
            const m = r.m, g = labGroup(m), c = m._cand;
            const cell = (cat) => { const x = m.scores[cat]; return x ? `<td class="num" title="${Math.round(x.cov * 100)}% coverage">${num1(x.s)}</td>` : `<td class="num muted">—</td>`; };
            return `<tr data-model="${esc(m.id)}" tabindex="0" aria-label="${esc(m.name)}: details" class="${selectedId === m.id ? "sel" : ""}" style="opacity:${Math.max(0.55, fadeOf(m)).toFixed(2)}">
                <td class="muted">${i + 1}</td>
                <td><span class="mname"><i style="background:${labColor(g)}"></i>${esc(m.name.replace(/^[^:]+: /, ""))}</span>${m._cost === 0 ? '<span class="tag free">free</span>' : ""}${r.front ? '<span class="tag front">efficient</span>' : ""}${r.di.conf ? "" : '<span class="tag fam" title="Thin benchmark coverage">thin</span>'}<span class="ch">${esc(m.vendor)}</span></td>
                <td class="muted">${esc(m.released || "—")}</td>
                <td class="num">${usd(m._cost)}<span class="ch">${esc(CHANNEL_NAME[m._ch])}</span></td>
                <td class="num"><span class="scorebar"><b style="width:${r.di.s}%"></b></span>${num1(r.di.s)}</td>
                <td class="num"><b>${usd(r.usd)}</b></td>
                ${tableCats().map(cell).join("")}</tr>`;
        }).join("") || `<tr><td colspan="${COLS.length + tableCats().length}" class="muted" style="padding:24px;text-align:center">No models match these filters.</td></tr>`;
        $("rowCount").textContent = `${shown.length} of ${rows.length} models`;
        $("showAll").hidden = showAllRows || rows.length <= 100;
    }

    // ── detail panel ─────────────────────────────────────────────────────────────────
    function select(id) { selectedId = id; renderDetail(); renderTable(); }
    function closeDetail() { selectedId = null; $("detailPanel").hidden = true; $("drawerScrim").hidden = true; renderTable(); }
    function renderDetail() {
        const el = $("detailPanel"), m = byId[selectedId];
        if (!m) { el.hidden = true; $("drawerScrim").hidden = true; return; }
        const costRows = CHANNELS.flatMap((ch) => (m.cost.channels[ch] || []).map((c) => ({ ch, c, v: blendPrice(c, blendObj()) })));
        const best = Math.min(...costRows.map((r) => r.v));
        const cats = DATA.config.categories;
        const metricRows = Object.entries(m.metrics).map(([k, d]) => ({ k, d, meta: DATA.metrics[k] })).filter((r) => r.meta).sort((a, b) => (b.d.s ?? -1) - (a.d.s ?? -1));
        el.innerHTML = `<button class="btn btn-ghost btn-icon close" id="closeDetail" aria-label="Close">${icon("x")}</button>
            <h3>${esc(m.name)}${m._cost === 0 ? '<span class="tag free">free</span>' : ""}${m.tools ? '<span class="tag">tools</span>' : ""}${m.reasoning ? '<span class="tag">reasoning</span>' : ""}</h3>
            <div class="sub">${esc(m.id)} · released ${esc(m.released || "?")}${age(m) != null ? ` (${age(m)} days ago)` : ""} · context ${m.ctx ? Math.round(m.ctx / 1000) + "k" : "?"}</div>
            <div class="detail-cols">
              <div><h4>Cost by channel ($/M tokens)</h4><table class="plain"><tr><th>Channel</th><th>Provider</th><th class="num">In</th><th class="num">Out</th><th class="num">Blend</th></tr>
                ${costRows.map((r) => `<tr class="${Math.abs(r.v - best) < 1e-12 ? "best" : ""}"><td>${CHANNEL_NAME[r.ch]}${r.ch === "primary" && r.c.via ? ` <span class="muted">· via ${esc(providerLabel(r.c.via))}</span>` : ""}</td><td>${esc(r.c.provider)}${r.c.note ? ` <span class="muted">· ${esc(r.c.note)}</span>` : ""}${r.c.reg_in != null ? ` <span class="tag deal" title="${esc(`${r.c.deal.kind.replace("_", " ")}: regular ${usd(r.c.reg_in)} in / ${usd(r.c.reg_out)} out`)}">deal</span>` : ""}</td><td class="num">${usd(r.c.in)}</td><td class="num">${usd(r.c.out)}</td><td class="num">${usd(r.v)}</td></tr>`).join("")}</table></div>
              <div><h4>Category scores</h4><table class="plain"><tr><th>Category</th><th class="num">Score</th><th class="num">Coverage</th><th class="num">$/100 pts</th></tr>
                ${Object.entries(cats).map(([k, c]) => { const x = m.scores[k]; return `<tr><td>${esc(c.label)}</td>${x ? `<td class="num">${num1(x.s)}</td><td class="num">${Math.round(x.cov * 100)}% · ${x.n}</td><td class="num">${usd(usd100(m._cost, x.s))}</td>` : '<td class="num muted">—</td><td class="num muted">too little data</td><td></td>'}</tr>`; }).join("")}</table>
                <h4 style="margin-top:12px">Alias fit</h4><div class="chip-row">${Object.keys(DATA.config.aliases).map((a) => `<button class="chip active" data-fit="${esc(a)}" data-fitmodel="${esc(m.id)}" title="How was this fit calculated?">${esc(a)} ${fitOf(m, a) == null ? "—" : num1(fitOf(m, a))}</button>`).join("")}</div></div>
              <div><h4>Benchmark metrics</h4><table class="plain"><tr><th>Metric</th><th class="num">Value</th><th class="num">0–100</th></tr>
                ${metricRows.length ? metricRows.map((r) => `<tr><td title="${esc(r.meta.desc)}">${esc(r.meta.label)}${r.d.how === "family" ? ' <span class="tag fam" title="Matched by model family, not the exact snapshot">family</span>' : ""}<div class="muted" style="font-size:.7rem">${esc(r.d.label)}</div></td><td class="num">${esc(r.d.v >= 1000 ? Math.round(r.d.v) : r.d.v.toFixed(1))}</td><td class="num">${r.d.s == null ? "—" : num1(r.d.s)}</td></tr>`).join("") : '<tr><td colspan="3" class="muted">No benchmark data matched this model.</td></tr>'}</table></div>
            </div>`;
        el.hidden = false; $("drawerScrim").hidden = false;
        $("closeDetail").onclick = closeDetail;
    }

    // ── fit explainer ────────────────────────────────────────────────────────────────
    const fitState = { alias: null, model: null, mode: "score", rows: 12 };
    const sumOf = (xs) => xs.reduce((a, b) => a + b, 0);
    const pct0 = (x) => Math.round(x * 100) + "%";
    const shortName = (m) => m.name.replace(/^[^:]+: /, "");
    const fmtRaw = (v) => (v == null ? "—" : Math.abs(v) >= 1000 ? String(Math.round(v)) : Math.abs(v) < 1 ? v.toFixed(2) : v.toFixed(1));
    const metricShort = (k) => (DATA.metrics[k] && DATA.metrics[k].short) || k;

    // Benchmarks that feed an alias (using its effective weights), grouped by use case.
    function fitColumns(alias) {
        const w = aliasWeights(alias);
        const used = Object.keys(w.cats).filter((c) => w.cats[c] > 0);
        const totalAW = sumOf(used.map((c) => w.cats[c]));
        return used.map((c) => {
            const ms = Object.entries(w.metrics[c]).filter(([, x]) => x > 0).sort((x, y) => y[1] - x[1]);
            const totalMW = sumOf(ms.map(([, x]) => x)), aw = w.cats[c] / totalAW;
            return { cat: c, aw, metrics: ms.map(([k, x]) => ({ k, w: x, eff: aw * (x / totalMW) })) };
        }).filter((c) => c.metrics.length);
    }
    // Decomposition of one model's fit into the points each benchmark adds, exactly as the Python build does, so
    // the points add up to the fit (±0.1 rounding). An untested benchmark or missing use case adds points at the
    // market prior (priorPts) instead of having its weight re-spread over what the model has.
    function fitBreakdown(m, alias) {
        const w = aliasWeights(alias), cs = fitInfo(m, alias).cats;
        const have = activeCats(w).filter((c) => cs[c]), filled = activeCats(w).filter((c) => !cs[c] && priorOf(c) != null);
        const counted = [...have, ...filled], totalAW = sumOf(counted.map((c) => w.cats[c]));
        const out = { have, filled, aw: {}, catScore: {}, pts: {}, catPts: {}, priorPts: {} };
        for (const c of counted) {
            const active = Object.entries(w.metrics[c]).filter(([, x]) => x > 0);
            const avail = active.filter(([k]) => m.metrics[k] && m.metrics[k].s != null);
            const prior = priorOf(c), useAll = prior != null;
            const totalMW = sumOf((useAll ? active : avail).map(([, x]) => x)), missMW = sumOf(active.map(([, x]) => x)) - sumOf(avail.map(([, x]) => x));
            out.aw[c] = w.cats[c] / totalAW; out.catScore[c] = cs[c] ? cs[c].s : prior; out.catPts[c] = 0;
            if (!cs[c]) { out.priorPts[c] = out.aw[c] * prior; out.catPts[c] = out.priorPts[c]; continue; }
            for (const [k, x] of avail) { const p = out.aw[c] * (x / totalMW) * m.metrics[k].s; out.pts[c + "|" + k] = p; out.catPts[c] += p; }
            if (useAll && missMW > 0) { out.priorPts[c] = out.aw[c] * (missMW / totalMW) * prior; out.catPts[c] += out.priorPts[c]; }
        }
        return out;
    }
    function whyNotRanked(m, alias) {
        const a = aliasLimits(alias);
        if (fitOf(m, alias) == null) return `too little data (${pct0(fitCovOf(m, alias) || 0)} of this alias's weight; needs ${pct0(a.min_share ?? 0.6)})`;
        if (m._wcost == null) return "no current price";
        if (!eligible(m, a)) return a.max_cost != null && m._wcost > a.max_cost ? `over the ${usd(a.max_cost)} cap`
            : a.min_cost && m._wcost < a.min_cost ? `under the ${usd(a.min_cost)} floor` : "outside this alias's requirements";
        return null;
    }
    function fitExample(m, alias) {
        const fb = fitBreakdown(m, alias), cats = DATA.config.categories, w = aliasWeights(alias).cats;
        if (fitOf(m, alias) == null || !fb.have.length) return `<p class="muted">${esc(shortName(m))} has too little data for a ${esc(alias)} fit.</p>`;
        const terms = [...fb.have, ...fb.filled].map((c) => `${esc(cats[c].short)}${fb.filled.includes(c) ? " <i>(market median)</i>" : ""} <b>${num1(fb.catScore[c])}</b> × ${pct0(fb.aw[c])}`).join(" + ");
        const dropped = Object.keys(w).filter((c) => w[c] > 0 && !fb.have.includes(c) && !fb.filled.includes(c)).map((c) => cats[c].short.toLowerCase());
        const filled = fb.filled.map((c) => cats[c].short.toLowerCase());
        return `<p class="example"><b>Worked example, ${esc(shortName(m))}:</b> ${terms} = <b>${num1(fitOf(m, alias))}</b>${filled.length ? `<br><span class="muted">No ${esc(filled.join(" / "))} score for this model, so it counts at the market median rather than being skipped.</span>` : ""}${dropped.length ? `<br><span class="muted">No ${esc(dropped.join(" / "))} score for this model, so that weight was spread over the others (which is why the percentages differ from the alias weights).</span>` : ""}</p>`;
    }
    function openFit(alias, modelId) {
        fitState.alias = alias; fitState.model = modelId && byId[modelId] ? modelId : null;
        $("fitModal").hidden = false; document.body.style.overflow = "hidden";
        renderFit(); $("fitModal").querySelector(".modal-card").scrollTop = 0; $("fitClose").focus();
    }
    function closeFit() { $("fitModal").hidden = true; document.body.style.overflow = ""; }
    function renderFit() {
        const alias = fitState.alias, a = DATA.config.aliases[alias];
        if (!a) return;
        const cats = DATA.config.categories, sc = DATA.config.scoring || { low_quantile: 0.05, high_quantile: 0.99, min_coverage: 0.35 };
        const hasPriors = !!(sc.priors && Object.keys(sc.priors).length);
        const cols = fitColumns(alias), st = aliasState(alias), cap = effectiveCap(alias), floor = effectiveFloor(alias), mode = fitState.mode;
        const card = $("fitModal").querySelector(".modal-card"), keep = card.scrollTop;
        const weights = cols.map((c) => `${esc(cats[c.cat].short)} ${pct0(c.aw)}`).join(" · ");
        const limits = [floor ? `blended cost ≥ ${usd(floor)}/M` : null, cap == null ? null : cap === 0 ? "free only" : `blended cost ≤ ${usd(cap)}/M`,
            ...(a.require || []).filter((r) => r !== "free").map((r) => (r === "tools" ? "tool use" : r === "reasoning" ? "reasoning support" : r)),
            a.min_context ? `≥${Math.round(a.min_context / 1000)}k context` : null].filter(Boolean).join(", ") || "no limits";
        const exId = fitState.model || (st.top && st.top.id), ex = exId && byId[exId];

        const benchRows = cols.map((c) => c.metrics.map((x, i) => {
            const meta = DATA.metrics[x.k];
            return `<tr>${i === 0 ? `<td rowspan="${c.metrics.length}"><b>${esc(cats[c.cat].label)}</b><div class="muted">${pct0(c.aw)} of fit</div></td>` : ""}
                <td title="${esc(meta.desc)}"><a data-gloss="${esc(x.k)}">${esc(meta.label)}</a></td><td class="num">×${x.w}</td><td class="num">${(x.eff * 100).toFixed(1)}%</td><td class="num">${meta.models}</td>
                <td class="num">${fmtRaw(meta.scale.lo)} → ${fmtRaw(meta.scale.hi)} <span class="muted">${esc(meta.unit)}</span></td>
                <td><a href="${esc(meta.url)}" target="_blank" rel="noopener">${esc(meta.source_label)}</a> <span class="muted">· ${esc(meta.as_of || "")}</span></td></tr>`;
        }).join("")).join("");

        const ranked = st.ranked.map((c) => c.id);
        const extra = [fitState.model, currentModelFor(alias)].filter((id) => id && byId[id] && !ranked.slice(0, fitState.rows).includes(id));
        const ids = [...ranked.slice(0, fitState.rows), ...new Set(extra)];
        const head1 = cols.map((c) => `<th colspan="${c.metrics.length + 1}" class="grp">${esc(cats[c.cat].label)} · ${pct0(c.aw)}</th>`).join("");
        const head2 = cols.map((c) => c.metrics.map((x) => `<th class="num mh" title="${esc(DATA.metrics[x.k].label)}: weight ×${x.w} in ${esc(cats[c.cat].short)}; ${(x.eff * 100).toFixed(1)}% of the ${esc(alias)} fit when present">${esc(metricShort(x.k))}<small>${(x.eff * 100).toFixed(0)}%</small></th>`).join("")
            + `<th class="num sub">${esc(cats[c.cat].short)}</th>`).join("");
        const body = ids.map((id) => {
            const m = byId[id], fb = fitBreakdown(m, alias), why = whyNotRanked(m, alias), rk = ranked.indexOf(id);
            const cells = cols.map((c) => {
                const counted = fb.have.includes(c.cat), filledCat = fb.filled.includes(c.cat);
                const mc = c.metrics.map((x) => {
                    const d = m.metrics[x.k], meta = DATA.metrics[x.k];
                    if (!d || d.s == null) return `<td class="num muted" title="${esc(meta.label)}: not tested${priorOf(c.cat) != null && (counted || filledCat) ? ` — counts at the ${esc(cats[c.cat].short)} market median (${num1(priorOf(c.cat))})` : ""}">—</td>`;
                    const tip = `${meta.label}: ${fmtRaw(d.v)} ${meta.unit} → ${d.s}/100 (weight ×${x.w})${d.how === "family" ? " · matched by model family" : ""}`;
                    if (!counted) return `<td class="num ghost" title="${esc(tip)} — not counted: too little data for this use case">${Math.round(d.s)}</td>`;
                    const shown = mode === "pts" ? fb.pts[c.cat + "|" + x.k].toFixed(1) : Math.round(d.s);
                    return `<td class="num" style="background:rgba(124,92,255,${(0.05 + d.s / 100 * 0.45).toFixed(2)})" title="${esc(tip)}">${shown}</td>`;
                }).join("");
                const sub = counted || filledCat ? (mode === "pts" ? fb.catPts[c.cat].toFixed(1) : num1(fb.catScore[c.cat])) + (filledCat ? "*" : "") : "—";
                return mc + `<td class="num sub">${sub}</td>`;
            }).join("");
            return `<tr class="${fitState.model === id ? "hl" : ""}"><td class="num muted">${rk >= 0 ? rk + 1 : "—"}</td>
                <td class="stick"><span class="mname" data-model="${esc(id)}">${esc(shortName(m))}</span>${why ? `<div class="muted why">not ranked: ${esc(why)}</div>` : ""}</td>
                <td class="num">${usdM(m._wcost)}</td>${cells}<td class="num muted">${pct0(fitCovOf(m, alias) || 0)}</td><td class="num fit"><b>${num1(fitOf(m, alias))}</b></td></tr>`;
        }).join("") || `<tr><td colspan="9" class="muted" style="padding:16px">No model has enough data under the current limits.</td></tr>`;

        const tab = (attr, val, label, on) => `<button class="tab ${on ? "active" : ""}" data-${attr}="${val}">${label}</button>`;
        const p = st.pri, scoreRows = ids.map((id) => {
            const m = byId[id], f = fitOf(m, alias), rk = ranked.indexOf(id), cp = costPts(m._wcost), sp = speedPts(m), sc2 = bestFitScore(f, m._wcost, m, p);
            const lat = m.latency || {}, latTip = lat.ttft_s != null || lat.tokens_per_s ? `${lat.ttft_s != null ? lat.ttft_s + " s to first token" : ""}${lat.ttft_s != null && lat.tokens_per_s ? ", " : ""}${lat.tokens_per_s ? lat.tokens_per_s + " tokens/s" : ""} (${lat.basis || "estimated"})` : "no latency data: counts as 50";
            return `<tr class="${fitState.model === id ? "hl" : ""}"><td class="num muted">${rk >= 0 ? rk + 1 : "—"}</td><td class="stick"><span class="mname" data-model="${esc(id)}">${esc(shortName(m))}</span></td>
                <td class="num">${f == null ? "—" : num1(f)}</td><td class="num">${usdM(m._wcost)}</td><td class="num">${cp == null ? "—" : num1(cp)}</td><td class="num" title="${esc(latTip)}">${num1(sp)}</td><td class="num fit"><b>${sc2 == null ? "—" : num1(sc2)}</b></td></tr>`;
        }).join("");
        $("fitBody").innerHTML = `<h2 id="fitTitle">How the “${esc(alias)}” fit is calculated</h2>
            ${P.weights[alias] ? `<p class="custom-note"><b>Using custom weights</b> for ${esc(alias)}${can("custom_weights") ? "" : " (preview: not saved on your plan)"}. <button class="btn btn-sm" data-wreset="${esc(alias)}">Reset to defaults</button></p>` : ""}
            <p class="lead">Fit is a 0–100 score: the weighted average of the use-case scores, using this alias's weights — <b>${weights}</b>. Best fit keeps only the models that meet its limits (${esc(limits)}) and ranks them by a best-fit score that also weighs cost and latency, by the priorities (see <i>Best fit: the priorities</i> below).</p>
            <ol class="steps">
              <li><b>Benchmark → 0–100.</b> Each benchmark is rescaled so the ${Math.round(sc.low_quantile * 100)}th percentile of every model you can currently buy ≈ 0 and the ${Math.round(sc.high_quantile * 100)}th ≈ 100 (the “0 → 100” column). That puts Elo, % correct and index scores on one scale.</li>
              <li><b>Benchmarks → use-case score.</b> Weighted average of the benchmarks, with the weights below. ${hasPriors ? "A benchmark the model wasn't tested on counts at the <i>market median</i> for that use case (neither 0 nor skipped), so a model is only credited for what it was actually tested on." : "Benchmarks the model wasn't tested on are skipped."} A use case only counts if the model has ≥ ${pct0(sc.min_coverage)} of its benchmark weight.</li>
              <li><b>Use cases → fit.</b> Weighted average of the use-case scores. ${hasPriors ? "A missing use case counts at its market median (marked *)" : "A missing score is never treated as 0: its weight is spread over the rest"}, and the model needs ≥ ${pct0(a.min_share ?? 0.6)} of this alias's weight (the <i>Data</i> column) to be ranked at all.</li>
            </ol>
            ${ex ? fitExample(ex, alias) : ""}
            <h3 id="fit-priorities">Best fit: the priorities</h3>
            <ol class="steps">
              <li><b>Price limit: in or out.</b> A model over the price limit (or under the floor, or missing a requirement) is never ranked, whatever its score.</li>
              <li><b>Priorities: the best mix.</b> Each model left gets three 0–100 scores: <i>fit</i> (performance, from performance tuning, above), <i>cost</i> (blended $/M on a log scale: $${COST_LO}/M or free = 100, $${COST_HI}/M = 0, about 27 points per 10× cheaper) and <i>latency</i> (time to a ~500-token answer, measured where possible, else estimated). The best-fit score weighs them by ${st.auto ? "the automatic priorities, as a typical request" : "this mode's priorities"}: <b>${priText(p)}</b>. The highest score is the best fit model, which Auto-Alias serves and the Auto-Chooser uses as the mode's default; equal scores go to the cheaper model.</li>
            </ol>
            <div class="tscroll"><table class="plain fit-table"><tr><th class="num">#</th><th class="stick">Model</th><th class="num">Fit</th><th class="num">$/M</th><th class="num" title="Cost points">Cost</th><th class="num" title="Latency points">Latency</th><th class="num">Score</th></tr>
              <tr class="muted"><td></td><td class="stick">weight</td><td class="num">×${pct0(p.performance)}</td><td></td><td class="num">×${pct0(p.cost)}</td><td class="num">×${pct0(p.speed)}</td><td></td></tr>${scoreRows || `<tr><td colspan="7" class="muted" style="padding:16px">No model has enough data under the current limits.</td></tr>`}</table></div>
            <h3>Benchmarks used</h3>
            <div class="tscroll"><table class="plain"><tr><th>Use case</th><th>Benchmark</th><th class="num" title="Weight inside the use case">Weight</th><th class="num" title="Share of the fit if the model has every benchmark">Share of fit</th><th class="num">Models scored</th><th class="num" title="Raw value that maps to 0 → 100">0 → 100 means</th><th>Source</th></tr>${benchRows}</table></div>
            <h3>How each model scored</h3>
            <div class="fit-controls"><div class="tabs">${tab("fitmode", "score", "Score 0–100", mode === "score")}${tab("fitmode", "pts", "Points added to fit", mode === "pts")}</div>
              <div class="tabs">${[12, 25, 50].map((n) => tab("fitrows", n, "Top " + n, fitState.rows === n)).join("")}</div></div>
            <div class="tscroll"><table class="plain fit-table"><tr><th colspan="3"></th>${head1}<th colspan="2"></th></tr>
              <tr><th class="num">#</th><th class="stick">Model</th><th class="num">$/M</th>${head2}<th class="num">Data</th><th class="num">Fit</th></tr>${body}</table></div>
            <p class="muted foot">Cells are the benchmark rescaled to 0–100 (hover for the raw value); the small percentage under each header is that benchmark's share of the fit when present. In <i>points</i> mode each cell is its contribution to the fit, so a row adds up to Fit (±0.1 from rounding). “—” = not tested; faint numbers = tested but not counted because the use case had too little data overall. Models are those ranked under the current cap (# is the best-fit rank), plus the model you clicked and the one set for this alias.</p>`;
        card.scrollTop = keep;
    }

    // ── methodology / sources ────────────────────────────────────────────────────────
    function renderMethod() {
        const cfg = DATA.config;
        const cards = Object.entries(cfg.categories).map(([k, c]) => {
            const items = Object.entries(c.metrics).filter(([m]) => DATA.metrics[m] && DATA.metrics[m].scale).sort((a, b) => b[1] - a[1])
                .map(([m, w]) => `<li title="${esc(DATA.metrics[m].desc)}"><span>${esc(DATA.metrics[m].label)} <span class="muted">×${w}</span></span><span>${DATA.metrics[m].models} models</span></li>`).join("");
            return `<div class="card"><h3>${esc(c.label)}</h3><ul>${items}</ul></div>`;
        }).join("");
        const sc = cfg.scoring || { low_quantile: 0.05, high_quantile: 0.99, min_coverage: 0.35, confident_coverage: 0.6 };
        const aliasW = Object.entries(cfg.aliases).map(([n, a]) => `<li><span>${esc(n)}</span><span>${Object.entries(a.weights).filter(([, w]) => w > 0).sort((x, y) => y[1] - x[1]).map(([c, w]) => `${esc(cfg.categories[c].short)} ${Math.round(w * 100)}%`).join(" · ")}</span></li>`).join("");
        $("methodology").innerHTML = cards + `<div class="card"><h3>Alias fit weights</h3><ul>${aliasW}</ul><p class="muted" style="margin-top:6px">Fit = weighted average of the use-case scores. Click any fit number for the full breakdown.</p></div><div class="card"><h3>Scoring</h3>
            <p>Each metric is rescaled to 0–100 between its ${Math.round(sc.low_quantile * 100)}th and ${Math.round(sc.high_quantile * 100)}th percentile across currently purchasable models, so Elo, % and index scales can be averaged.</p>
            <p>A category score is the weighted mean of the metrics a model has (weights ×n, tunable per alias), shown only if they carry ≥${Math.round(sc.min_coverage * 100)}% of the category's weight. Under ${Math.round(sc.confident_coverage * 100)}% is flagged <i>thin</i>.</p>
            <p>Lowest cost = cheapest of primary-provider list price, OpenRouter's cheapest healthy endpoint, and Nous Portal. Batch, priority/flex tiers and third-party 4-bit endpoints are excluded.</p>
            <p>Approved providers: ${esc(approvedText())}. Only their prices count, and only models sold through them are shown or picked.${isGuest() ? "" : ' <a href="#settings/providers">Manage</a>'}</p>
            <p>Reasoning models spend extra output tokens, so per-token cost understates their real cost per task.</p></div>`;
    }
    function renderSources(st) {
        const live = (st && st.sources) || {};
        const now = st ? st.now : Date.now() / 1000;
        $("sourcesTable").innerHTML = `<tr><th>Source</th><th>Status</th><th>Fetched</th><th class="num">Every</th><th class="num">Records</th></tr>` +
            Object.entries(DATA.sources).map(([n, s0]) => { const s = live[n] || s0; const state = sourceState(n, s, s0.interval_minutes);
                return `<tr><td><a href="${esc(s0.url)}" target="_blank" rel="noopener">${esc(s0.label)}</a></td>
                <td><i class="dot ${state === "none" ? "" : state}"></i> ${esc(state)}${s.error ? `<div class="err-text" style="font-size:.74rem">${esc(s.error)}</div>` : ""}</td>
                <td>${esc(ago(s.fetched_at ? now - s.fetched_at : null))}</td><td class="num">${s0.interval_minutes >= 120 ? s0.interval_minutes / 60 + " h" : s0.interval_minutes + " min"}</td><td class="num">${s.records ?? "—"}</td></tr>`; }).join("") +
            `<tr><th colspan="5">Benchmarks in use</th></tr>` +
            Object.entries(DATA.metrics).map(([k, m]) => `<tr><td><a href="${esc(m.url)}" target="_blank" rel="noopener">${esc(m.label)}</a></td><td colspan="2">${esc(m.source_label)} · as of ${esc(m.as_of || "?")}</td><td class="num">${m.scale ? "" : "dropped (too few models)"}</td><td class="num">${m.models}</td></tr>`).join("");
        const un = DATA.diagnostics.unmatched;
        $("diagnostics").innerHTML = `<summary>Strong benchmark entries with no purchasable match (${un.length}) (these are matched by exact name only, never guessed)</summary>
            <table class="plain"><tr><th>Metric</th><th>Name in source</th><th class="num">Value</th><th class="num">0–100</th></tr>${un.map((u) => `<tr><td>${esc(DATA.metrics[u.metric].label)}</td><td>${esc(u.name)}</td><td class="num">${u.value}</td><td class="num">${u.norm}</td></tr>`).join("")}</table>`;
    }

    // ── glossary ─────────────────────────────────────────────────────────────────────
    function glossaryTerms() {
        const sc = DATA.config.scoring || { low_quantile: 0.05, high_quantile: 0.99, min_coverage: 0.35, confident_coverage: 0.6 };
        const lo = Math.round(sc.low_quantile * 100), hi = Math.round(sc.high_quantile * 100);
        return [
            ["Fit", "A 0–100 score for how well a model suits one alias: the weighted average of the dimension scores, using that alias's weights. Click any fit number to see the arithmetic."],
            ["Dimension (use case)", `One of the four things being judged. Each dimension score is a weighted average of its benchmarks, shown only when the model has at least ${Math.round(sc.min_coverage * 100)}% of that dimension's benchmark weight.`],
            ["Benchmark score, 0–100", `Raw benchmark values are rescaled so the ${lo}th percentile of models you can buy ≈ 0 and the ${hi}th ≈ 100. That is relative to today's field rather than an absolute grade, so scores shift a little as new models arrive.`],
            ["Data (coverage)", "The share of an alias's weight that a model actually has scores for. A missing benchmark is never counted as 0: its weight is spread over the rest. Models below the alias's minimum share aren't ranked."],
            ["Thin", `Fewer benchmarks than usual (under ${Math.round(sc.confident_coverage * 100)}% of the weight) stand behind the score, so treat it as a rougher estimate. Drawn as a hollow dot on the matrix.`],
            ["Lowest available cost", `The cheapest of three channels: the lab's own price (primary), OpenRouter's cheapest healthy endpoint, and Nous Portal, counting only approved providers (${approvedText()}). Batch pricing, priority/flex tiers, unhealthy endpoints and third-party 4-bit endpoints are excluded.`],
            ["Approved providers", "The routers and lab APIs this workspace may buy through, set by its owners and admins under Settings (the deployment's config.json decides which are offered at all). Prices from anyone else are ignored, and a model with no approved price is left out of picks, the matrix, the leaderboard, the ranking API and the gateway."],
            ["Blended cost", `Input, cached-input and output prices combined into one $/M tokens figure, weighted by the workspace's cost basis: the token mix its agents actually send and receive, learned from their Auto-Chooser calls (now ${basisInfo().label}), or the standard 3 input : 1 output until there is enough usage. Cached input is priced at a provider's cache-read price, or its full input price if it has none. Fixed ratios and input-only or output-only views are in the cost-basis menu; Settings → Cost basis chooses what picks and routes use.`],
            ["$ / 100 pts", "Blended $/M tokens ÷ score × 100: what 100 points of capability would cost at that model's efficiency. Lower is better; free models show Free."],
            ["Efficiency frontier", "Models for which nothing else is both cheaper (or equal) and better. Drawn as the dashed line on the matrix."],
            ["Top fit", "The three different models with the highest fit among those that meet the alias's limits (cost cap, tool use, context). Equal fits go to the cheaper model, and a model sold two ways (for example paid and :free) is listed once."],
            ["Elo", "A rating built from head-to-head votes: beating a stronger opponent moves it more. Only differences matter; a 100-point gap means the higher-rated model wins about 64% of votes."],
            ["Reasoning effort", "Many models run at several effort levels (low, high, max). Benchmarks list each separately and the leaderboard keeps the best, so real cost can be higher than the per-token price implies because high effort uses more tokens."],
            ["Family match", "A benchmark result matched by model family rather than the exact dated snapshot. Flagged “family” in the model detail."],
            ["Free", "A $0 price on at least one channel, such as an OpenRouter :free variant or a first-party free tier. These are usually rate-limited and often have different data-use terms, so check them before relying on them."],
        ];
    }
    function benchEntry(k) {
        const m = DATA.metrics[k], cats = DATA.config.categories;
        const uses = Object.entries(cats).filter(([, d]) => d.metrics[k] !== undefined).map(([c, d]) => `<a data-gloss="dim-${esc(c)}">${esc(d.short)}</a> ×${d.metrics[k]}`);
        const scale = m.scale ? `${fmtRaw(m.scale.lo)} → ${fmtRaw(m.scale.hi)} ${esc(m.unit)} maps to 0 → 100` : "not used: too few models have it";
        return `<div class="gl-item" id="gl-${esc(k)}"><h4>${esc(m.label)}</h4>
            <p>${esc(m.explain || m.desc)}</p>
            <dl class="gl-facts">
              <div><dt>Unit</dt><dd>${esc(m.unit)}</dd></div>
              <div><dt>0–100 scale</dt><dd>${scale}</dd></div>
              <div><dt>Models scored</dt><dd>${m.models}</dd></div>
              <div><dt>Used in (default weight)</dt><dd>${uses.join(" · ") || "—"}</dd></div>
              <div><dt>Source</dt><dd><a href="${esc(m.url)}" target="_blank" rel="noopener">${esc(m.source_label)}</a> · as of ${esc(m.as_of || "?")}</dd></div>
            </dl>
            ${m.caveat ? `<p class="gl-caveat"><b>Watch out:</b> ${esc(m.caveat)}</p>` : ""}</div>`;
    }
    function renderGlossary() {
        const cfg = DATA.config, cats = cfg.categories, seen = new Set();
        const dims = Object.entries(cats).map(([c, d]) => {
            const aliases = Object.entries(cfg.aliases).filter(([, a]) => (a.weights[c] || 0) > 0).sort((x, y) => y[1].weights[c] - x[1].weights[c])
                .map(([n, a]) => `${esc(n)} ${Math.round(a.weights[c] * 100)}%`);
            const bms = Object.entries(d.metrics).filter(([k]) => DATA.metrics[k]).sort((x, y) => y[1] - x[1])
                .map(([k, w]) => `<a data-gloss="${esc(k)}">${esc(metricShort(k))}</a> <span class="muted">×${w}</span>`);
            return `<div class="gl-item" id="gl-dim-${esc(c)}"><h4>${esc(d.label)}</h4><p>${esc(d.explain || "")}</p>
                <p class="gl-meta"><b>Counts most for:</b> ${aliases.join(" · ")}</p><p class="gl-meta"><b>Benchmarks (default weight):</b> ${bms.join(" · ")}</p></div>`;
        }).join("");
        // each benchmark is listed once, under the first dimension that uses it
        const benchGroups = Object.entries(cats).map(([c, d]) => {
            const keys = Object.keys(d.metrics).filter((k) => DATA.metrics[k] && !seen.has(k)).sort((x, y) => d.metrics[y] - d.metrics[x]);
            keys.forEach((k) => seen.add(k));
            return keys.length ? `<h4 class="gl-group">${esc(d.label)}</h4><div class="gl-grid">${keys.map(benchEntry).join("")}</div>` : "";
        }).join("");
        const terms = glossaryTerms().map(([t, d]) => `<dt>${esc(t)}</dt><dd>${esc(d)}</dd>`).join("");
        $("glossaryBody").innerHTML = `<h3>Dimensions</h3><div class="gl-grid">${dims}</div>
            <h3>Benchmarks</h3>${benchGroups}
            <h3>Terms</h3><dl class="gl-terms">${terms}</dl>`;
    }
    function goGlossary(key) {
        if (!$("fitModal").hidden) closeFit();
        const el = document.getElementById("gl-" + key);
        if (!el) return;
        el.scrollIntoView({ behavior: "smooth", block: "center" });
        el.classList.add("flash"); setTimeout(() => el.classList.remove("flash"), 2000);
    }

    // ── CSV ──────────────────────────────────────────────────────────────────────────
    function downloadCSV() {
        if (!can("csv_export")) return isGuest() ? openSignup("Export the leaderboard as CSV") : openUpgrade("csv_export");
        const cats = Object.keys(DATA.config.categories), aliases = Object.keys(DATA.config.aliases);
        const head = ["id", "name", "released", "cost_blended_usd_per_m", "cost_channel", "cost_provider", "input_usd_per_m", "output_usd_per_m",
            ...cats.flatMap((c) => [c + "_score", c + "_usd_per_100pts"]), ...aliases.map((a) => "fit_" + a)];
        const rows = DATA.models.filter((m) => m._cost != null).map((m) => [m.id, m.name, m.released || "", m._cost, m._ch, m._cand.provider, m._cand.in, m._cand.out,
            ...cats.flatMap((c) => [m.scores[c] ? m.scores[c].s : "", m.scores[c] ? usd100(m._cost, m.scores[c].s).toFixed(4) : ""]), ...aliases.map((a) => (fitOf(m, a) ?? ""))]);
        const csv = [head, ...rows].map((r) => r.map((c) => `"${String(c).replace(/"/g, '""')}"`).join(",")).join("\n");
        const a = document.createElement("a");
        a.href = URL.createObjectURL(new Blob([csv], { type: "text/csv" })); a.download = "lom_leaderboard.csv"; a.click();
        URL.revokeObjectURL(a.href);
    }

    // ── render + events ──────────────────────────────────────────────────────────────
    function renderAll() {
        if (!DATA.models.some((m) => Object.keys(m.scores).length)) {
            toast("No benchmark data yet — check the Sources section");
        }
        invalidateFit();
        renderControls(); renderAliases(); renderChartsIfVisible(); renderTable(); renderDetail(); renderMethod(); renderSources(null); renderGlossary();
        if (!$("fitModal").hidden) renderFit();
        renderSettings(); renderChooser(); renderChooserReport(); renderAutoAlias(); updateFooter();
    }
    function rerenderViews() { renderControls(); renderAliases(); renderChartsIfVisible(); renderTable(); renderDetail(); }
    const ATTRIBUTION = "Artificial Analysis, Epoch AI (CC-BY 4.0), LMArena (CC-BY 4.0), LiveBench, Hugging Face Open LLM Leaderboard, data from BenchLM.ai (CC BY-NC 4.0), Vellum and Stanford HELM";
    function updateFooter() {
        const built = new Date(DATA.generated_at);
        $("footerText").innerHTML = `<span>${DATA.models.length} models · data as of <time datetime="${esc(DATA.generated_at)}" title="${esc(built.toLocaleString())}">${esc(relTime(built.getTime() / 1000))}</time> · <a href="#methodology/sources">Sources &amp; licences</a></span>
            <nav aria-label="Footer"><a href="/docs" target="_blank" rel="noopener">API docs</a><a href="/status" target="_blank" rel="noopener">Status</a><a href="/security" target="_blank" rel="noopener">Security</a><a href="/terms" target="_blank" rel="noopener">Terms</a><a href="/privacy" target="_blank" rel="noopener">Privacy</a></nav>`;
        const attr = $("attribution");
        if (attr) attr.innerHTML = `Benchmark data from ${esc(ATTRIBUTION)}. Each source's licence applies to its data; non-commercial (NC) data is shown for reference.`;
    }

    // ── views (hash routing) ─────────────────────────────────────────────────────────
    function showView(v, sub) {
        if (v === "picks") v = "modes";  // the tab was called Picks; old links and saved prefs still work
        P.view = VIEWS.includes(v) ? v : "modes";
        if (LEAGUE.includes(P.view)) P.league = P.view;  // #league opens the League page last visited
        savePrefs();
        const group = NAV_GROUP[P.view];
        document.querySelectorAll(".view").forEach((el) => el.classList.toggle("on", el.dataset.section === P.view));
        document.querySelectorAll("#viewNav [data-nav]").forEach((a) => { const on = a.dataset.nav === group; a.classList.toggle("active", on); if (on) a.setAttribute("aria-current", "page"); else a.removeAttribute("aria-current"); });
        document.querySelectorAll(".subnav [data-sub]").forEach((a) => { const on = a.dataset.sub === P.view; a.classList.toggle("active", on); if (on) a.setAttribute("aria-current", "page"); else a.removeAttribute("aria-current"); });
        if (P.view === "matrix" && DATA && chartsStale) requestAnimationFrame(drawCharts);
        if (P.view === "chooser") renderChooser();
        if (P.view === "chooser-report") renderChooserReport();
        if (P.view === "auto-alias") renderAutoAlias(sub);
        if (P.view === "deals") renderDeals();
        if (P.view === "settings") { settingsPage = SETTINGS_ALIAS[sub] || (SETTINGS_PAGES.some(([k]) => k === sub) ? sub : "general"); renderSettings(); }
        const anchor = sub && P.view === "methodology" && document.getElementById(sub);
        if (anchor) requestAnimationFrame(() => anchor.scrollIntoView({ block: "start" })); else if (!(P.view === "auto-alias" && sub)) window.scrollTo({ top: 0 });
    }
    // shareable views: the leaderboard and matrix filters travel in the hash, e.g. #leaderboard?dim=cat:math&min=60&f=free,tools
    const VIEW_FILTERS = [["fEfficient", "efficient"], ["fFree", "free"], ["fTools", "tools"], ["fConfident", "covered"]];
    let pendingViewQs = null;
    function viewState() {
        const q = new URLSearchParams();
        q.set("dim", P.dim);
        if (P.q) q.set("q", P.q);
        if (P.minScore !== DEFAULTS.minScore) q.set("min", String(P.minScore));
        if (P.blend !== DEFAULTS.blend) q.set("blend", P.blend);
        if (P.sort.key !== DEFAULTS.sort.key || P.sort.dir !== DEFAULTS.sort.dir) q.set("sort", `${P.sort.key}:${P.sort.dir > 0 ? "asc" : "desc"}`);
        const f = VIEW_FILTERS.filter(([k]) => P[k]).map(([, n]) => n);
        if (f.length) q.set("f", f.join(","));
        if (P.labsOff.length) q.set("hide", P.labsOff.join(","));
        return q.toString().replace(/%3A/g, ":").replace(/%2C/g, ",");
    }
    function applyViewState(qs) {
        const q = new URLSearchParams(qs);
        const dim = q.get("dim");
        if (dim && DATA && ((dim.startsWith("cat:") && DATA.config.categories[dim.slice(4)]) || (dim.startsWith("alias:") && (WS.alias_defs || {})[dim.slice(6)]))) P.dim = dim;
        P.q = (q.get("q") || "").slice(0, 80);
        P.minScore = q.has("min") ? clamp(Number(q.get("min")) || 0, 0, 100) : DEFAULTS.minScore;
        if (BLENDS.includes(q.get("blend"))) P.blend = q.get("blend");
        const [sk, sd] = (q.get("sort") || "").split(":");
        P.sort = sk ? { key: sk, dir: sd === "desc" ? -1 : 1 } : { ...DEFAULTS.sort };
        const f = (q.get("f") || "").split(",");
        for (const [k, n] of VIEW_FILTERS) P[k] = f.includes(n);
        P.labsOff = (q.get("hide") || "").split(",").filter(Boolean);
        savePrefs();
    }
    function shareView() {
        const url = `${location.origin}/app#${P.view}?${viewState()}`;
        history.replaceState(null, "", `#${P.view}?${viewState()}`);
        (navigator.clipboard ? navigator.clipboard.writeText(url) : Promise.reject()).then(() => toast("Link copied: it opens this view with the same filters"), () => prompt("Copy this link", url));
    }
    function route() {
        const [path, qs] = location.hash.replace(/^#/, "").split("?");
        const [v, sub] = path.split("/");
        if (qs && !DATA) pendingViewQs = qs;  // applied once the first snapshot has loaded
        if (qs && DATA && (v === "leaderboard" || v === "matrix")) {
            applyViewState(qs);
            prepare(); rerenderViews();
        }
        if (v === "glossary") { showView("methodology", "glossary"); return; }
        if (v === "routing" || v === "routes" || v === "alias" || v === "aliases") { location.replace("#auto-alias"); return; }  // the retired gateway's tab, and short forms
        if (v === "league") { location.replace("#" + (LEAGUE.includes(P.league) ? P.league : LEAGUE[0])); return; }
        if (v === "chooser" && ["report", "reporting", "log"].includes(sub)) { location.replace("#chooser-report"); return; }
        if (v === "settings" && sub === "history") { location.replace("#auto-alias/history"); return; }  // pick history moved to Auto-Alias
        showView(v || P.view || "modes", sub);
    }

    // ── getting started checklist (new workspaces, owners and admins) ─────────────────────
    function renderOnboarding() {
        const box = $("onboarding"), o = ME.onboarding;
        if (!box) return;
        const key = "mf_onb_done_" + ((ME.workspace || {}).id || "");
        let dismissed = false;
        try { dismissed = localStorage.getItem(key) === "1"; } catch (e) { /* private mode */ }
        if (!o || isGuest() || !isAdmin() || dismissed) { box.hidden = true; return; }
        const steps = [
            ME.verification_required && ["verified", "Confirm your email", "Needed before you create keys or invite people.", `<button class="btn btn-sm" data-resend-verify-top>Resend link</button>`],
            ["tuned", "Tune a mode", "Set the price limit, priorities or weights on a card below, or add your own mode.", ""],
            ["key", "Create an API key", "Each agent or service gets its own key, scoped to what it needs.", `<a class="btn btn-sm" href="#settings/api">Create key</a>`],
            ["call", "Connect a product", "Install the Auto-Chooser plugin, or subscribe an app to an Auto-Alias.", `<a class="btn btn-sm" href="#chooser">Auto-Chooser</a> <a class="btn btn-sm" href="#auto-alias">Auto-Alias</a>`],
            ["webhook", "Get notified when a best fit model changes", can("webhooks") ? "We POST a signed event to your endpoint." : "Webhooks come with Pro.", `<a class="btn btn-sm" href="#settings/webhooks">${can("webhooks") ? "Set up" : "See Pro"}</a>`],
            ["invite", "Invite your team", can("team") ? "Share aliases, weights and keys with teammates." : "Shared workspaces come with Team.", `<a class="btn btn-sm" href="#settings/members">${can("team") ? "Invite" : "See Team"}</a>`],
        ].filter(Boolean);
        const done = steps.filter(([k]) => o[k]).length;
        if (done === steps.length) { box.hidden = true; return; }
        box.hidden = false;
        box.innerHTML = `<div class="onb-head"><div><h2 id="onbTitle">Get set up</h2><p>${done} of ${steps.length} done</p></div><div class="onb-bar" role="progressbar" aria-valuemin="0" aria-valuemax="${steps.length}" aria-valuenow="${done}" aria-label="Setup progress"><i style="width:${(done / steps.length) * 100}%"></i></div>
            <button class="btn btn-ghost btn-sm" data-onb-dismiss aria-label="Hide the setup checklist">Hide</button></div>
            <ol class="onb-steps">${steps.map(([k, title, text, action]) => `<li class="${o[k] ? "done" : ""}"><span class="onb-dot" aria-hidden="true">${o[k] ? icon("check") : ""}</span><div class="grow"><b>${esc(title)}</b>${o[k] ? '<span class="sr-only"> (done)</span>' : ""}<span>${esc(text)}</span></div>${o[k] ? "" : action}</li>`).join("")}</ol>`;
        box.querySelector("[data-onb-dismiss]").onclick = () => { try { localStorage.setItem(key, "1"); } catch (e) { /* ignore */ } box.hidden = true; };
        const rv = box.querySelector("[data-resend-verify-top]");
        if (rv) rv.onclick = async () => { try { await api("POST", "/api/auth/verify/resend"); toast("Confirmation link sent to " + ME.user.email); } catch (err) { apiFail(err); } };
    }

    // ── chrome: account menu, plan badge, guest bar ──────────────────────────────────
    function renderChrome() {
        const guest = isGuest(), ws = ME.workspace;
        $("guestBar").hidden = !guest || !cloud();
        $("signupBtn").hidden = !guest || !cloud(); $("signinBtn").hidden = !guest || !cloud();
        $("accountMenu").hidden = guest;
        $("wsSwitch").hidden = guest || !cloud();
        $("addAliasBtn").hidden = guest || ME.role === "viewer";
        $("viewOnly").hidden = guest || ME.role !== "viewer";
        document.body.classList.toggle("read-only", !guest && ME.role === "viewer");
        $("verifyBar").hidden = guest || !cloud() || ME.verified !== false || !ME.verification_required;
        renderOnboarding();
        const qLim = !guest && ME.workspace ? ME.workspace.entitlements.limits.api_requests_per_day : null, qUsed = (ME.usage || {}).api_requests_today || 0;
        const qShow = cloud() && qLim && qUsed >= qLim * 0.8 && $("verifyBar").hidden;
        $("quotaBar").hidden = !qShow;
        if (qShow) $("quotaText").innerHTML = qUsed >= qLim ? `<b>Daily API limit reached.</b> Requests get 429 until midnight UTC. ${isAdmin() ? "Upgrade for a higher limit." : "Ask an admin to upgrade."}`
            : `<b>${Math.round((qUsed / qLim) * 100)}% of today's API quota used</b> (${qUsed.toLocaleString()} of ${qLim.toLocaleString()} requests).`;
        if (ME.user) $("verifyEmail").textContent = ME.user.email || "";
        if (ws) {
            $("wsName").textContent = ws.name;
            const plan = ws.effective_plan;
            $("upgradeBtn").hidden = !cloud() || plan !== "free";
            const name = (ME.user && (ME.user.name || ME.user.email)) || "You";
            $("avatarBtn").textContent = name.trim().split(/[\s@.]+/).filter(Boolean).slice(0, 2).map((w) => w[0].toUpperCase()).join("") || "M";
            $("menuName").textContent = ME.user.name || "Your account"; $("menuEmail").textContent = ME.user.email || (cloud() ? "" : "Self-hosted instance");
            $("menuPlan").textContent = ws.entitlements.label + " plan";
            document.querySelectorAll("[data-cloud-only]").forEach((el) => { el.hidden = !cloud(); });
        } else $("upgradeBtn").hidden = true;
        document.title = guest ? "Live LLM matrix — League of Models" : `${ws ? ws.name + " — " : ""}League of Models`;
    }
    async function openWsMenu() {
        const pop = $("wsPop"), btn = $("wsName");
        if (!pop.hidden) { pop.hidden = true; btn.setAttribute("aria-expanded", "false"); return; }
        pop.innerHTML = '<div class="lbl">Workspaces</div><div class="spinner" style="margin:10px auto;width:18px;height:18px"></div>';
        pop.hidden = false; btn.setAttribute("aria-expanded", "true");
        try {
            const r = await getJSON("/api/workspaces");
            pop.innerHTML = `<div class="lbl">Workspaces</div>${r.workspaces.map((w) => `<button data-ws-pick="${esc(w.id)}" class="${w.id === r.current ? "cur" : ""}" ${w.id === r.current ? 'aria-current="true"' : ""}>${icon("layers")}<span>${esc(w.name)}</span>${w.id === r.current ? "" : `<span class="ws-role">${esc(w.role)}</span>`}</button>`).join("")}
                <hr><a href="#settings/general" data-ws-close>${icon("plus")}Create workspace</a><a href="#settings/members" data-ws-close>${icon("users")}Members</a><a href="#settings/general" data-ws-close>${icon("settings")}Workspace settings</a>`;
        } catch (e) { pop.innerHTML = `<div class="lbl">Couldn't load workspaces</div>`; }
    }
    async function refreshMe() {
        try { ME = await getJSON("/api/me"); renderChrome(); } catch (e) { /* keep the last copy */ }
    }

    // ── dialogs ──────────────────────────────────────────────────────────────────────
    let dialogReturn = null;
    function openDialog(html) {
        if ($("dialog").hidden) dialogReturn = document.activeElement;
        $("dialogBody").innerHTML = html; $("dialog").hidden = false; document.body.style.overflow = "hidden";
        const h = $("dialogBody").querySelector("h2, h3");
        if (h) h.id = "dialogTitle";
        const f = $("dialogBody").querySelector("input:not([type=hidden]), button.btn-primary");
        setTimeout(() => (f || $("dialog").querySelector(".modal-x")).focus(), 30);
    }
    function closeDialog() {
        $("dialog").hidden = true; document.body.style.overflow = "";
        if (dialogReturn && document.contains(dialogReturn)) dialogReturn.focus();
        dialogReturn = null;
    }
    // keep keyboard focus inside an open dialog; Escape closes it
    document.addEventListener("keydown", (e) => {
        const dlg = $("dialog");
        if (!dlg || dlg.hidden) return;
        if (e.key !== "Tab") return;
        const items = [...dlg.querySelectorAll('button, a[href], input, select, textarea, [tabindex="0"]')].filter((x) => !x.disabled && x.offsetParent);
        if (!items.length) return;
        const first = items[0], last = items[items.length - 1];
        if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
        else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
        else if (!dlg.contains(document.activeElement)) { e.preventDefault(); first.focus(); }
    });
    let PLANS = null;
    async function plansData() { if (!PLANS) PLANS = await getJSON("/api/plans"); return PLANS; }
    async function openUpgrade(feature, reason) {
        if (!cloud()) return toast(reason || "Not available on this instance");
        if (isGuest()) return openSignup(reason);
        const { plans: PL, features } = await plansData();
        const want = feature && features[feature] ? features[feature] : null;
        const rec = feature && !PL.pro.features[feature] && PL.team.features[feature] ? "team" : "pro";
        const card = (k) => { const p = PL[k]; return `<div class="up-plan ${k === rec ? "rec" : ""}"><h3>${esc(p.label)}${k === rec ? '<span class="pill grad">Recommended</span>' : ""}</h3>
            <div class="pr">$${p.price.month}<span> / month</span></div><ul>${p.highlights.slice(1, 5).map((h) => `<li>${icon("check")}${esc(h)}</li>`).join("")}</ul>
            <button class="btn ${k === rec ? "btn-primary" : ""} btn-block" data-checkout="${k}">Upgrade to ${esc(p.label)}</button></div>`; };
        openDialog(`<div class="dlg"><h2>${want ? `Unlock ${esc(want.toLowerCase())}` : "Upgrade your workspace"}</h2>
            <p>${esc(reason || (want ? `${want} is included in paid plans.` : "Get custom weights, webhooks, higher API limits and more aliases."))}</p>
            <div class="up-plans">${card("pro")}${card("team")}</div>
            <p class="muted" style="font-size:.8rem;margin:0">Cancel any time. ${ME.dev_billing ? "<b>Development mode:</b> upgrades switch instantly, no payment." : "Secure checkout by Stripe."} <a href="/pricing" target="_blank" rel="noopener">Compare plans</a></p></div>`);
    }
    function openSignup(reason) {
        openDialog(`<div class="dlg"><h2>Create your free workspace</h2><p>${esc(reason ? reason + " with a free account." : "Save your own aliases, cost caps and current models, and get API access.")}</p>
            <div class="actions" style="justify-content:flex-start"><a class="btn btn-primary" href="/signup">Start free</a><a class="btn" href="/login">I have an account</a></div></div>`);
    }
    async function checkout(plan) {
        try { const r = await api("POST", "/api/billing/checkout", { plan, interval: "month" }); location.href = r.url; }
        catch (e) { apiFail(e); }
    }
    function openAddAlias() {
        if (isGuest()) return openSignup("Build your own aliases");
        const lim = ent().limits.aliases, n = Object.keys(DATA.config.aliases).length;
        if (lim != null && n >= lim) return openUpgrade("aliases", `Your plan includes ${lim} aliases.`);
        const have = new Set(Object.keys(DATA.config.aliases));
        const presets = Object.entries(PRESETS).map(([k, a]) => `<button type="button" class="preset" data-preset="${esc(k)}" ${have.has(k) ? "disabled" : ""}><b>${esc(k)}</b><span>${esc(a.note || "")}</span></button>`).join("");
        const cats = Object.entries(DATA.config.categories).map(([c, d]) => `<label class="field"><span class="lbl">${esc(d.short)} weight</span><input type="number" min="0" max="1" step="0.05" name="w_${esc(c)}" value="${c === "chat" ? 0.4 : ["agentic", "coding", "reasoning"].includes(c) ? 0.2 : 0}"></label>`).join("");
        openDialog(`<div class="dlg"><h2>Add a mode</h2><p>A mode is a model slot and a way of choosing, like <i>Summarizer</i> or <i>Code review</i>; it is also a Hermes model alias. Start from a preset or define your own.</p>
            <form id="aliasForm">
                <div class="field"><span class="lbl">Start from a preset</span><div class="preset-grid">${presets}<button type="button" class="preset on" data-preset=""><b>Custom</b><span>Set the budget, requirements and weights yourself.</span></button></div></div>
                <div class="field"><label for="aName">Name</label><input type="text" id="aName" maxlength="32" placeholder="e.g. Summarizer" required></div>
                <div id="customFields">
                    <div class="row2"><label class="field"><span class="lbl">Cost cap, $/M blended</span><input type="number" min="0" step="0.05" name="cap" placeholder="no cap"></label>
                        <label class="field"><span class="lbl">Cost floor, $/M blended</span><input type="number" min="0" step="0.05" name="floor" placeholder="none" title="Leave out models cheaper than this, e.g. so a premium alias never repeats a budget alias's pick"></label></div>
                    <div class="row2" style="margin-top:12px"><label class="field"><span class="lbl">Min context (tokens)</span><input type="number" min="0" step="1000" name="ctx" placeholder="any"></label></div>
                    <div class="field" style="margin-top:12px"><span class="lbl">Requirements</span><div class="check-row"><label class="check"><input type="checkbox" name="tools"> Tool use</label><label class="check"><input type="checkbox" name="reasoning"> Reasoning</label><label class="check"><input type="checkbox" name="free"> Free only</label></div></div>
                    <div class="row2" style="margin-top:12px">${cats}</div>
                </div>
                <div class="form-error" id="aliasErr" hidden style="color:var(--bad);font-size:.86rem"></div>
                <div class="actions"><button type="button" class="btn" data-close-dialog>Cancel</button><button class="btn btn-primary" type="submit">Add mode</button></div>
            </form></div>`);
        let preset = "";
        $("dialogBody").querySelectorAll("[data-preset]").forEach((b) => b.addEventListener("click", () => {
            preset = b.dataset.preset;
            $("dialogBody").querySelectorAll("[data-preset]").forEach((x) => x.classList.toggle("on", x === b));
            $("customFields").hidden = !!preset;
            if (preset && !$("aName").value) $("aName").value = preset;
        }));
        $("aliasForm").addEventListener("submit", async (e) => {
            e.preventDefault();
            const f = e.target, name = $("aName").value.trim(), body = { name: name || preset };
            if (preset) body.preset = preset;
            else {
                const num = (k) => (f[k].value === "" ? null : Number(f[k].value));
                body.definition = { max_cost: num("cap"), min_cost: num("floor"), min_context: num("ctx"), require: ["tools", "reasoning", "free"].filter((r) => f[r].checked),
                    weights: Object.fromEntries(Object.keys(DATA.config.categories).map((c) => [c, Number(f["w_" + c].value) || 0])), note: "Custom alias" };
            }
            try { const ws = await api("POST", "/api/workspace/aliases", body); closeDialog(); adoptWorkspace(ws); await loadModes(); invalidateFit(); rerenderViews(); refreshMe(); toast(`Added ${body.name}`); }
            catch (err) { if (err.status === 402) { closeDialog(); apiFail(err); } else { $("aliasErr").textContent = err.message; $("aliasErr").hidden = false; } }
        });
    }
    // Drag a card by its header to reorder; the new order is saved to the workspace.
    function initAliasDrag() {
        const grid = $("aliasGrid");
        if (!grid || grid._dnd) return;
        grid._dnd = true;
        let dragged = null;
        const cards = () => [...grid.querySelectorAll(".alias-card")];
        grid.addEventListener("pointerdown", (e) => {
            const card = e.target.closest(".alias-card");
            card && (card.draggable = !isGuest() && !!e.target.closest(".ac-head") && !e.target.closest("input,button,select,textarea"));
        });
        grid.addEventListener("dragstart", (e) => {
            dragged = e.target.closest && e.target.closest(".alias-card");
            if (!dragged) return;
            e.dataTransfer.effectAllowed = "move";
            e.dataTransfer.setData("text/plain", dragged.dataset.alias);
            requestAnimationFrame(() => dragged && dragged.classList.add("dragging"));
        });
        grid.addEventListener("dragover", (e) => {
            if (!dragged) return;
            e.preventDefault();
            const over = e.target.closest(".alias-card");
            if (!over || over === dragged) return;
            const list = cards();
            grid.insertBefore(dragged, list.indexOf(over) < list.indexOf(dragged) ? over : over.nextSibling);
        });
        grid.addEventListener("dragend", async () => {
            if (!dragged) return;
            dragged.classList.remove("dragging"); dragged.draggable = false; dragged = null;
            const order = cards().map((c) => c.dataset.alias);
            if (order.join("\u0000") === Object.keys(DATA.config.aliases).join("\u0000")) return;
            try { adoptWorkspace(await api("PUT", "/api/workspace/aliases/order", { order })); invalidateFit(); setSaveState("saved", "Saved"); }
            catch (e) { apiFail(e); renderAliases(); }
        });
    }
    async function removeAlias(name) {
        if (!await confirmDialog(`Remove the ${name} alias?`, "Its weights, cap, route and current model are removed too. Agents asking for it will get an error.", "Remove alias", true)) return;
        try { const ws = await api("DELETE", "/api/workspace/aliases/" + encodeURIComponent(name)); adoptWorkspace(ws); delete CH[name]; await loadModes(); invalidateFit(); if (P.dim === "alias:" + name) P.dim = "cat:coding"; rerenderViews(); refreshMe(); toast(`Removed ${name}`); }
        catch (e) { apiFail(e); }
    }
    async function setCurrent(alias, model) {
        if (isGuest()) return;
        try { const ws = await api("PUT", "/api/workspace/current", { alias, model }); adoptWorkspace(ws); invalidateFit(); refreshAlias(alias); renderCharts(); setSaveState("saved", "Saved"); }
        catch (e) { apiFail(e); }
    }

    // ── settings view ────────────────────────────────────────────────────────────────
    const fmtDate = (ts) => (ts ? new Date(ts * 1000).toLocaleDateString(undefined, { year: "numeric", month: "short", day: "numeric" }) : "never");
    // ── settings: sub-pages with a left nav (#settings/<page>) ──────────────────────
    const SETTINGS_PAGES = [
        ["general", "General", "settings"], ["members", "Members", "users"], ["providers", "Approved providers", "shield"], ["cost", "Cost basis", "sliders"],
        ["security", "Security", "lock"], ["api", "API keys", "key"], ["webhooks", "Webhooks", "zap"],
        ["usage", "Usage", "chart"], ["billing", "Plan & billing", "credit"], ["audit", "Audit log", "book"],
    ];
    const SETTINGS_ALIAS = { plan: "billing", team: "members", webhook: "webhooks", keys: "api" };
    let settingsPage = "general";
    const ROLE_INFO = { owner: "Full control, billing and ownership", admin: "Manage members, keys, providers and webhooks", member: "Edit aliases, weights and routes", viewer: "Read-only access" };
    const AUDIT_LABELS = {
        "signup": "Created the account", "login": "Signed in", "plan.changed": "Plan changed", "checkout.started": "Started checkout",
        "key.created": "Created an API key", "key.revoked": "Revoked an API key", "member.invited": "Invited a member", "member.invite_revoked": "Revoked an invitation",
        "member.joined": "Joined the workspace", "member.removed": "Removed a member", "member.left": "Left the workspace", "member.role_changed": "Changed a member's role",
        "member.added": "Added a member", "workspace.ownership_transferred": "Transferred ownership", "workspace.created": "Created the workspace", "workspace.renamed": "Renamed the workspace",
        "providers.updated": "Changed approved providers", "webhook.updated": "Changed the webhook", "webhook.tested": "Sent a test webhook", "alias.added": "Added an alias", "alias.removed": "Removed an alias",
        "tuning.saved": "Changed weights or caps", "route.configured": "Changed how an Auto-Alias moves", "chooser_log.clear": "Cleared the Auto-Chooser log", "password.changed": "Changed their password",
        "password.reset": "Reset their password", "password.reset_requested": "Asked for a password reset", "email.verified": "Confirmed their email", "profile.updated": "Updated their profile",
        "audit.exported": "Exported the audit log", "session.revoked": "Signed out other sessions", "webhook.redelivered": "Redelivered a webhook",
        "quota.warning": "API quota 80% used", "quota.reached": "API quota reached",
    };
    function meter(label, used, lim) {
        const pct = lim ? Math.min(100, (used / lim) * 100) : 4;
        const warn = lim && used / lim >= 0.8 ? (used >= lim ? " full" : " warn") : "";
        return `<div class="meter${warn}"><span class="lbl">${esc(label)}</span><b>${used.toLocaleString()} <small>/ ${lim == null ? "unlimited" : lim.toLocaleString()}</small></b><div class="bar"><i style="width:${pct}%"></i></div></div>`;
    }
    const lockNote = (feature, text) => `<div class="lock-note">${icon("lock")}<span>${esc(text)}</span><button class="btn btn-sm btn-primary" data-upgrade="${feature}">Upgrade</button></div>`;
    const isAdmin = () => ["owner", "admin"].includes(ME.role);
    function settingsNav() {
        const pages = SETTINGS_PAGES.filter(([k]) => cloud() || !["members", "billing", "security", "usage"].includes(k));
        return `<nav class="set-nav" aria-label="Settings">${pages.map(([k, label, ic]) => `<a href="#settings/${k}" class="${k === settingsPage ? "on" : ""}" ${k === settingsPage ? 'aria-current="page"' : ""}>${icon(ic)}<span>${esc(label)}</span></a>`).join("")}</nav>`;
    }
    async function renderSettings() {
        const box = $("settingsBody");
        if (!box || P.view !== "settings") return;
        if (isGuest()) {
            box.innerHTML = `<div class="card set-card full"><h2>${icon("sparkle")}Create a free workspace</h2><p>Settings, API keys and webhooks belong to a workspace.</p><a class="btn btn-primary" href="/signup">Start free</a> <a class="btn" href="/login">Sign in</a></div>`;
            return;
        }
        box.innerHTML = `<div class="set-layout">${settingsNav()}<div class="set-main" id="setMain"><div class="spinner" style="margin:40px auto"></div></div></div>`;
        const page = SETTINGS_PAGE_RENDER[settingsPage] || SETTINGS_PAGE_RENDER.general;
        let html;
        try { html = await page(); } catch (err) { html = `<div class="card set-card">${esc(err.message || "Couldn't load this page.")}</div>`; }
        if (P.view !== "settings" || !$("setMain")) return;
        $("setMain").innerHTML = html;
        if (settingsPage === "providers") updateProvCard();
        const title = (SETTINGS_PAGES.find(([k]) => k === settingsPage) || [, "Settings"])[1];
        document.title = `${title} · Settings — ${ME.workspace ? ME.workspace.name + " — " : ""}League of Models`;
    }
    const SETTINGS_PAGE_RENDER = {
        async general() {
            const ws = ME.workspace, admin = isAdmin();
            const wsCard = `<div class="card set-card"><h2>${icon("settings")}Workspace</h2><p>The workspace holds your aliases, weights, caps, keys and members.</p>
                <form class="stack-form" id="wsNameForm"><label class="field"><span class="lbl">Workspace name</span><input type="text" id="wsNameInput" maxlength="60" value="${esc(ws.name)}" ${admin ? "" : "disabled"}></label>
                ${admin ? `<div><button class="btn btn-primary" type="submit">Save name</button></div>` : `<p class="muted small">Only owners and admins can rename the workspace.</p>`}</form>
                <dl class="kv"><dt>Workspace ID</dt><dd><code>${esc(ws.id)}</code></dd><dt>Your role</dt><dd><span class="pill muted">${esc(ME.role)}</span> <span class="muted small">${esc(ROLE_INFO[ME.role] || "")}</span></dd></dl></div>`;
            if (!cloud()) return wsCard;
            const u = ME.user;
            const profile = `<div class="card set-card"><h2>${icon("users")}Your profile</h2><p>How you appear to teammates and in the audit log.</p>
                <form class="stack-form" id="profileForm"><label class="field"><span class="lbl">Name</span><input type="text" id="profileName" maxlength="80" value="${esc(u.name || "")}" autocomplete="name"></label>
                <label class="field"><span class="lbl">Email</span><input type="email" value="${esc(u.email)}" disabled></label>
                <div class="row-gap">${ME.verified ? '<span class="pill good">email confirmed</span>' : '<span class="pill warn">email not confirmed</span> <button class="btn btn-sm" type="button" data-resend-verify>Resend link</button>'}<span style="flex:1"></span><button class="btn btn-primary" type="submit">Save profile</button></div></form></div>`;
            let list = { workspaces: [] };
            try { list = await getJSON("/api/workspaces"); } catch (e) { /* optional */ }
            const wsRows = list.workspaces.map((w) => `<div class="list-row">${icon("layers")}<div class="grow"><b>${esc(w.name)}</b><div class="meta">${esc(w.role)} · ${esc(w.plan)} plan</div></div>${w.id === ws.id ? '<span class="pill good">current</span>' : `<button class="btn btn-sm" data-switch-ws="${esc(w.id)}">Switch</button>`}</div>`).join("");
            const wsList = `<div class="card set-card"><h2>${icon("layers")}Your workspaces</h2><p>Keep separate products, teams or environments apart. Each workspace has its own plan.</p>
                <div class="list">${wsRows}</div><form class="inline-form" id="newWsForm" style="margin-top:12px"><input type="text" id="newWsName" maxlength="60" placeholder="New workspace name" required><button class="btn" type="submit">${icon("plus")}Create</button></form></div>`;
            const leave = ME.role !== "owner" ? `<div class="card set-card danger-zone"><h2>${icon("logout")}Leave workspace</h2><p>You lose access to ${esc(ws.name)} until someone invites you again.</p><button class="btn btn-danger" data-leave-ws>Leave ${esc(ws.name)}</button></div>` : "";
            return `<div class="set-cols">${wsCard}${profile}${wsList}${leave}</div>`;
        },
        async members() {
            const admin = isAdmin(), owner = ME.role === "owner";
            const m = await getJSON("/api/members");
            const roleSel = (x) => `<select class="role-select" data-role-for="${esc(x.id)}" aria-label="Role for ${esc(x.name || x.email)}">${["admin", "member", "viewer"].map((r) => `<option value="${r}" ${x.role === r ? "selected" : ""}>${r}</option>`).join("")}</select>`;
            const rows = m.members.map((x) => {
                const self = x.id === ME.user.id, editable = admin && x.role !== "owner" && !self;
                return `<div class="list-row"><span class="avatar sm">${esc((x.name || x.email)[0].toUpperCase())}</span><div class="grow"><b>${esc(x.name || x.email)}${self ? ' <span class="muted">(you)</span>' : ""}</b><div class="meta">${esc(x.email)} · joined ${fmtDate(x.created_at)}${x.last_login_at ? ` · last sign-in ${fmtDate(x.last_login_at)}` : ""}</div></div>
                    ${editable ? roleSel(x) : `<span class="pill ${x.role === "owner" ? "grad" : "muted"}" title="${esc(ROLE_INFO[x.role] || "")}">${esc(x.role)}</span>`}
                    ${owner && !self ? `<button class="btn btn-sm btn-ghost" data-make-owner="${esc(x.id)}" title="Transfer ownership">Make owner</button>` : ""}
                    ${editable ? `<button class="btn btn-sm btn-ghost" data-unmember="${esc(x.id)}" aria-label="Remove ${esc(x.name || x.email)}">${icon("x")}</button>` : ""}</div>`;
            }).join("");
            const inv = (m.invites || []).map((i) => `<div class="list-row pending">${icon("users")}<div class="grow"><b>${esc(i.email)}</b><div class="meta">invited ${fmtDate(i.created_at)} · expires ${fmtDate(i.expires_at)}</div></div><span class="pill warn">${esc(i.role)} · pending</span>
                ${admin ? `<button class="btn btn-sm btn-ghost" data-reinvite="${esc(i.email)}" data-reinvite-role="${esc(i.role)}">Resend</button><button class="btn btn-sm btn-ghost" data-uninvite="${esc(i.id)}" aria-label="Revoke invitation">${icon("x")}</button>` : ""}</div>`).join("");
            const used = m.members.length + (m.invites || []).length;
            const form = can("team") ? (admin ? `<form class="inline-form" id="memberForm"><input type="email" id="memberEmail" placeholder="teammate@company.com" required aria-label="Email to invite">
                <select id="memberRole" aria-label="Role"><option value="member">Member</option><option value="viewer">Viewer</option><option value="admin">Admin</option></select>
                <button class="btn btn-primary" type="submit">${icon("plus")}Invite</button></form><p class="muted small" style="margin-top:8px">${used} of ${m.limit == null ? "unlimited" : m.limit} seats used, pending invitations included. They get an email with a link that works for 7 days.</p>` : "")
                : lockNote("team", "Shared workspaces are part of Team.");
            const roles = `<div class="card set-card"><h2>${icon("info")}Roles</h2><dl class="kv roles">${Object.entries(ROLE_INFO).map(([r, d]) => `<dt><span class="pill muted">${r}</span></dt><dd>${esc(d)}</dd>`).join("")}</dl></div>`;
            return `<div class="card set-card"><h2>${icon("users")}Members</h2><p>Everyone in the workspace shares its aliases, weights, caps and keys.</p>
                <div class="list">${rows}${inv}</div><div style="margin-top:14px">${form}</div></div>${roles}`;
        },
        async providers() {
            const keepDraft = PROV && provDirty() ? provDraft : null;
            PROV = await getJSON("/api/providers"); provDraft = keepDraft || new Set(PROV.approved);
            return providersCard();
        },
        async cost() { COSTB = await getJSON("/api/cost-basis"); costDraft = null; return costBasisCard(); },
        async security() { return securityPage(); },
        async usage() { return usagePage(); },
        async api() { return apiKeysPage(); },
        async webhooks() { return webhooksPage(); },
        async billing() { return billingPage(); },
        async audit() { return auditPage(); },
    };

    async function securityPage() {
        const pw = `<div class="card set-card"><h2>${icon("lock")}Password</h2><p>Changing it signs you out of every other session.</p>
            <form class="stack-form" id="pwForm"><label class="field"><span class="lbl">Current password</span><input type="password" id="pwCurrent" autocomplete="current-password" required></label>
            <label class="field"><span class="lbl">New password</span><input type="password" id="pwNew" autocomplete="new-password" minlength="8" required placeholder="At least 8 characters"></label>
            <div><button class="btn btn-primary" type="submit">Change password</button></div></form></div>`;
        const ss = (await getJSON("/api/me/sessions")).sessions;
        const contact = (await getJSON("/api/config").catch(() => ({}))).contact_email || "sales@modelfit.ai";
        const rows = ss.map((x) => `<div class="list-row">${icon(x.current ? "check" : "terminal")}<div class="grow"><b>${esc(x.device)}</b>${x.current ? ' <span class="pill good">this session</span>' : ""}
            <div class="meta">${x.ip ? esc(x.ip) + " · " : ""}signed in ${fmtDate(x.created_at)} · active ${relTime(x.last_seen_at)}</div></div>
            ${x.current ? "" : `<button class="btn btn-sm btn-ghost" data-end-session="${esc(x.id)}">Sign out</button>`}</div>`).join("");
        const sessions = `<div class="card set-card"><h2>${icon("shield")}Active sessions</h2><p>Where your account is signed in. Sign out anything you don't recognise, then change your password.</p>
            <div class="list">${rows || '<div class="list-empty">No other sessions.</div>'}</div>
            ${ss.length > 1 ? `<div style="margin-top:12px"><button class="btn" id="endOthers">${icon("logout")}Sign out all other sessions</button></div>` : ""}</div>`;
        const sso = `<div class="card set-card"><h2>${icon("users")}Single sign-on and provisioning</h2><p>SAML 2.0 / OIDC single sign-on with your identity provider (Okta, Entra ID, Google Workspace), enforced SSO, and SCIM user provisioning are available on Enterprise agreements.</p>
            <dl class="kv"><dt>SAML / OIDC SSO</dt><dd><span class="pill muted">Enterprise</span></dd><dt>SCIM provisioning</dt><dd><span class="pill muted">Enterprise</span></dd><dt>Audit log export</dt><dd>${can("audit_export") ? '<span class="pill good">included</span>' : '<span class="pill muted">Team</span>'}</dd></dl>
            <div style="margin-top:12px"><a class="btn" href="mailto:${esc(contact)}?subject=Enterprise%20SSO">Talk to us about Enterprise</a> <a class="btn btn-ghost" href="/security" target="_blank" rel="noopener">Security overview</a></div></div>`;
        return `<div class="set-cols">${pw}${sessions}${sso}</div>`;
    }
    const SCOPE_INFO = { read: "Auto-Alias routes, picks, market data and MCP (GET /v1/…)", choose: "The Auto-Chooser: /v1/choose, /v1/rank, /v1/triage" };
    async function apiKeysPage() {
        const admin = isAdmin(), base = location.origin;
        if (!cloud()) return `<div class="card set-card"><h2>${icon("key")}API keys</h2><p>Self-hosted: requests from this machine need no key.</p><div class="code-snip">curl ${esc(base)}/v1/recommendations</div></div>`;
        const keys = await getJSON("/api/keys");
        const keyRows = keys.keys.map((k) => {
            const exp = k.expired ? '<span class="pill bad">expired</span>' : k.expires_at ? `<span class="pill ${k.expires_at - Date.now() / 1000 < 7 * 86400 ? "warn" : "muted"}" title="${esc(new Date(k.expires_at * 1000).toLocaleString())}">expires ${fmtDate(k.expires_at)}</span>` : "";
            return `<div class="list-row${k.expired ? " pending" : ""}">${icon("key")}<div class="grow"><b>${esc(k.name)}</b> <code>${esc(k.prefix)}…</code> ${k.scopes.map((x) => `<span class="tag" title="${esc(SCOPE_INFO[x] || "")}">${esc(x)}</span>`).join(" ")} ${exp}
                <div class="meta">created ${fmtDate(k.created_at)}${k.created_by ? ` by ${esc(k.created_by)}` : ""} · last used ${k.last_used_at ? `<span title="${esc(new Date(k.last_used_at * 1000).toLocaleString())}">${relTime(k.last_used_at)}</span>${k.last_used_ip ? ` from ${esc(k.last_used_ip)}` : ""}` : "never"}</div></div>
                ${admin ? `<button class="btn btn-sm btn-danger" data-revoke="${esc(k.id)}">Revoke</button>` : ""}</div>`;
        }).join("");
        const full = keys.limit != null && keys.keys.length >= keys.limit;
        const form = admin ? `<form class="key-form" id="keyForm"><label class="field"><span class="lbl">Name</span><input type="text" id="keyName" placeholder="e.g. production router" maxlength="60" required></label>
            <fieldset class="field"><legend class="lbl">Scopes</legend>${Object.entries(SCOPE_INFO).map(([x, d]) => `<label class="check"><input type="checkbox" name="keyScope" value="${x}" checked> <b>${x}</b> <span class="muted small">${esc(d)}</span></label>`).join("")}</fieldset>
            <label class="field"><span class="lbl">Expires</span><select id="keyExpiry"><option value="">Never</option><option value="30">In 30 days</option><option value="90" selected>In 90 days</option><option value="365">In 1 year</option></select></label>
            <div>${full ? `<button class="btn btn-primary" type="button" data-upgrade="">${icon("lock")}Key limit reached · upgrade</button>` : `<button class="btn btn-primary" type="submit">${icon("plus")}Create key</button>`} <span class="muted small">${keys.keys.length} of ${keys.limit == null ? "unlimited" : keys.limit} keys</span></div></form>` : "";
        return `<div class="card set-card"><h2>${icon("key")}API keys</h2><p>Apps subscribe to Auto-Alias at <code>/v1/routes</code> and agents ask the Auto-Chooser at <code>/v1/choose</code>. Give each service its own key with only the scopes it needs. <a href="/docs" target="_blank" rel="noopener">API docs</a></p>
            <div class="list">${keyRows || '<div class="list-empty">No keys yet.</div>'}</div>
            <div class="code-snip" style="margin-top:14px">curl ${esc(base)}/v1/routes \\\n  -H "Authorization: Bearer mf_live_…"</div></div>
            ${admin ? `<div class="card set-card"><h2>${icon("plus")}Create a key</h2>${form}</div>` : ""}`;
    }
    async function webhooksPage() {
        const admin = isAdmin(), hook = WS.webhook || {};
        const head = `<div class="card set-card"><h2>${icon("zap")}Webhook</h2><p>We POST a signed event whenever an alias's #1 pick or route changes, and retry twice (after 10 s and 60 s) if your endpoint fails. <a href="/docs#webhooks" target="_blank" rel="noopener">Verify signatures</a></p>
            ${can("webhooks") ? `<form class="inline-form" id="hookForm"><input type="url" id="hookUrl" placeholder="https://your-app.com/hooks/lom" value="${esc(hook.url || "")}" ${admin ? "" : "disabled"} aria-label="Webhook URL"><button class="btn btn-primary" type="submit" ${admin ? "" : "disabled"}>Save</button></form>
                <div class="w-actions" style="margin-top:12px">${hook.has_secret ? `<span class="muted" style="font-size:.8rem">Signing secret ends in <code>${esc(hook.secret_hint)}</code></span>` : ""}<span style="flex:1"></span>
                ${admin && hook.url ? `<button class="btn btn-sm" id="hookTest">Send test</button><button class="btn btn-sm" id="hookRotate">Rotate secret</button>` : ""}</div>`
            : lockNote("webhooks", "Webhooks are part of Pro.")}</div>`;
        if (!can("webhooks") || !admin) return head;
        const log = (await getJSON("/api/workspace/webhook/deliveries")).deliveries;
        const rows = log.map((d) => `<tr><td class="nowrap" title="${esc(new Date(d.at * 1000).toLocaleString())}">${relTime(d.at)}</td><td><code>${esc(d.event)}</code>${d.attempt > 1 ? ` <span class="meta">attempt ${d.attempt}</span>` : ""}</td>
            <td>${d.ok ? `<span class="pill good">${d.status || "ok"}</span>` : `<span class="pill bad" title="${esc(d.error || "")}">${d.status || "failed"}</span>`}</td><td class="meta trunc" title="${esc(d.error || d.url)}">${esc(d.error || d.url)}</td>
            <td class="num nowrap">${d.took_ms != null ? d.took_ms + " ms" : "—"}</td><td><button class="btn btn-sm btn-ghost" data-redeliver="${d.id}">Redeliver</button></td></tr>`).join("");
        return head + `<div class="card set-card"><h2>${icon("history")}Recent deliveries</h2><p>The last 200 attempts, newest first. Redeliver sends the same payload, freshly signed, to the current URL.</p>
            ${rows ? `<div class="table-wrap"><table class="audit-table"><thead><tr><th>When</th><th>Event</th><th>Status</th><th>Detail</th><th class="num">Time</th><th></th></tr></thead><tbody>${rows}</tbody></table></div>` : '<div class="list-empty">No deliveries yet. Send a test to check your endpoint.</div>'}</div>`;
    }
    async function usagePage() {
        const u = await getJSON("/api/usage?days=30"), lim = u.limit;
        const limOnScale = lim && u.peak >= lim * 0.25;  // otherwise a tiny workload would be a flat line under the limit
        const max = Math.max(limOnScale ? lim : 0, Math.ceil(u.peak * 1.15), 10), W = 720, H = 180, pad = 32, bw = (W - pad) / u.series.length;
        const y = (v) => H - 18 - (v / max) * (H - 30);
        const bars = u.series.map((d, i) => {
            const cls = lim && d.requests > lim ? "over" : lim && d.requests >= lim * u.warn_at ? "warn" : "";
            return `<rect class="${cls}" x="${pad + i * bw + 1}" y="${y(d.requests)}" width="${Math.max(1, bw - 2)}" height="${Math.max(0, H - 18 - y(d.requests))}" rx="2"><title>${esc(d.day)}: ${d.requests.toLocaleString()} requests</title></rect>`;
        }).join("");
        const limLine = limOnScale ? `<line class="lim" x1="${pad}" x2="${W}" y1="${y(lim)}" y2="${y(lim)}"/><text class="lim-t" x="${W - 4}" y="${y(lim) - 4}" text-anchor="end">daily limit ${lim.toLocaleString()}</text>` : "";
        const ticks = [0, Math.round(max / 2), max].map((v) => `<text x="${pad - 6}" y="${y(v) + 3}" text-anchor="end">${v >= 1000 ? (v / 1000).toFixed(v % 1000 ? 1 : 0) + "k" : v}</text>`).join("");
        const xl = [0, Math.floor(u.series.length / 2), u.series.length - 1].map((i) => `<text x="${pad + i * bw + bw / 2}" y="${H - 3}" text-anchor="${i === 0 ? "start" : i === u.series.length - 1 ? "end" : "middle"}">${esc(u.series[i].day.slice(5))}</text>`).join("");
        const chart = `<svg class="usage-chart" viewBox="0 0 ${W} ${H}" role="img" aria-label="Daily API requests, last ${u.days} days">${ticks}${bars}${limLine}${xl}</svg>`;
        const table = `<details class="chart-table"><summary>Show as a table</summary><div class="table-wrap"><table class="audit-table"><thead><tr><th>Day (UTC)</th><th class="num">Requests</th></tr></thead><tbody>${u.series.slice().reverse().map((d) => `<tr><td>${esc(d.day)}</td><td class="num">${d.requests.toLocaleString()}</td></tr>`).join("")}</tbody></table></div></details>`;
        const tiles = `<div class="stat-tiles"><div><span class="lbl">Today</span><b>${u.today.toLocaleString()}</b><small>${lim ? `of ${lim.toLocaleString()} (${Math.round((u.today / lim) * 100)}%)` : "no daily limit"}</small></div>
            <div><span class="lbl">Last ${u.days} days</span><b>${u.total.toLocaleString()}</b><small>requests</small></div><div><span class="lbl">Busiest day</span><b>${u.peak.toLocaleString()}</b><small>requests</small></div>
            <div><span class="lbl">Daily average</span><b>${(u.total / u.days < 10 ? (u.total / u.days).toFixed(1) : Math.round(u.total / u.days).toLocaleString())}</b><small>requests</small></div></div>`;
        const keyRows = u.per_key.map((k) => `<tr><td><b>${esc(k.name)}</b> <code>${esc(k.prefix)}…</code></td><td class="num">${k.requests.toLocaleString()}</td><td class="num">${u.total ? Math.round((k.requests / u.total) * 100) + "%" : "—"}</td><td class="meta">${k.last_used_at ? relTime(k.last_used_at) : "never"}</td></tr>`).join("");
        return `<div class="card set-card"><h2>${icon("chart")}API usage</h2><p>Requests to <code>/v1</code> and MCP, per UTC day. Owners and admins get an email at ${Math.round(u.warn_at * 100)}% and 100% of the daily limit.</p>
            ${tiles}${chart}${lim && !limOnScale ? `<p class="muted small">Your daily limit of ${lim.toLocaleString()} is off the scale of this chart.</p>` : ""}${table}${ME.workspace.effective_plan !== "team" && lim ? `<p class="muted small" style="margin-top:10px">Need more? <button class="btn btn-sm" data-upgrade="">Compare plans</button></p>` : ""}</div>
            <div class="card set-card"><h2>${icon("key")}By API key</h2><p>Requests per key over the last ${u.days} days (keys created before this release start counting now).</p>
            ${keyRows ? `<div class="table-wrap"><table class="audit-table"><thead><tr><th>Key</th><th class="num">Requests</th><th class="num">Share</th><th>Last used</th></tr></thead><tbody>${keyRows}</tbody></table></div>` : '<div class="list-empty">No API keys yet.</div>'}</div>`;
    }
    async function billingPage() {
        const ws = ME.workspace, e = ws.entitlements, u = ME.usage || {}, admin = isAdmin();
        return `<div class="card set-card"><h2>${icon("credit")}Plan &amp; usage</h2><p>${cloud() ? "Billing is per workspace." : "A self-hosted instance has every feature enabled."}</p>
            <div class="plan-line"><span class="big">${esc(e.label)}</span>${ws.plan_status !== "active" ? `<span class="pill warn">${esc(ws.plan_status)}</span>` : '<span class="pill good">active</span>'}
                ${ws.current_period_end ? `<span class="muted" style="font-size:.84rem">renews ${fmtDate(ws.current_period_end)}</span>` : ""}
                <span style="flex:1"></span>${cloud() && admin ? (ws.effective_plan === "free" ? `<button class="btn btn-grad" data-upgrade="">${icon("sparkle")}Upgrade</button>` : `<button class="btn" id="portalBtn">${ME.dev_billing ? "Downgrade to Free (dev)" : "Manage billing & invoices"}</button>`) : ""}</div>
            <div class="meters">${meter("Aliases", u.aliases || 0, e.limits.aliases)}${meter("API requests today", u.api_requests_today || 0, e.limits.api_requests_per_day)}${meter("API keys", u.api_keys || 0, e.limits.api_keys)}${cloud() ? meter("Seats", u.members || 1, e.limits.members) : ""}</div></div>`;
    }
    let auditFilter = { type: "", actor: "" }, auditRows = [], auditNext = null;
    function auditDesc(ev) {
        const d = ev.data || {}, bits = [];
        if (d.alias) bits.push(`alias <b>${esc(d.alias)}</b>`);
        if (d.email) bits.push(esc(d.email));
        if (d.role) bits.push(`role <b>${esc(d.role)}</b>${d.was ? ` (was ${esc(d.was)})` : ""}`);
        if (d.plan) bits.push(`plan <b>${esc(d.plan)}</b>`);
        if (d.name) bits.push(`“${esc(d.name)}”`);
        if (d.approved) bits.push(`${d.approved.length} providers`);
        if (d.mode) bits.push(`mode ${esc(d.mode)}`);
        if (d.rows != null) bits.push(`${d.rows} rows`);
        if (d.scopes) bits.push(`scopes ${d.scopes.map(esc).join(", ")}`);
        if (d.expires_at) bits.push(`expires ${fmtDate(d.expires_at)}`);
        if (d.used != null && d.limit != null) bits.push(`${d.used.toLocaleString()} of ${d.limit.toLocaleString()} requests`);
        if (d.count != null) bits.push(`${d.count} sessions`);
        return bits.join(" · ");
    }
    function auditRowHtml(ev) {
        const who = ev.actor_name || ev.actor_email || (ev.user_id ? ev.user_id : "System");
        return `<tr><td class="nowrap">${new Date(ev.at * 1000).toLocaleString()}</td><td>${esc(who)}${ev.actor_email && ev.actor_name ? `<div class="meta">${esc(ev.actor_email)}</div>` : ""}</td>
            <td><b>${esc(AUDIT_LABELS[ev.type] || ev.type)}</b><div class="meta"><code>${esc(ev.type)}</code></div></td><td>${auditDesc(ev)}</td><td class="meta nowrap">${esc((ev.data || {}).ip || "")}</td></tr>`;
    }
    async function auditPage(append) {
        if (!isAdmin()) return `<div class="card set-card"><h2>${icon("book")}Audit log</h2><div class="lock-note">${icon("lock")}<span>Only workspace owners and admins can see the audit log.</span></div></div>`;
        const qs = new URLSearchParams({ limit: "100" });
        if (auditFilter.type) qs.set("type", auditFilter.type);
        if (auditFilter.actor) qs.set("actor", auditFilter.actor);
        if (append && auditNext) qs.set("before", auditNext);
        const r = await getJSON("/api/audit?" + qs);
        auditRows = append ? auditRows.concat(r.events) : r.events; auditNext = r.next;
        const types = [["", "All activity"], ["member", "Members"], ["key", "API keys"], ["providers", "Providers"], ["webhook", "Webhooks"], ["alias", "Aliases"], ["route", "Routes"], ["plan", "Billing"], ["password", "Security"], ["login", "Sign-ins"]];
        const exportQs = new URLSearchParams(); if (auditFilter.type) exportQs.set("type", auditFilter.type); if (auditFilter.actor) exportQs.set("actor", auditFilter.actor);
        return `<div class="card set-card"><h2>${icon("book")}Audit log</h2><p>Who changed what in this workspace${r.retention_days ? `, last ${r.retention_days} days` : ""}. Auto-Chooser requests have their own log under <a href="#chooser-report">Auto-Chooser → Reporting</a>; default-model switches are under <a href="#auto-alias/history">Auto-Alias</a>.</p>
            <div class="audit-tools"><select id="auditType" aria-label="Filter by activity">${types.map(([v, l]) => `<option value="${v}" ${auditFilter.type === v ? "selected" : ""}>${l}</option>`).join("")}</select>
                <input type="search" id="auditActor" placeholder="Filter by email" value="${esc(auditFilter.actor)}" aria-label="Filter by email"><span style="flex:1"></span>
                ${r.can_export ? `<a class="btn btn-sm" href="/api/audit/export?format=csv&${exportQs}" download>${icon("download")}CSV</a><a class="btn btn-sm" href="/api/audit/export?format=json&${exportQs}" download>${icon("download")}JSON</a>` : `<button class="btn btn-sm" data-upgrade="audit_export">${icon("lock")}Export</button>`}</div>
            <div class="table-wrap"><table class="plain audit-table"><thead><tr><th>When</th><th>Who</th><th>What</th><th>Details</th><th>IP</th></tr></thead>
            <tbody>${auditRows.map(auditRowHtml).join("") || '<tr><td colspan="5" class="list-empty">Nothing recorded yet.</td></tr>'}</tbody></table></div>
            ${auditNext ? '<div style="text-align:center;margin-top:12px"><button class="btn btn-sm" id="auditMore">Load older</button></div>' : ""}</div>`;
    }

    // ── approved providers (Settings) ────────────────────────────────────────────────
    // Per workspace: only these providers' prices count, and only models sold through them are picked, ranked or routed
    // for this workspace. Owners and admins edit it; members see it read-only. config.json decides which providers a
    // deployment offers at all (the rest are shown greyed out).
    let PROV = null, provDraft = null;
    const PROV_GROUPS = [["router", "Routers & gateways", "One account that sells many labs' models."], ["lab", "Lab APIs", "The lab's own API, at its list price."]];
    function providersCard() {
        if (!PROV) return "";
        const edit = PROV.editable, offered = new Set(PROV.offered);
        const groups = PROV_GROUPS.map(([kind, title, hint]) => {
            const items = Object.entries(PROV.catalog).filter(([, p]) => p.kind === kind);
            if (!items.length) return "";
            return `<div class="prov-group"><div class="prov-title"><b>${esc(title)}</b><span class="muted">${esc(hint)}</span></div>
                <div class="prov-grid">${items.map(([id, p]) => `<label class="check prov-opt" ${offered.has(id) ? "" : 'title="Not offered on this deployment"'}><input type="checkbox" data-prov="${esc(id)}" ${provDraft.has(id) ? "checked" : ""} ${edit && offered.has(id) ? "" : "disabled"}><span>${esc(p.label)}</span></label>`).join("")}</div></div>`;
        }).join("");
        return `<div class="card set-card" id="set-providers"><h2>${icon("shield")}Approved providers</h2>
            <p>Prices are taken only from the providers this workspace approves, and only models you can buy through them are picked, ranked, charted or routed. Everything else is left out.</p>
            ${edit ? "" : `<div class="lock-note">${icon("lock")}<span>Only workspace owners and admins can change the approved providers.</span></div>`}
            ${groups}
            <div class="prov-note" id="provNote" hidden></div>
            <div class="w-actions prov-actions"><span class="muted" id="provSummary" style="font-size:.84rem"></span><span style="flex:1"></span>
                ${edit ? `<button class="btn btn-sm btn-ghost" id="provAll">Select all</button><button class="btn btn-sm btn-ghost" id="provNone">Clear</button>
                <button class="btn btn-sm" id="provReset" ${PROV.overridden ? "" : "hidden"} title="Approve every provider this deployment offers">Reset to default</button>
                <button class="btn btn-primary" id="provSave" disabled>Save</button>` : ""}</div></div>`;
    }
    // ── settings: cost basis (how input, cached-input and output prices weigh into one $/M) ──
    let COSTB = null, costDraft = null;
    const cbPct = (x) => (x == null ? "–" : `${(100 * x).toFixed(x < 0.1 ? 1 : 0)}%`);
    const cbNum = (x, d = 0) => (x == null ? "–" : Number(x).toLocaleString(undefined, { maximumFractionDigits: d }));
    function costBasisCard() {
        if (!COSTB) return "";
        const edit = COSTB.editable, pref = (costDraft || COSTB.preference || { basis: "usage" });
        const basis = pref.basis || "usage", L = COSTB.learned || {}, live = L.live || {}, obs = live.observed || {}, w = live.weight || {};
        const cust = pref.custom || COSTB.blend || { input: 3, cached: 0, output: 1 };
        const opt = (v, title, hint) => `<label class="check cb-opt"><input type="radio" name="costBasis" value="${v}" ${basis === v ? "checked" : ""} ${edit ? "" : "disabled"}><span><b>${esc(title)}</b> <span class="muted small">${esc(hint)}</span></span></label>`;
        const custom = `<div class="row2 cb-custom" ${basis === "custom" ? "" : "hidden"}>${["input", "cached", "output"].map((k) => `<label class="field"><span class="lbl">${k === "cached" ? "Cached input" : k[0].toUpperCase() + k.slice(1)} weight</span><input type="number" min="0" step="any" data-cbw="${k}" value="${+(cust[k] || 0).toFixed(4)}" ${edit ? "" : "disabled"}></label>`).join("")}</div>`;
        const learned = `<dl class="kv">
            <dt>Now pricing on</dt><dd><b>${esc(COSTB.basis.label || "")}</b> <span class="pill ${COSTB.basis.source === "usage" ? "good" : "muted"}">${esc(BASIS_SOURCE[COSTB.basis.source] || COSTB.basis.source)}</span></dd>
            <dt>Published usage mix</dt><dd>${L.published ? `${esc(L.published_label)} <span class="muted small">since ${relTime(L.published_at)}</span>` : `<span class="muted">not yet: needs ${COSTB.method.min_calls} Auto-Chooser calls (${cbNum(live.calls, 1)} so far, recent calls weigh most)</span>`}</dd>
            <dt>Live estimate</dt><dd>${esc(L.live_label || "")} <span class="muted small">(${cbPct(w.cached_share)} of the cached share and ${cbPct(w.output_per_input)} of the ratio is your own evidence, the rest the standard ${esc(COSTB.standard_label || "3:1")})</span></dd>
            <dt>Calls observed</dt><dd>${cbNum(live.calls, 1)} requests · ${cbNum(live.billed_calls, 1)} with billed usage <span class="muted small">(decayed, ${COSTB.method.half_life_days}-day half-life)</span></dd>
            <dt>Cached share of input</dt><dd>${cbPct(obs.cached_share)} <span class="muted small">the prefix a call repeats from the session's last call while a prompt cache would still hold it</span></dd>
            <dt>Output per input token</dt><dd>${obs.billed_output_per_input != null ? `${cbNum(obs.billed_output_per_input, 4)} billed` : "–"}${obs.estimated_output_per_input != null ? ` · ${cbNum(obs.estimated_output_per_input, 4)} estimated` : ""} <span class="muted small">visible answer only; thinking is priced per call and per model</span></dd></dl>`;
        return `<div class="card set-card" id="set-cost"><h2>${icon("sliders")}Cost basis</h2>
            <p>Picks, Auto-Alias routes, price limits, the matrix and the leaderboard compare models on one blended price per million tokens. The cost basis decides how input, cached input and output prices weigh into it. The Auto-Chooser prices each call on its own tokens instead, whatever the basis.</p>
            ${edit ? "" : `<div class="lock-note">${icon("lock")}<span>Only workspace owners and admins can change the cost basis.</span></div>`}
            <div class="cb-form"><fieldset class="field cb-choice"><legend class="lbl">Price models on</legend>
                ${opt("usage", "Your agents' usage", "learned from their Auto-Chooser calls; the standard ratio until there are enough")}
                ${opt("standard", `Standard ${COSTB.standard_label || "3:1"}`, "the market convention, the same for everyone")}
                ${opt("custom", "A custom mix", "fixed token weights for input, cached input and output")}
            </fieldset>${custom}
            ${edit ? `<div class="w-actions"><span style="flex:1"></span><button class="btn btn-primary" id="costSave" disabled>Save</button></div>` : ""}</div>
            <h3 style="margin-top:18px">What your calls show</h3>${learned}
            <p class="muted small" style="margin-top:12px">Token sums, not averages, decide the mix (a 200k-token call costs as much as 200 small ones). The published mix moves at most hourly and only when the estimate moves materially, so routes do not flap. See Methodology → Blended cost.</p></div>`;
    }
    function costBasisBody() {
        const basis = (document.querySelector('input[name="costBasis"]:checked') || {}).value || "usage";
        if (basis !== "custom") return { basis };
        const custom = {};
        document.querySelectorAll("input[data-cbw]").forEach((el) => { custom[el.dataset.cbw] = Math.max(0, Number(el.value) || 0); });
        return { basis, custom };
    }
    async function saveCostBasis() {
        const btn = $("costSave"); if (btn) btn.disabled = true;
        try {
            COSTB = await api("PUT", "/api/cost-basis", costBasisBody()); costDraft = null;
            await loadData();
            invalidateFit(); rerenderViews(); renderSettings();
            toast(`Cost basis saved · ${COSTB.basis.label}`);
        } catch (e) { apiFail(e); if (btn) btn.disabled = false; }
    }
    function provDirty() { return !!PROV && !(provDraft.size === PROV.approved.length && PROV.approved.every((id) => provDraft.has(id))); }
    function updateProvCard() {
        if (!PROV || !$("provSummary")) return;
        const n = provDraft.size, total = PROV.offered.length, dirty = provDirty();
        $("provSummary").textContent = `${n} of ${total} approved${dirty ? " · unsaved changes" : PROV.models != null ? ` · ${PROV.models} models available` : ""}`;
        const notes = [];
        if (!n) notes.push("Nothing is approved, so no model would be priced, picked or ranked.");
        const el = $("provNote");
        el.hidden = !notes.length; el.innerHTML = notes.map((t) => `${icon("info")}<span>${esc(t)}</span>`).join("");
        const save = $("provSave"); if (save) save.disabled = !dirty;
    }
    async function saveProviders(body) {
        const btn = $("provSave"); if (btn) btn.disabled = true;
        try {
            const r = await api("PUT", "/api/providers", body);
            PROV = r; provDraft = new Set(r.approved);
            await loadData();
            try { adoptWorkspace(await getJSON("/api/workspace")); } catch (e) { /* the poll catches up */ }
            invalidateFit(); rerenderViews(); renderSettings();
            toast(`Approved providers saved · ${r.models} models${r.models_before != null ? ` (was ${r.models_before})` : ""}`);
        } catch (e) { apiFail(e); updateProvCard(); }
    }
    async function settingsAction(fn, okMsg) {
        try { const out = await fn(); if (okMsg) toast(okMsg); await refreshMe(); WS = await getJSON("/api/workspace"); renderSettings(); return out; }
        catch (e) { apiFail(e); }
    }
    function bindSettings() {
        const box = $("settingsBody");
        box.addEventListener("submit", async (e) => {
            e.preventDefault();
            const id = e.target.id;
            if (id === "keyForm") {
                const k = await settingsAction(() => api("POST", "/api/keys", keyFormBody()));
                if (k && k.key) openNewKey(k);
            } else if (id === "hookForm") {
                const r = await settingsAction(() => api("PUT", "/api/workspace/webhook", { url: $("hookUrl").value }), "Webhook saved");
                if (r && r.secret) showSecret(r.secret);
            } else if (id === "memberForm") {
                await settingsAction(() => api("POST", "/api/members", { email: $("memberEmail").value, role: $("memberRole").value }), `Invitation sent to ${$("memberEmail").value}`);
            } else if (id === "wsNameForm") {
                await settingsAction(() => api("PUT", "/api/workspace/name", { name: $("wsNameInput").value }), "Workspace renamed");
            } else if (id === "profileForm") {
                await settingsAction(() => api("PUT", "/api/me/profile", { name: $("profileName").value }), "Profile saved");
            } else if (id === "pwForm") {
                const ok = await settingsAction(() => api("PUT", "/api/me/password", { current: $("pwCurrent").value, password: $("pwNew").value }), "Password changed. Other sessions were signed out.");
                if (ok) e.target.reset();
            } else if (id === "newWsForm") {
                const r = await settingsAction(() => api("POST", "/api/workspaces", { name: $("newWsName").value }));
                if (r) location.reload();
            }
        });
        box.addEventListener("change", async (e) => {
            const t = e.target;
            if (t.dataset && t.dataset.prov && provDraft) {
                if (t.checked) provDraft.add(t.dataset.prov); else provDraft.delete(t.dataset.prov);
                return updateProvCard();
            }
            if (t.dataset && t.dataset.roleFor) return settingsAction(() => api("PUT", "/api/members/" + t.dataset.roleFor, { role: t.value }), "Role updated");
            if (t.name === "costBasis" || t.dataset.cbw) {
                const body = costBasisBody(); costDraft = body.basis === "custom" ? body : { basis: body.basis };
                const box2 = document.querySelector(".cb-custom"); if (box2) box2.hidden = body.basis !== "custom";
                const sv = $("costSave"); if (sv) sv.disabled = false;
                return;
            }
            if (t.id === "auditType") { auditFilter.type = t.value; return renderSettings(); }
            if (t.id === "auditActor") { auditFilter.actor = t.value.trim(); return renderSettings(); }
        });
        box.addEventListener("click", async (e) => {
            const t = e.target.closest("button");
            if (!t) return;
            if (t.id === "provAll" || t.id === "provNone") {
                provDraft = new Set(t.id === "provAll" ? PROV.offered : []);
                box.querySelectorAll("input[data-prov]").forEach((c) => { c.checked = provDraft.has(c.dataset.prov); });
                updateProvCard();
            }
            else if (t.id === "provSave") await saveProviders({ approved: [...provDraft] });
            else if (t.id === "costSave") await saveCostBasis();
            else if (t.id === "provReset" && await confirmDialog("Approve every provider again?", "Every provider this deployment offers is approved again, and picks are recomputed.", "Reset")) await saveProviders({ reset: true });
            else if (t.dataset.revoke && await confirmDialog("Revoke this API key?", "Anything using it stops working immediately. This can't be undone.", "Revoke key", true)) await settingsAction(() => api("DELETE", "/api/keys/" + t.dataset.revoke), "Key revoked");
            else if (t.dataset.unmember && await confirmDialog("Remove this member?", "They lose access to the workspace and are signed out of it.", "Remove", true)) await settingsAction(() => api("DELETE", "/api/members/" + t.dataset.unmember), "Member removed");
            else if (t.dataset.uninvite && await confirmDialog("Revoke this invitation?", "The emailed link stops working.", "Revoke", true)) await settingsAction(() => api("DELETE", "/api/invites/" + t.dataset.uninvite), "Invitation revoked");
            else if (t.dataset.reinvite) await settingsAction(() => api("POST", "/api/members", { email: t.dataset.reinvite, role: t.dataset.reinviteRole }), "Invitation sent again");
            else if (t.dataset.makeOwner && await confirmDialog("Transfer ownership?", "They become the owner, with control of billing and the workspace. You become an admin.", "Transfer", true)) await settingsAction(() => api("POST", `/api/members/${t.dataset.makeOwner}/owner`), "Ownership transferred");
            else if (t.dataset.switchWs) { try { await api("POST", "/api/workspaces/switch", { id: t.dataset.switchWs }); location.hash = "#modes"; location.reload(); } catch (err) { apiFail(err); } }
            else if (t.dataset.leaveWs !== undefined && await confirmDialog(`Leave ${ME.workspace.name}?`, "You lose access until someone invites you again.", "Leave", true)) { try { await api("DELETE", "/api/members/" + ME.user.id); location.href = "/app"; } catch (err) { apiFail(err); } }
            else if (t.dataset.resendVerify !== undefined) { try { await api("POST", "/api/auth/verify/resend"); toast("Confirmation link sent to " + ME.user.email); } catch (err) { apiFail(err); } }
            else if (t.dataset.endSession) await settingsAction(() => api("DELETE", "/api/me/sessions/" + t.dataset.endSession), "Session signed out");
            else if (t.id === "endOthers" && await confirmDialog("Sign out every other session?", "Every browser and device except this one is signed out.", "Sign out others", true)) await settingsAction(() => api("POST", "/api/me/sessions/revoke-others"), "Other sessions signed out");
            else if (t.dataset.redeliver) { const r = await settingsAction(() => api("POST", `/api/workspace/webhook/deliveries/${t.dataset.redeliver}/redeliver`)); if (r) toast(r.ok ? "Delivered" : "Delivery failed: " + r.error); }
            else if (t.id === "auditMore") { const html = await auditPage(true); $("setMain").innerHTML = html; }
            else if (t.id === "hookTest") { const r = await settingsAction(() => api("POST", "/api/workspace/webhook/test")); if (r) toast(r.ok ? "Test event delivered" : "Delivery failed: " + r.error); }
            else if (t.id === "hookRotate" && await confirmDialog("Rotate the signing secret?", "Your receiver must switch to the new secret, or it will reject events.", "Rotate")) { const r = await settingsAction(() => api("PUT", "/api/workspace/webhook", { url: (WS.webhook || {}).url, rotate: true })); if (r) showSecret(r.secret); }
            else if (t.id === "portalBtn") { try { const r = await api("POST", "/api/billing/portal"); location.href = r.url; } catch (err) { apiFail(err); } }
        });
    }
    // ── a new key, shown once: copy it, or download it as a key file to upload to a Hermes gateway chat ──
    const keyFileCmd = () => `curl -fsSL ${location.origin}/install/hermes | sh -s -- --key-file "<path of the uploaded file>"`;
    const keyFileChatMessage = () => `I've attached a League of Models API key file. Please install the League of Models Auto-Chooser plugin into this Hermes profile only, reading the key from that file. Don't print the key or paste it anywhere. Run this in your terminal:\n\n${keyFileCmd()}\n\nThen delete the file and tell me which profile it installed into.`;
    function keyFile(k, fmt) {
        const exp = k.expires_at ? new Date(k.expires_at * 1000).toISOString().slice(0, 10) : "never";
        const scopes = (k.scopes || []).join(" ");
        if (fmt === "csv") {
            const q = (v) => `"${String(v).replace(/"/g, '""')}"`;
            return ["name,key,scopes,expires,server", [k.name || "", k.key, scopes, exp, location.origin].map(q).join(",")].join("\r\n") + "\r\n";
        }
        return [`League of Models API key`, ``, `Name:    ${k.name || ""}`, `Key:     ${k.key}`, `Scopes:  ${scopes}`, `Expires: ${exp}`, `Server:  ${location.origin}`, ``,
            `To install the Auto-Chooser plugin into one Hermes profile, run this in that profile's terminal, then delete this file:`, ``,
            `curl -fsSL ${location.origin}/install/hermes | sh -s -- --key-file "<path of this file>"`, ``,
            `Keep this file secret. If it leaks, revoke the key in Settings > API keys.`, ``].join("\n");
    }
    function downloadKeyFile(k, fmt) {
        const slug = String(k.name || "key").toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, "").slice(0, 40) || "key";
        const blob = new Blob([keyFile(k, fmt)], { type: fmt === "csv" ? "text/csv" : "text/plain" });
        const a = document.createElement("a");
        a.href = URL.createObjectURL(blob); a.download = `league-of-models-key-${slug}.${fmt}`;
        document.body.appendChild(a); a.click(); a.remove();
        setTimeout(() => URL.revokeObjectURL(a.href), 1000);
        toast(`Key file downloaded (.${fmt})`);
    }
    function openNewKey(k) {
        openDialog(`<div class="dlg"><h2>Your new API key</h2><p>Copy or download it now: for your security it won't be shown again.</p>
            <div class="key-reveal"><code id="newKey">${esc(k.key)}</code><button class="btn btn-sm" id="copyKey">${icon("copy")}Copy</button></div>
            <div class="w-actions" style="margin:10px 0 4px"><button class="btn btn-sm" data-keyfile="txt">${icon("download")}Download .txt</button><button class="btn btn-sm" data-keyfile="csv">${icon("download")}Download .csv</button></div>
            <div class="lbl" style="margin:14px 0 6px">Send it through a gateway chat</div>
            <ol class="steps" style="margin:6px 0 10px 20px"><li><b>Download</b> the key as a file.</li><li><b>Upload</b> the file to the Hermes gateway chat (Telegram, Discord, Slack…) of the profile you want, with this message:</li></ol>
            <div class="key-reveal"><code id="keyFileMsg" style="white-space:pre-wrap;word-break:normal;overflow-wrap:anywhere">${esc(keyFileChatMessage())}</code><button class="btn btn-sm" id="copyKeyFileMsg">${icon("copy")}Copy</button></div>
            <ol class="steps" start="3" style="margin:10px 0 10px 20px"><li><b>Approve</b> the command when Hermes asks, then send <code>/restart</code>.</li><li><b>Delete</b> the upload from the chat and the file from your computer.</li></ol>
            <p class="muted" style="font-size:.8rem">The installer reads the key from the file, so it never appears in a command line or a chat message. The file still sits in the chat's history until you delete it. For nothing secret in the chat at all, use <a href="#chooser" data-close-dialog>Chooser → Get a chat install message</a> (a one-time code).</p>
            <div class="actions"><button class="btn btn-primary" data-close-dialog>Done</button></div></div>`);
        const dlg = $("dialog");
        dlg.querySelectorAll("[data-keyfile]").forEach((b) => b.addEventListener("click", () => downloadKeyFile(k, b.dataset.keyfile)));
        const mb = $("copyKeyFileMsg");
        if (mb) mb.addEventListener("click", () => navigator.clipboard.writeText($("keyFileMsg").textContent).then(() => toast("Message copied: send it with the file"), () => toast("Select the message and copy it")));
    }
    function keyFormBody() {
        return { name: $("keyName").value, scopes: [...document.querySelectorAll('input[name="keyScope"]:checked')].map((c) => c.value), expires_days: $("keyExpiry").value || null };
    }
    // a styled replacement for window.confirm(): resolves true when the action button is pressed
    function confirmDialog(title, body, action = "Confirm", danger = false) {
        return new Promise((resolve) => {
            openDialog(`<div class="dlg"><h2>${esc(title)}</h2><p>${esc(body)}</p><div class="actions"><button class="btn" data-confirm="0">Cancel</button><button class="btn ${danger ? "btn-danger-solid" : "btn-primary"}" data-confirm="1">${esc(action)}</button></div></div>`);
            const dlg = $("dialog");
            const done = (v) => { dlg.removeEventListener("click", onClick, true); document.removeEventListener("keydown", onKey, true); obs.disconnect(); closeDialog(); resolve(v); };
            const onClick = (ev) => { const b = ev.target.closest("[data-confirm],[data-close-dialog]"); if (b) { ev.stopPropagation(); done(b.dataset.confirm === "1"); } else if (ev.target === dlg) done(false); };
            const onKey = (ev) => { if (ev.key === "Escape") { ev.stopPropagation(); done(false); } };
            const obs = new MutationObserver(() => { if (dlg.hidden) done(false); });
            dlg.addEventListener("click", onClick, true); document.addEventListener("keydown", onKey, true); obs.observe(dlg, { attributes: true, attributeFilter: ["hidden"] });
            setTimeout(() => { const b = dlg.querySelector('[data-confirm="1"]'); if (b) b.focus(); }, 30);
        });
    }
    function showSecret(secret) {
        openDialog(`<div class="dlg"><h2>Webhook signing secret</h2><p>Verify <code>X-LOM-Signature</code> with this secret. It is shown once.</p>
            <div class="key-reveal"><code id="newKey">${esc(secret)}</code><button class="btn btn-sm" id="copyKey">${icon("copy")}Copy</button></div>
            <div class="actions"><button class="btn btn-primary" data-close-dialog>Done</button></div></div>`);
    }

    // ── chooser view: setup, stats and the audit log of every /v1/choose request ─────
    const relTime = (ts) => { if (!ts) return "—"; const s = Date.now() / 1000 - ts; return s < 90 ? "just now" : s < 5400 ? Math.round(s / 60) + " min ago" : s < 129600 ? Math.round(s / 3600) + " h ago" : Math.round(s / 86400) + " d ago"; };
    let CHOOSER = null, chooserFilter = { decision: "", session: "" }, chooserOpen = null;
    const DECISION_PILL = { switch: "warn", choose: "good", stay: "muted", none: "muted" };
    const usd6 = (v) => (v == null ? "—" : "$" + (Math.abs(v) < 0.01 ? v.toFixed(5) : v.toFixed(4)));
    const installCmd = () => `curl -fsSL ${location.origin}/install/hermes | sh -s -- --key ${cloud() ? "mf_live_…" : "local"}`;
    const CHAT_CMDS = [["/chooser", "status and savings for this session"], ["/chooser <mode>", "use a mode, e.g. /chooser coding"], ["/chooser modes", "list the modes and the default"], ["/chooser default", "back to the default mode"],
        ["/chooser tradeoff 50/30/20", "performance / cost / latency priorities (--save keeps them in the mode)"],
        ["/chooser set cost=0.7", "custom criteria for this session"], ["/chooser save <name>", "save those criteria as a new mode"],
        ["/chooser disable", "turn it off in this profile"], ["/chooser uninstall", "remove it from this profile"]];
    const chatMessage = (cmd, once) => `Please install the League of Models Auto-Chooser plugin into this Hermes profile only. Run this in your terminal:\n\n${cmd}\n\nThen tell me which profile it installed into.${once ? " The code works once, within 15 minutes." : ""}`;
    // numbered steps for installing from a Hermes gateway chat (Connect Hermes card and the chat-install dialog)
    function chatSteps(inDialog) {
        const steps = [
            inDialog ? `<b>Copy</b> the message below.` : `Click <b>Get a chat install message</b> and copy it.${cloud() ? " It holds a one-time code (single use, 15 minutes), not your API key, so no key lands in the chat history." : ""}`,
            `<b>Paste it</b> into the gateway chat of the Hermes profile you want. The agent runs the installer with its terminal tool, in that profile only.`,
            `<b>Approve</b> the command when Hermes asks: it pipes a download to <code>sh</code>.`,
            `Send <b><code>/restart</code></b> to restart the gateway and load the plugin, then <b><code>/chooser</code></b> to check it is on.`];
        return `<ol class="steps" style="margin:6px 0 10px 20px">${steps.map((x) => `<li>${x}</li>`).join("")}</ol>`;
    }
    async function openChatInstall() {
        let cmd = `curl -fsSL ${location.origin}/install/hermes | sh -s -- --key local`, once = false;
        if (cloud()) {
            try { cmd = (await api("POST", "/api/hermes/install-code", {})).command; once = true; } catch (e) { return apiFail(e); }
        }
        openDialog(`<div class="dlg"><h2>Install from a chat</h2>
            ${chatSteps(true)}
            <div class="key-reveal"><code id="chatMsg" style="white-space:pre-wrap;word-break:normal;overflow-wrap:anywhere">${esc(chatMessage(cmd, once))}</code><button class="btn btn-sm" id="copyChatMsg">${icon("copy")}Copy</button></div>
            ${once ? `<p class="muted" style="font-size:.8rem">The message holds a one-time code, not your API key. The code expires in 15 minutes. Running it creates a new key named after the profile, so you can revoke it in <a href="#settings/api">Settings → API keys</a>.</p>` : ""}
            <div class="actions"><button class="btn btn-primary" data-close-dialog>Done</button></div></div>`);
        const btn = $("copyChatMsg");
        if (btn) btn.addEventListener("click", () => navigator.clipboard.writeText($("chatMsg").textContent).then(() => toast("Message copied: paste it into the chat"), () => toast("Select the message and copy it")));
    }
    function connectCard() {
        return `<div class="card set-card full gw" id="connectHermes"><div class="gw-grid"><div>
            <h2>${icon("terminal")}Install the plugin</h2>${chooserStatus()}
            <p>One command installs the Auto-Chooser plugin for Hermes Agent and enables it. Before every model call it asks which model, provider and reasoning level to use, following your default mode. Your agent keeps its own provider keys: League of Models stores none.</p>
            <div class="code-wrap"><div class="code-snip" id="installCmd" tabindex="0" aria-label="Install command">${esc(installCmd())}</div>
                <button class="btn btn-sm" data-copyinstall="1" aria-label="Copy the install command">${icon("copy")}Copy</button></div>
            <p class="muted" style="font-size:.8rem;margin-top:10px">${cloud() ? `Replace <code>mf_live_…</code> with a key: <a href="#settings/api">create one in Settings → API keys</a>. ` : "This instance needs no key. "}It installs into one Hermes profile: the active one, or the one you name with <code>--profile NAME</code>. To start in a mode other than the default, add <code>--mode NAME</code>. Turn it off later with <code>--disable</code>, or remove it with <code>--uninstall</code>.</p>
            <div class="lbl" style="margin:14px 0 6px">From a gateway chat</div>
            <p style="font-size:.86rem">Talking to Hermes on Telegram, Discord, Slack or another gateway? Install without a terminal of your own:</p>
            ${chatSteps()}
            <p class="muted" style="font-size:.8rem">Or upload a key file: create a key in <a href="#settings/api">Settings → API keys</a>, download it as <code>.txt</code> or <code>.csv</code>, and send it to the chat with the message shown there. The installer reads it with <code>--key-file</code>.</p>
            ${cloud() && !isAdmin() ? `<p class="muted" style="font-size:.8rem">Ask a workspace admin: install codes create an API key.</p>` : `<button class="btn btn-sm" data-chatinstall="1">${icon("copy")}Get a chat install message</button>`}
            </div><div><div class="lbl" style="margin-bottom:8px">Chat commands in Hermes</div>
            <div class="cmd-list">${CHAT_CMDS.map(([c, d]) => `<div class="cmd"><code>${esc(c)}</code><span>${esc(d)}</span></div>`).join("")}</div>
            <div class="lbl" style="margin:16px 0 6px">Other agents</div>
            <p style="font-size:.84rem">Any agent can ask before a call: <code>POST /v1/choose</code> with the messages and a mode returns the model, provider and reasoning level.</p>
            <p style="margin-top:10px;font-size:.84rem"><a href="/developers#chooser" target="_blank" rel="noopener">API reference</a> · <a href="https://github.com/JSturdivant/ai-leaderboard/blob/HEAD/docs/HERMES.md" target="_blank" rel="noopener">Plugin guide</a></p></div></div></div>`;
    }
    // Is the plugin talking to us? From the newest log entry (the Controls page reads one).
    function chooserStatus() {
        const st = CH_STATUS;
        if (!st) return "";
        if (!st.last) return `<div class="ch-status off">${icon("info")}<span>Not connected yet: no Auto-Chooser requests in the last 30 days.</span></div>`;
        const n = st.sessions;
        return `<div class="ch-status on"><span class="dot"></span><span>Active · last request ${esc(relTime(st.last.at))}${st.last.agent ? ` from ${esc(st.last.agent)}` : ""}${n ? ` · ${n} agent session${n === 1 ? "" : "s"} in 30 days` : ""}</span><a href="#chooser-report">Reporting</a></div>`;
    }
    // What each mode asks of the Auto-Chooser on top of the shared criteria, as short tags.
    function chooserCriteria(m) {
        const c = m.constraints || {}, o = m.options || {}, out = [], n = (x) => (Array.isArray(x) ? x.length : 0);
        if (c.free) out.push("Free only"); else if (c.max_blended_cost != null) out.push(`≤ ${usd(c.max_blended_cost)}/M`);
        if (c.max_cost_per_request != null) out.push(`≤ ${usd(c.max_cost_per_request)} a call`);
        if (c.require_tools) out.push("Tool use");
        if (c.reasoning) out.push("Reasoning");
        if (c.min_context) out.push(`≥${Math.round(c.min_context / 1000)}k context`);
        if (n(c.models)) out.push(`only ${n(c.models)} model${n(c.models) === 1 ? "" : "s"}`);
        if (n(c.exclude_models)) out.push(`never ${n(c.exclude_models)} model${n(c.exclude_models) === 1 ? "" : "s"}`);
        if (n(c.vendors)) out.push(`only ${c.vendors.join(", ")}`);
        if (n(c.exclude_vendors)) out.push(`never ${c.exclude_vendors.join(", ")}`);
        if (n(c.countries)) out.push(`only ${c.countries.join(", ")}`);
        if (n(c.exclude_countries)) out.push(`never ${c.exclude_countries.join(", ")}`);
        if (Array.isArray(c.providers)) out.push(`${c.providers.length} provider${c.providers.length === 1 ? "" : "s"}`);
        if (o.reasoning_effort && o.reasoning_effort !== "auto") out.push(`reasoning ${o.reasoning_effort}`);
        if (o.max_reasoning_effort) out.push(`reasoning ≤ ${o.max_reasoning_effort}`);
        if (o.sufficiency === "off") out.push("no sufficiency bar");
        else if (typeof o.sufficiency === "number") out.push(`sufficiency ${o.sufficiency}`);
        return out.length ? out.map((t) => `<span class="tag fam">${esc(t)}</span>`).join(" ") : `<span class="muted">No extra limits</span>`;
    }
    function defaultModeCard() {
        if (!MODES || !MODES.data || !MODES.data.length) return "";
        const ro = isGuest() || ME.role === "viewer";
        const cur = MODES.default_mode || (MODES.data.find((m) => m.is_default) || {}).name || "";
        const sel = `<label class="inline-field"><span>Default mode</span><select id="chDefaultMode" ${ro ? "disabled" : ""}>${MODES.data.map((m) => `<option value="${esc(m.name)}" ${m.name === cur ? "selected" : ""}>${esc(m.name)}</option>`).join("")}</select></label>`;
        const rows = MODES.data.map((m) => {
            const def = m.name === cur;
            return `<div class="list-row ms-row"><div class="ms-name"><b>${esc(m.name)}</b>${def ? ` <span class="pill good">${icon("star")}Default</span>` : ""}${m.source === "preset" ? ` <span class="badge lock">Preset</span>` : ""}<code class="ms-cmd">/chooser ${esc(m.name.toLowerCase())}</code></div>
                <div class="ms-bar">${tradeoffBar(m.tradeoff)}</div><div class="ms-cons">${chooserCriteria(m)}</div></div>`;
        }).join("");
        return `<div class="card set-card full" id="modesSummary"><div class="ms-head"><h2>${icon("target")}Default mode</h2><div class="view-actions">${sel}<a class="btn btn-sm" href="#modes">${icon("sliders")}Edit modes</a></div></div>
            <p>The Auto-Chooser follows the default mode when an agent names none. In Hermes, <code>/chooser &lt;mode&gt;</code> switches for a session. Each mode's priorities and limits are set on <a href="#modes">Modes</a>.</p>
            <div class="list"><div class="list-row ms-row ms-th"><span>Mode</span><span>Priorities</span><span>Limits</span></div>${rows}</div></div>`;
    }
    // ── chooser performance report: savings against the agents' default models, upgrades, performance ─────
    let REPORT = null, reportDays = 30, reportChart = null, taxChart = null;
    // a duration in milliseconds, at a readable unit
    const msR = (ms) => ms == null ? "—" : ms >= 3600000 ? (ms / 3600000).toFixed(1) + " h" : ms >= 60000 ? (ms / 60000).toFixed(1) + " min" : ms >= 1000 ? (ms / 1000).toFixed(1) + " s" : Math.round(ms) + " ms";
    // the Chooser log's time column: the agent's own time (round trip) when it reported one, else the server's
    function tookCell(x) {
        const ms = x.client_ms != null ? x.client_ms : x.server_ms != null ? x.server_ms : x.took_ms;
        const tip = [x.client_ms != null ? `agent ${x.client_ms.toFixed(1)} ms (request + round trip)` : null, x.server_ms != null ? `server ${x.server_ms.toFixed(1)} ms` : null,
            x.took_ms != null ? `decision ${x.took_ms.toFixed(1)} ms` : null, x.failed_ms ? `+ ${msR(x.failed_ms)} lost to the call before (no answer)` : null].filter(Boolean).join(" · ");
        return `<td class="num nowrap" title="${esc(tip)}">${ms != null ? msR(ms) : "—"}${x.client_ms != null ? "" : ms != null ? ' <small class="muted">server</small>' : ""}</td>`;
    }
    const REPORT_DAYS = [[1, "24 h"], [7, "7 days"], [30, "30 days"]];
    const usdR = (v) => {
        if (v == null) return "—";
        if (v === 0) return "$0";
        const a = Math.abs(v), s = a >= 100 ? a.toLocaleString(undefined, { maximumFractionDigits: 0 }) : a >= 1 ? a.toFixed(2) : a >= 0.01 ? a.toFixed(3) : a >= 0.0001 ? a.toFixed(4) : a.toFixed(6);
        return (v < 0 ? "−$" : "$") + s;
    };
    const ptsR = (v) => (v == null ? "—" : `${v > 0 ? "+" : v < 0 ? "−" : "±"}${Math.abs(v).toFixed(1)} pts`);
    const pctR = (v) => (v == null ? "—" : Math.round(v * 100) + "%");
    const mName = (id) => bareName((byId[id] || {}).name || id || "—");
    const OUTCOME_LABEL = { cheaper: "Cheaper", kept: "Kept", upgraded: "Upgraded", other: "Other" };
    function outcomeBar(b) {
        const n = b.baselined || 0;
        if (!n) return `<span class="muted">—</span>`;
        const seg = ["cheaper", "kept", "upgraded", "other"].filter((k) => b[k]).map((k) => `<i class="rp-${k}" style="flex:${b[k]}" title="${OUTCOME_LABEL[k]}: ${b[k]} of ${n}"></i>`).join("");
        return `<div class="rp-bar" role="img" aria-label="${["cheaper", "kept", "upgraded", "other"].map((k) => `${OUTCOME_LABEL[k]} ${b[k] || 0}`).join(", ")}">${seg}</div>`;
    }
    const rpLegend = (keys) => `<div class="rp-legend">${keys.map((k) => `<span><i class="rp-${k}"></i>${k === "cheaper" ? "Cheaper model" : k === "upgraded" ? "Upgrade" : k === "kept" ? "Kept default" : "Other"}</span>`).join("")}</div>`;
    function reportCard(rep) {
        const ctrl = `<div class="rp-ctrl"><div class="seg" role="radiogroup" aria-label="Report period">${REPORT_DAYS.map(([d, l]) => `<button class="tab ${reportDays === d ? "active" : ""}" role="radio" aria-checked="${reportDays === d}" data-rpdays="${d}">${l}</button>`).join("")}</div>
            ${rep && rep.requests.decided ? `<a class="btn btn-sm" href="/api/chooser/report.csv?days=${reportDays}" download>${icon("download")}CSV</a>` : ""}</div>`;
        const head = `<div class="ms-head"><h2>${icon("chart")}Performance report</h2>${ctrl}</div>`;
        if (!rep) return `<div class="card set-card full" id="chooserReport">${head}<div class="pick-empty">Could not load the report.</div></div>`;
        const req = rep.requests, c = rep.cost, o = rep.outcomes, p = rep.performance;
        const foot = `<p class="muted rp-foot">${req.total.toLocaleString()} request${req.total === 1 ? "" : "s"}${req.errors ? ` (${req.errors} rejected)` : ""} · ${req.sessions} agent session${req.sessions === 1 ? "" : "s"} · the log keeps 30 days.</p>`;
        if (!req.baselined) return `<div class="card set-card full" id="chooserReport">${head}<p class="rp-headline">${esc(rep.headline)}</p>${timeTaxSection(rep.time_tax)}${req.total ? foot : ""}</div>`;
        const meter = (label, val, sub, tip) => `<div class="meter"${tip ? ` title="${esc(tip)}"` : ""}><span class="lbl">${label}</span><b>${val}</b><span class="rp-sub">${sub}</span></div>`;
        const net = c.net_saved_usd;
        const meters = `<div class="meters rp-meters">
            ${meter(net >= 0 ? "Net saved" : "Net extra spend", `${usdR(Math.abs(net))} <small>${c.net_saved_pct != null ? Math.abs(c.net_saved_pct) + "%" : ""}</small>`, c.projected_30d_usd != null && rep.window.days > 1 ? `≈ ${usdR(Math.abs(c.projected_30d_usd))} per 30 days at this rate` : `vs ${usdR(c.baseline_usd)} on the default models`, "Estimated cost of the models your agents would have called, minus the Auto-Chooser's picks, across every compared request")}
            ${meter("Cheaper models", `${o.cheaper.count.toLocaleString()} <small>${pctR(o.cheaper.share)} of calls</small>`, `${usdR(o.cheaper.saved_usd)} saved${o.cheaper.avg_performance_delta != null ? ` · ${ptsR(o.cheaper.avg_performance_delta)}` : ""}`, "Requests sent to a cheaper model than the default; the points are the benchmark performance given up on that request's mix")}
            ${meter("Upgrades for harder tasks", `${o.upgraded.count.toLocaleString()} <small>${pctR(o.upgraded.share)} of calls</small>`, o.upgraded.count ? `${usdR(o.upgraded.cost_usd)} extra · ${ptsR(o.upgraded.avg_performance_gain)}` : "none needed", "Requests sent to a more capable, pricier model than the default; the points are the benchmark performance gained")}
            ${meter("Performance vs default", ptsR(p.avg_delta), p.compared ? `as good or better on ${pctR(p.as_good_or_better_share)} of calls` : "no benchmark data to compare", `Average benchmark performance of the Auto-Chooser's pick minus the default's, on each request's mix (${p.compared.toLocaleString()} requests with scores for both). Met the request's sufficiency bar: Auto-Chooser ${pctR(p.chooser_met_target_share)}, default ${pctR(p.baseline_met_target_share)}.`)}</div>`;
        const diff = rep.by_complexity.filter((b) => b.requests);
        const diffTable = `<div class="rp-scroll"><table class="plain rp-table"><tr><th>Difficulty</th><th class="num">Calls</th><th>Outcome</th><th class="num">Net saved</th><th class="num">Perf</th></tr>
            ${diff.map((b) => `<tr><td>${esc(b.key)}</td><td class="num">${b.requests.toLocaleString()}</td><td>${outcomeBar(b)}</td><td class="num">${usdR(b.net_saved_usd)}</td><td class="num">${ptsR(b.avg_performance_delta)}</td></tr>`).join("")}</table></div>`;
        const moves = rep.moves.slice(0, 6);
        const movesTable = moves.length ? `<div class="rp-scroll"><table class="plain rp-table"><tr><th>Default → Auto-Chooser</th><th class="num">Calls</th><th class="num">Net saved</th><th class="num">Perf</th></tr>
            ${moves.map((m) => `<tr><td><span class="rp-dot rp-${m.outcome}" title="${OUTCOME_LABEL[m.outcome]}"></span><span title="${esc(m.from)}">${esc(mName(m.from))}</span> → <b title="${esc(m.to)}">${esc(mName(m.to))}</b></td><td class="num">${m.count.toLocaleString()}</td><td class="num">${usdR(m.net_saved_usd)}</td><td class="num">${ptsR(m.avg_performance_delta)}</td></tr>`).join("")}</table></div>`
            : `<div class="list-empty">Every request stayed on the default model.</div>`;
        const ups = rep.examples.biggest_upgrades;
        const upList = ups.length ? `<div class="rp-ups">${ups.map((x) => `<div class="rp-up"><div><b>${esc(x.task || x.category || "task")}</b><span class="muted"> · ${esc(x.complexity || "")}${x.mode ? " · " + esc(x.mode) : ""} · ${relTime(x.at)}</span></div>
                <div class="rp-up-m">${esc(mName(x.baseline_model))} → <b>${esc(mName(x.model))}</b><span class="rp-up-n">+${usdR(-x.saved_usd)}${x.performance_delta != null ? ` · ${ptsR(x.performance_delta)}` : ""}</span></div></div>`).join("")}</div>`
            : `<div class="list-empty">No upgrades in this period: the default models were up to every task.</div>`;
        const kinds = req.baseline_kinds, srcs = p.sources || {};
        const notes = `<details class="rp-notes"><summary>${icon("info")}How this is measured</summary><ul>${rep.notes.map((n) => `<li>${esc(n)}</li>`).join("")}
            <li>This period: ${kinds.default.toLocaleString()} compared with the request's default model, ${kinds.incumbent.toLocaleString()} with the session's current model${req.unbaselined ? `, ${req.unbaselined.toLocaleString()} with no baseline (not compared)` : ""}.${srcs.recomputed ? ` ${srcs.recomputed.toLocaleString()} baseline score${srcs.recomputed === 1 ? " was" : "s were"} recomputed from today's benchmarks (logged before the Auto-Chooser recorded them).` : ""}</li></ul></details>`;
        return `<div class="card set-card full" id="chooserReport">${head}<p class="rp-headline">${esc(rep.headline)}</p>${meters}
            <div class="rp-grid"><div><div class="lbl">Saved and spent per day</div>${rpLegend(["cheaper", "upgraded"])}<div class="rp-chart"><canvas id="rpChart" role="img" aria-label="${esc(`Per day: money saved by cheaper models (up) and spent on upgrades (down). Total ${usdR(c.gross_saved_usd)} saved, ${usdR(c.upgrade_cost_usd)} on upgrades.`)}"></canvas></div></div>
            <div><div class="lbl">By task difficulty</div>${rpLegend(["cheaper", "kept", "upgraded", "other"])}${diffTable}</div></div>
            <div class="rp-grid"><div><div class="lbl">Top model moves</div>${movesTable}</div><div><div class="lbl">Biggest upgrades</div>${upList}</div></div>
            ${timeTaxSection(rep.time_tax)}${tokensSection(rep.tokens)}${notes}${foot}</div>`;
    }
    // the time tax: how long agents spent asking the Auto-Chooser before their model calls
    function timeTaxSection(t) {
        if (!t || !(t.calls + t.failed_calls)) return "";
        const meter = (label, val, sub, tip) => `<div class="meter" title="${esc(tip)}"><span class="lbl">${label}</span><b>${val}</b><span class="rp-sub">${sub}</span></div>`;
        const n = t.calls + t.failed_calls;
        const meters = `<div class="meters rp-meters rp-tax-meters">
            ${meter("Total", msR(t.total_ms), `${n.toLocaleString()} call${n === 1 ? "" : "s"}${t.failed_calls ? ` · ${t.failed_calls.toLocaleString()} without an answer (${msR(t.failed_ms)})` : ""}`, "Wall time agents spent asking the Auto-Chooser in this period, every call included (rejected ones, and calls that got no answer)")}
            ${meter("Per call", msR(t.avg_ms_per_call), `median ${msR(t.p50_ms)} · p95 ${msR(t.p95_ms)}`, "Average wall time of one Auto-Chooser call")}
            ${meter("Per turn", msR(t.avg_ms_per_turn), t.turns ? `${t.turns.toLocaleString()} turn${t.turns === 1 ? "" : "s"} · ${t.calls_per_turn} call${t.calls_per_turn === 1 ? "" : "s"} each` : "no turns", "Time per user turn: a turn starts at the first model call after the user's message (api_call_index 1); calls inside the tool loop add to it")}
            ${meter("Per session", msR(t.avg_ms_per_session), `${t.sessions.toLocaleString()} session${t.sessions === 1 ? "" : "s"} (tasks)`, "Time per agent session (one task, start to finish)")}</div>`;
        const src = t.measured_by_agent
            ? `Measured by the agent on ${pctR(t.agent_share)} of calls (building the request and the round trip)${t.avg_network_ms != null ? `: the server's ${msR(t.avg_server_ms)} plus ${msR(t.avg_network_ms)} of network and client time per call` : ""}${t.measured_by_agent < t.calls ? "; the rest is the server's time" : ""}.`
            : `The server's time per call${t.avg_server_ms != null ? ` (${msR(t.avg_server_ms)} on average)` : ""}; the network round trip is not in it. The Hermes plugin 1.8+ reports the agent's own time.`;
        return `<div class="rp-tax"><div class="lbl">Time tax</div><p class="muted cx-ev">How long your agents waited on the Auto-Chooser before their model calls. ${src}</p>${meters}
            <div class="rp-chart rp-tax-chart"><canvas id="rpTaxChart" role="img" aria-label="${esc(`Time spent asking the Auto-Chooser per day. ${msR(t.total_ms)} in total, ${msR(t.avg_ms_per_call)} per call.`)}"></canvas></div></div>`;
    }
    function drawTaxChart(rep) {
        if (taxChart) { taxChart.destroy(); taxChart = null; }
        const cv = $("rpTaxChart"), t = rep && rep.time_tax;
        if (!cv || !t || typeof Chart === "undefined") return;
        const days = t.by_day, text = css("--text-secondary"), grid = css("--chart-grid");
        const fmtDay = (d) => new Date(d + "T00:00:00Z").toLocaleDateString(undefined, { month: "short", day: "numeric", timeZone: "UTC" });
        taxChart = new Chart(cv.getContext("2d"), {
            type: "bar",
            data: { labels: days.map((d) => fmtDay(d.day)), datasets: [{ label: "Time asking the Auto-Chooser", data: days.map((d) => d.total_ms), backgroundColor: css("--rp-time"),
                borderRadius: 4, borderSkipped: "start", borderWidth: 0, categoryPercentage: 0.8, barPercentage: 0.9, maxBarThickness: 22 }] },
            options: { responsive: true, maintainAspectRatio: false, animation: false, interaction: { mode: "index", intersect: false },
                scales: { x: { grid: { display: false }, ticks: { color: text, maxRotation: 0, autoSkip: true, maxTicksLimit: 8, font: { size: 11 } } },
                    y: { beginAtZero: true, grid: { color: grid }, border: { display: false }, ticks: { color: text, font: { size: 11 }, maxTicksLimit: 4, callback: (v) => (v ? msR(v) : "0") } } },
                plugins: { legend: { display: false }, annotation: { annotations: {} },
                    tooltip: { callbacks: { label: (it) => ` ${msR(it.raw)} in all`,
                        footer: (items) => { const d = days[items[0].dataIndex], k = d.calls + d.failed_calls; return k ? [`${k} call${k === 1 ? "" : "s"} · ${msR(d.avg_ms_per_call)} per call`, d.turns ? `${d.turns} turn${d.turns === 1 ? "" : "s"} · ${msR(d.avg_ms_per_turn)} per turn` : null].filter(Boolean) : "No calls"; } } } } },
        });
    }
    // where the tokens go across the period's calls: the parts of a call as a share of tokens and of spend
    function tokensSection(t) {
        if (!t || !t.total_tokens) return "";
        const cls = (k) => (k === "output" ? "cx-s6" : `cx-s${CTX_KEYS.indexOf(k) + 1}`);
        const cats = t.categories.filter((x) => x.tokens);
        const bar = (key) => `<div class="cx-bar" role="img" aria-label="${esc(cats.map((x) => `${x.label} ${pctR(x[key])}`).join(", "))}">${cats.map((x) => `<span class="${cls(x.key)}" style="flex-grow:${x[key] || 0}" title="${esc(`${x.label}: ${pctR(x[key])}`)}"></span>`).join("")}</div>`;
        const rows = t.categories.map((x) => `<tr><td><span class="cx-dot ${cls(x.key)}"></span>${esc(x.label)}</td><td class="num">${kTok(x.tokens)}</td><td class="num">${pctR(x.token_share)}</td><td class="num">${x.cached_share == null ? "—" : pctR(x.cached_share)}</td><td class="num">${usdR(x.usd)}</td><td class="num">${pctR(x.usd_share)}</td></tr>`).join("");
        const sub = `${t.requests.toLocaleString()} call${t.requests === 1 ? "" : "s"}, ${kTok(t.avg_tokens_per_call)} tokens each on average${t.measured < t.requests ? ` (${t.measured.toLocaleString()} measured by the client, the rest estimated)` : " (measured by the client)"}${t.avg_window_use_at_horizon != null ? ` · windows ${pctR(t.avg_window_use_at_horizon)} full at the horizon on average` : ""}${t.window_pressured ? `, ${t.window_pressured.toLocaleString()} close to full` : ""}.`;
        return `<div class="cx rp-tokens"><div class="lbl">Where the tokens go</div><p class="muted cx-ev">${sub}</p>
            <div class="rp-tk-bars"><span class="muted">Tokens</span>${bar("token_share")}<span class="muted">Spend</span>${bar("usd_share")}</div>
            <div class="rp-scroll"><table class="plain rp-table"><tr><th>Part of the call</th><th class="num">Tokens</th><th class="num">Share</th><th class="num">From cache</th><th class="num">Spend</th><th class="num">Share</th></tr>${rows}</table></div></div>`;
    }
    function drawReportChart(rep) {
        drawTaxChart(rep);
        if (reportChart) { reportChart.destroy(); reportChart = null; }
        const cv = $("rpChart");
        if (!cv || !rep || typeof Chart === "undefined") return;
        const days = rep.by_day, save = css("--rp-save"), up = css("--rp-upgrade"), text = css("--text-secondary"), grid = css("--chart-grid");
        const fmtDay = (d) => new Date(d + "T00:00:00Z").toLocaleDateString(undefined, { month: "short", day: "numeric", timeZone: "UTC" });
        const bar = { borderRadius: 4, borderSkipped: "start", borderWidth: 0, categoryPercentage: 0.8, barPercentage: 0.9, maxBarThickness: 22 };
        reportChart = new Chart(cv.getContext("2d"), {
            type: "bar",
            data: { labels: days.map((d) => fmtDay(d.day)), datasets: [
                { label: "Saved by cheaper models", data: days.map((d) => d.saved_usd), backgroundColor: save, ...bar },
                { label: "Spent on upgrades", data: days.map((d) => -d.upgrade_cost_usd), backgroundColor: up, ...bar }] },
            options: { responsive: true, maintainAspectRatio: false, animation: false, interaction: { mode: "index", intersect: false },
                scales: { x: { stacked: true, grid: { display: false }, ticks: { color: text, maxRotation: 0, autoSkip: true, maxTicksLimit: 8, font: { size: 11 } } },
                    y: { stacked: true, grid: { color: grid }, border: { display: false }, ticks: { color: text, font: { size: 11 }, maxTicksLimit: 5, callback: (v) => usdR(v) } } },
                plugins: { legend: { display: false }, annotation: { annotations: {} },
                    tooltip: { callbacks: { label: (it) => ` ${it.dataset.label}: ${usdR(Math.abs(it.raw))}`,
                        footer: (items) => { const d = days[items[0].dataIndex]; return d.requests ? `Net ${usdR(d.net_saved_usd)} · ${d.requests} call${d.requests === 1 ? "" : "s"}` : "No calls"; } } } } },
        });
    }
    function fitInfoLine(f) {
        if (f == null) return "";
        const suf = f.sufficiency;
        if (suf == null) return "";
        const txt = typeof suf === "object" ? Object.entries(suf).map(([k, v]) => `${esc(k.replace(/_/g, " "))}: <b>${esc(typeof v === "object" ? JSON.stringify(v) : v)}</b>`).join(" · ") : `<b>${esc(suf)}</b>`;
        return `<p class="cl-why">${icon("check")}<span>Sufficiency: ${txt}</span></p>`;
    }
    const DEP_LABEL = { independent: "ask only", no_context: "ask only", related: "ask + some context", dependent: "ask + context" };
    const pct = (v) => Math.round((v || 0) * 100) + "%";
    function taskCell(x) {
        const t = x.task_type ? x.task_type.replace(/_/g, " ") : (x.category || "—");
        const bits = [x.complexity, x.dependence ? DEP_LABEL[x.dependence] || x.dependence : null].filter(Boolean);
        const title = [x.category, x.confidence != null ? `confidence ${pct(x.confidence)}` : null,
            x.context_weight != null ? `context weight ${x.context_weight}` : null].filter(Boolean).join(" · ");
        return `<td title="${esc(title)}">${esc(t)}${bits.length ? `<small>${esc(bits.join(" · "))}</small>` : ""}</td>`;
    }
    // what the triage read and concluded: the ask, how much the conversation counted and why, task types, complexity
    function triageLines(t) {
        if (!t) return "";
        const s = t.scope || {}, d = t.complexity_drivers || {};
        const types = (t.task_types || []).map((k) => `${esc(k.label || k.type)} <b>${pct(k.p)}</b>`).join(" · ");
        const ctx = s.mode !== "ask_first" ? "Whole request read as one text."
            : s.dependence === "no_context" ? "No earlier conversation: the ask alone decides."
            : `Conversation weight <b>${esc(s.context_weight)}</b> vs the ask's 1 (${esc(DEP_LABEL[s.dependence] || s.dependence)}): ${esc((s.reasons || []).join("; "))}.`;
        const drivers = `${d.words != null ? d.words : "?"} words, ${d.cues || 0} complexity cues, ${d.constraints || 0} constraints${d.code ? ", code" : ""}, hard-task share ${pct(d.hard_task_share)}`;
        const sig = (t.signals || []).map((g) => `${esc(g.signal)}${g.scope && g.scope !== "ask" ? ` <span class="muted">(${esc(g.scope)})</span>` : ""}`).join(", ");
        const ask = s.ask_preview ? `“${esc(s.ask_preview)}${(s.ask_chars || 0) > (s.ask_preview || "").length ? "…" : ""}”` : "(no user message in view)";
        return `<p class="cl-why">${icon("layers")}<span>Triage of the ask ${ask}${s.in_tool_loop ? " (inside a tool loop)" : ""}: ${types} · complexity <b>${esc(t.complexity)}</b> (${esc(t.complexity_score)}; ${drivers}).</span></p>
            <p class="cl-why">${icon("info")}<span>${ctx}${sig ? ` Signals: ${sig}.` : ""}${t.cached ? ' <span class="muted">(triage cached)</span>' : ""}</span></p>`;
    }
    // what the call is made of, the way an agent's context view shows it: one bar across the chosen model's window,
    // a segment per category (system prompt, tool schemas, history, ask, tool results), the answer and thinking, then
    // what stays free; the legend gives each part's tokens, cache state and cost, and how much it counted in the triage
    const CTX_KEYS = ["system", "tools", "history", "ask", "tool_results"];
    const kTok = (n) => (n == null ? "—" : n >= 1e6 ? (n / 1e6).toFixed(n >= 1e7 ? 0 : 1) + "M" : n >= 1e3 ? (n / 1e3).toFixed(n >= 1e4 ? 0 : 1) + "k" : String(n));
    function contextLines(c) {
        if (!c || !c.composition) return "";
        const w = c.window || {}, out = c.output || {}, comp = c.composition;
        const outTok = (out.answer_tokens || 0) + (out.thinking_tokens || 0);
        const span = w.context_window || (c.total_tokens + outTok) || 1;
        const segs = CTX_KEYS.map((k, i) => ({ k, label: comp[k].label, tok: comp[k].tokens, cls: `cx-s${i + 1}`,
            note: `${comp[k].cached ? "cached" : comp[k].cached_tokens ? kTok(comp[k].cached_tokens) + " cached" : "new"} · ${usd6(comp[k].usd)}` }))
            .concat([{ k: "output", label: "Answer + thinking", tok: outTok, cls: "cx-s6", note: `${kTok(out.answer_tokens)} answer, ${kTok(out.thinking_tokens)} thinking · ${usd6(out.usd)}` }]);
        const free = w.context_window ? Math.max(0, w.context_window - c.total_tokens - outTok) : 0;
        const bar = segs.filter((g) => g.tok > 0).map((g) => `<span class="${g.cls}" style="flex-grow:${g.tok / span}" title="${esc(`${g.label}: ${g.tok.toLocaleString()} tok (${pct(g.tok / span)} of the window) · ${g.note}`)}"></span>`).join("")
            + (free ? `<span class="cx-free" style="flex-grow:${free / span}" title="Free: ${free.toLocaleString()} tok"></span>` : "");
        const legend = segs.map((g) => `<span><i class="${g.cls}"></i>${esc(g.label)} <b>${kTok(g.tok)}</b> <span class="muted">${esc(g.note)}</span></span>`).join("")
            + (free ? `<span><i class="cx-free"></i>Free <b>${kTok(free)}</b></span>` : "");
        const ev = c.evidence_share || {};
        const evTxt = ["ask", "context", "tool_loop", "standing"].filter((k) => ev[k]).map((k) => `${({ ask: "ask", context: "conversation", tool_loop: "tool loop", standing: "standing instructions" })[k]} ${pct(ev[k])}`).join(", ");
        const win = w.context_window ? `${kTok(w.context_window)} window: ${pct(w.utilization)} used now, ${pct(w.utilization_at_horizon)} at the horizon${c.growth_per_call ? ` (+${kTok(c.growth_per_call)} per call)` : ""}${w.pressure_points ? ` · −${w.pressure_points} points for a filling window` : ""}` : "window size unknown";
        const tools = c.tools_count ? ` · ${c.tools_count} tools on offer${(c.tools_called || []).length ? `, called ${esc(c.tools_called.join(", "))}` : ""}` : "";
        return `<div class="cx"><div class="cx-head">${icon("layers")}<span>Context <b>${kTok(c.total_tokens)}</b> tok (${c.source === "client" ? "measured by the client" : "estimated"}${c.tokenizer_factor && c.tokenizer_factor !== 1 ? `, ×${c.tokenizer_factor} for this model's tokenizer` : ""}) · ${win}${tools}</span></div>
            <div class="cx-bar" role="img" aria-label="${esc(segs.map((g) => `${g.label} ${g.tok} tokens`).join(", "))}">${bar}</div>
            <div class="cx-legend">${legend}</div>${evTxt ? `<p class="cx-ev muted">Counted in the triage: ${evTxt}.</p>` : ""}</div>`;
    }
    function switchLines(sw) {
        const L = sw && sw.ledger;
        if (!L) return "";
        const st = L.stay || {}, to = L.switch || {}, sc = L.score || {};
        const parts = Object.entries(sc).filter(([k]) => k !== "total" && k !== "threshold" && sc[k])
            .map(([k, v]) => `${esc(k)} ${v > 0 ? "+" : ""}${esc(v)}`).join(", ");
        const net = L.net_usd == null ? "" : L.net_usd >= 0 ? `saves <b>${usd6(L.net_usd)}</b>` : `costs <b>${usd6(-L.net_usd)}</b> more`;
        const nums = `Context ${(L.context_tokens || 0).toLocaleString()} tok: stay reads ${usd6(st.context_usd)} from cache, ` +
            `${esc(bareName((byId[to.model] || {}).name || to.model || "the alternative"))} pays ${usd6(L.transport_usd)} to port it` +
            `${to.cached_tokens ? ` (${to.cached_tokens.toLocaleString()} still cached there)` : ""}` +
            `${to.return_usd ? `, ${usd6(to.return_usd)} to come back` : ""} · switching ${net} per call (${esc(L.basis)}, ${esc(L.horizon_turns)} turns)` +
            `${parts ? ` · ${parts} = <b>${esc(sc.total)}</b> vs ${esc(sc.threshold)}` : ""}.`;
        return `<p class="cl-why">${icon("route")}<span>${nums}</span></p>`;
    }
    // the conclusions of the calculation behind a decision: what it came to (in words), the models compared, the
    // stay-vs-switch dollars, and the weights, quality bar and filters that were applied
    const signed = (v) => (v == null ? "—" : (v > 0 ? "+" : "") + num1(v));
    const modelName = (id) => esc(bareName((byId[id] || {}).name || id || "—"));
    const ROLE_TAG = { chosen: ["good", "chosen"], stay: ["good", "stay"], incumbent: ["muted", "current"], alternative: ["muted", ""] };
    function rankingTable(c) {
        const rk = c.ranking || [];
        if (!rk.length) return "";
        const parts = (x) => Object.entries(x.parts || {}).filter(([, v]) => v).map(([k, v]) => `${esc(k)} ${num1(v)}`).join(" · ");
        const rows = rk.map((x) => {
            const [cls, label] = ROLE_TAG[x.role] || ROLE_TAG.alternative;
            return `<tr><td>${modelName(x.model)}${label ? ` <span class="pill ${cls}">${label}</span>` : ""}</td><td class="num"><b>${num1(x.score)}</b></td>
                <td class="num">${num1(x.quality)}${x.meets_target === false ? ' <span class="muted" title="below the quality this ask needs">↓</span>' : ""}</td>
                <td class="num">${usd6(x.call_usd)}</td><td class="num">${x.vs_stay != null && x.cost_basis !== "reference" ? "×" + esc(Number(x.vs_stay.toPrecision(2))) : "—"}</td>
                <td class="num">${num1(x.speed)}</td><td class="muted">${parts(x)}</td></tr>`;
        }).join("");
        return `<div class="table-wrapper"><table class="plain cl-calc"><tr><th>Compared</th><th class="num">Score</th><th class="num">Quality</th><th class="num">This call</th><th class="num" title="cost relative to staying (hop: one call there and back; move: the session moves)">Cost vs stay</th><th class="num">Speed</th><th>Weighted points</th></tr>${rows}</table></div>`;
    }
    function ledgerTable(L) {
        if (!L) return "";
        const st = L.stay || {}, to = L.switch || {}, sc = L.score || {}, q = L.quality || {};
        const n = (L.context_tokens || 0);
        const ctxCell = (m) => `${usd6(m.context_usd)}<small>${(m.cached_tokens || 0).toLocaleString()} of ${n.toLocaleString()} tok cached ($${esc(m.cache_read_per_m ?? "—")}/M), rest at $${esc(m.input_per_m ?? "—")}/M${m.write_premium_per_m ? ` + $${esc(m.write_premium_per_m)}/M write` : ""}</small>`;
        const per = L.basis === "hop" ? "this call, then back" : `per call over ${esc(L.horizon_turns)} turns (session moves)`;
        const parts = Object.entries(sc).filter(([k]) => k !== "total" && k !== "threshold" && sc[k]).map(([k, v]) => `${esc(k)} ${signed(v)}`).join(", ") || "no difference";
        const net = L.net_usd >= 0 ? `Switching saves <b>${usd6(L.net_usd)}</b>${L.net_percent != null ? ` (${esc(Math.abs(L.net_percent))}%)` : ""}` : `Switching costs <b>${usd6(-L.net_usd)}</b> more${L.net_percent != null && L.net_percent >= -100 ? ` (${esc(Math.abs(L.net_percent))}%)` : ""}`;
        return `<div class="table-wrapper"><table class="plain cl-calc"><tr><th>Stay vs switch</th><th class="num">Stay: ${modelName(st.model)}</th><th class="num">Switch: ${modelName(to.model)}</th></tr>
            <tr><td>The ${n.toLocaleString()}-token conversation</td><td class="num">${ctxCell(st)}</td><td class="num">${ctxCell(to)}</td></tr>
            <tr><td>This call</td><td class="num">${usd6(st.call_usd)}</td><td class="num">${usd6(to.call_usd)}</td></tr>
            ${L.basis === "hop" && to.return_usd ? `<tr><td>Coming back later (re-sync ${modelName(st.model)})</td><td class="num">—</td><td class="num">${usd6(to.return_usd)}</td></tr>` : ""}
            <tr><td>Cost, ${per}</td><td class="num"><b>${usd6(L.stay_usd)}</b></td><td class="num"><b>${usd6(L.switch_usd)}</b></td></tr>
            <tr><td>Quality${q.target != null ? ` (this ask needs ${num1(q.target)}${q.floor != null ? `, floor ${num1(q.floor)}` : ""})` : ""}</td><td class="num">${num1(q.current)}</td><td class="num">${num1(q.alternative)}${q.alternative_meets_target === false ? ' <span class="muted">↓</span>' : ""}</td></tr>
            <tr><td colspan="3">${net}. Weighted by the mode: ${parts} = <b>${signed(sc.total)}</b> against the <b>${esc(sc.threshold)}</b> a switch needs.</td></tr></table></div>`;
    }
    function criteriaLine(c) {
        const w = c.weights || {}, q = c.quality || {}, f = c.filters || {};
        const LBL = { performance: "quality", savings: "cost", latency: "speed" };
        const ws = Object.entries(w).filter(([k, v]) => k !== "basis" && v).map(([k, v]) => `${esc(LBL[k] || k)} ${Math.round(v * 100)}%`).join(" · ");
        const bar = q.target != null ? `Quality bar <b>${num1(q.target)}</b> (${Math.round((q.required_share || 0) * 100)}% of the best, ${num1(q.best)} ${modelName(q.best_model)})${q.floor != null ? `, floor <b>${num1(q.floor)}</b>` : ""}.` : (q.floor != null ? `Quality floor <b>${num1(q.floor)}</b>.` : "");
        const ex = Object.entries(f.excluded || {}).map(([k, v]) => `${esc(k.replace(/_/g, " "))} ${esc(v)}`).join(", ");
        return `<p class="cl-why">${icon("sliders")}<span>${f.candidates ? `Weights${w.basis ? ` (${esc(w.basis)})` : ""}: ${ws || "—"}. ` : ""}${bar} ${esc(f.candidates ?? "?")} candidate${f.candidates === 1 ? "" : "s"} scored${ex ? `; excluded: ${ex}` : ""}.</span></p>`;
    }
    function calcBlock(r) {
        const c = r.calculation;
        if (!c) return null;
        const re = r.reasoning && r.reasoning.effort ? ` Reasoning: <b>${esc(r.reasoning.effort)}</b> (${esc(r.reasoning.reason || "")}${r.reasoning.expected_usd ? `; thinking ≈${usd6(r.reasoning.expected_usd)}` : ""}).` : "";
        const dec = { switch: "good", choose: "good", stay: "muted", none: "muted" }[c.decision] || "muted";
        return `<p class="cl-why">${icon("check")}<span><span class="pill ${dec}">${esc(c.decision)}</span> ${esc(c.conclusion)}${re}</span></p>
            ${rankingTable(c)}${ledgerTable(r.switching && r.switching.ledger)}${criteriaLine(c)}`;
    }
    const logModeName = (x) => x.mode_name || (typeof x.mode === "string" ? x.mode : x.mode && x.mode.name) || (x.response && x.response.mode && x.response.mode.name) || "";
    // the constraints a call enforced, as short chips ("providers openrouter, nous", "max cost $2.50/M"), plus the full text for a tooltip
    const conVal = (v) => Array.isArray(v) ? v.join(", ") : v === true ? "" : typeof v === "object" && v ? JSON.stringify(v) : String(v);
    function constraintChips(c) {
        return Object.entries(c || {}).filter(([, v]) => v != null && v !== false && !(Array.isArray(v) && !v.length)).map(([k, v]) => {
            const val = conVal(v);
            return { text: k.replace(/_/g, " ") + (val ? " " + val : ""), full: k + (val ? ": " + val : "") };
        });
    }
    function constraintsCell(x) {
        const chips = constraintChips(x.constraints);
        if (!chips.length) return `<td class="cl-con"><span class="muted">none</span></td>`;
        return `<td class="cl-con" title="${esc(chips.map((c) => c.full).join("\n"))}">${chips.map((c) => `<span class="tag fam">${esc(c.text)}</span>`).join(" ")}</td>`;
    }
    function chooserRow(x) {
        const err = x.status >= 400, model = x.model ? bareName((byId[x.model] || {}).name || x.model) : "—";
        return `<tr class="cl-row${chooserOpen === x.id ? " open" : ""}" data-logid="${x.id}">
            <td title="${esc(new Date(x.at * 1000).toLocaleString())}">${relTime(x.at)}</td>
            <td class="cl-sess" title="${esc(x.session_id || "")}">${esc(x.agent || "—")}${x.session_id ? `<small>${esc(String(x.session_id).slice(-8))}</small>` : ""}</td>
            ${taskCell(x)}
            <td>${err ? `<span class="pill bad" title="${esc(x.error || "")}">error ${x.status}</span>` : `<span class="pill ${DECISION_PILL[x.decision] || "muted"}">${esc(x.decision || "—")}</span>`}${x.switch_net_usd != null ? `<small title="Switching to the best alternative, per call (stay minus switch): the stay-vs-switch math behind this decision">${x.switch_net_usd >= 0 ? "switch saves " : "switch costs "}${usd6(Math.abs(x.switch_net_usd))}</small>` : ""}</td>
            <td class="cl-mode">${logModeName(x) || x.profile ? `<b>${esc(logModeName(x) || x.profile)}</b>` : '<span class="muted">—</span>'}</td>
            ${constraintsCell(x)}
            <td title="${esc(x.model || "")}">${esc(model)}${x.provider ? `<small>${esc(x.provider)}</small>` : ""}</td>
            <td>${x.reasoning_effort ? `<span class="tag fam">${esc(x.reasoning_effort)}</span>` : '<span class="muted">—</span>'}</td>
            <td class="num">${usd6(x.expected_usd)}</td><td class="num" style="color:${(x.saved_usd || 0) > 0 ? "var(--good)" : "inherit"}">${usd6(x.saved_usd)}</td>
            ${tookCell(x)}</tr>`;
    }
    function chooserPitch() {
        return `<div class="card set-card full route-pitch"><h2>${icon("sparkle")}The right model for every agent call</h2>
            <p>The Auto-Chooser runs before each LLM call your agent makes and recommends the model, provider and reasoning level for that call, using your modes. It recommends only: your agent calls the provider itself, and League of Models never holds your provider keys.</p>
            <ul class="ticks-sm"><li>${icon("check")}A drop-in plugin for Hermes Agent, or one API call from any agent</li><li>${icon("check")}Cache- and switching-cost-aware savings, per call</li><li>${icon("check")}Modes you tune once, shared with Auto-Alias</li><li>${icon("check")}A savings report and a full audit log of every request and answer</li></ul>
            <div class="w-actions" style="margin-top:16px"><a class="btn btn-primary" href="/signup">Start free</a><a class="btn" href="#methodology/how-chooser">How it works</a><a class="btn" href="/developers#chooser" target="_blank" rel="noopener">Read the docs</a></div></div>`;
    }
    // Auto-Chooser → Controls: install the plugin, and the default mode with each mode's per-call criteria
    let CH_STATUS = null;
    async function renderChooser() {
        const box = $("chooserBody");
        if (!box || P.view !== "chooser") return;
        if (isGuest()) { box.innerHTML = chooserPitch(); return; }
        const [, last] = await Promise.all([loadModes(), getJSON("/api/chooser/log?limit=1").catch(() => null)]);
        if (P.view !== "chooser") return;
        CH_STATUS = last ? { last: (last.items || [])[0] || null, sessions: ((last.stats || {}).sessions || []).length } : null;
        box.innerHTML = connectCard() + defaultModeCard();
    }
    // Auto-Chooser → Reporting: the performance report and the log
    async function renderChooserReport(append) {
        const box = $("reportBody");
        if (!box || P.view !== "chooser-report") return;
        if (isGuest()) { box.innerHTML = chooserPitch(); return; }
        const q = new URLSearchParams({ limit: "50" });
        if (chooserFilter.decision) q.set("decision", chooserFilter.decision);
        if (chooserFilter.session) q.set("session", chooserFilter.session);
        if (append && CHOOSER && CHOOSER.next_before) q.set("before", CHOOSER.next_before);
        let page;
        const repP = append && REPORT ? Promise.resolve(REPORT) : getJSON("/api/chooser/report?days=" + reportDays).catch(() => null);
        try { page = await getJSON("/api/chooser/log?" + q); } catch (e) { box.innerHTML = `<div class="pick-empty">Could not load the Auto-Chooser log (${esc(e.message)}).</div>`; return; }
        REPORT = await repP;
        if (P.view !== "chooser-report") return;
        CHOOSER = append && CHOOSER ? { ...page, items: CHOOSER.items.concat(page.items) } : page;
        const admin = ["owner", "admin"].includes(ME.role);
        const sessions = CHOOSER.stats.sessions || [];
        const opt = (v, l, cur) => `<option value="${esc(v)}" ${v === cur ? "selected" : ""}>${esc(l)}</option>`;
        const filters = `<div class="cl-filters">
            <select id="clDecision" aria-label="Decision">${[["", "All decisions"], ["switch", "Switch"], ["stay", "Stay"], ["choose", "Choose"], ["none", "None"], ["error", "Errors"]].map(([v, l]) => opt(v, l, chooserFilter.decision)).join("")}</select>
            <select id="clSession" aria-label="Session">${opt("", "All sessions", chooserFilter.session)}${sessions.map((x) => opt(x.session_id, `${x.agent || "agent"} · …${String(x.session_id).slice(-8)} · ${x.requests} calls`, chooserFilter.session)).join("")}</select>
            <button class="btn btn-sm" data-clrefresh="1">${icon("refresh")}Refresh</button>
            <a class="btn btn-sm" href="/api/chooser/log/export?${esc(new URLSearchParams({ ...(chooserFilter.decision ? { decision: chooserFilter.decision } : {}), ...(chooserFilter.session ? { session: chooserFilter.session } : {}) }).toString())}" download title="Download the full requests and answers (matching the filters above) as a JSON file to share with Claude Code">${icon("download")}Export</a>
            ${admin ? `<button class="btn btn-sm btn-ghost" data-clclear="1">${icon("trash")}Clear log</button>` : ""}</div>`;
        const items = CHOOSER.items;
        const table = items.length ? `<div class="table-wrapper"><table class="plain cl-table"><tr><th>When</th><th>Agent · session</th><th>Task</th><th>Decision</th><th>Mode</th><th>Constraints</th><th>Model · provider</th><th>Reasoning</th><th class="num">Expected</th><th class="num">Saved</th><th class="num">Took</th></tr>
                ${items.map(chooserRow).join("")}</table></div>${CHOOSER.next_before ? `<div style="text-align:center;margin-top:12px"><button class="btn btn-sm" data-clmore="1">Load more</button></div>` : ""}`
            : `<div class="list-empty">No Auto-Chooser requests${chooserFilter.decision || chooserFilter.session ? " match these filters" : ` yet. <a href="#chooser">Install the plugin</a>, or POST to /v1/choose with a workspace key`}.</div>`;
        box.innerHTML = reportCard(REPORT) + `<div class="card set-card full"><h2>${icon("history")}Request log</h2><p>Every request your agents sent to the Auto-Chooser and the recommendation that came back. Click a row to see the full payload and answer.</p>${filters}${table}</div>`;
        drawReportChart(REPORT);
        if (chooserOpen) openChooserEntry(chooserOpen, true);
    }
    async function openChooserEntry(id, keep) {
        const row = document.querySelector(`#reportBody tr[data-logid="${id}"]`);
        document.querySelectorAll("#reportBody tr.cl-detail").forEach((r) => r.remove());
        document.querySelectorAll("#reportBody tr.cl-row.open").forEach((r) => r.classList.remove("open"));
        if (!row || (chooserOpen === id && !keep)) { chooserOpen = null; return; }
        chooserOpen = id; row.classList.add("open");
        const det = document.createElement("tr"); det.className = "cl-detail";
        det.innerHTML = `<td colspan="11"><div class="spinner" style="margin:16px auto"></div></td>`;
        row.after(det);
        let e;
        try { e = await getJSON("/api/chooser/log/" + id); } catch (err) { det.innerHTML = `<td colspan="11"><div class="pick-empty">${esc(err.message)}</div></td>`; return; }
        const pane = (title, obj, key, note) => `<div class="cl-pane"><div class="cl-pane-head"><b>${title}</b>${note ? `<span class="muted">${note}</span>` : ""}<button class="btn btn-sm btn-ghost" data-clcopy="${key}">${icon("copy")}Copy</button></div><pre class="code-snip cl-json">${esc(JSON.stringify(obj, null, 2))}</pre></div>`;
        const r = e.response || {}, modeLine = r.mode && r.mode.name ? `<p class="cl-why">${icon("target")}<span>Mode: <b>${esc(r.mode.name)}</b>${r.mode.is_default ? " (default)" : ""}${r.mode.source === "preset" ? " · preset" : ""}</span></p>` : "", why = r.reason ? `<p class="cl-why">${icon("info")}<span>${esc(r.reason)}${r.reasoning && r.reasoning.effort ? ` Reasoning: <b>${esc(r.reasoning.effort)}</b> (${esc(r.reasoning.reason || "")}).` : ""}</span></p>` : "";
        const errLine = e.status >= 400 && e.error ? `<p class="cl-why">${icon("info")}<span><span class="pill bad">error ${esc(e.status)}</span> ${esc(e.error)}</span></p>` : "";
        const math = calcBlock(r) || `${why}${switchLines(r.switching)}${fitInfoLine(r.fit)}`;
        det.innerHTML = `<td colspan="11">${errLine}${modeLine}${triageLines(r.triage)}${contextLines(r.context)}${math}<div class="cl-panes">${pane("Request payload", e.request, "request", `${(e.request_bytes / 1024).toFixed(1)} KB${e.truncated ? " · large content trimmed for storage" : ""}`)}${pane("Recommendation", e.response, "response", e.status >= 400 ? "error " + e.status : `${e.took_ms != null ? e.took_ms + " ms" : ""}`)}</div></td>`;
        det.querySelectorAll("[data-clcopy]").forEach((b) => b.addEventListener("click", (ev) => { ev.stopPropagation(); navigator.clipboard.writeText(JSON.stringify(e[b.dataset.clcopy], null, 2)).then(() => toast("Copied")); }));
    }
    function bindChooser() {
        const box = $("chooserBody"), rep_ = $("reportBody");
        box.addEventListener("click", (e) => {
            const b = e.target.closest("button");
            if (!b) return;
            if (b.dataset.copyinstall) navigator.clipboard.writeText(installCmd()).then(() => toast("Install command copied"), () => toast("Select the command and copy it"));
            else if (b.dataset.chatinstall) openChatInstall();
        });
        box.addEventListener("change", async (e) => {
            if (e.target.id !== "chDefaultMode") return;
            await setDefaultMode(e.target.value);
            renderChooser();
        });
        rep_.addEventListener("click", async (e) => {
            const b = e.target.closest("button");
            if (b) {
                if (b.dataset.rpdays) { reportDays = Number(b.dataset.rpdays); renderChooserReport(); }
                else if (b.dataset.clrefresh) { chooserOpen = null; renderChooserReport(); }
                else if (b.dataset.clmore) renderChooserReport(true);
                else if (b.dataset.clclear && await confirmDialog("Clear the Auto-Chooser log?", "Every Auto-Chooser log entry in this workspace is deleted. This can't be undone.", "Clear log", true)) { try { await api("DELETE", "/api/chooser/log"); toast("Auto-Chooser log cleared"); chooserOpen = null; renderChooserReport(); } catch (err) { apiFail(err); } }
                return;
            }
            const row = e.target.closest("tr.cl-row");
            if (row) openChooserEntry(Number(row.dataset.logid));
        });
        rep_.addEventListener("change", (e) => {
            if (e.target.id === "clDecision") chooserFilter.decision = e.target.value;
            else if (e.target.id === "clSession") chooserFilter.session = e.target.value;
            else return;
            chooserOpen = null; renderChooserReport();
        });
    }


    // ── Auto-Alias: each mode's Best fit model behind an alias (a route), pinning, how to subscribe, history ──
    // Routes come from GET /api/routing (router.py: the #1 fit or a pin, with fallbacks); a mode's controls are saved with
    // PUT /api/routing/routes/<alias>. History is pick_history: kind 'route' is a switch of the model an alias serves, the
    // rest are changes of the mode's #1 fit (the same moves, unless the alias is pinned).
    let ROUTING = null, ALIAS_HIST = null, aliasHistMode = "", aliasHistAll = false;
    const envName = (a) => "LOM_ALIAS_" + (String(a).replace(/[^A-Za-z0-9]+/g, "_").replace(/^_+|_+$/g, "").toUpperCase() || "X");
    const aaRO = () => isGuest() || ME.role === "viewer";
    const modelLabel = (id) => (id ? (byId[id] ? shortName(byId[id]) : bareName(id)) : "—");
    function aliasPitch() {
        return `<div class="card set-card full route-pitch"><h2>${icon("route")}One alias per mode, always on the best model</h2>
            <p>Point your apps at a mode's alias instead of a model ID. Auto-Alias keeps every alias on its mode's best fit model as prices and benchmarks move, and tells your apps when it switches.</p>
            <ul class="ticks-sm"><li>${icon("check")}Always the mode's best fit model, or pin one</li><li>${icon("check")}Ordered fallbacks for requests the main model can't serve</li><li>${icon("check")}Subscribe by webhook, config file, REST or MCP</li><li>${icon("check")}A history of every switch</li></ul>
            <div class="w-actions" style="margin-top:16px"><a class="btn btn-primary" href="/signup">Start free</a><a class="btn" href="#methodology/how-alias">How it works</a><a class="btn" href="/docs#routes" target="_blank" rel="noopener">Read the docs</a></div></div>`;
    }
    function aliasNames() {
        const routes = (ROUTING && ROUTING.routes) || {}, order = Object.keys((DATA && DATA.config.aliases) || {});
        return [...order.filter((a) => routes[a]), ...Object.keys(routes).filter((a) => !order.includes(a))];
    }
    function aliasCfg(name) {
        const r = ROUTING.routes[name] || {}, stored = (ROUTING.config || {})[name] || {}, d = ROUTING.defaults || {}, lim = (ROUTING.limits || {}).fallbacks;
        const fb = stored.fallbacks ?? d.fallbacks ?? 2;
        return { mode: r.mode || "auto", pinned: r.pinned || null, fallbacks: lim == null ? fb : Math.min(fb, lim) };
    }
    function aliasRow(name) {
        const r = ROUTING.routes[name], cfg = aliasCfg(name), ro = aaRO(), gated = !can("routing_controls");
        const m = r.model && byId[r.model], low = m && m._wcand;
        const scoreOf = r.score_of || {}, top = r.top_pick, held = cfg.mode === "pinned" && top && r.model && top !== r.model;
        const gain = held && scoreOf[top] != null && scoreOf[r.model] != null ? scoreOf[top] - scoreOf[r.model] : null;
        const model = r.model ? `<div class="aa-model"><b data-model="${esc(r.model)}" tabindex="0" role="button" title="${esc(r.model)} (click for details)">${esc(modelLabel(r.model))}</b>${cfg.mode === "pinned" ? ` <span class="badge lock">Pinned</span>` : ""}${m ? dealTag(m, true) : ""}</div>
                <div class="aa-meta">${low ? `${usdM(m._wcost)} · via ${esc(low.provider.replace(/ \(.*\)$/, ""))}` : ""}${r.fit != null ? ` · fit ${num1(r.fit)}` : ""} · since ${esc(relTime(r.since))}</div>
                <div class="aa-why">${esc(r.reason || "")}</div>${held ? `<div class="aa-held">${icon("info")}<span>Best fit model: <b data-model="${esc(top)}" role="button" tabindex="0">${esc(modelLabel(top))}</b>${gain != null ? ` (${gain >= 0 ? "+" : ""}${num1(gain)} best-fit score)` : ""}. Pinned instead.</span></div>` : ""}`
            : `<div class="aa-why">${esc(r.reason || "No eligible model")}</div>`;
        const fbs = (r.fallbacks || []).length ? `<ol class="aa-fb">${r.fallbacks.map((f) => `<li><span data-model="${esc(f)}" role="button" tabindex="0" title="${esc(f)}">${esc(modelLabel(f))}</span></li>`).join("")}</ol>` : `<span class="muted">None</span>`;
        const lim = (ROUTING.limits || {}).fallbacks, maxFb = lim == null ? 5 : Math.min(5, lim);
        const lock = gated ? ` title="Pinning is a Pro feature" data-upgrade="routing_controls"` : "";
        const dis = (x) => (ro || x ? "disabled" : "");
        const ctl = `<div class="aa-ctl">
            <div class="seg" role="radiogroup" aria-label="${esc(name)}: follow the best fit model or pin one">${[["auto", "Follow best fit"], ["pinned", "Pin"]].map(([v, l]) => `<label class="tab ${cfg.mode === v ? "active" : ""}"${v === "pinned" ? lock : ""}><input type="radio" class="sr-only" name="aa-${esc(envName(name))}" value="${v}" data-aamode="${esc(name)}" ${cfg.mode === v ? "checked" : ""} ${dis(v === "pinned" && gated)}>${l}${v === "pinned" && gated ? icon("lock") : ""}</label>`).join("")}</div>
            <div class="aa-ctl-row">${cfg.mode === "pinned" ? `<label class="aa-f"><span>Model</span><input type="text" list="modelList" data-aapin="${esc(name)}" value="${esc(cfg.pinned || "")}" placeholder="vendor/model" ${dis(gated)}></label>` : ""}
            <label class="aa-f"><span>Fallbacks</span><select data-aafb="${esc(name)}" ${dis(false)} aria-label="${esc(name)}: number of fallbacks">${Array.from({ length: maxFb + 1 }, (_, i) => `<option value="${i}" ${cfg.fallbacks === i ? "selected" : ""}>${i}</option>`).join("")}</select></label></div></div>`;
        return `<div class="aa-row" data-aarow="${esc(name)}">
            <div class="aa-name"><b>${esc(name)}</b><code title="The alias in the config file">${esc(envName(name))}</code><a class="aa-edit" href="#modes" title="Edit ${esc(name)}'s criteria on Modes">${icon("sliders")}Criteria</a></div>
            <div>${model}</div><div>${fbs}</div>${ctl}</div>`;
    }
    function aliasesCard() {
        const names = aliasNames(), ro = aaRO();
        const note = isGuest() ? "" : ME.role === "viewer" ? `<div class="preview-note">${icon("lock")}<span>View only: ask an admin to change how aliases move.</span></div>`
            : !can("routing_controls") ? `<div class="preview-note">${icon("lock")}<span>Pinning is a Pro feature. Fallbacks are on every plan.</span><a data-upgrade="routing_controls">Upgrade</a></div>` : "";
        return `<div class="card set-card full" id="aliasRoutes"><div class="ms-head"><h2>${icon("route")}Your aliases</h2><span class="save-state" id="aaSave" aria-live="polite"></span></div>
            <p>One alias per <a href="#modes">mode</a>. Apps ask for the alias and get the mode's best fit model, the same model the Auto-Chooser uses as the mode's default, plus fallbacks for requests it can't serve. A mode's criteria live on Modes; pin a model here to override the best fit.</p>${note}
            <div class="aa-list${ro ? " is-ro" : ""}"><div class="aa-row aa-th"><span>Alias</span><span>Best fit model</span><span>Fallbacks, in order</span><span>Follow or pin</span></div>
            ${names.map(aliasRow).join("") || `<div class="list-empty">No aliases yet: <a href="#modes">add a mode</a>.</div>`}</div></div>`;
    }
    function subscribeCard() {
        const base = location.origin, first = aliasNames()[0] || "Default", key = cloud() ? "mf_live_…" : null;
        const auth = key ? ` \\\n  -H "Authorization: Bearer ${key}"` : "";
        const hook = (WS && WS.webhook) || {}, hookOn = !!hook.url;
        let host = ""; try { host = hookOn ? new URL(hook.url).host : ""; } catch (e) { host = hook.url; }
        const tile = (ic, title, how, body, foot) => `<div class="sub-tile"><div class="sub-h">${icon(ic)}<b>${title}</b><span class="pill muted">${how}</span></div>${body}${foot ? `<div class="sub-foot">${foot}</div>` : ""}</div>`;
        const snip = (id, text) => `<div class="code-wrap"><div class="code-snip" id="${id}" tabindex="0">${esc(text)}</div><button class="btn btn-sm" data-aacopy="${id}" aria-label="Copy">${icon("copy")}Copy</button></div>`;
        const hookFoot = !can("webhooks") ? `<a class="btn btn-sm" data-upgrade="webhooks">${icon("lock")}Webhooks come with Pro</a>`
            : hookOn ? `<span class="pill good">${icon("check")}Sending to ${esc(host)}</span> <a href="#settings/webhooks">Manage</a>` : `<a class="btn btn-sm" href="#settings/webhooks">${icon("plus")}Set up a webhook</a>`;
        return `<div class="card set-card full" id="aliasSubscribe"><h2>${icon("zap")}Subscribe</h2>
            <p>Use an alias where you would put a model ID, then choose how your apps hear about a change. ${key ? `Requests need an API key with the <code>read</code> scope: <a href="#settings/api">create one in Settings → API keys</a>.` : "This instance needs no key."}</p>
            <div class="sub-grid">
            ${tile("zap", "Webhook", "push", `<p>We POST a signed <code>route.changed</code> event the moment an alias's model moves, with the old and new model.</p>`, hookFoot)}
            ${tile("download", "Config file", "poll", `<p>Every alias and its fallbacks in one file, as dotenv or JSON. The ETag makes polling cheap.</p>${snip("aaEnv", `curl -s "${base}/v1/aliases/config?format=env"${auth}`)}`,
                `<a class="btn btn-sm" href="/v1/aliases/config?format=env" download="lom-aliases.env">${icon("download")}.env</a> <a class="btn btn-sm" href="/v1/aliases/config" download="lom-aliases.json">${icon("download")}JSON</a>`)}
            ${tile("route", "REST", "pull", `<p>One alias: its model, fallbacks and why. Add <code>?tools=1</code> or <code>?context=N</code> to skip models that can't serve the request.</p>${snip("aaRest", `curl -s "${base}/v1/routes/${encodeURIComponent(first)}"${auth}`)}`)}
            ${tile("layers", "MCP", "agents", `<p>Agents read aliases as tools: <code>list_aliases</code>, <code>get_alias_model</code> and <code>get_alias_config</code>, on the hosted endpoint <code>${esc(base)}/mcp</code> or the stdio bridge.</p>`,
                `<a class="btn btn-sm" href="/downloads/lom_mcp.py" download>${icon("download")}lom_mcp.py</a> <a href="/docs#mcp" target="_blank" rel="noopener">MCP docs</a>`)}
            </div></div>`;
    }
    function historyCard() {
        const H = ALIAS_HIST || { history: [], days: null }, names = aliasNames();
        const rows = H.history.filter((h) => (aliasHistAll || h.kind === "route") && (!aliasHistMode || h.alias === aliasHistMode)).slice(0, 200);
        const opt = (v, l) => `<option value="${esc(v)}" ${aliasHistMode === v ? "selected" : ""}>${esc(l)}</option>`;
        const ctl = `<div class="view-actions"><select id="aaHistMode" aria-label="Alias">${opt("", "All aliases")}${names.map((n) => opt(n, n)).join("")}</select>
            <label class="check"><input type="checkbox" id="aaHistAll" ${aliasHistAll ? "checked" : ""}> Include #1 fit changes</label></div>`;
        const list = rows.map((h) => `<div class="list-row aa-hrow"><span class="meta" title="${esc(new Date(h.at * 1000).toLocaleString())}">${esc(relTime(h.at))}</span><b>${esc(h.alias)}</b>
            <span class="aa-move"><span data-model="${esc(h.from_model || "")}" role="button" tabindex="0">${esc(modelLabel(h.from_model))}</span> → <b data-model="${esc(h.to_model || "")}" role="button" tabindex="0">${esc(modelLabel(h.to_model))}</b></span>
            ${h.kind === "route" ? `<span class="pill good" title="The model the alias serves changed: subscribers were told">Switched</span>` : `<span class="pill muted" title="The mode's best fit model changed (a pinned alias stays on its pin)">#1 fit</span>`}</div>`).join("");
        const empty = H.history.length ? "No changes match these filters." : "No switches yet. They appear here when new market data or your criteria change a mode's best fit model.";
        return `<div class="card set-card full" id="aliasHistory"><div class="ms-head"><h2>${icon("history")}History</h2>${ctl}</div>
            <p>Every time the model an alias serves changed${H.days ? `, over the last ${H.days} days` : ""}. With <b>#1 fit changes</b>, also every time a mode's best fit model changed, including while its alias was pinned.</p>
            <div class="list">${list || `<div class="list-empty">${empty}</div>`}</div></div>`;
    }
    async function renderAutoAlias(sub) {
        const box = $("autoAliasBody");
        if (!box || P.view !== "auto-alias") return;
        if (isGuest()) { box.innerHTML = aliasPitch(); return; }
        if (!DATA) return;  // names and prices come from the market data; loadData renders this again once it is in
        let r, h;
        try { [r, h] = await Promise.all([getJSON("/api/routing"), getJSON("/api/workspace/history").catch(() => null)]); }
        catch (e) { box.innerHTML = `<div class="pick-empty">Could not load your aliases (${esc(e.message)}).</div>`; return; }
        if (P.view !== "auto-alias") return;
        ROUTING = r; ALIAS_HIST = h;
        box.innerHTML = aliasesCard() + subscribeCard() + historyCard();
        if (sub === "history") requestAnimationFrame(() => { const el = $("aliasHistory"); if (el) el.scrollIntoView({ block: "start" }); });
    }
    function aaSaveState(kind, text) { const el = $("aaSave"); if (el) { el.className = "save-state " + kind; el.textContent = text; } }
    async function saveAliasRoute(name, patch) {
        if (aaRO()) return;
        const body = { ...aliasCfg(name), ...patch };
        if (body.mode !== "pinned") body.pinned = null;
        aaSaveState("saving", "Saving…");
        try {
            const out = await api("PUT", "/api/routing/routes/" + encodeURIComponent(name), body);
            ROUTING = out; lastOwnSave = Date.now();
            const row = document.querySelector(`#autoAliasBody [data-aarow="${CSS.escape(name)}"]`);
            if (row) row.outerHTML = aliasRow(name);
            aaSaveState("saved", "Saved " + new Date().toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }));
            try { knownVersion = (await getJSON("/api/workspace/version")).version; } catch (e) { /* the watcher catches up */ }
            loadModes().then(refreshModeMarks);  // a pin changes the model the mode's alias and Auto-Chooser default use
            getJSON("/api/workspace/history").then((h) => { ALIAS_HIST = h; const c = $("aliasHistory"); if (c) c.outerHTML = historyCard(); }).catch(() => {});
        } catch (e) {
            aaSaveState("error", "Not saved");
            apiFail(e);
            const row = document.querySelector(`#autoAliasBody [data-aarow="${CSS.escape(name)}"]`);
            if (row) row.outerHTML = aliasRow(name);
        }
    }
    function bindAutoAlias() {
        const box = $("autoAliasBody");
        box.addEventListener("change", (e) => {
            const t = e.target;
            if (t.dataset.aamode) {
                const name = t.dataset.aamode, r = ROUTING.routes[name] || {};
                // pinning starts from the model the alias uses now
                saveAliasRoute(name, t.value === "pinned" ? { mode: "pinned", pinned: aliasCfg(name).pinned || r.model } : { mode: "auto" });
            } else if (t.dataset.aapin) {
                const v = t.value.trim();
                if (!v.includes("/")) { toast("Pin a model id like vendor/model"); t.value = aliasCfg(t.dataset.aapin).pinned || ""; return; }
                saveAliasRoute(t.dataset.aapin, { mode: "pinned", pinned: v });
            } else if (t.dataset.aafb) saveAliasRoute(t.dataset.aafb, { fallbacks: Number(t.value) });
            else if (t.id === "aaHistMode") { aliasHistMode = t.value; $("aliasHistory").outerHTML = historyCard(); }
            else if (t.id === "aaHistAll") { aliasHistAll = t.checked; $("aliasHistory").outerHTML = historyCard(); }
        });
        box.addEventListener("click", (e) => {
            const b = e.target.closest("[data-aacopy]");
            if (!b) return;
            const el = $(b.dataset.aacopy);
            navigator.clipboard.writeText(el.textContent).then(() => toast("Copied"), () => toast("Select the command and copy it"));
        });
    }

    // ── deals view ───────────────────────────────────────────────────────────────────
    let DEALS = null, dealFilter = "all";
    const KIND_PILL = { promo: "good", price_cut: "warn", offer: "grad" };
    const nameOf = (id) => (byId[id] ? shortName(byId[id]) : bareName(id));
    // A pick's deal tag: how much the deal behind its lowest price undercuts the model's lowest price without deals.
    // ws: price on the workspace's basis (modes, Auto-Alias), else on the viewed one (League views).
    function dealTag(m, ws = false) {
        const c = m && (ws ? m._wcand : m._cand), cost = m && (ws ? m._wcost : m._cost);
        if (!c || !c.deal || c.reg_in == null) return "";
        const b = ws ? workspaceBlend() : blendObj(), regular = (x) => (x.reg_in != null && x.in ? { ...x, in: x.reg_in, out: x.reg_out, cr: x.cr == null ? null : x.cr * x.reg_in / x.in } : x);
        const reg = Math.min(...CHANNELS.flatMap((ch) => (m.cost.channels[ch] || []).map((x) => blendPrice(regular(x), b))));
        const pct = reg > 0 ? Math.round(100 * (1 - cost / reg)) : 0;
        return pct > 0 ? `<span class="tag deal" title="${esc(`${c.deal.kind.replace("_", " ")} via ${c.provider}: ${pct}% below its best price without deals (${usd(reg)}/M). See Deals.`)}">−${pct}%</span>` : "";
    }
    function dealDates(d) {
        const out = [];
        if (d.first_seen) out.push((d.kind === "price_cut" ? "cut " : "since ") + relTime(d.since_ts));
        if (d.ends) out.push("ends " + esc(d.ends));
        return out.join(" · ") || "—";
    }
    async function renderDeals() {
        const box = $("dealsBody");
        if (!box || P.view !== "deals" || !DATA) return;  // loadData renders it once the market data is in
        try { DEALS = await getJSON("/api/deals"); } catch (e) { box.innerHTML = `<div class="pick-empty">Could not load deals (${esc(e.message)}).</div>`; return; }
        const D = DEALS, all = D.deals, best = all.filter((d) => d.best_price), changing = all.filter((d) => d.affects.length);
        const stat = (label, n, sub) => `<div class="meter"><span class="lbl">${esc(label)}</span><b>${n} <small>${esc(sub)}</small></b></div>`;
        const provs = new Set(all.map((d) => d.via));
        const stats = `<div class="meters deal-stats">${stat("Deals on offer", all.length, `across ${provs.size} provider${provs.size === 1 ? "" : "s"}`)}${stat("Lower a model's best price", best.length, "the cheapest way to buy it")}${stat("Change your modes' fits", changing.length, `in ${Object.keys(D.aliases).length} mode${Object.keys(D.aliases).length === 1 ? "" : "s"}`)}</div>`;
        const aliasRows = Object.entries(D.aliases).map(([alias, x]) => {
            const now = x.shortlist, reg = x.shortlist_regular;
            const li = (id, cls, extra) => `<li class="${cls}"><span data-model="${esc(id)}" style="cursor:pointer">${esc(nameOf(id))}</span>${extra || ""}</li>`;
            const withD = now.map((id) => { const dr = x.driven[id]; return li(id, dr ? "gain" : "", dr ? ` <span class="tag deal">−${Math.round(dr.deal.pct)}% via ${esc(dr.deal.provider)}</span>` : ""); }).join("");
            const without = reg.map((id) => li(id, now.includes(id) ? "" : "lost")).join("");
            return `<div class="deal-alias"><div><div class="alias-name">${esc(alias)}</div>${x.top !== x.top_regular ? `<span class="pill good">New #1</span>` : ""}</div>
                <div><span class="lbl">With deals (live)</span><ol>${withD || "<li class=\"muted\">no eligible model</li>"}</ol></div>
                <div><span class="lbl">At regular prices</span><ol>${without || "<li class=\"muted\">no eligible model</li>"}</ol></div></div>`;
        }).join("");
        const aliasCard = `<div class="card set-card full"><h2>${icon("target")}Modes changed by deals</h2>
            ${aliasRows ? `<p>Each mode's top three fits at today's deal prices, next to what they would be at regular prices. Auto-Alias follows the live best fit and moves back when a deal ends.</p>${aliasRows}`
                : `<p class="muted" style="margin:0">No deal changes any of your modes right now: none brings a better model under a mode's price limit or ahead of an equal fit.</p>`}</div>`;
        const rows = (dealFilter === "picks" ? changing : dealFilter === "best" ? best : all);
        const kindPill = (d) => `<span class="pill ${KIND_PILL[d.kind] || "muted"}" title="${esc(d.kind === "promo" ? `Published by ${d.source}: the provider lists the regular and the discounted price` : d.kind === "price_cut" ? `Price fell from a price that held for ${(DATA.config.deals || {}).price_cut_min_days || 7}+ days` : (d.title || "Announced offer"))}">${esc(d.kind_label)}</span>`;
        const table = rows.length ? `<div class="table-wrapper card"><table class="plain deals-table"><tr><th>Model</th><th>Offer</th><th class="num">Price $/M</th><th class="num">Off</th><th>Model's best price</th><th>Your picks</th><th>When</th></tr>
            ${rows.map((d) => `<tr class="${d.best_price ? "" : "dim"}">
                <td><span class="pick-name" data-model="${esc(d.model)}" style="cursor:pointer" title="${esc(d.model)}">${esc(nameOf(d.model))}</span>${d.new ? '<span class="tag deal">new</span>' : ""}<span class="ch">${esc(d.vendor)}</span></td>
                <td>${kindPill(d)} <span class="muted" style="font-size:.82rem">${esc(d.provider)}${providerLabel(d.via) !== d.provider ? " · " + esc(providerLabel(d.via)) : ""}</span>${d.title ? `<div class="muted" style="font-size:.78rem">${d.url ? `<a href="${esc(d.url)}" target="_blank" rel="noopener">${esc(d.title)}</a>` : esc(d.title)}</div>` : ""}</td>
                <td class="num"><span class="was">${usd(d.reg_blended)}</span><b>${usd(d.blended)}</b></td>
                <td class="num off">−${Math.round(d.pct)}%</td>
                <td>${d.best_price ? (d.model_saving_pct > 0 ? `<span class="off">−${Math.round(d.model_saving_pct)}%</span> <span class="muted" style="font-size:.8rem">vs. its next cheapest offer</span>` : `<span class="muted" style="font-size:.82rem">cheapest, ties another offer</span>`) : `<span class="muted" style="font-size:.82rem">still cheaper elsewhere</span>`}</td>
                <td class="affects">${d.affects.map((a) => `<span class="pill good" title="${esc(a.rank_regular ? `#${a.rank_regular} at regular prices` : "not in the top three at regular prices")}">${esc(a.alias)} #${a.rank}${a.rank_regular ? ` (was #${a.rank_regular})` : " (new)"}</span>`).join("") || '<span class="muted">—</span>'}</td>
                <td class="muted" style="font-size:.8rem;white-space:nowrap">${dealDates(d)}</td></tr>`).join("")}</table></div>`
            : `<div class="list-empty card">${all.length ? "No deals match this filter." : "No promotions or price cuts on your approved providers right now. This page fills in on its own as soon as one appears."}</div>`;
        const seg = `<div class="toolbar card"><div class="toolbar-row"><div class="seg">${[["all", `All (${all.length})`], ["best", `Best prices (${best.length})`], ["picks", `Changing picks (${changing.length})`]].map(([k, l]) => `<button class="tab ${dealFilter === k ? "active" : ""}" data-dealfilter="${k}">${l}</button>`).join("")}</div>
            <div class="toolbar-grow"></div><span class="muted" style="font-size:.8rem">Approved providers: ${esc(approvedText())} · cost basis ${esc(BLEND_LABEL[`${D.cost_basis.input}:${D.cost_basis.output}`] || "blended")}</span></div></div>`;
        box.innerHTML = stats + aliasCard + `<h2 class="section-title">Every deal</h2>` + seg + table;
    }
    function bindDeals() {
        $("dealsBody").addEventListener("click", (e) => {
            const t = e.target.closest("[data-dealfilter]");
            if (!t) return;
            dealFilter = t.dataset.dealfilter;
            renderDeals();
        });
    }

    function bind() {
        // keyboard access for clickable non-buttons (sortable headers, model rows, cards): Enter or Space activates them
        document.addEventListener("keydown", (e) => {
            if ((e.key !== "Enter" && e.key !== " ") || e.target.matches("button, a, input, select, textarea, summary")) return;
            const t = e.target.closest('[tabindex="0"][data-sort], [tabindex="0"][data-model], [tabindex="0"][data-fit]');
            if (t && t === e.target) { e.preventDefault(); t.click(); }
        });
        document.addEventListener("click", (e) => {
            if (e.target.closest("[data-share-view]")) { shareView(); return; }
            const t = e.target.closest("[data-dim],[data-lab],[data-model],[data-view],[data-sort],[data-capreset],[data-fit],[data-fitmode],[data-fitrows],[data-mine],[data-wreset],[data-wcat],[data-gloss],[data-tune],[data-remove],[data-addalias],[data-upgrade],[data-checkout],[data-close-dialog],#copyKey");
            if (!t) return;
            if (t.id === "copyKey") { navigator.clipboard.writeText($("newKey").textContent).then(() => toast("Copied")); return; }
            if (t.dataset.closeDialog !== undefined) return closeDialog();
            if (t.dataset.upgrade !== undefined) { closeDialog(); return openUpgrade(t.dataset.upgrade || null); }
            if (t.dataset.checkout) return checkout(t.dataset.checkout);
            if (t.dataset.addalias !== undefined) return openAddAlias();
            if (t.dataset.remove) return removeAlias(t.dataset.remove);
            if (t.dataset.tune) {
                const name = t.dataset.tune, panel = aliasCardEl(name).querySelector("[data-wdetails]");
                P.wOpen[name] = panel.hidden; panel.hidden = !panel.hidden; t.setAttribute("aria-expanded", String(!panel.hidden)); savePrefs();
                return;
            }
            if (t.dataset.wcat) {
                const key = t.dataset.wcat, open = t.getAttribute("aria-expanded") !== "true", box = t.closest(".w-dim").querySelector("[data-wmets]");
                const n = box ? box.children.length : 0, noun = `${n} benchmark${n === 1 ? "" : "s"}`;
                if (box) box.hidden = !open;
                t.setAttribute("aria-expanded", String(open));
                t.title = `${open ? "Hide" : "Show"} ${noun}`;
                t.setAttribute("aria-label", t.getAttribute("aria-label").replace(/: (show|hide) .*$/, `: ${open ? "hide" : "show"} ${noun}`));
                P.wCatOpen[key] = open; savePrefs();
            }
            else if (t.dataset.dim) { P.dim = t.dataset.dim; savePrefs(); rerenderViews(); }
            else if (t.dataset.lab) { const g = t.dataset.lab, i = P.labsOff.indexOf(g); if (i >= 0) P.labsOff.splice(i, 1); else P.labsOff.push(g); savePrefs(); renderControls(); renderCharts(); renderTable(); }
            else if (t.dataset.view) { P.dim = "alias:" + t.dataset.view; P.grid = false; savePrefs(); renderControls(); renderAliases(); renderTable(); chartsStale = true; location.hash = "#matrix"; if (currentView() === "matrix") renderCharts(); }
            else if (t.dataset.capreset) { delete P.capOverride[t.dataset.capreset]; scheduleSave(); refreshAlias(t.dataset.capreset); renderCharts(); }
            else if (t.dataset.floorreset) { delete P.floorOverride[t.dataset.floorreset]; scheduleSave(); refreshAlias(t.dataset.floorreset); renderCharts(); }
            else if (t.dataset.wreset) resetWeights(t.dataset.wreset);
            else if (t.dataset.gloss) { if (P.view !== "methodology") location.hash = "#methodology"; setTimeout(() => goGlossary(t.dataset.gloss), 60); }
            else if (t.dataset.fitmode) { fitState.mode = t.dataset.fitmode; renderFit(); }
            else if (t.dataset.fitrows) { fitState.rows = Number(t.dataset.fitrows); renderFit(); }
            else if (t.dataset.fit) openFit(t.dataset.fit, t.dataset.fitmodel || null);
            else if (t.dataset.mine !== undefined) { P.mineOnly = t.dataset.mine === "1"; savePrefs(); renderControls(); renderCharts(); renderMineNote(); }
            else if (t.dataset.sort !== undefined && t.closest("#tableHead")) {
                const k = t.dataset.sort; if (!k) return;
                P.sort = P.sort.key === k ? { key: k, dir: -P.sort.dir } : { key: k, dir: k === "score" || k.startsWith("cat:") ? -1 : 1 };
                savePrefs(); renderTable();
            } else if (t.dataset.model) { if (!$("fitModal").hidden) closeFit(); select(t.dataset.model); }
        });
        $("aliasGrid").addEventListener("input", (e) => {
            const t = e.target;
            if (chInput(e)) return;
            if (t.dataset.wdim || t.dataset.wmet) return onWeightInput(t);
            if (!t.dataset.capslider) return;
            lastSliderInput = Date.now();
            const name = t.dataset.capslider, cap = posToCap(Number(t.value));
            P.capOverride[name] = cap === null ? "none" : cap;
            scheduleSave(); refreshAlias(name, { skipSlider: true }); redrawChartsSoon();
        });
        $("aliasGrid").addEventListener("click", chClick);
        bindTri($("aliasGrid"));
        $("aliasGrid").addEventListener("keydown", chKey);
        $("aliasGrid").addEventListener("change", (e) => {
            const t = e.target;
            if (chChange(e)) return;
            if (t.dataset.cap) {
                const name = t.dataset.cap, v = t.value.trim(), n = Number(v);
                if (v === "") P.capOverride[name] = "none";
                else if (Number.isFinite(n) && n >= 0) P.capOverride[name] = n;
                scheduleSave(); refreshAlias(name); t.value = effectiveCap(name) ?? ""; renderCharts();
            } else if (t.dataset.floor) {
                const name = t.dataset.floor, v = t.value.trim(), n = Number(v);
                if (v === "" || n === 0) P.floorOverride[name] = "none";
                else if (Number.isFinite(n) && n > 0) P.floorOverride[name] = n;
                scheduleSave(); refreshAlias(name); t.value = effectiveFloor(name) ?? ""; renderCharts();
            } else if (t.dataset.current) setCurrent(t.dataset.current, t.value.trim());
        });
        const on = (id, ev, fn) => $(id).addEventListener(ev, fn);
        document.querySelectorAll(".blend-select").forEach((el) => el.addEventListener("change", (e) => { P.blend = e.target.value; savePrefs(); prepare(); rerenderViews(); }));
        on("fadeSelect", "change", (e) => { P.fade = Number(e.target.value); savePrefs(); renderCharts(); renderTable(); });
        on("hideSelect", "change", (e) => { P.hide = Number(e.target.value); savePrefs(); renderCharts(); renderTable(); });
        on("searchBox", "input", (e) => { P.q = e.target.value.trim(); savePrefs(); renderCharts(); renderTable(); });
        on("minScore", "input", (e) => { P.minScore = clamp(Number(e.target.value) || 0, 0, 100); savePrefs(); renderTable(); });
        for (const [id, key, charts_] of [["optFrontier", "frontier", true], ["optCaps", "caps", true], ["optGrid", "grid", true],
            ["fEfficient", "fEfficient"], ["fFree", "fFree"], ["fTools", "fTools"], ["fConfident", "fConfident"]]) {
            on(id, "change", (e) => { P[key] = e.target.checked; savePrefs(); if (charts_) renderCharts(); renderTable(); });
        }
        on("filtersBtn", "click", () => { const p = $("filtersPanel"); p.hidden = !p.hidden; $("filtersBtn").setAttribute("aria-expanded", String(!p.hidden)); });
        on("showAll", "click", () => { showAllRows = true; renderTable(); });
        on("downloadCsv", "click", downloadCSV);
        on("addAliasBtn", "click", openAddAlias);
        on("upgradeBtn", "click", () => openUpgrade(null));
        on("refreshBtn", "click", async () => {
            $("refreshBtn").disabled = true;
            try { await api("POST", "/api/refresh"); toast("Refresh started"); schedulePoll(500); }
            catch (e) { toast("Could not start refresh"); $("refreshBtn").disabled = false; }
        });
        on("logoutBtn", "click", async () => { try { await api("POST", "/api/auth/logout"); } finally { location.href = "/"; } });
        const pop = (btn, el) => {
            on(btn, "click", (e) => { e.stopPropagation(); const open = $(el).hidden; document.querySelectorAll(".menu-pop,.sources-pop").forEach((x) => { x.hidden = true; }); $("wsName").setAttribute("aria-expanded", "false"); $(el).hidden = !open; $(btn).setAttribute("aria-expanded", String(open)); });
        };
        pop("avatarBtn", "menuPop"); pop("statusPill", "sourcesPop");
        on("wsName", "click", (e) => { e.stopPropagation(); $("menuPop").hidden = true; $("sourcesPop").hidden = true; openWsMenu(); });
        $("wsPop").addEventListener("click", async (e) => {
            const pick = e.target.closest("[data-ws-pick]");
            if (pick && !pick.classList.contains("cur")) {
                try { await api("POST", "/api/workspaces/switch", { id: pick.dataset.wsPick }); location.hash = "#modes"; location.reload(); } catch (err) { apiFail(err); }
            }
            if (e.target.closest("a,[data-ws-pick]")) { $("wsPop").hidden = true; $("wsName").setAttribute("aria-expanded", "false"); }
        });
        on("verifyResend", "click", async () => {
            try { await api("POST", "/api/auth/verify/resend"); toast("Confirmation link sent to " + ME.user.email); } catch (err) { apiFail(err); }
        });
        document.addEventListener("click", (e) => {
            if (!e.target.closest(".menu-pop,.sources-pop")) { $("menuPop").hidden = true; $("sourcesPop").hidden = true; $("wsPop").hidden = true; $("wsName").setAttribute("aria-expanded", "false"); }
        });
        $("menuPop").addEventListener("click", (e) => { if (e.target.closest("a")) $("menuPop").hidden = true; });
        on("drawerScrim", "click", closeDetail);
        on("fitClose", "click", closeFit);
        on("fitModal", "click", (e) => { if (e.target === $("fitModal")) closeFit(); });
        on("dialog", "click", (e) => { if (e.target === $("dialog")) closeDialog(); });
        document.addEventListener("keydown", (e) => {
            if (e.key !== "Escape") return;
            if (!$("dialog").hidden) closeDialog(); else if (!$("fitModal").hidden) closeFit(); else if (!$("detailPanel").hidden) closeDetail();
        });
        document.addEventListener("themechange", () => { if (DATA) { chartsStale = true; renderCharts(); } if (P.view === "chooser-report") drawReportChart(REPORT); });
        window.addEventListener("hashchange", route);
        bindSettings(); bindChooser(); bindAutoAlias(); bindDeals();
    }

    function init() {
        const ann = window.chartjsPluginAnnotation || window["chartjs-plugin-annotation"];
        if (ann) Chart.register(ann);
        Chart.register(aliasLabelPlugin);
        Chart.defaults.font.family = getComputedStyle(document.body).fontFamily;
        if (/[?&]debug\b/.test(location.search)) window.__lb = { computeFit, aliasWeights, getData: () => DATA };  // console/test handle
        // pending edits are flushed when the tab is hidden or closed (keepalive lets the request outlive the page)
        const flush = () => { if (dirty) saveNow(true); if (chPending.size) chSaveNow(true); };
        window.addEventListener("pagehide", flush);
        document.addEventListener("visibilitychange", () => { if (document.visibilityState === "hidden") flush(); });
        // remember a slider drag in progress so a background refresh never swaps the page under it
        document.addEventListener("pointerdown", (e) => { if (e.target.matches && e.target.matches('input[type="range"]')) pointerDown = true; });
        for (const ev of ["pointerup", "pointercancel"]) window.addEventListener(ev, () => { pointerDown = false; });
        const qs = new URLSearchParams(location.search);
        if (qs.get("upgraded")) setTimeout(() => toast(`Welcome to ${qs.get("upgraded")[0].toUpperCase() + qs.get("upgraded").slice(1)}! Every feature is unlocked.`), 600);
        if (qs.get("welcome")) setTimeout(() => toast(ME.role === "viewer" ? `Welcome to ${ME.workspace.name}. You have view-only access.` : ME.workspaces > 1 || ME.role !== "owner" ? `Welcome to ${ME.workspace.name}.` : "Your workspace is ready. Tune a mode or add your own."), 600);
        if (qs.toString()) history.replaceState(null, "", location.pathname + location.hash);
        bind(); route(); poll();
    }
    document.addEventListener("DOMContentLoaded", init);
})();
