// Typeset math in Showdown prompts, reference answers and text results with the vendored KaTeX.
// Delimiters: $...$ and \(...\) inline, $$...$$ and \[...\] display. A "$" is only math when it hugs its content
// ("$5 and $6" stays text), and anything KaTeX cannot parse is left as typed.
(function () {
    "use strict";
    if (!window.katex) return;
    const RX = /\$\$([\s\S]+?)\$\$|\\\[([\s\S]+?)\\\]|\\\(([\s\S]+?)\\\)|\$(?![\s$])((?:[^$\\\n]|\\.)+?)(?<![\s\\])\$(?!\d)/g;
    function typeset(el) {
        const src = el.textContent;
        let last = 0, found = false;
        const frag = document.createDocumentFragment();
        for (const m of src.matchAll(RX)) {
            const display = m[1] !== undefined || m[2] !== undefined;
            const tex = (m[1] ?? m[2] ?? m[3] ?? m[4]).trim();
            const span = document.createElement("span");
            try {
                window.katex.render(tex, span, { displayMode: display, throwOnError: true, strict: "ignore", trust: false });
            } catch (e) { continue; }
            if (m.index > last) frag.append(src.slice(last, m.index));
            frag.append(span);
            last = m.index + m[0].length;
            found = true;
        }
        if (!found) return;
        if (last < src.length) frag.append(src.slice(last));
        el.setAttribute("aria-label", src);
        el.replaceChildren(frag);
    }
    // text results are one <p> per paragraph: typeset each, so a stray "$" in one cannot reach into another
    document.querySelectorAll("[data-math]").forEach((el) => {
        if (el.matches(".slide-text")) el.querySelectorAll("p").forEach(typeset); else typeset(el);
    });
})();
