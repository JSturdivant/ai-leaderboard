"""mdtext: model text to safe HTML (Markdown subset, math kept intact)."""

import unittest

from modelfit import mdtext
from modelfit.mdtext import render


class MdTextTests(unittest.TestCase):
    def test_markdown_subset(self):
        html = render("**Method: substitution.** Let it be.\nSecond line.\n\n- one\n- two\n\n1. a\n2. b\n\n### Head\n> quote\n---")
        for bit in ("<strong>Method: substitution.</strong>", "<br>Second line.", "<ul><li>one</li><li>two</li></ul>",
                    "<ol><li>a</li><li>b</li></ol>", "<h5>Head</h5>", "<blockquote>quote</blockquote>", "<hr>"):
            self.assertIn(bit, html)

    def test_math_is_marked_and_untouched_by_markdown(self):
        html = render(r"Let $u = \sin x$ and $a_1 * b_2$. Then" + "\n\n" + r"$$\int_0^1 u^3\,du = \frac{1}{4}$$")
        self.assertIn('data-display="0" data-tex="u = \\sin x"', html)
        self.assertIn('data-tex="a_1 * b_2"', html)                    # * and _ inside math are not emphasis
        self.assertIn('data-display="1" data-tex="\\int_0^1 u^3\\,du = \\frac{1}{4}"', html)
        self.assertNotIn("<em>", html)
        self.assertIn(r">$u = \sin x$</span>", html)                  # fallback text is the original source
        self.assertIn("\\(\\tfrac14\\)", render(r"So \(\tfrac14\)."))
        self.assertIn('data-display="1"', render(r"\[x^2\]"))

    def test_currency_and_plain_text_are_not_math(self):
        self.assertNotIn("tex", render("It costs $5 and then $6, not math. Also a lone $ sign."))
        self.assertNotIn("<strong>", render("2 * 3 * 4 = 24"))

    def test_code_is_verbatim(self):
        html = render("Use `$x$ and **y**` here.\n\n```py\nprint('$a$ **b**')\n```")
        self.assertIn("<code>$x$ and **y**</code>", html)
        self.assertIn("<pre><code>print('$a$ **b**')</code></pre>", html)
        self.assertNotIn("tex", html)

    def test_hostile_input_is_escaped(self):
        html = render('<script>alert(1)</script> **<img src=x onerror=alert(1)>** [x](javascript:alert(1)) $<b>$')
        self.assertNotIn("<script", html)
        self.assertNotIn("<img", html)
        self.assertNotIn("<a ", html)
        self.assertNotIn("<b>", html)
        self.assertIn("&lt;script&gt;", html)
        self.assertNotIn(mdtext.OPEN, html)                            # no stray placeholders leak out

    def test_attribute_cannot_be_broken_out_of(self):
        html = render('$x" onmouseover="alert(1)$')
        self.assertNotIn('" onmouseover', html)

    def test_empty(self):
        self.assertIn("empty response", render("  \n"))
        self.assertIn("empty response", render(None))


if __name__ == "__main__":
    unittest.main()
