// League of Models: Showdown carousels (moved only by the on-screen buttons) and click-to-run sandboxed apps.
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
            const left = slides[i].getBoundingClientRect().left - track.getBoundingClientRect().left + track.scrollLeft;
            track.scrollTo({ left, behavior: "smooth" });
            mark(i);
        };
        root.querySelector("[data-prev]").addEventListener("click", () => go(cur - 1));
        root.querySelector("[data-next]").addEventListener("click", () => go(cur + 1));
        marks.forEach((b) => b.addEventListener("click", () => go(+b.dataset.go)));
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
