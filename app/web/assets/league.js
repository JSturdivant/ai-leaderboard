// League of Models: Showdown carousels and click-to-run sandboxed apps.
(function () {
    "use strict";
    document.querySelectorAll("[data-carousel]").forEach((root) => {
        const track = root.querySelector(".carousel-track");
        const slides = Array.from(track.children);
        const marks = Array.from(root.querySelectorAll("[data-go]"));
        let cur = 0;
        const mark = (i) => {
            cur = i;
            marks.forEach((b) => b.classList.toggle("on", +b.dataset.go === i));
            root.querySelector("[data-prev]").disabled = i === 0;
            root.querySelector("[data-next]").disabled = i === slides.length - 1;
        };
        const go = (i) => {
            i = Math.max(0, Math.min(slides.length - 1, i));
            track.scrollTo({ left: slides[i].offsetLeft - track.offsetLeft, behavior: "smooth" });
            mark(i);
        };
        root.querySelector("[data-prev]").addEventListener("click", () => go(cur - 1));
        root.querySelector("[data-next]").addEventListener("click", () => go(cur + 1));
        marks.forEach((b) => b.addEventListener("click", () => go(+b.dataset.go)));
        track.addEventListener("keydown", (e) => {
            if (e.target !== track) return; // leave arrow keys alone inside a running app
            if (e.key === "ArrowRight") { e.preventDefault(); go(cur + 1); }
            if (e.key === "ArrowLeft") { e.preventDefault(); go(cur - 1); }
        });
        let t = null; // follow swipes and trackpad scrolls
        track.addEventListener("scroll", () => {
            clearTimeout(t);
            t = setTimeout(() => mark(Math.round(track.scrollLeft / Math.max(1, track.clientWidth))), 80);
        }, { passive: true });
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
        f.addEventListener("load", () => f.focus());
    });
})();
