"""Approved providers per workspace: validation, a workspace's slice of the market, and the settings API."""

import copy
import json
import time
import unittest
from unittest import mock

import server
from modelfit import build as B
from modelfit import providers, scoring as sc, tenants, view
from tests import helpers
from tests.test_build import RAW, cfg
from tests.test_server import Client, ServerCase

FULL = {"openrouter", "nous", "acme_direct"}


def build_snapshot(approved=None):
    c = cfg()
    if approved is not None:
        c["approved_providers"] = approved
    with mock.patch.object(B, "load_raw", side_effect=lambda n: RAW.get(n)), mock.patch.object(B, "load_status", return_value={}):
        return B.build(c, now=helpers.NOW)


class ProviderListTests(unittest.TestCase):
    def test_parse_cleans_and_validates(self):
        c = {"approved_providers": ["openrouter", "nous"]}
        self.assertEqual(providers.parse([" OpenRouter", "nous", "openrouter", ""], c), ["openrouter", "nous"])
        self.assertEqual(providers.parse([], c), [])
        for bad in ("openrouter", [1], None, {"a": 1}):
            with self.assertRaises(ValueError, msg=bad):
                providers.parse(bad, c)
        with self.assertRaisesRegex(ValueError, "unknown provider: nope"):
            providers.parse(["nope"], c)
        with self.assertRaisesRegex(ValueError, "not offered on this deployment: anthropic"):
            providers.parse(["openrouter", "anthropic"], c)  # a real provider, but config.json doesn't offer it
        self.assertEqual(providers.parse(["anthropic"], {}), ["anthropic"])  # no ceiling: everything is offered

    def test_state(self):
        c = {"approved_providers": ["openrouter", "nous", "anthropic"]}
        st = providers.state(c, None)
        self.assertEqual((st["offered"], st["approved"], st["overridden"]), (["anthropic", "nous", "openrouter"],) * 2 + (False,))
        st = providers.state(c, ["nous", "anthropic", "xai"])  # xai is no longer offered: ignored
        self.assertEqual((st["approved"], st["overridden"]), (["anthropic", "nous"], True))
        self.assertEqual(st["catalog"]["openrouter"], {"label": "OpenRouter", "kind": "router"})


class ViewTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.snap = build_snapshot()

    def ids(self, snap):
        return sorted(m["id"] for m in snap["models"])

    def test_a_slice_prices_like_a_build_with_only_those_providers_approved(self):
        # Same models and prices as a build with only those providers approved. Scores deliberately differ: a build
        # rescales benchmarks to the smaller market, a slice keeps the global scale so a score means the same everywhere.
        for approved in (["openrouter"], ["nous"], ["acme_direct"], ["nous", "acme_direct"]):
            v, built = view.restrict(self.snap, set(approved)), build_snapshot(approved)
            self.assertEqual(self.ids(v), self.ids(built), approved)
            for a, b in zip(v["models"], built["models"]):
                self.assertEqual(a["cost"], b["cost"], (approved, a["id"]))
                self.assertEqual(a["free"], b["free"], (approved, a["id"]))
        orig = {m["id"]: m for m in self.snap["models"]}
        for m in view.restrict(self.snap, {"nous"})["models"]:
            self.assertEqual(m["scores"], orig[m["id"]]["scores"])  # the global scale
            self.assertEqual(m["fit"], orig[m["id"]]["fit"])

    def test_everything_offered_changes_nothing(self):
        v = view.restrict(self.snap, FULL)
        self.assertEqual(self.ids(v), self.ids(self.snap))
        self.assertEqual([m["cost"]["lowest"] for m in v["models"]], [m["cost"]["lowest"] for m in self.snap["models"]])

    def test_prices_are_recomputed_from_what_is_left(self):
        v = {m["id"]: m for m in view.restrict(self.snap, {"openrouter"})["models"]}
        low = v["acme/alpha-1"]["cost"]["lowest"]  # Nous Portal's cheaper promo price is gone
        self.assertEqual((low["via"], low["provider"]), ("openrouter", "OkHost"))
        self.assertNotIn("nous", v["acme/alpha-1"]["cost"]["channels"])
        self.assertNotIn("acme/nous-only", v)
        cat = next(iter(v["acme/alpha-1"]["scores"]))
        self.assertAlmostEqual(v["acme/alpha-1"]["usd_per_100"][cat], sc.usd_per_100(low["blended"], v["acme/alpha-1"]["scores"][cat]["s"], 5), places=3)

    def test_empty_set_and_flags(self):
        v = view.restrict(self.snap, set())
        self.assertEqual((v["models"], v["_view"], v["config"]["providers"]["approved"]), ([], True, []))
        self.assertTrue(v["alias_picks"]["Cheap"]["shortlist"] == [])
        self.assertNotIn("_view", self.snap)  # the shared snapshot is never modified
        self.assertEqual(len(self.snap["models"]), len(build_snapshot()["models"]))


class WorkspaceTests(unittest.TestCase):
    def setUp(self):
        self.env = helpers.Env()
        self.ws = tenants.selfhost_workspace()

    def tearDown(self):
        self.env.stop()

    def test_default_is_the_full_snapshot_and_a_list_is_a_cached_slice(self):
        snap = tenants.snapshot()
        self.assertIs(tenants.snapshot_for(self.ws), snap)
        tenants.set_approved_providers(self.ws, ["nous"])
        v = tenants.snapshot_for(self.ws)
        self.assertIsNot(v, snap)
        self.assertTrue(all(m["cost"]["lowest"]["via"] == "nous" for m in v["models"]))
        self.assertIs(tenants.snapshot_for(self.ws), v)  # cached
        self.assertIs(tenants.snapshot_for(self.ws, v), v)  # a slice is never sliced again
        self.assertEqual(json.loads(tenants.snapshot_json_for(self.ws))["config"]["providers"]["approved"], ["nous"])
        tenants.set_approved_providers(self.ws, None)
        self.assertIs(tenants.snapshot_for(self.ws), snap)

    def test_recommendations_and_routes_follow_the_workspace(self):
        before = tenants.recompute(self.ws)
        tenants.set_approved_providers(self.ws, ["nous"])
        recs = tenants.recommendations(self.ws["id"])
        self.assertEqual(recs["approved_providers"], ["nous"])
        for e in recs["aliases"].values():
            self.assertTrue(all(p["cost"]["via"] == "nous" for p in e["picks"]))
        self.assertNotEqual(before["approved_providers"], recs["approved_providers"])

    def test_settings_validate_and_survive_cleaning(self):
        for bad in (["nope"], "nous", [3]):
            with self.assertRaises(ValueError):
                tenants.set_approved_providers(self.ws, bad)
        tenants.set_approved_providers(self.ws, [])
        data, _, _ = tenants.get_settings(self.ws["id"])
        self.assertEqual(tenants.clean(data)["approved_providers"], [])
        self.assertEqual(tenants.snapshot_for(self.ws)["models"], [])
        data["approved_providers"] = "junk"
        self.assertIsNone(tenants.clean(data)["approved_providers"])


class SelfhostApiTests(ServerCase):
    def setUp(self):
        super().setUp()
        tenants.set_approved_providers(tenants.selfhost_workspace(), None)

    def test_get_describes_the_setting(self):
        st, out, _ = self.c.call("GET", "/api/providers")
        self.assertEqual(st, 200)
        self.assertTrue(out["editable"] and not out["overridden"])
        self.assertEqual(out["approved"], out["offered"])
        self.assertEqual(out["models"], len(self.env.snap["models"]))

    def test_save_slices_every_view_of_the_market_and_reset_restores_it(self):
        full = len(self.env.snap["models"])
        st, out, _ = self.c.call("PUT", "/api/providers", {"approved": ["Nous", "nous"]})
        self.assertEqual((st, out["approved"], out["overridden"], out["models_before"]), (200, ["nous"], True, full), out)
        self.assertLess(out["models"], full)
        snap = self.c.call("GET", "/api/snapshot")[1]
        self.assertEqual({m["cost"]["lowest"]["via"] for m in snap["models"]}, {"nous"})
        self.assertEqual(len(snap["models"]), out["models"])
        self.assertEqual(self.c.call("GET", "/v1/market")[1]["count"], out["models"])
        self.assertEqual(self.c.call("GET", "/v1/recommendations")[1]["approved_providers"], ["nous"])
        self.assertEqual(self.c.call("GET", "/api/workspace")[1]["approved_providers"], ["nous"])

        st, out, _ = self.c.call("PUT", "/api/providers", {"reset": True})
        self.assertEqual((st, out["overridden"], out["models"]), (200, False, full))
        self.assertEqual(len(self.c.call("GET", "/api/snapshot")[1]["models"]), full)

    def test_empty_list_leaves_nothing_to_pick(self):
        st, out, _ = self.c.call("PUT", "/api/providers", {"approved": []})
        self.assertEqual((st, out["approved"], out["models"]), (200, [], 0))

    def test_validation_and_csrf(self):
        for bad in ({"approved": ["nope"]}, {"approved": "nous"}, {"approved": [3]}, {}, {"other": 1}):
            self.assertEqual(self.c.call("PUT", "/api/providers", bad)[0], 400, bad)
        self.assertEqual(self.c.call("PUT", "/api/providers", {"approved": ["nous"]}, headers={"X-Requested-With": "x"})[0], 403)
        self.assertFalse(self.c.call("GET", "/api/providers")[1]["overridden"])

    def test_what_the_deployment_does_not_offer_cannot_be_approved(self):
        self.env.cfg["approved_providers"] = ["nous"]
        try:
            st, out, _ = self.c.call("PUT", "/api/providers", {"approved": ["openrouter"]})
            self.assertEqual(st, 400)
            self.assertIn("not offered", out["error"])
            self.assertEqual(self.c.call("PUT", "/api/providers", {"approved": ["nous"]})[0], 200)
        finally:
            self.env.cfg.pop("approved_providers")


class CloudApiTests(ServerCase):
    MODE = "cloud"

    def signup(self, client=None):
        client = client or self.c
        st, out, _ = client.call("POST", "/api/auth/signup", {"email": f"u{time.time_ns()}@example.com", "password": "correcthorse", "name": "Ada"})
        self.assertEqual(st, 201, out)

    def test_signed_out_can_read_but_not_write(self):
        st, out, _ = self.c.call("GET", "/api/providers")
        self.assertEqual((st, out["editable"], out["overridden"]), (200, False, False))
        self.assertEqual(self.c.call("PUT", "/api/providers", {"approved": ["nous"]})[0], 401)
        self.assertEqual(len(self.c.call("GET", "/api/snapshot")[1]["models"]), len(self.env.snap["models"]))

    def test_a_workspace_owner_edits_only_their_own_workspace(self):
        self.signup()
        other = Client(self.port)
        self.signup(other)
        st, out, _ = self.c.call("PUT", "/api/providers", {"approved": ["nous"]})
        self.assertEqual((st, out["editable"], out["approved"]), (200, True, ["nous"]), out)
        self.assertEqual({m["cost"]["lowest"]["via"] for m in self.c.call("GET", "/api/snapshot")[1]["models"]}, {"nous"})
        # the other workspace, and signed-out visitors, still see the whole market
        full = len(self.env.snap["models"])
        self.assertEqual(len(other.call("GET", "/api/snapshot")[1]["models"]), full)
        self.assertEqual(len(Client(self.port).call("GET", "/api/snapshot")[1]["models"]), full)
        self.assertFalse(other.call("GET", "/api/providers")[1]["overridden"])

    def test_members_can_read_but_not_change_the_list(self):
        self.signup()
        ws = tenants.snapshot_for  # noqa: F841 (documenting that reads are open)
        me = self.c.call("GET", "/api/me")[1]
        member = server.Ctx({"id": "u_member"}, {"id": me["workspace"]["id"]}, "member", "session")

        class H:
            def body(self, *a):
                return {"approved": ["nous"]}

        with self.assertRaises(server.ApiError) as cm:
            server.api_providers_save(H(), member)
        self.assertEqual(cm.exception.status, 403)
        out = server.api_providers(None, member)
        self.assertFalse(out["editable"])


if __name__ == "__main__":
    unittest.main()
