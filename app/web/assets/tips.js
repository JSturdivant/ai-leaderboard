// Moves small explanatory text into a hover tooltip on its title. Descriptions stay in the DOM
// (hidden), so code that fills or reads them keeps working; the tooltip reads them live on hover.
(function () {
    // [description selector, how to find its title from the description]
    var RULES = [
        [".view-head > div > p", function (d) { return d.parentNode.querySelector("h1"); }],
        [".set-card > h2 + p", function (d) { return d.previousElementSibling; }],
        [".w-hint", function (d) {
            for (var e = d.previousElementSibling; e; e = e.previousElementSibling) {
                if (e.classList.contains("tune-head")) return e.querySelector("b");
                if (e.classList.contains("lbl")) return e;
            }
            return d.parentNode.querySelector(":scope > .lbl");
        }],
        [".method-lede, #attribution", function (d) { return d.previousElementSibling; }],
        [".rp-tax > .cx-ev, .rp-tokens > .cx-ev", function (d) { return d.previousElementSibling; }],
        [".pri-hint", function (d) { return d.parentNode.querySelector(".lbl"); }],
        [".alias-note", function (d) { return d.previousElementSibling; }],
        [".prov-title > .muted", function (d) { return d.previousElementSibling; }],
        [".sub-tile > p", function (d) { return d.parentNode.querySelector(".sub-h b"); }],
    ];
    var tip, cur, hideT;

    function html(d) { return d.hasAttribute("title") ? d.getAttribute("title").replace(/[&<>]/g, function (c) { return { "&": "&amp;", "<": "&lt;", ">": "&gt;" }[c]; }) : d.innerHTML; }
    function empty(d) { return !(d.getAttribute("title") || d.textContent).trim(); }

    function scan() {
        RULES.forEach(function (r) {
            document.querySelectorAll(r[0]).forEach(function (d) {
                if (d._tipDone || empty(d)) return;
                var t = r[1](d);
                if (!t || t.contains(d) || t._tipDesc) return;
                d._tipDone = true; t._tipDesc = d;
                t.classList.add("has-tip"); t.tabIndex = 0;
                d.hidden = true;
            });
        });
    }

    function show(t) {
        clearTimeout(hideT);
        var d = t._tipDesc; if (!d || empty(d)) return;
        if (!tip) {
            tip = document.createElement("div"); tip.className = "tip-pop"; tip.setAttribute("role", "tooltip");
            tip.addEventListener("mouseenter", function () { clearTimeout(hideT); });
            tip.addEventListener("mouseleave", hide);
            document.body.appendChild(tip);
        }
        cur = t; tip.innerHTML = html(d); tip.style.display = "block";
        var b = t.getBoundingClientRect(), w = tip.offsetWidth, h = tip.offsetHeight;
        var left = Math.max(8, Math.min(b.left, innerWidth - w - 8));
        var top = b.bottom + 6 + h > innerHeight && b.top - h - 6 > 0 ? b.top - h - 6 : b.bottom + 6;
        tip.style.left = left + "px"; tip.style.top = top + "px";
    }
    function hide() { hideT = setTimeout(function () { if (tip) tip.style.display = "none"; cur = null; }, 120); }

    function target(e) { return e.target.closest && e.target.closest(".has-tip"); }
    document.addEventListener("mouseover", function (e) { var t = target(e); if (t && t !== cur) show(t); });
    document.addEventListener("mouseout", function (e) { var t = target(e); if (t && !(e.relatedTarget && t.contains(e.relatedTarget))) hide(); });
    document.addEventListener("focusin", function (e) { var t = target(e); if (t) show(t); });
    document.addEventListener("focusout", function (e) { if (target(e)) hide(); });
    document.addEventListener("keydown", function (e) { if (e.key === "Escape" && tip) tip.style.display = "none"; });

    var queued = false;
    function queue() { if (queued) return; queued = true; requestAnimationFrame(function () { queued = false; scan(); }); }
    new MutationObserver(queue).observe(document.documentElement, { childList: true, subtree: true });
    queue();
})();
