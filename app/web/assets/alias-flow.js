// "How Auto-Alias works": an animated, six-step explainer of how a mode's default model is kept current and published.
// Registers with the shared engine in assets/chooser-flow.js (load this after it) and mounts into every
// [data-alias-flow] element (app Methodology, the Auto-Alias page). Same behaviour as the Auto-Chooser flow: it plays
// only while on screen, and with prefers-reduced-motion each step shows its finished state.
// The example is illustrative (fictional models, plausible prices), the same cast as the Auto-Chooser flow.
(function () {
    "use strict";
    const F = window.ChooserFlow;
    if (!F || !F.register) return;
    const icon = F.icon;
    const code = (lines) => lines.map((l) => `<span class="cf-ln">${l}</span>`).join("");

    // ── the example: the Coding mode's default model moves from Atlas Pro to a new, cheaper, better Quill Coder 2 ──
    const THRESHOLD = 1.0, GAIN = 2.6, GAUGE_MAX = 4;          // fit points
    const RANKED = [                                           // order before the refresh, then by fit
        { name: "Atlas Pro", tag: "today", cls: "cur", fit: 86.0, price: "$2.40" },
        { name: "Kestrel 70B", fit: 81.2, price: "$0.60" },
        { name: "Quill Coder 2", tag: "new", cls: "new", fit: 88.6, price: "$1.20" },
        { name: "Nimbus Flash", fit: 74.5, price: "$0.30" },
    ];
    const CUTS = [["Over $3.00 / M", 247], ["No tool calls", 29], ["Under 128k context", 15]];

    const STEPS = [
        { title: "You define a mode", dur: 6600, scene: sceneMode,
          text: "A mode holds your criteria: a benchmark mix, a price limit and must-haves like tool calls. Your apps use the mode's name, never a model ID." },
        { title: "The market moves", dur: 6800, scene: sceneMarket,
          text: "Every refresh pulls live prices from the providers you approve and scores from nine evaluators. A new model or a price cut can change the answer." },
        { title: "It ranks every model", dur: 8000, scene: sceneRank,
          text: "Models over the price limit or missing a must-have drop out. The rest get a fit score: every benchmark weighted by your mix." },
        { title: "Hold or switch", dur: 7600, scene: sceneHold,
          text: "The default model is sticky: it moves only when the top pick beats it by more than your switch threshold, so noise never churns your apps." },
        { title: "It publishes the change", dur: 7400, scene: scenePublish,
          text: "The new default goes live with ordered fallbacks, lands in your history and reaches your webhook as a signed route.changed event." },
        { title: "Your apps follow", dur: 7600, scene: sceneFollow,
          text: "Apps subscribe by webhook, config file, REST or MCP, and call the provider with their own keys. League of Models never sees the traffic." },
    ];

    function sceneMode(el, T) {
        const mix = [["Coding", 50, "#7c5cff"], ["Agentic", 30, "#5b8cff"], ["Reasoning", 20, "#22d3ee"]];
        el.innerHTML = `<div class="cf-s af-s-mode">
            <div class="cf-box cf-tri cf-a" data-k="mode"><div class="cf-box-h">${icon("target")}Mode · Coding</div>
                <div class="cf-tri-row cf-a" data-k="mix"><span>What matters</span><div><div class="cf-stack">${mix.map(([, , c]) => `<i style="background:${c}"></i>`).join("")}</div>
                    <div class="cf-legend">${mix.map(([n, p, c]) => `<span style="--c:${c}">${n} ${p}%</span>`).join("")}</div></div></div>
                <div class="cf-tri-row cf-a" data-k="cap"><span>Price limit</span><div class="cf-v"><span class="cf-chip">≤ $3.00 per M tokens</span></div></div>
                <div class="cf-tri-row cf-a" data-k="needs"><span>Must have</span><div class="cf-v"><span class="cf-chip ok">${icon("check")}Tool calls</span><span class="cf-chip ok">${icon("check")}128k context</span></div></div></div>
            <div class="af-side">
                <div class="cf-code cf-a" data-k="env"><div class="cf-code-h"><b>.env</b> · from Auto-Alias</div><pre>${code([
                    `<span class="c"># your app reads the alias, not a model ID</span>`,
                    `<span class="k">LOM_ALIAS_CODING</span>=<span class="s">atlas-pro</span>`,
                    `<span class="k">LOM_ALIAS_CODING_FALLBACKS</span>=<span class="s">kestrel-70b</span>`])}</pre></div>
                <div class="af-today cf-a" data-k="today"><span class="cf-lbl">Default model today</span><b>Atlas Pro</b><span>fit 86.0 · $2.40 / M · for 41 days</span></div></div></div>`;
        T.pipe("mode");
        T.at(0, () => T.on("mode"));
        T.at(500, () => { T.on("mix"); el.querySelectorAll(".cf-stack i").forEach((b, i) => { b.style.width = mix[i][1] + "%"; }); });
        T.at(1300, () => T.on("cap"));
        T.at(1900, () => T.on("needs"));
        T.at(2700, () => T.on("env"));
        T.lines(2900, el, 260);
        T.at(4100, () => T.on("today"));
    }

    function sceneMarket(el, T) {
        const feed = [
            ["OpenRouter", "prices for 474 models", ""],
            ["New model", "Quill Coder 2 is on sale", "hl"],
            ["Price cut", "Quill Coder 2 −20% via OpenRouter", "hl"],
            ["LiveBench", "368 new results", ""],
            ["LMArena", "11,320 rows", ""],
        ];
        el.innerHTML = `<div class="cf-s af-s-market">
            <div class="cf-box af-feed cf-a" data-k="feed"><div class="cf-box-h"><span class="cf-live"></span>Refresh · today 06:00 UTC</div>
                <div class="af-feed-rows">${feed.map(([src, what, cls], i) => `<div class="af-feed-row cf-a ${cls}" data-k="e${i}"><b>${src}</b><span>${what}</span></div>`).join("")}</div></div>
            <div class="af-stats">
                <div class="cf-box af-stat cf-a" data-k="s1"><span class="cf-num-big" data-k="n1">0</span><span>models priced and scored</span></div>
                <div class="cf-box af-stat cf-a" data-k="s2"><span class="cf-num-big" data-k="n2">0</span><span>benchmarks from 9 evaluators</span></div>
                <div class="cf-foot cf-a" data-k="foot">${icon("refresh")}Prices and scores refresh on their own, all day</div></div></div>`;
        T.pipe("feed");
        T.at(0, () => T.on("feed"));
        feed.forEach((f, i) => T.at(400 + i * 650, () => T.on("e" + i)));
        T.at(900, () => T.on("s1"));
        T.count(900, T.q("n1"), 0, 332, 1600, (v) => Math.round(v));
        T.at(1700, () => T.on("s2"));
        T.count(1700, T.q("n2"), 0, 40, 1400, (v) => Math.round(v));
        T.at(3600, () => T.pipe("feed"));
        T.at(4700, () => T.on("foot"));
        T.at(5100, () => T.pipe("think"));
    }

    function sceneRank(el, T) {
        const lo = 60, pos = (f) => Math.max(0, Math.min(100, ((f - lo) / (100 - lo)) * 100));
        const rows = RANKED.map((r, i) => `<div class="cf-tr af-tr cf-a" data-k="r${i}" style="transform:translateY(${i * 44}px)">
            <div class="cf-m">${r.name}${r.tag ? `<small class="${r.cls}" data-k="tag${i}">${r.tag}</small>` : `<small></small>`}</div>
            <div class="af-fit"><div class="cf-qbar"><i data-w="${pos(r.fit)}"></i></div></div>
            <div class="cf-cost">${r.price}</div>
            <div class="cf-score" data-k="f${i}">–</div></div>`).join("");
        el.innerHTML = `<div class="cf-s af-s-rank">
            <div class="af-cut cf-a" data-k="cut"><span class="af-cut-n"><b data-k="left">332</b> models</span>${CUTS.map(([l, n], i) => `<span class="cf-chip muted cf-a" data-k="c${i}">${l} <em>−${n}</em></span>`).join("")}</div>
            <div class="cf-table"><div class="cf-thead af-tr cf-a" data-k="th"><span>Top 4 of 41</span><span>Fit for Coding</span><span>$ / M</span><span style="text-align:right">Fit</span></div>
                <div class="cf-tbody">${rows}</div></div>
            <p class="cf-cap cf-a" data-k="capn">The fit is the mode's benchmark mix applied to each model's scores. Prices are the lowest from the providers you approve, deals included.</p></div>`;
        const tr = el.querySelectorAll(".cf-tbody .cf-tr");
        T.pipe("think");
        T.at(0, () => T.on("cut"));
        let left = 332;
        CUTS.forEach(([, n], i) => {
            const t = 400 + i * 700, from = left; left -= n;
            T.at(t, () => T.on("c" + i));
            T.count(t, T.q("left"), from, left, 500, (v) => Math.round(v));
        });
        T.at(2600, () => T.on("th"));
        tr.forEach((r, i) => T.at(2700 + i * 110, () => r.classList.add("on")));
        T.at(3300, () => el.querySelectorAll(".af-fit .cf-qbar i").forEach((b) => { b.style.width = b.dataset.w + "%"; }));
        RANKED.forEach((r, i) => T.count(3300, T.q("f" + i), 0, r.fit, 900, (v) => v.toFixed(1)));
        T.at(4900, () => {
            const order = RANKED.map((r, i) => [r.fit, i]).sort((a, b) => b[0] - a[0]);
            order.forEach(([, i], n) => { tr[i].style.transform = `translateY(${n * 44}px)`; });
            tr[order[0][1]].classList.add("best");
            const tag = T.q("tag" + order[0][1]);
            if (tag) { tag.textContent = "new #1"; tag.className = "top"; }
        });
        T.at(6000, () => T.on("capn"));
    }

    function sceneHold(el, T) {
        const at = (v) => (v / GAUGE_MAX) * 100;
        el.innerHTML = `<div class="cf-s cf-s-switch af-s-hold">
            <div class="cf-box cf-opt cf-a" data-k="cur"><h4><span class="cf-chip muted">Today</span>Atlas Pro</h4><ul>
                <li class="cf-a" data-k="c1">Fit for Coding<b>86.0</b></li><li class="cf-a" data-k="c2">Price<b>$2.40 / M</b></li></ul></div>
            <div class="cf-box cf-opt cf-a" data-k="new"><h4><span class="cf-chip">Top pick</span>Quill Coder 2</h4><ul>
                <li class="cf-a" data-k="n1">Fit for Coding<b>88.6</b></li><li class="cf-a hl" data-k="n2">Price, on a deal<b>$1.20 / M</b></li></ul></div>
            <div class="cf-verdict">
                <div class="cf-a" data-k="gauge"><div class="cf-gauge-l"><span>Fit gain over today's model</span><b data-k="gain">+0.0</b></div>
                    <div class="cf-gauge"><i data-k="fill"></i><span class="cf-tick" style="left:${at(THRESHOLD)}%"><span>switch threshold ${THRESHOLD.toFixed(1)}</span></span>
                        <span class="cf-tick faint cf-hide-sm" style="left:${at(0.4)}%"><span class="af-tick-l">+0.4 would hold</span></span></div></div>
                <div class="cf-stamp cf-a" data-k="stamp"><span class="cf-big">${icon("check")}Switch · Coding → Quill Coder 2</span><span class="cf-chip">Better and half the price</span></div></div></div>`;
        T.pipe("think");
        T.at(0, () => T.on("cur"));
        T.at(250, () => T.on("new"));
        T.at(700, () => T.on("c1")); T.at(1000, () => T.on("c2"));
        T.at(1400, () => T.on("n1")); T.at(1700, () => T.on("n2"));
        T.at(2400, () => T.on("gauge"));
        T.at(2700, () => { T.q("fill").style.width = at(GAIN) + "%"; });
        T.count(2700, T.q("gain"), 0, GAIN, 900, (v) => "+" + v.toFixed(1));
        T.at(4100, () => T.on("stamp"));
    }

    function scenePublish(el, T) {
        el.innerHTML = `<div class="cf-s af-s-pub">
            <div class="cf-code cf-a" data-k="route"><div class="cf-code-h"><b>GET</b> /v1/routes/coding</div><pre>${code([
                `{`,
                `  <span class="k">"alias"</span>: <span class="s">"coding"</span>,`,
                `  <span class="k">"model"</span>: <span class="s">"quill-coder-2"</span>,`,
                `  <span class="k">"fallbacks"</span>: [ <span class="s">"atlas-pro"</span>, <span class="s">"kestrel-70b"</span> ],`,
                `  <span class="k">"reason"</span>: <span class="s">"switched to the new top pick"</span>,`,
                `  <span class="k">"version"</span>: <span class="n">18</span>, <span class="k">"ttl_seconds"</span>: <span class="n">300</span>`,
                `}`])}</pre></div>
            <div class="cf-side">
                <div class="cf-box cf-log cf-a" data-k="hist"><div class="cf-box-h">${icon("history")}Auto-Alias history</div><div class="cf-log-rows">
                    <div class="cf-log-row new" data-k="row"><span>just now</span><b>Coding · Atlas Pro → Quill Coder 2</b><em>+2.6</em></div>
                    <div class="cf-log-row"><span>41 d</span><b>Coding · Kestrel 70B → Atlas Pro</b><em>+3.1</em></div>
                    <div class="cf-log-row"><span>2 mo</span><b>Chat · Nimbus Lite → Nimbus Flash</b><em>+1.8</em></div></div></div>
                <div class="af-hook cf-a" data-k="hook">${icon("zap")}<span><b>POST</b> your webhook · <code>route.changed</code> · signed</span><span class="cf-chip ok" data-k="ok">200</span></div></div></div>`;
        T.pipe("think");
        T.at(0, () => T.on("route"));
        T.lines(200, el.querySelector('[data-k="route"]'), 150);
        T.at(1500, () => T.pipe("publish"));
        T.at(2300, () => T.on("hist"));
        T.at(2800, () => T.on("row"));
        T.at(4200, () => T.q("row").classList.add("settled"));
        T.at(4300, () => T.on("hook"));
    }

    function sceneFollow(el, T) {
        const subs = [
            ["zap", "Webhook", "push", `<code>route.changed</code> → reload the alias`],
            ["download", "Config file", "poll", `<code>LOM_ALIAS_CODING=<span class="af-swap" data-k="envv">atlas-pro</span></code>`],
            ["route", "REST", "pull", `<code>GET /v1/routes/coding</code> · ETag`],
            ["layers", "MCP", "agents", `<code>get_alias_model("coding")</code>`],
        ];
        el.innerHTML = `<div class="cf-s af-s-follow">
            <div class="af-subs">${subs.map(([ic, name, how, line], i) => `<div class="cf-box af-sub cf-a" data-k="s${i}"><div class="af-sub-h">${icon(ic)}<b>${name}</b><span class="cf-chip muted">${how}</span></div><div class="af-sub-l">${line}</div></div>`).join("")}</div>
            <div class="cf-note cf-a" data-k="note">${icon("shield")}<span>Your app now calls <b>Quill Coder 2</b> with its own provider key. If a request needs something it can't do, it tries <b>Atlas Pro</b>, then <b>Kestrel 70B</b>.</span></div></div>`;
        T.pipe("publish");
        subs.forEach((s, i) => T.at(200 + i * 450, () => T.on("s" + i)));
        T.at(2600, () => { const v = T.q("envv"); v.textContent = "quill-coder-2"; v.classList.add("on"); });
        T.at(3400, () => T.pipe("live"));
        T.at(3800, () => T.on("note"));
    }

    F.register("alias", {
        selector: "[data-alias-flow]", label: "How Auto-Alias keeps a mode's default model current, step by step", steps: STEPS, cls: "af",
        nodes: [{ k: "market", icon: "chart", label: "Market data" }, { k: "alias", icon: "route", label: "Auto-Alias", hub: true }, { k: "apps", icon: "terminal", label: "Your apps" }],
        links: [{ k: "feed", tag: "every refresh" }, { k: "pub", tag: "default model" }],
        arc: null,
        states: {
            mode: { on: ["alias"] },
            feed: { on: ["market"], shoot: ["feed", "fwd"] },
            think: { busy: "alias" },
            publish: { on: ["alias", "apps"], shoot: ["pub", "fwd"] },
            live: { on: ["apps"] },
        },
    });
})();
