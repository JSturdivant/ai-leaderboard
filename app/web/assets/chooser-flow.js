// Animated step-by-step explainers, and the first of them: "How the Auto-Chooser works", one POST /v1/choose decision.
// The engine (mount, timeline, step rail, pipeline) is shared: a flow is a definition of pipeline nodes, pipeline
// states and steps, and each step's scene builds its markup and schedules its animation on a timeline.
// The Auto-Chooser flow mounts into every [data-chooser-flow] element (landing page, app Methodology); other flows
// register with ChooserFlow.register (assets/alias-flow.js: "How Auto-Alias works", [data-alias-flow]).
// No dependencies. A flow plays only while on screen, pauses with the tab hidden, and with prefers-reduced-motion it
// does not autoplay: each step then shows its finished state. The examples are illustrative: fictional models.
(function () {
    "use strict";
    const RM = window.matchMedia ? matchMedia("(prefers-reduced-motion: reduce)") : null;
    const reduced = () => !!(RM && RM.matches);
    const icon = (n) => `<svg class="i" aria-hidden="true"><use href="/assets/icons.svg#${n}"/></svg>`;
    const ease = (p) => 1 - Math.pow(1 - p, 3);
    const clamp = (x, a = 0, b = 1) => Math.min(b, Math.max(a, x));

    // ── the example (numbers are consistent with docs/CHOOSER_ALGORITHM.md, rounded) ──
    // Coding mode: quality 60 / cost 30 / speed 10; good-enough bar 84; switch threshold 2 (8 inside a tool loop).
    const BAR = 84;
    const CANDS = [
        { id: "atlas-pro", name: "Atlas Pro", tag: "current", q: 92, cost: "$0.093", speed: 52, score: 71.8 },
        { id: "quill-coder", name: "Quill Coder", q: 87, cost: "$0.014", speed: 68, score: 78.8 },
        { id: "kestrel-70b", name: "Kestrel 70B", q: 78, cost: "$0.006", speed: 61, score: 76.0 },
        { id: "nimbus-flash", name: "Nimbus Flash", q: 71, cost: "$0.003", speed: 90, score: 75.7 },
    ];
    const FILTERS = [
        ["Sold by your approved providers", 312, 198],
        ["Supports tool calls", 198, 141],
        ["Fits a 41k-token context", 141, 117],
        ["Under your cost cap per call", 117, 64],
        ["Quality floor for this difficulty", 64, 23],
    ];

    const STEPS = [
        { title: "Your agent asks", dur: 6200, scene: sceneAsk,
          text: "Before each model call, the agent sends the Auto-Chooser the prompt, the conversation's size, the model it is on and your mode." },
        { title: "It reads the task", dur: 6600, scene: sceneRead,
          text: "A local classifier works out the kind of task, how hard it is and what it needs: tools, long context, vision. No LLM call." },
        { title: "It narrows the market", dur: 7000, scene: sceneNarrow,
          text: "Every purchasable model is checked against your approved providers, constraints and cost caps, plus a quality floor for this difficulty." },
        { title: "It weighs the rest", dur: 8400, scene: sceneWeigh,
          text: "The survivors are scored on quality, cost and speed by your mode's priorities. Past the good-enough bar, extra quality counts for little and cost decides." },
        { title: "Stay or switch", dur: 7800, scene: sceneSwitch,
          text: "Moving loses the warm prompt cache, so the Auto-Chooser prices the rebuild and switches only when the gain clears a threshold." },
        { title: "Your agent calls direct", dur: 7600, scene: sceneCall,
          text: "The answer names a model, provider and reasoning level. Your agent calls the provider with its own keys, and every decision lands in your log." },
    ];

    // ── scenes: each builds its markup, then schedules what happens when on the timeline T ──
    function sceneAsk(el, T) {
        el.innerHTML = `<div class="cf-s cf-s-ask">
            <div class="cf-box cf-a" data-k="chat"><div class="cf-box-h"><span class="cf-live"></span>Coding agent · turn 38</div>
                <div class="cf-msg cf-msg-user"><span data-k="typed"></span><i class="cf-caret" data-k="caret"></i></div>
                <div class="cf-msg-sys cf-a" data-k="hold"><span class="cf-spin"></span>Checking with the Auto-Chooser before it calls a model</div></div>
            <div class="cf-arrow cf-a" data-k="arrow">${icon("arrow-right")}</div>
            <div class="cf-code cf-a" data-k="req"><div class="cf-code-h"><b>POST</b> /v1/choose</div><pre>${[
                `{`,
                `  <span class="k">"messages"</span>: [ <span class="c">…38 turns…</span> ],`,
                `  <span class="k">"incumbent"</span>: <span class="s">"atlas-pro"</span>,`,
                `  <span class="k">"mode"</span>: <span class="s">"coding"</span>,`,
                `  <span class="k">"metadata"</span>: { <span class="k">"prompt_tokens"</span>: <span class="n">41200</span> }`,
                `}`].map((l) => `<span class="cf-ln">${l}</span>`).join("")}</pre></div></div>`;
        T.pipe("idle");
        T.at(0, () => T.on("chat"));
        T.type(300, T.q("typed"), "The login test fails after the refactor. Fix it.", 1500);
        T.at(1900, () => { T.q("caret").classList.add("off"); T.on("hold"); });
        T.at(2300, () => { T.on("arrow"); T.on("req"); T.pipe("agent"); });
        T.lines(2500, el, 200);
        T.at(4000, () => { T.q("req").classList.add("sent"); T.pipe("ask"); });
        T.at(4950, () => T.pipe("think"));
    }

    function sceneRead(el, T) {
        const mix = [["Coding", 52, "#7c5cff"], ["Agentic", 24, "#5b8cff"], ["Reasoning", 18, "#22d3ee"], ["Other", 6, "var(--text-muted)"]];
        el.innerHTML = `<div class="cf-s cf-s-read">
            <div><div class="cf-lbl">The ask</div>
                <p class="cf-quote">The login <mark data-k="m1">test fails</mark> after the <mark data-k="m2">refactor</mark>. <mark data-k="m3">Fix it</mark>.</p>
                <ul class="cf-cues"><li class="cf-a" data-k="c1"><b>test fails</b> → a debugging task</li><li class="cf-a" data-k="c2"><b>refactor</b> → code</li>
                <li class="cf-a" data-k="c3"><b>Fix it</b> → builds on the earlier turns, so their difficulty counts</li></ul></div>
            <div class="cf-box cf-tri">
                <div class="cf-tri-row cf-a" data-k="task"><span>Task</span><div class="cf-v"><span class="cf-chip">Debugging</span><span class="cf-chip muted">confidence 0.81</span></div></div>
                <div class="cf-tri-row cf-a" data-k="mix"><span>Skills</span><div><div class="cf-stack">${mix.map(([, , c]) => `<i style="background:${c}"></i>`).join("")}</div>
                    <div class="cf-legend">${mix.map(([n, p, c]) => `<span style="--c:${c}">${n} ${p}%</span>`).join("")}</div></div></div>
                <div class="cf-tri-row cf-a" data-k="diff"><span>Difficulty</span><div class="cf-v"><div class="cf-meter"><i data-k="needle"></i></div><span class="cf-meter-l">Medium-high</span></div></div>
                <div class="cf-tri-row cf-a" data-k="needs"><span>Needs</span><div class="cf-v"><span class="cf-chip ok">${icon("check")}Tool calls</span><span class="cf-chip ok">${icon("check")}41k context</span></div></div>
                <div class="cf-foot cf-a" data-k="foot">${icon("zap")}Local classifier · no LLM call · under 2 ms</div>
            </div></div>`;
        T.pipe("think");
        [["m1", "c1", 500], ["m2", "c2", 1300], ["m3", "c3", 2100]].forEach(([m, c, t]) => { T.at(t, () => T.on(m)); T.at(t + 250, () => T.on(c)); });
        T.at(2900, () => T.on("task"));
        T.at(3500, () => { T.on("mix"); el.querySelectorAll(".cf-stack i").forEach((b, i) => { b.style.width = mix[i][1] + "%"; }); });
        T.at(4300, () => { T.on("diff"); T.q("needle").style.left = "68%"; });
        T.at(5000, () => T.on("needs"));
        T.at(5600, () => T.on("foot"));
    }

    function sceneNarrow(el, T) {
        const N = 160, order = shuffle(N, 7);
        const keep = FILTERS.map(([, , to]) => Math.round((to / 312) * N));       // dots left after each filter
        el.innerHTML = `<div class="cf-s cf-s-narrow">
            <div class="cf-box cf-pool cf-a" data-k="pool"><div class="cf-pool-h"><span class="cf-num-big" data-k="count">312</span><span data-k="unit">model offers on the market</span></div>
                <div class="cf-dots">${"<i></i>".repeat(N)}</div></div>
            <ul class="cf-filters">${FILTERS.map(([label, from, to], i) => `<li class="cf-a" data-k="f${i}">${icon("check")}<span>${label}</span><em>−${from - to}</em></li>`).join("")}</ul></div>`;
        const dots = el.querySelectorAll(".cf-dots i"), count = T.q("count");
        T.pipe("think");
        T.at(0, () => T.on("pool"));
        let gone = 0;
        FILTERS.forEach(([, from, to], i) => {
            const t = 700 + i * 950;
            T.at(t, () => T.on("f" + i));
            T.at(t + 200, () => { for (; gone < N - keep[i]; gone++) dots[order[gone]].classList.add("out"); });
            T.count(t + 200, count, from, to, 650, (v) => Math.round(v));
        });
        T.at(5800, () => { dots.forEach((d) => { if (!d.classList.contains("out")) d.classList.add("win"); }); T.q("unit").textContent = "candidates left for this call"; });
    }

    function sceneWeigh(el, T) {
        const pos = (q) => clamp((q - 50) / 50) * 100;                               // quality axis: 50 → 100
        const rows = CANDS.map((c, i) => {
            const base = Math.min(c.q, BAR), extra = Math.max(0, c.q - BAR);
            return `<div class="cf-tr cf-a" data-k="r${i}" style="transform:translateY(${i * 44}px)">
                <div class="cf-m">${c.name}${c.tag ? `<small class="cur">${c.tag}</small>` : `<small data-k="tag${i}"></small>`}</div>
                <div class="cf-qual"><div class="cf-qbar ${c.q < BAR ? "short" : ""}"><i data-w="${pos(base)}"></i><i class="x" data-l="${pos(BAR)}" data-w="${pos(BAR + extra) - pos(BAR)}"></i><b class="cf-qtick" style="left:${pos(BAR)}%"></b></div><span class="cf-qv">${c.q}</span></div>
                <div class="cf-cost cf-a" data-k="c${i}">${c.cost}</div>
                <div class="cf-sbar cf-col-speed"><i data-w="${c.speed}"></i></div>
                <div class="cf-score" data-k="s${i}">–</div></div>`;
        }).join("");
        el.innerHTML = `<div class="cf-s cf-s-weigh">
            <div class="cf-mix-h cf-a" data-k="head"><span class="cf-lbl">Coding mode</span><div class="cf-trade"><span style="width:60%;background:#7c5cff">Quality 60</span><span style="width:30%;background:#5b8cff">Cost 30</span><span style="width:10%;background:#22d3ee" title="Speed 10">10</span></div></div>
            <div class="cf-table"><div class="cf-thead cf-a" data-k="th"><span>4 of 23 shown</span><span class="cf-th-q">Quality<em class="cf-bar-tag" data-k="bartag" style="left:calc((100% - 30px) * ${pos(BAR) / 100})"><span class="cf-hide-sm">Good enough · </span>${BAR}</em></span><span>Cost / call</span><span class="cf-col-speed">Speed</span><span style="text-align:right">Score</span></div>
                <div class="cf-tbody">${rows}</div></div>
            <p class="cf-cap cf-a" data-k="cap"><span class="cf-show-sm">The dashed line is the good-enough bar (${BAR}). </span>Quality past the bar counts a quarter as much, so the most capable model isn't the best fit for this call. Costs include the prompt cache and thinking tokens.</p></div>`;
        const tr = el.querySelectorAll(".cf-tr");
        T.pipe("think");
        T.at(0, () => { T.on("head"); T.on("th"); });
        tr.forEach((r, i) => T.at(150 + i * 110, () => r.classList.add("on")));
        T.at(900, () => el.querySelectorAll(".cf-qbar i:first-child").forEach((b) => { b.style.width = b.dataset.w + "%"; }));
        T.at(1700, () => { el.querySelector(".cf-table").classList.add("lined"); T.on("bartag"); });
        T.at(2300, () => el.querySelectorAll(".cf-qbar i.x").forEach((b) => { b.style.left = b.dataset.l + "%"; b.style.width = b.dataset.w + "%"; b.classList.add("on"); }));
        CANDS.forEach((c, i) => T.at(3100 + i * 140, () => T.on("c" + i)));
        T.at(3900, () => el.querySelectorAll(".cf-sbar i").forEach((b) => { b.style.width = b.dataset.w + "%"; }));
        CANDS.forEach((c, i) => T.count(4700, T.q("s" + i), 0, c.score, 900, (v) => v.toFixed(1)));
        T.at(6000, () => {
            const rank = CANDS.map((c, i) => [c.score, i]).sort((a, b) => b[0] - a[0]);
            rank.forEach(([, i], r) => { tr[i].style.transform = `translateY(${r * 44}px)`; });
            tr[rank[0][1]].classList.add("best");
            const tag = T.q("tag" + rank[0][1]);
            if (tag) { tag.textContent = "best fit"; tag.className = "top"; }
        });
        T.at(6900, () => T.on("cap"));
    }

    function sceneSwitch(el, T) {
        el.innerHTML = `<div class="cf-s cf-s-switch">
            <div class="cf-box cf-opt cf-a" data-k="stay"><h4><span class="cf-chip muted">Stay</span>Atlas Pro</h4><ul>
                <li class="cf-a" data-k="st1">41k tokens cached here<b>warm</b></li><li class="cf-a" data-k="st2">Each call<b>$0.093</b></li></ul></div>
            <div class="cf-box cf-opt cf-a" data-k="sw"><h4><span class="cf-chip">Switch</span>Quill Coder</h4><ul>
                <li class="cf-a hl" data-k="sw1">Rebuild the cache once<b>+$0.025</b></li><li class="cf-a" data-k="sw2">Then each call<b>$0.010</b></li></ul></div>
            <div class="cf-cmp cf-a" data-k="cmp"><span class="cf-lbl">Next 5 turns</span>
                <div class="cf-cmp-row"><span>Stay</span><div class="cf-hbar"><i class="stay" data-w="100"></i></div><b data-k="v1">$0.00</b></div>
                <div class="cf-cmp-row"><span>Switch</span><div class="cf-hbar"><i class="reb" data-w="5.3"></i><i class="run" data-w="9.6"></i></div><b data-k="v2">$0.00</b></div></div>
            <div class="cf-verdict">
                <div class="cf-a" data-k="gauge"><div class="cf-gauge-l"><span>Score gap, switch over stay</span><b data-k="gap">+0.0</b></div>
                    <div class="cf-gauge"><i data-k="fill"></i><span class="cf-tick" style="left:20%"><span>switch bar 2</span></span><span class="cf-tick faint cf-hide-sm" style="left:80%"><span>8 inside a tool loop</span></span></div></div>
                <div class="cf-stamp cf-a" data-k="stamp"><span class="cf-big">${icon("check")}Switch · saves 85%</span><span class="cf-chip">Reasoning: medium</span></div></div></div>`;
        T.pipe("think");
        T.at(0, () => T.on("stay"));
        T.at(250, () => T.on("sw"));
        T.at(800, () => T.on("st1")); T.at(1150, () => T.on("st2"));
        T.at(1600, () => T.on("sw1")); T.at(1950, () => T.on("sw2"));
        T.at(2500, () => { T.on("cmp"); el.querySelectorAll(".cf-hbar i").forEach((b) => { b.style.width = b.dataset.w + "%"; }); });
        T.count(2600, T.q("v1"), 0, 0.47, 800, (v) => "$" + v.toFixed(2));
        T.count(2600, T.q("v2"), 0, 0.07, 800, (v) => "$" + v.toFixed(2));
        T.at(3800, () => T.on("gauge"));
        T.at(4100, () => { T.q("fill").style.width = "70%"; });
        T.count(4100, T.q("gap"), 0, 7.0, 900, (v) => "+" + v.toFixed(1));
        T.at(5300, () => T.on("stamp"));
    }

    function sceneCall(el, T) {
        el.innerHTML = `<div class="cf-s cf-s-call">
            <div class="cf-code cf-a" data-k="ans"><div class="cf-code-h"><b>200 OK</b> · decided in 6 ms</div><pre>${[
                `{`,
                `  <span class="k">"decision"</span>: <span class="s">"switch"</span>,`,
                `  <span class="k">"model"</span>: <span class="s">"quill-coder"</span>,`,
                `  <span class="k">"provider"</span>: <span class="s">"openrouter"</span>,`,
                `  <span class="k">"reasoning"</span>: { <span class="k">"effort"</span>: <span class="s">"medium"</span> },`,
                `  <span class="k">"savings"</span>: { <span class="k">"vs_incumbent"</span>: {`,
                `      <span class="k">"horizon_usd"</span>: <span class="n">0.40</span>,`,
                `      <span class="k">"percent"</span>: <span class="n">85</span> } }`,
                `}`].map((l) => `<span class="cf-ln">${l}</span>`).join("")}</pre></div>
            <div class="cf-side">
                <div class="cf-note cf-a" data-k="note">${icon("shield")}<span>Your agent calls OpenRouter with its own key. League of Models never sees the traffic and adds no markup.</span></div>
                <div class="cf-box cf-log cf-a" data-k="log"><div class="cf-box-h">${icon("history")}Your Auto-Chooser log</div><div class="cf-log-rows">
                    <div class="cf-log-row new" data-k="row"><span>just now</span><b>Debugging · switch → Quill Coder</b><em>−$0.40</em></div>
                    <div class="cf-log-row"><span>2 min</span><b>Chat · stay on Atlas Pro</b><em>$0.00</em></div>
                    <div class="cf-log-row"><span>9 min</span><b>Summary · switch → Nimbus Flash</b><em>−$0.12</em></div></div>
                    <div class="cf-saved"><span>Saved today against your default model</span><b data-k="saved">$18.36</b></div></div></div></div>`;
        T.pipe("answer");
        T.at(0, () => T.on("ans"));
        T.lines(200, el, 140);
        T.at(1400, () => T.pipe("direct"));
        T.at(2700, () => T.on("note"));
        T.at(3500, () => T.on("log"));
        T.at(4000, () => T.on("row"));
        T.at(5200, () => T.q("row").classList.add("settled"));
        T.count(4300, T.q("saved"), 18.36, 18.76, 900, (v) => "$" + v.toFixed(2));
    }

    // deterministic shuffle (mulberry32) so the same dots drop out every time
    function shuffle(n, seed) {
        let s = seed >>> 0;
        const rnd = () => { s = (s + 0x6d2b79f5) >>> 0; let t = s; t = Math.imul(t ^ (t >>> 15), t | 1); t ^= t + Math.imul(t ^ (t >>> 7), t | 61); return ((t ^ (t >>> 14)) >>> 0) / 4294967296; };
        const a = Array.from({ length: n }, (_, i) => i);
        for (let i = n - 1; i > 0; i--) { const j = Math.floor(rnd() * (i + 1)); [a[i], a[j]] = [a[j], a[i]]; }
        return a;
    }

    // ── one instance ──
    // the pipeline across the top of the stage: nodes joined by links (a null link is a gap), plus an optional arc under it
    function pipeHtml(def) {
        const nodes = def.nodes.map((n) => `<div class="cf-node${n.hub ? " cf-n-ch" : ""}" data-n="${n.k}">${icon(n.icon)}${n.label}</div>`);
        const links = def.links.map((l) => (l ? `<div class="cf-link" data-l="${l.k}"><span class="cf-tag">${l.tag}</span></div>` : `<div class="cf-gap"></div>`));
        const parts = nodes.flatMap((n, i) => (i < links.length ? [n, links[i]] : [n]));
        return parts.join("") + (def.arc ? `<div class="cf-direct" data-l="${def.arc.k}"><span class="cf-tag">${def.arc.tag}</span></div>` : "");
    }

    function mount(root, def) {
        def = def || FLOWS.chooser;
        if (!root || !def || root.dataset.cfMounted) return;
        root.dataset.cfMounted = "1";
        root.classList.add("cf");
        if (def.cls) root.classList.add(def.cls);
        root.setAttribute("role", "region");
        if (!root.getAttribute("aria-label")) root.setAttribute("aria-label", def.label);
        const STEPS = def.steps;
        root.innerHTML = `<div class="cf-grid">
            <div class="cf-stage" aria-hidden="true">
                <div class="cf-pipe">${pipeHtml(def)}</div>
                <div class="cf-scene"></div>
                <div class="cf-badge">${def.badge || "Illustrative example · fictional models"}</div>
            </div>
            <div class="cf-rail">
                <p class="cf-mobile-desc" aria-hidden="true"></p>
                <ol class="cf-steps">${STEPS.map((s, i) => `<li><button type="button" class="cf-step" data-i="${i}">
                    <span class="cf-num">${i + 1}</span><span><b>${s.title}</b><span class="cf-desc">${s.text}</span></span><span class="cf-prog"><i></i></span></button></li>`).join("")}</ol>
                <div class="cf-ctrl"><button type="button" class="cf-play"></button><span class="cf-count"></span></div>
            </div></div>`;
        const scene = root.querySelector(".cf-scene"), stepsEl = [...root.querySelectorAll(".cf-step")], playBtn = root.querySelector(".cf-play");
        const pipe = root.querySelector(".cf-pipe");
        const nodes = Object.fromEntries(def.nodes.map((n) => [n.k, pipe.querySelector(`[data-n="${n.k}"]`)]));
        const arc = def.arc ? pipe.querySelector(`[data-l="${def.arc.k}"]`) : null;
        const mobileDesc = root.querySelector(".cf-mobile-desc"), countEl = root.querySelector(".cf-count");

        let idx = 0, clock = 0, last = 0, raf = 0, queue = [], tweens = [];
        let userPaused = reduced(), visible = false, started = false, instant = false;

        // a pipeline state: {on: [node], busy: node, shoot: [link, "fwd" | "back" | "u"], arc: true}
        function setPipe(state) {
            Object.values(nodes).forEach((n) => n.classList.remove("on", "busy"));
            if (arc) arc.classList.remove("on");
            const st = def.states[state] || {};
            (st.on || []).forEach((k) => nodes[k].classList.add("on"));
            if (st.busy) nodes[st.busy].classList.add("on", "busy");
            if (st.arc && arc) arc.classList.add("on");
            if (st.shoot) {
                const host = pipe.querySelector(`[data-l="${st.shoot[0]}"]`);
                if (!host) return;
                host.querySelectorAll(".cf-pkt").forEach((p) => p.remove());
                if (instant) return;
                const p = document.createElement("i"); p.className = "cf-pkt " + st.shoot[1]; host.appendChild(p);
            }
        }

        // the timeline handed to a scene; in instant mode (reduced motion) everything runs at once, to its end state
        function timeline(sceneEl) {
            const q = (k) => sceneEl.querySelector(`[data-k="${k}"]`);
            const at = (t, fn) => { if (instant) fn(); else queue.push({ t, fn }); };
            const tween = (t, d, fn) => { if (instant) fn(1); else at(t, () => tweens.push({ t0: clock, d, fn })); };
            return {
                q, at, pipe: (s) => at(0, () => setPipe(s)),
                on: (k) => { const n = q(k); if (n) n.classList.add("on"); },
                lines: (t, host, gap) => host.querySelectorAll(".cf-ln").forEach((l, i) => at(t + i * gap, () => l.classList.add("on"))),
                type: (t, node, text, d) => { node.textContent = ""; tween(t, d, (p) => { node.textContent = text.slice(0, Math.round(text.length * p)); }); },
                count: (t, node, from, to, d, fmt) => { if (node) tween(t, d, (p) => { node.textContent = fmt(from + (to - from) * ease(p)); }); },
            };
        }

        function show(i) {
            idx = (i + STEPS.length) % STEPS.length;
            clock = 0; queue = []; tweens = [];
            instant = reduced();
            const s = STEPS[idx];
            stepsEl.forEach((b, j) => {
                b.classList.toggle("on", j === idx); b.classList.toggle("done", j < idx);
                if (j === idx) b.setAttribute("aria-current", "step"); else b.removeAttribute("aria-current");
                b.querySelector(".cf-prog i").style.transform = `scaleX(${j < idx ? 1 : 0})`;
            });
            mobileDesc.innerHTML = `<b>${s.title}.</b> ${s.text}`;
            countEl.textContent = `Step ${idx + 1} of ${STEPS.length}`;
            s.scene(scene, timeline(scene));
            if (instant) { stepsEl[idx].querySelector(".cf-prog i").style.transform = "scaleX(1)"; scene.querySelectorAll(".cf-a, .cf-ln").forEach((n) => n.classList.add("on")); }
            queue.sort((a, b) => a.t - b.t);
            flush();
        }

        function flush() {
            while (queue.length && queue[0].t <= clock) queue.shift().fn();
            tweens = tweens.filter((tw) => { const p = clamp((clock - tw.t0) / tw.d); tw.fn(p); return p < 1; });
        }

        function frame(ts) {
            raf = 0;
            if (!playing()) return;
            clock += Math.min(64, Math.max(0, ts - (last || ts)));
            last = ts;
            flush();
            const dur = STEPS[idx].dur;
            stepsEl[idx].querySelector(".cf-prog i").style.transform = `scaleX(${clamp(clock / dur)})`;
            if (clock >= dur) show(idx + 1);
            raf = requestAnimationFrame(frame);
        }

        const playing = () => visible && !userPaused && !document.hidden;
        function sync() {
            root.classList.toggle("paused", !playing());
            playBtn.innerHTML = userPaused ? `<svg viewBox="0 0 12 12"><path d="M3 1.5v9l7.5-4.5z"/></svg>Play` : `<svg viewBox="0 0 12 12"><path d="M2.5 1.5h2.6v9H2.5zM6.9 1.5h2.6v9H6.9z"/></svg>Pause`;
            playBtn.setAttribute("aria-label", userPaused ? "Play the walkthrough" : "Pause the walkthrough");
            if (playing() && !raf) { last = 0; raf = requestAnimationFrame(frame); }
            if (!playing() && raf) { cancelAnimationFrame(raf); raf = 0; }
        }

        stepsEl.forEach((b) => b.addEventListener("click", () => {
            if (reduced()) userPaused = true; else userPaused = false;
            show(+b.dataset.i); sync();
        }));
        root.querySelector(".cf-steps").addEventListener("keydown", (e) => {
            const k = e.key, d = k === "ArrowDown" || k === "ArrowRight" ? 1 : k === "ArrowUp" || k === "ArrowLeft" ? -1 : 0;
            if (!d) return;
            e.preventDefault();
            const n = (idx + d + STEPS.length) % STEPS.length;
            stepsEl[n].focus(); stepsEl[n].click();
        });
        playBtn.addEventListener("click", () => {
            userPaused = !userPaused;
            if (!userPaused && reduced()) instant = true;
            sync();
        });
        document.addEventListener("visibilitychange", sync);

        // start the first time it is on screen, from step 1; afterwards pause and resume with visibility
        if ("IntersectionObserver" in window) {
            new IntersectionObserver((ents) => {
                ents.forEach((e) => {
                    visible = e.isIntersecting;
                    if (visible && !started) { started = true; show(0); }
                    sync();
                });
            }, { threshold: 0.35 }).observe(root);
        } else { visible = true; started = true; show(0); }
        show(0); sync();
    }

    // ── the flows on this page: each mounts into the elements matching its selector ──
    const FLOWS = {};
    let ready = document.readyState !== "loading";
    function mountAll(scope) {
        if (!ready) return;
        Object.values(FLOWS).forEach((def) => (scope || document).querySelectorAll(def.selector).forEach((el) => mount(el, def)));
    }
    function register(name, def) { FLOWS[name] = def; mountAll(); }
    window.ChooserFlow = { mount, mountAll, register, icon, shuffle };
    if (!ready) document.addEventListener("DOMContentLoaded", () => { ready = true; mountAll(); });

    register("chooser", {
        selector: "[data-chooser-flow]", label: "How the Auto-Chooser picks a model, step by step", steps: STEPS,
        nodes: [{ k: "agent", icon: "terminal", label: "Your agent" }, { k: "ch", icon: "sparkle", label: "Auto-Chooser", hub: true }, { k: "prov", icon: "layers", label: "Provider" }],
        links: [{ k: "ask", tag: "asks" }, null],
        arc: { k: "direct", tag: "direct call · your keys" },
        states: {
            agent: { on: ["agent"] },
            ask: { on: ["agent"], shoot: ["ask", "fwd"] },
            think: { busy: "ch" },
            answer: { on: ["ch", "agent"], shoot: ["ask", "back"] },
            direct: { on: ["agent", "prov"], arc: true, shoot: ["direct", "u"] },
        },
    });
})();
