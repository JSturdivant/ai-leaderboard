// Typeset the formulas the server marked up (<span class="tex" data-tex="..." data-display="0|1">) with the vendored
// KaTeX. If KaTeX cannot parse one, the span keeps its original source text.
(function () {
    "use strict";
    if (!window.katex) return;
    document.querySelectorAll(".tex").forEach((el) => {
        const src = el.textContent;
        try {
            window.katex.render(el.dataset.tex, el, { displayMode: el.dataset.display === "1", throwOnError: true, strict: "ignore", trust: false });
            el.setAttribute("aria-label", src);
        } catch (e) { /* leave the source text */ }
    });
})();
