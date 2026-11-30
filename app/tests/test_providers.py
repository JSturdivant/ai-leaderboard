"""Approved providers: validation, the runtime override, and the settings API (self-hosted editable, cloud read-only)."""

import copy
import json
import os
import time
import unittest
from unittest import mock

import server
from modelfit import build as B
from modelfit import providers, scheduler, settings
from tests import helpers
from tests.test_build import RAW
from tests.test_server import ServerCase


def cfg_with(approved=None):
    c = copy.deepcopy(helpers.test_cfg())
    c["cost"]["primary_litellm_providers"] = {"acme_direct": ["acme"]}
    if approved is not None:
        c["approved_providers"] = approved
    return c


class OverrideTests(unittest.TestCase):
    def setUp(self):
        self.env = helpers.Env()

    def tearDown(self):
        self.env.stop()

    def test_parse_cleans_and_validates(self):
        c = cfg_with()
        self.assertEqual(providers.parse([" OpenRouter", "nous", "openrouter", ""], c), ["openrouter", "nous"])
        self.assertEqual(providers.parse(["openrouter", "*"], c), ["*"])
        self.assertEqual(providers.parse([], c), [])
        for bad in ("openrouter", [1], ["nope"], None, {"a": 1}):
            with self.assertRaises(ValueError, msg=bad):
                providers.parse(bad, c)

    def test_override_roundtrip_wins_over_the_config_default(self):
        c = cfg_with(["openrouter"])
        self.assertIsNone(providers.load_override())
        self.assertEqual(providers.apply_override(copy.deepcopy(c))["approved_providers"], ["openrouter"])
        providers.save_override(["anthropic", "nous"])
        self.assertEqual(providers.load_override(), ["anthropic", "nous"])
        self.assertEqual(providers.apply_override(copy.deepcopy(c))["approved_providers"], ["anthropic", "nous"])
        st = providers.state(providers.apply_override(copy.deepcopy(c)))
        self.assertEqual((st["approved"], st["overridden"], st["all"]), (["anthropic", "nous"], True, False))
        providers.clear_override()
        providers.clear_override()  # idempotent
        self.assertIsNone(providers.load_override())

    def test_a_corrupt_override_file_is_ignored(self):
        providers.override_path().parent.mkdir(parents=True, exist_ok=True)
        providers.override_path().write_text("{not json")
        self.assertIsNone(providers.load_override())
        providers.override_path().write_text(json.dumps({"approved": "openrouter"}))
        self.assertIsNone(providers.load_override())

    def test_state_lists_the_catalogue_and_the_default(self):
        st = providers.state(cfg_with())
        self.assertTrue(st["all"])
        self.assertEqual(st["approved"], sorted(st["catalog"]))
        self.assertEqual(st["catalog"]["openrouter"], {"label": "OpenRouter", "kind": "router"})
        self.assertEqual(st["catalog"]["anthropic"]["kind"], "lab")
        self.assertFalse(st["overridden"])

    def test_saving_an_override_triggers_a_rebuild(self):
        self.env.latest.write_text("{}")
        self.assertFalse(scheduler.needs_rebuild(False))
        time.sleep(0.02)
        providers.save_override(["openrouter"])
        os.utime(providers.override_path(), (time.time() + 5, time.time() + 5))
        self.assertTrue(scheduler.needs_rebuild(False))


class ApiMixin:
    """The server reads its config through load_config; give it the override merge the real one has."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env.cfg.update({k: v for k, v in cfg_with().items() if k in ("cost",)})
        cls.patches = [
            mock.patch.object(server, "load_config", side_effect=lambda: providers.apply_override(copy.deepcopy(cls.env.cfg))),
            mock.patch.object(server, "LATEST", cls.env.latest), mock.patch.object(B, "LATEST", cls.env.latest),
            mock.patch.object(B, "load_raw", side_effect=lambda n: RAW.get(n)), mock.patch.object(B, "load_status", return_value={}),
        ]
        for p in cls.patches:
            p.start()

    @classmethod
    def tearDownClass(cls):
        for p in cls.patches:
            p.stop()
        super().tearDownClass()

    def setUp(self):
        super().setUp()
        providers.clear_override()
        self.env.latest.write_text(json.dumps(self.env.snap))  # each test starts from the full market


class SelfhostProviderApiTests(ApiMixin, ServerCase):
    def test_get_describes_the_setting(self):
        st, out, _ = self.c.call("GET", "/api/providers")
        self.assertEqual(st, 200)
        self.assertTrue(out["editable"] and out["all"] and not out["overridden"])
        self.assertIn("openrouter", out["catalog"])
        self.assertEqual(out["models"], len(self.env.snap["models"]))

    def test_save_rebuilds_the_snapshot_and_reset_restores_it(self):
        st, out, _ = self.c.call("PUT", "/api/providers", {"approved": ["Nous", "nous"]})
        self.assertEqual((st, out["approved"], out["overridden"]), (200, ["nous"], True), out)
        self.assertLess(out["models"], out["models_before"])
        snap = json.loads(self.env.latest.read_text())
        self.assertEqual({m["cost"]["lowest"]["via"] for m in snap["models"]}, {"nous"})
        self.assertEqual(snap["config"]["providers"]["approved"], ["nous"])
        self.assertEqual(self.c.call("GET", "/api/providers")[1]["approved"], ["nous"])
        self.assertEqual(self.c.call("GET", "/v1/recommendations")[1]["approved_providers"], ["nous"])

        st, out, _ = self.c.call("PUT", "/api/providers", {"reset": True})
        self.assertEqual((st, out["overridden"], out["models"]), (200, False, len(self.env.snap["models"])))
        self.assertIsNone(providers.load_override())

    def test_empty_list_is_allowed_and_leaves_nothing_to_pick(self):
        st, out, _ = self.c.call("PUT", "/api/providers", {"approved": []})
        self.assertEqual((st, out["approved"], out["models"]), (200, [], 0))

    def test_validation(self):
        for bad in ({"approved": ["nope"]}, {"approved": "nous"}, {"approved": [3]}, {}, {"other": 1}):
            self.assertEqual(self.c.call("PUT", "/api/providers", bad)[0], 400, bad)
        self.assertIsNone(providers.load_override())

    def test_csrf_header_is_required_to_write(self):
        st, _, _ = self.c.call("PUT", "/api/providers", {"approved": ["nous"]}, headers={"X-Requested-With": "x"})
        self.assertEqual(st, 403)
        self.assertIsNone(providers.load_override())


class CloudProviderApiTests(ApiMixin, ServerCase):
    MODE = "cloud"

    def signup(self):
        st, out, _ = self.c.call("POST", "/api/auth/signup", {"email": f"u{time.time_ns()}@example.com", "password": "correcthorse", "name": "Ada"})
        self.assertEqual(st, 201, out)

    def test_visible_but_read_only_in_the_cloud(self):
        st, out, _ = self.c.call("GET", "/api/providers")
        self.assertEqual((st, out["editable"]), (200, False))
        self.signup()
        st, out, _ = self.c.call("PUT", "/api/providers", {"approved": ["nous"]})
        self.assertEqual(st, 403, out)
        self.assertIsNone(providers.load_override())

    def test_signed_out_cannot_write(self):
        self.assertEqual(self.c.call("PUT", "/api/providers", {"approved": ["nous"]})[0], 401)

if __name__ == "__main__":
    unittest.main()
