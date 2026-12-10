"""Alias routes: best-fit routes, pinning, fallbacks and request filtering; the retired gateway answers 410 and holds no keys."""

import json
import sqlite3
import time
import unittest

from lom import db, plans, router, tenants
from lom import picks as picks_mod
from tests import helpers
from tests.test_server import Client, ServerCase


def row(mid, tools=True, ctx=128000, gateway=True):
    chans = {"openrouter": [{"in": 1.0, "out": 4.0, "provider": "X", "note": None}]} if gateway else {"nous": [{"in": 1.0, "out": 4.0}]}
    return {"id": mid, "base": mid.split(":")[0], "name": mid, "tools": tools, "ctx": ctx, "reasoning": False,
            "cost": {"lowest": {"blended": 1.75, "in": 1.0, "out": 4.0, "channel": "openrouter", "provider": "X"}, "channels": chans}}


class ChooseTests(unittest.TestCase):
    BY = {m: row(m) for m in ("a/top", "a/old", "a/third")}
    CFG = dict(router.DEFAULTS)

    def test_first_route_is_the_top_pick(self):
        self.assertEqual(router._choose(self.CFG, ["a/top", "a/old"], {}, self.BY), ("a/top", "top pick"))

    def test_a_route_follows_the_best_fit_however_small_the_gain(self):
        # no switch threshold: the route is always the mode's #1 fit, so the alias, the Auto-Chooser's default model and
        # the Modes card's Best fit model agree
        model, why = router._choose(self.CFG, ["a/top", "a/old"], {"model": "a/old"}, self.BY)
        self.assertEqual((model, why), ("a/top", "switched to the new top pick"))
        self.assertEqual(router._choose(self.CFG, ["a/top", "a/old"], {"model": "a/top"}, self.BY), ("a/top", "top pick"))

    def test_a_route_that_is_no_longer_eligible_switches_immediately(self):
        model, _ = router._choose(self.CFG, ["a/top", "a/third"], {"model": "a/old"}, self.BY)
        self.assertEqual(model, "a/top")

    def test_pinned_routes_and_their_safety_net(self):
        cfg = {**self.CFG, "mode": "pinned", "pinned": "a/third"}
        self.assertEqual(router._choose(cfg, ["a/top"], {}, self.BY), ("a/third", "pinned"))
        model, why = router._choose({**cfg, "pinned": "gone/model"}, ["a/top"], {}, self.BY)
        self.assertEqual(model, "a/top")
        self.assertIn("not purchasable", why)

    def test_no_candidates(self):
        self.assertEqual(router._choose(self.CFG, [], {}, self.BY)[0], None)

    def test_routes_from_the_switch_threshold_era_are_recomputed(self):
        self.assertTrue(router.needs_update({}))
        self.assertTrue(router.needs_update({"Coding": {"model": "a/old", "min_gain": 1.0}}))
        self.assertFalse(router.needs_update({"Coding": {"model": "a/top"}}))


class ChainTests(unittest.TestCase):
    BY = {"m/route": row("m/route", tools=False, ctx=32000), "m/fb1": row("m/fb1"), "m/fb2": row("m/fb2", gateway=False),
          "m/spare": row("m/spare", ctx=1_000_000)}
    ROUTE = {"model": "m/route", "fallbacks": ["m/fb1", "m/fb2"], "pool": ["m/fb1", "m/fb2", "m/spare"]}

    def test_plain_request_uses_route_then_fallbacks(self):
        self.assertEqual(router.serving_chain(self.ROUTE, self.BY, {}), ["m/route", "m/fb1", "m/fb2"])

    def test_tool_calls_and_long_prompts_filter_the_chain(self):
        self.assertEqual(router.serving_chain(self.ROUTE, self.BY, {"tools": True}), ["m/fb1", "m/fb2", "m/spare"])
        self.assertEqual(router.serving_chain(self.ROUTE, self.BY, {"context": 500_000}), ["m/spare"])


class ConfigTests(unittest.TestCase):
    def test_validation(self):
        self.assertEqual(router.parse_config({}), router.DEFAULTS)
        self.assertEqual(router.parse_config({"mode": "pinned", "pinned": "a/b", "fallbacks": 4})["pinned"], "a/b")
        # the retired switch threshold is ignored, not an error, so older clients keep working
        self.assertEqual(router.parse_config({"min_gain": 3}), router.DEFAULTS)
        for bad in ({"mode": "x"}, {"mode": "pinned"}, {"fallbacks": 9}, {"fallbacks": True}, []):
            with self.assertRaises(ValueError, msg=bad):
                router.parse_config(bad)

    @helpers.capped_free
    def test_plan_gates(self):
        free, pro = {"plan": "free", "plan_status": "active"}, {"plan": "pro", "plan_status": "active"}
        with self.assertRaises(plans.Upgrade):
            router.parse_config({"mode": "pinned", "pinned": "a/b"}, free)
        with self.assertRaises(plans.Upgrade):
            router.parse_config({"fallbacks": 4}, free)
        router.parse_config({"mode": "pinned", "pinned": "a/b", "fallbacks": 3}, pro)
        # a downgrade clamps stored controls instead of breaking the route
        eff = router.effective_config(free, {"mode": "pinned", "pinned": "a/b", "min_gain": 5, "fallbacks": 3})
        self.assertEqual(eff, {"mode": "auto", "pinned": None, "fallbacks": 3})


class RouteStateTests(unittest.TestCase):
    def setUp(self):
        self.env = helpers.Env("cloud")
        db.run("INSERT INTO workspaces (id, name, plan, created_at) VALUES ('ws_r', 'R', 'pro', 0)")
        tenants.init_workspace("ws_r")
        self.ws = db.one("SELECT * FROM workspaces WHERE id='ws_r'")

    def tearDown(self):
        self.env.stop()

    def test_routes_follow_picks_and_record_changes(self):
        tenants.recompute(self.ws)
        r = router.load("ws_r")[0]["Cheap"]
        self.assertEqual((r["model"], r["fallbacks"], r["mode"]), ("acme/alpha-1", ["acme/gamma-2"], "auto"))
        tenants.set_route(self.ws, "Cheap", {"mode": "pinned", "pinned": "acme/gamma-2"})
        r = router.load("ws_r")[0]["Cheap"]
        self.assertEqual((r["model"], r["reason"], r["fallbacks"]), ("acme/gamma-2", "pinned", ["acme/alpha-1"]))
        hist = [h for h in tenants.history(self.ws) if h["kind"] == "route"]
        self.assertEqual((hist[0]["from_model"], hist[0]["to_model"]), ("acme/alpha-1", "acme/gamma-2"))

    def test_every_mode_default_model_is_its_best_fit(self):
        # the model the Modes card shows as Best fit model (the #1 of the picks) is the alias route and the Auto-Chooser's
        # default model for the mode, for every mode
        tenants.recompute(self.ws)
        defs = tenants.effective_defs(tenants.clean(tenants.get_settings("ws_r")[0]))
        picks = picks_mod.score_workspace(tenants.view_for(self.ws), defs)
        routes = router.load("ws_r")[0]
        for m in tenants.chooser_modes(self.ws)[1]:
            if m["source"] != "workspace":
                continue
            best = (picks[m["name"]]["shortlist"] or [None])[0]
            self.assertEqual(routes[m["name"]]["model"], best, m["name"])
            self.assertEqual((m["default_model"] or {}).get("model"), best, m["name"])

    def test_a_route_held_under_the_old_switch_threshold_moves_to_the_best_fit(self):
        tenants.recompute(self.ws)
        routes, _ = router.load("ws_r")
        routes["Cheap"].update(model="acme/gamma-2", min_gain=1.0, reason="holding: the top pick is only +0.5 fit (switch threshold 1)")
        db.run("UPDATE ws_routes SET data=? WHERE workspace_id='ws_r'", json.dumps(routes))
        dm = next(m for m in tenants.chooser_modes(self.ws)[1] if m["name"] == "Cheap")["default_model"]
        self.assertEqual(dm["model"], "acme/alpha-1")
        r = router.load("ws_r")[0]["Cheap"]
        self.assertEqual(r["model"], "acme/alpha-1")
        self.assertNotIn("min_gain", r)

    def test_resolve_and_request_constraints(self):
        tenants.recompute(self.ws)
        out = router.resolve(self.ws, "cheap", self.env.snap)
        self.assertEqual((out["alias"], out["model"], [f["model"] for f in out["fallbacks"]]), ("Cheap", "acme/alpha-1", ["acme/gamma-2"]))
        with self.assertRaises(KeyError):
            router.resolve(self.ws, "Nope", self.env.snap)


class KeyPurgeTests(unittest.TestCase):
    def test_the_migration_deletes_stored_provider_keys(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute("CREATE TABLE schema_version (version INTEGER NOT NULL)")
        for i, sql in enumerate(db.MIGRATIONS[:2], start=1):           # a database from before the gateway was retired
            conn.executescript("BEGIN;" + sql + ";COMMIT;")
        conn.execute("INSERT INTO schema_version VALUES (2)")
        conn.execute("INSERT INTO workspaces (id, name, plan, created_at) VALUES ('w', 'W', 'free', 0)")
        conn.execute("INSERT INTO provider_keys VALUES ('w', 'openrouter', 'sealed', 'abcd', 0)")
        db.migrate(conn)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM provider_keys").fetchone()[0], 0)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM chooser_log").fetchone()[0], 0)


class RetiredGatewayTests(ServerCase):
    MODE = "cloud"

    def setUp(self):
        super().setUp()
        self.c.call("POST", "/api/auth/signup", {"email": f"g{time.time_ns()}@example.com", "password": "correcthorse"})
        self.key = self.c.call("POST", "/api/keys", {"name": "agent"})[1]["key"]
        self.agent = Client(self.port)

    def test_chat_completions_is_gone_and_no_keys_are_accepted(self):
        st, out, _ = self.agent.call("POST", "/v1/chat/completions", {"model": "Cheap", "messages": [{"role": "user", "content": "hi"}]},
                                     headers={"Authorization": f"Bearer {self.key}", "X-Requested-With": ""})
        self.assertEqual((st, out["error"]["code"]), (410, "gateway_retired"))
        self.assertIn("/v1/choose", out["error"]["message"])
        st, _, _ = self.c.call("PUT", "/api/routing/providers/openrouter", {"key": "sk-or-v1-" + "k" * 30})
        self.assertEqual(st, 410)
        self.assertEqual(db.one("SELECT COUNT(*) AS n FROM provider_keys")["n"], 0)
        routing = self.c.call("GET", "/api/routing")[1]
        self.assertNotIn("providers", routing)

    def test_resolve_api_and_openai_model_list(self):
        h = {"Authorization": f"Bearer {self.key}"}
        st, out, r = self.agent.call("GET", "/v1/routes/Cheap?tools=1", headers=h)
        self.assertEqual((st, out["model"], out["ttl_seconds"]), (200, "acme/alpha-1", router.TTL))
        self.assertTrue(r.getheader("ETag"))
        self.assertEqual(self.agent.call("GET", "/v1/routes/Cheap?context=999999999", headers=h)[1]["model"], None)
        st, models, _ = self.agent.call("GET", "/v1/models", headers=h)
        self.assertEqual((models["object"], models["data"][0]["id"], models["data"][0]["lom"]["routes_to"]), ("list", "Cheap", "acme/alpha-1"))
        self.assertIn("Cheap", self.agent.call("GET", "/v1/routes", headers=h)[1]["routes"])

    @helpers.capped_free
    def test_route_controls_are_gated_on_free(self):
        st, out, _ = self.c.call("PUT", "/api/routing/routes/Cheap", {"mode": "pinned", "pinned": "acme/gamma-2"})
        self.assertEqual((st, out["feature"]), (402, "routing_controls"))
        self.c.call("POST", "/api/billing/checkout", {"plan": "pro"})
        st, out, _ = self.c.call("PUT", "/api/routing/routes/Cheap", {"mode": "pinned", "pinned": "acme/gamma-2", "fallbacks": 3})
        self.assertEqual((st, out["routes"]["Cheap"]["model"]), (200, "acme/gamma-2"))


if __name__ == "__main__":
    unittest.main()
