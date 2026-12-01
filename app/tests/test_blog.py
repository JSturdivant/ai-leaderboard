"""The public blog: open to everyone, generated from the live snapshot."""

import re
import unittest

from modelfit import blog
from tests.test_server import Client, ServerCase


class BlogTests(ServerCase):
    def setUp(self):
        self.c = Client(self.port)

    def test_index_and_posts_are_public(self):
        st, body, _ = self.c.call("GET", "/blog")
        self.assertEqual(st, 200)
        html = body.decode()
        self.assertIn("Model spotlights", html)
        for p in blog.POSTS:
            self.assertIn(f"/blog/{p['slug']}", html)
            st, page, resp = self.c.call("GET", f"/blog/{p['slug']}")
            self.assertEqual(st, 200, p["slug"])
            self.assertIn("text/html", resp.getheader("Content-Type"))
            self.assertIn("<h1>", page.decode())

    def test_model_spotlight_pages(self):
        links = re.findall(r'href="(/blog/spotlight-[^"]+)"', self.c.call("GET", "/blog")[1].decode())
        self.assertTrue(links)
        st, page, _ = self.c.call("GET", links[0])
        self.assertEqual(st, 200)
        self.assertIn("Facts", page.decode())

    def test_unknown_post_404s(self):
        self.assertEqual(self.c.call("GET", "/blog/nope")[0], 404)
        self.assertEqual(self.c.call("GET", "/blog/spotlight-nope")[0], 404)

    def test_escaping(self):
        self.assertNotIn("<script>", blog.table(["h"], [[blog.esc("<script>")]]))


class BlogCloudTests(BlogTests):
    MODE = "cloud"


if __name__ == "__main__":
    unittest.main()
