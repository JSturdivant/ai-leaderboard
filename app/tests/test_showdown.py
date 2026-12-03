"""League of Models Showdown: artifact folder loading, the page, and sandboxed app serving."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from modelfit import showdown
from tests.test_server import Client, ServerCase


def make_folder(root):
    p = root / "prompts"
    for pid, kind, order in (("haiku", "text", 1), ("game", "html", 2), ("empty", "text", 3)):
        (p / pid / "results").mkdir(parents=True)
        (p / pid / "prompt.json").write_text(json.dumps({"title": pid.title() + " <prompt>", "kind": kind, "order": order,
                                                         **({"reference": "It is <42>."} if pid == "empty" else {}),
                                                         **({"max_cost_usd": 5} if pid == "game" else {})}))
        (p / pid / "prompt.md").write_text(f"Do the {pid} thing.")
    for rid, label, order in (("acme--b", "Model B", 2), ("acme--a", "Model A <x>", 1)):
        r = p / "haiku" / "results" / rid
        r.mkdir()
        meta = {"model": rid.replace("--", "/"), "label": label, "order": order}
        if rid == "acme--a":
            meta.update(usage={"input_tokens": 12, "output_tokens": 1200, "reasoning_tokens": 300},
                        latency={"ttft_s": 0.5, "total_s": 10.5}, cost_usd=0.0123)
        (r / "meta.json").write_text(json.dumps(meta))
        (r / "output.md").write_text("line one\nline two\n\n<script>alert(1)</script>")
    r = p / "game" / "results" / "acme--a"
    r.mkdir()
    (r / "meta.json").write_text(json.dumps({"model": "acme/a", "label": "Model A", "cost_usd": 4.99}))
    (r / "index.html").write_text("<!DOCTYPE html><html><head><title>g</title></head><body><canvas></canvas></body></html>")
    bad = p / "haiku" / "results" / "Bad Name"  # invalid id: ignored by load(), reported by check()
    bad.mkdir()
    (bad / "meta.json").write_text("{}")
    badstats = p / "game" / "results" / "acme--badstats"
    badstats.mkdir()
    (badstats / "meta.json").write_text(json.dumps({"model": "acme/x", "usage": {"output_tokens": "lots"}, "latency": 3, "cost_usd": -1}))
    (badstats / "index.html").write_text("<html></html>")
    over = p / "game" / "results" / "acme--over"
    over.mkdir()
    (over / "meta.json").write_text(json.dumps({"model": "acme/o", "cost_usd": 5.01}))
    (over / "index.html").write_text("<html></html>")
    nometa = p / "game" / "results" / "acme--nometa"
    nometa.mkdir()
    (nometa / "index.html").write_text("<html></html>")
    logo = p / showdown.LOGO_PROMPT  # featured at the top of the page, not listed
    (logo / "results" / "pix--one").mkdir(parents=True)
    (logo / "prompt.json").write_text(json.dumps({"title": "Logo", "kind": "image", "order": 4, "models": ["pix/one"]}))
    (logo / "prompt.md").write_text("Draw the logo.")
    (logo / "results" / "pix--one" / "meta.json").write_text(json.dumps({"model": "pix/one", "label": "Pix One", "cost_usd": 0.04}))
    (logo / "results" / "pix--one" / "output.png").write_bytes(PNG)


PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16


class LoadTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        make_folder(self.root)

    def tearDown(self):
        self.tmp.cleanup()

    def test_load_orders_and_skips_invalid(self):
        ps = showdown.load(self.root)
        self.assertEqual([p["id"] for p in ps], ["haiku", "game", "empty", showdown.LOGO_PROMPT])
        self.assertEqual(ps[3]["models"], ["pix/one"])
        self.assertEqual(ps[3]["results"][0]["kind"], "image")
        self.assertEqual([r["id"] for r in ps[0]["results"]], ["acme--a", "acme--b"])
        self.assertEqual([r["id"] for r in ps[1]["results"]], ["acme--over", "acme--badstats", "acme--a"])  # by label: acme/o < acme/x < Model A
        self.assertEqual(ps[2]["results"], [])

    def test_check_reports_problems(self):
        probs = "\n".join(showdown.check(self.root))
        self.assertIn("Bad Name: folder name", probs)
        self.assertIn("acme--nometa/meta.json", probs)
        self.assertIn("Bad Name: needs one of", probs)
        self.assertIn('"usage.output_tokens" must be a non-negative number', probs)
        self.assertIn('"latency" must be an object', probs)
        self.assertIn('"cost_usd" must be a non-negative number', probs)
        self.assertIn("acme--over/meta.json: cost_usd 5.01 is over the prompt's cap of 5", probs)
        self.assertIn('acme--badstats/meta.json: "cost_usd" is required', probs)  # invalid value counts as missing
        self.assertNotIn(showdown.LOGO_PROMPT, probs)

    def test_check_enforces_prompt_model_list(self):
        r = self.root / "prompts" / showdown.LOGO_PROMPT / "results" / "acme--a"
        r.mkdir()
        (r / "meta.json").write_text(json.dumps({"model": "acme/a"}))
        (r / "output.md").write_text("ascii")
        self.assertIn('acme--a/meta.json: model acme/a is not in the prompt\'s "models" list', "\n".join(showdown.check(self.root)))

    def test_stats(self):
        st = showdown.stats({"usage": {"input_tokens": 10, "output_tokens": 100}, "latency": {"ttft_s": 1, "total_s": 5}, "cost_usd": 0.5})
        self.assertEqual(st["tokens_per_s"], 25.0)  # 100 tokens over 4 s of generation
        self.assertEqual(showdown.stats({"latency": {"tokens_per_s": 80, "total_s": 2}, "usage": {"output_tokens": 10}})["tokens_per_s"], 80)
        bad = showdown.stats({"usage": {"input_tokens": True, "output_tokens": -3}, "cost_usd": "1"})
        self.assertEqual({k for k, v in bad.items() if v is not None}, set())

    def test_cost_levels_and_time_fractions(self):
        self.assertEqual(showdown.cost_levels([0.0001, 0.001, 0.01, None, 0]), [1, 3, 5, None, 1])  # log scale; 0 is cheapest
        self.assertEqual(showdown.cost_levels([0.5, 0.5]), [1, 1])
        self.assertEqual(showdown.cost_levels([None]), [None])
        self.assertEqual(showdown.time_fractions([2, 8, None]), [0.25, 1.0, None])
        self.assertEqual(showdown.time_fractions([0, None]), [1.0, None])
        self.assertEqual([showdown._bill_stack(n).count('class="bill"') for n in range(1, 6)], [1, 2, 3, 4, 5])

    def test_find_rejects_traversal(self):
        self.assertIsNone(showdown.find("..", "acme--a", self.root))
        self.assertIsNone(showdown.find("game", "../../haiku", self.root))
        self.assertEqual(showdown.find("game", "acme--a", self.root)["kind"], "html")

    def test_shim_goes_inside_head(self):
        html = showdown.app_html(showdown.find("game", "acme--a", self.root)).decode()
        self.assertTrue(html.startswith("<!DOCTYPE html><html><head><script>"))
        self.assertIn("localStorage", html)
        self.assertIn("ArrowDown", html)  # key guard: stops arrows/Space scrolling the page around the game
        self.assertIn("preventDefault", html)
        self.assertIn("touchstart", html)  # touch input is blocked inside games
        self.assertIn("touch-action:none", html)

    def test_repo_folder_is_valid(self):
        self.assertEqual(showdown.check(), [])
        self.assertGreaterEqual(len(showdown.load()), 3)


class ShowdownServerTests(ServerCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.tmp = tempfile.TemporaryDirectory()
        make_folder(Path(cls.tmp.name))
        cls.dir_patch = mock.patch.object(showdown, "SHOWDOWN_DIR", Path(cls.tmp.name))
        cls.dir_patch.start()

    @classmethod
    def tearDownClass(cls):
        cls.dir_patch.stop()
        cls.tmp.cleanup()
        super().tearDownClass()

    def setUp(self):
        self.c = Client(self.port)

    def test_league_overview(self):
        st, body, _ = self.c.call("GET", "/league")
        self.assertEqual(st, 200)
        html = body.decode()
        self.assertIn("League of Models", html)  # site brand in the nav and title
        self.assertIn('href="/league/showdown"', html)
        self.assertIn('href="/league/blog"', html)

    def test_showdown_page(self):
        st, body, resp = self.c.call("GET", "/league/showdown")
        self.assertEqual(st, 200)
        self.assertIn("frame-ancestors 'none'", resp.getheader("Content-Security-Policy"))
        html = body.decode()
        self.assertIn('id="haiku"', html)
        self.assertIn("Model A &lt;x&gt;", html)
        self.assertNotIn("<script>alert(1)", html)
        self.assertIn("line one<br>line two", html)  # a newline inside a paragraph is a line break
        self.assertIn('data-src="/league/showdown/run/game/acme--a/"', html)
        self.assertIn("No results yet", html)
        self.assertIn("Cost cap $5 per model", html)
        self.assertIn('/vendor/katex/katex.min.js', html)  # math typesetting loads on this page
        self.assertIn('/assets/math.js', html)
        self.assertIn('Reference answer</summary><div class="md"><p>It is &lt;42&gt;.</p></div>', html)
        self.assertLess(html.index("Model A &lt;x&gt;"), html.index("Model B"))
        for bit in ("<dt>Tokens</dt><dd>12 in · 1,200 out (300 reasoning)</dd>", "<dt>Speed</dt><dd>120 tok/s</dd>",
                    "<dt>First token</dt><dd>500 ms</dd>", "<dt>Total time</dt><dd>10.5 s</dd>", "<dt>Cost</dt><dd>$0.0123</dd>"):
            self.assertIn(bit, html)
        self.assertIn("Run stats not recorded", html)  # Model B recorded none
        # model picker: Cost and Total time rows, one indicator per model (Model B recorded neither)
        self.assertIn('data-sort="cost"', html)
        self.assertIn('data-sort="time"', html)
        haiku = html[html.index('id="haiku"'):html.index('id="game"')]
        self.assertEqual(haiku.count('class="bill"'), 1)  # Model A, the only priced run: a stack of one bill
        self.assertIn("Cost $0.0123: a stack of 1 of 5", haiku)
        self.assertIn("Total time 10.5 s: 100% of the slowest model", html)
        self.assertIn("Cost for Model B: not recorded", html)
        self.assertIn("Total time for Model B: not recorded", html)

    def test_logo_hero_shows_only_art_and_attribution(self):
        html = self.c.call("GET", "/league/showdown")[1].decode()
        hero = html[html.index('<figure class="logo-hero">'):html.index("</figure>")]
        self.assertIn('<img src="/league/showdown/image/%s/pix--one"' % showdown.LOGO_PROMPT, hero)
        self.assertIn("<figcaption>Logo by Pix One</figcaption>", hero)
        self.assertNotIn("$0.04", hero)
        self.assertLess(html.index("logo-hero"), html.index("Same prompt. Every model."))
        self.assertNotIn('id="%s"' % showdown.LOGO_PROMPT, html)  # not listed with the other prompts

    def test_image_result_served(self):
        st, body, resp = self.c.call("GET", "/league/showdown/image/%s/pix--one" % showdown.LOGO_PROMPT)
        self.assertEqual(st, 200)
        self.assertEqual(resp.getheader("Content-Type"), "image/png")
        self.assertEqual(body, PNG)
        self.assertEqual(self.c.call("GET", "/league/showdown/image/haiku/acme--a")[0], 404)  # text result: no image

    def test_katex_assets_served_locally(self):
        for path, ctype in (("/vendor/katex/katex.min.js", "javascript"), ("/vendor/katex/katex.min.css", "css"),
                            ("/vendor/katex/fonts/KaTeX_Main-Regular.woff2", "woff2"), ("/assets/math.js", "javascript")):
            st, _, resp = self.c.call("GET", path)
            self.assertEqual(st, 200, path)
            self.assertIn(ctype, resp.getheader("Content-Type"), path)

    def test_app_served_sandboxed(self):
        st, body, resp = self.c.call("GET", "/league/showdown/run/game/acme--a/")
        self.assertEqual(st, 200)
        csp = resp.getheader("Content-Security-Policy")
        self.assertIn("sandbox allow-scripts", csp)
        self.assertIn("connect-src 'none'", csp)
        self.assertIn("frame-ancestors 'self'", csp)
        self.assertEqual(resp.getheader("X-Frame-Options"), "SAMEORIGIN")
        self.assertIn(b"<canvas>", body)
        # the next response on the same handler gets the normal policy back
        self.assertIn("frame-ancestors 'none'", self.c.call("GET", "/league/showdown")[2].getheader("Content-Security-Policy"))

    def test_app_redirects_to_slash_and_source_is_plain(self):
        st, _, resp = self.c.call("GET", "/league/showdown/run/game/acme--a")
        self.assertEqual(st, 302)
        self.assertEqual(resp.getheader("Location"), "/league/showdown/run/game/acme--a/")
        st, body, resp = self.c.call("GET", "/league/showdown/source/game/acme--a")
        self.assertEqual(st, 200)
        self.assertIn("text/plain", resp.getheader("Content-Type"))
        self.assertIn(b"<canvas>", body)

    def test_missing_and_text_results_404(self):
        for path in ("/league/showdown/run/game/nope/", "/league/showdown/run/haiku/acme--a/", "/league/showdown/run/../x/",
                     "/league/showdown/source/game/acme--nometa", "/league/nope", "/league/showdown/extra"):
            self.assertEqual(self.c.call("GET", path)[0], 404, path)


if __name__ == "__main__":
    unittest.main()
