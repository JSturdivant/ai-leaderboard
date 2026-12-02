// League of Models: Showdown carousels (moved only by the on-screen buttons) and click-to-run sandboxed apps.
(function () {
    "use strict";
    document.querySelectorAll("[data-carousel]").forEach((root) => {
        const track = root.querySelector(".carousel-track");
        const slides = Array.from(track.children);
        const marks = Array.from(root.querySelectorAll("[data-go]"));
        const dotBox = root.querySelector(".carousel-dots");
        const dots = Array.from(dotBox.children);
        const cells = Array.from(root.querySelectorAll(".carousel-models > *"));
        const chips = Array.from(root.querySelectorAll(".chip"));
        let cur = 0;
        let seq = slides.map((_, i) => i); // display order: original indexes
        const mark = (i) => {
            cur = i;
            marks.forEach((b) => b.classList.toggle("on", +b.dataset.go === i));
            const pos = seq.indexOf(i);
            root.querySelector("[data-prev]").disabled = pos === 0;
            root.querySelector("[data-next]").disabled = pos === seq.length - 1;
        };
        const go = (i) => {
            i = Math.max(0, Math.min(slides.length - 1, i));
            const left = slides[i].getBoundingClientRect().left - track.getBoundingClientRect().left + track.scrollLeft;
            track.scrollTo({ left, behavior: "smooth" });
            mark(i);
        };
        const step = (d) => go(seq[Math.max(0, Math.min(seq.length - 1, seq.indexOf(cur) + d))]);
        root.querySelector("[data-prev]").addEventListener("click", () => step(-1));
        root.querySelector("[data-next]").addEventListener("click", () => step(1));
        marks.forEach((b) => b.addEventListener("click", () => go(+b.dataset.go)));

        // Sort by Cost / Total time: high to low, then low to high, then back to the default (release order).
        const sorts = Array.from(root.querySelectorAll("[data-sort]"));
        sorts.forEach((btn) => btn.addEventListener("click", () => {
            const key = btn.dataset.sort;
            const dir = btn.dataset.dir === "desc" ? "asc" : btn.dataset.dir === "asc" ? "" : "desc";
            sorts.forEach((b) => { b.dataset.dir = ""; b.classList.remove("active"); });
            if (dir) { btn.dataset.dir = dir; btn.classList.add("active"); }
            const val = (i) => { const v = chips[i].dataset[key]; return v === "" ? null : +v; };
            seq = slides.map((_, i) => i);
            if (dir) seq.sort((a, b) => {
                const x = val(a), y = val(b);
                if (x === null || y === null) return x === y ? a - b : x === null ? 1 : -1; // unknown goes last
                return (dir === "desc" ? y - x : x - y) || a - b;
            });
            const rank = {};
            seq.forEach((o, r) => { rank[o] = r; });
            cells.forEach((c) => { // grid rows: label, then one cell per model
                const row = Math.floor(cells.indexOf(c) / (slides.length + 1));
                c.style.order = c.dataset.go === undefined ? row * 1000 : row * 1000 + 1 + rank[+c.dataset.go];
            });
            seq.forEach((o, r) => {
                track.appendChild(slides[o]);
                dotBox.appendChild(dots[o]);
                const n = slides[o].querySelector(".slide-count");
                if (n) n.textContent = (r + 1) + " / " + slides.length;
            });
            go(cur);
        }));
        mark(0);
    });

    document.addEventListener("click", (e) => {
        const btn = e.target.closest("[data-run]");
        if (!btn) return;
        const box = btn.closest(".slide-app");
        const f = document.createElement("iframe");
        f.src = box.dataset.src;
        f.setAttribute("sandbox", box.dataset.sandbox);
        f.setAttribute("title", box.dataset.title + " app");
        f.setAttribute("allow", "autoplay; fullscreen");
        box.replaceChildren(f);
        box.classList.add("running");
        // Say who has the keyboard: the game (arrow keys and Space are kept from scrolling the page) or the page.
        const hint = document.createElement("p");
        hint.className = "slide-hint";
        box.after(hint);
        const sync = () => {
            const live = document.activeElement === f;
            box.classList.toggle("live", live);
            hint.textContent = live ? "Keyboard is on the game: arrow keys and Space won\u2019t scroll the page. Click outside it to get the page back."
                : "Click the game to give it the keyboard.";
        };
        window.addEventListener("blur", () => setTimeout(sync, 0)); // focus moved into the frame (or away)
        window.addEventListener("focus", sync);
        document.addEventListener("focusin", sync);
        document.addEventListener("click", (ev) => { if (!box.contains(ev.target)) setTimeout(sync, 0); });
        f.addEventListener("load", () => { f.focus(); sync(); });
        sync();
    });
})();
