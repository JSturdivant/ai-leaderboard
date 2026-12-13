"""The cost basis learned from usage (lom/workload.py, docs/COST_BASIS.md): the cache-aware blend, the estimate from
token sums, decay, publishing with hysteresis, the workspace's preference, the views priced on it, and the Auto-Chooser's
answer-length estimate from the workspace's and the session's own answers."""

import json
import math
import unittest

from lom import build, calibration, chooser, chooserlog, db, tenants
from lom import scoring as sc
from lom import workload as W
from tests import helpers
from tests.test_chooser import CODE, market
from tests.test_server import ServerCase

STD = {"input": 3, "output": 1}
AGENT = {"input": 0.25, "cached": 0.72, "output": 0.03}   # a coding agent: mostly cached input, little output


def sums(calls, inp, cacheable, billed=0, prompt=0, output=0, est=0, est_in=0, est_out=0):
    return {"calls": calls, "input": inp, "cacheable": cacheable, "billed_calls": billed, "billed_prompt": prompt,
            "billed_output": output, "est_calls": est, "est_input": est_in, "est_output": est_out}


class BlendTests(unittest.TestCase):
    def test_the_standard_blend_is_unchanged(self):
        self.assertAlmostEqual(sc.blended(1.0, 4.0, STD), 1.75)
        self.assertAlmostEqual(sc.blended(1.0, 4.0, STD, 0.1), 1.75)          # no cached share: the cache price is unused
        self.assertAlmostEqual(sc.offer_blended({"in": 1.0, "out": 4.0, "cr": 0.1}, STD), 1.75)

    def test_cached_input_is_priced_at_the_cache_read_price_or_the_input_price_without_one(self):
        self.assertAlmostEqual(sc.blended(1.0, 4.0, AGENT, 0.1), 0.25 + 0.072 + 0.12)
        self.assertAlmostEqual(sc.blended(1.0, 4.0, AGENT), 0.25 + 0.72 + 0.12)

    def test_an_agent_workload_prefers_the_offer_with_cheap_cache_reads(self):
        caching = {"in": 1.0, "out": 4.0, "cr": 0.1, "provider": "A", "note": None, "via": "openrouter"}
        plain = {"in": 0.6, "out": 4.0, "cr": None, "provider": "B", "note": None, "via": "openrouter"}
        chan = {"openrouter": [caching, plain]}
        self.assertEqual(build.lowest_price(chan, STD)[2]["provider"], "B")    # 3:1 says the plain offer is cheaper
        self.assertEqual(build.lowest_price(chan, AGENT)[2]["provider"], "A")  # the agent's real mix says otherwise

    def test_describe_and_normalise(self):
        self.assertEqual(W.describe(STD), {"input_per_output": 3.0, "cached_share": 0.0, "label": "3:1 input:output"})
        d = W.describe(AGENT)
        self.assertEqual(d["label"], "32:1 input:output, 74% of input cached")
        self.assertIsNone(W.normalise({"input": 1, "output": 0}))
        self.assertIsNone(W.normalise({"input": -1, "output": 1}))
        self.assertAlmostEqual(sum(W.normalise({"input": 2, "cached": 5, "output": 1}).values()), 1.0)


class EstimateTests(unittest.TestCase):
    def test_no_data_is_the_deployment_default(self):
        e = W.estimate({}, STD)
        self.assertEqual(e["mix"], {"input": 0.75, "cached": 0.0, "output": 0.25})
        self.assertEqual(e["weight"], {"cached_share": 0.0, "output_per_input": 0.0})

    def test_a_few_calls_barely_move_it_and_many_calls_dominate(self):
        few = W.estimate(sums(3, 3 * 40_000, 3 * 36_000, 3, 3 * 40_000, 3 * 400), STD)
        many = W.estimate(sums(3000, 3000 * 40_000, 3000 * 36_000, 3000, 3000 * 40_000, 3000 * 400), STD)
        self.assertLess(few["cached_share"], 0.15)
        self.assertAlmostEqual(many["cached_share"], 0.9, delta=0.01)
        self.assertAlmostEqual(many["output_per_input"], 0.01, delta=0.0005)
        # the prior's weight: linear for the cached share, log-space for the ratio
        self.assertAlmostEqual(few["cached_share"], 3 * 0.9 / (3 + W.PRIOR_CALLS), places=3)
        self.assertAlmostEqual(math.log(few["output_per_input"]),
                               (3 * math.log(0.01) + W.PRIOR_CALLS * math.log(1 / 3)) / (3 + W.PRIOR_CALLS), places=3)

    def test_token_sums_not_averages_of_ratios(self):
        # one 200k-token call with 2k out and nine 1k-token calls with 1k out each: tokens, not calls, set the ratio
        e = W.estimate(sums(10_000, 1, 0, 10_000, 200_000 + 9 * 1_000, 2_000 + 9 * 1_000), STD)
        self.assertAlmostEqual(e["observed"]["billed_output_per_input"], 11_000 / 209_000, places=5)

    def test_billed_answers_outweigh_the_choosers_estimates(self):
        e = W.estimate(sums(1000, 1000, 0, 1000, 1000, 10, 1000, 1000, 1000), STD)
        expect = math.exp((1000 * math.log(0.01) + W.EST_WEIGHT * 1000 * math.log(1.0) + W.PRIOR_CALLS * math.log(1 / 3))
                          / (1000 + W.EST_WEIGHT * 1000 + W.PRIOR_CALLS))
        self.assertAlmostEqual(e["output_per_input"], expect, places=4)

    def test_decay_halves_the_sums_every_half_life(self):
        d = W.decay(sums(100, 1000, 500), 0, W.HALF_LIFE_DAYS * 86400)
        self.assertAlmostEqual(d["calls"], 50)
        self.assertAlmostEqual(d["cacheable"], 250)
        # shares are unchanged by decay alone: only new calls move them
        self.assertEqual(W.estimate(d, STD)["observed"], W.estimate(sums(100, 1000, 500), STD)["observed"])


class ObservationTests(unittest.TestCase):
    CONV = {"prefix_tokens": 30_000, "new_tokens": 2_000, "cache_ttl_seconds": 300, "context_reset": False}

    def test_the_first_call_of_a_session_has_nothing_cached(self):
        self.assertEqual(W.request_tokens({}, self.CONV), (32_000, 0.0))

    def test_a_continuing_call_repeats_its_prefix_while_the_cache_lives(self):
        self.assertEqual(W.request_tokens({"cached_tokens": 30_000, "seconds_since_last_request": 12}, self.CONV), (32_000, 30_000))
        self.assertEqual(W.request_tokens({"cached_tokens": None}, self.CONV, current_model="coder/pro"), (32_000, 30_000))
        self.assertEqual(W.request_tokens({"cached_tokens": 30_000, "seconds_since_last_request": 900}, self.CONV)[1], 0.0)
        self.assertEqual(W.request_tokens({"cached_tokens": 500}, self.CONV)[1], 0.0)                 # below the minimum
        self.assertEqual(W.request_tokens({"cached_tokens": 4_000}, {**self.CONV, "context_reset": True})[1], 4_000)
        self.assertEqual(W.request_tokens({}, {**self.CONV, "context_reset": True}, current_model="coder/pro")[1], 0.0)

    def test_billed_answers_leave_thinking_out(self):
        self.assertEqual(W.billed_tokens({"prompt_tokens": 5000, "output_tokens": 1200, "reasoning_tokens": 900}), (5000, 300))
        self.assertEqual(W.billed_tokens({"prompt_tokens": 5000, "output_tokens": 300, "reasoning_tokens": 900}), (5000, 300))
        self.assertEqual(W.billed_tokens({"prompt_tokens": 5000, "output_tokens": 300}), (5000, 300))
        self.assertIsNone(W.billed_tokens({"output_tokens": 300}))
        self.assertIsNone(W.billed_tokens(None))


class PreferenceTests(unittest.TestCase):
    def test_parse(self):
        self.assertIsNone(W.parse_preference(None))
        self.assertEqual(W.parse_preference({"basis": "standard"}), {"basis": "standard"})
        got = W.parse_preference({"basis": "custom", "custom": {"input": 1, "cached": 2, "output": 1}})
        self.assertEqual(got, {"basis": "custom", "custom": {"input": 0.25, "cached": 0.5, "output": 0.25}})
        for bad in ({"basis": "cheap"}, {"basis": "custom"}, {"basis": "custom", "custom": {"input": 1}},
                    {"basis": "custom", "custom": {"input": 1, "output": True}}, {"basis": "custom", "custom": {"in": 1, "output": 1}}, "usage"):
            with self.assertRaises(ValueError):
                W.parse_preference(bad)

    def test_resolve(self):
        self.assertEqual(W.resolve(None, None, STD)[1]["source"], "standard")    # usage, nothing learned yet
        blend, info = W.resolve(None, AGENT, STD)
        self.assertEqual((blend, info["source"], info["preference"]), (AGENT, "usage", "usage"))
        self.assertEqual(W.resolve({"basis": "standard"}, AGENT, STD)[0], STD)
        self.assertEqual(W.resolve({"basis": "custom", "custom": {"input": 0.5, "cached": 0, "output": 0.5}}, AGENT, STD)[1]["source"], "custom")


class AnswerTests(unittest.TestCase):
    def test_no_history_is_the_triage(self):
        n, d = W.answer_estimate(800, "medium")
        self.assertEqual((n, d["basis"], d["workspace_factor"]), (800, "triage", 1.0))

    def test_the_workspace_factor_and_the_session_refine_it(self):
        cal = {"output": {"medium": (0.25, 10_000)}}
        n, d = W.answer_estimate(800, "medium", cal)
        self.assertAlmostEqual(n, 800 * 0.25 ** (10_000 / (10_000 + calibration.PRIOR_N)), delta=1)
        self.assertEqual(d["basis"], "learned")
        base = n
        n2, d2 = W.answer_estimate(800, "medium", cal, {"calls": 12, "tokens": 90})
        self.assertAlmostEqual(n2, math.exp((12 * math.log(90) + W.SESSION_PRIOR_N * math.log(base)) / 16), delta=1)
        self.assertEqual(d2["session_weight"], 0.75)
        self.assertEqual(W.answer_estimate(800, "low", cal)[0], 800)   # another complexity has learned nothing

    def test_the_chooser_uses_it_and_says_so(self):
        req, ctx = chooser.parse({"messages": CODE})
        plain = chooser.choose(market(), req, ctx)
        req, ctx = chooser.parse({"messages": CODE})
        ctx.update(calibration={"output": {plain["triage"]["complexity"]: (0.2, 100_000)}}, answer_history={"calls": 20, "tokens": 120})
        short = chooser.choose(market(), req, ctx)
        self.assertEqual(plain["assumptions"]["output_estimate"]["basis"], "triage")
        self.assertEqual(plain["assumptions"]["output_tokens"], plain["assumptions"]["output_estimate"]["tokens"])
        est = short["assumptions"]["output_estimate"]
        self.assertEqual((est["basis"], est["session_calls"]), ("learned", 20))
        self.assertLess(short["assumptions"]["output_tokens"], plain["assumptions"]["output_tokens"] / 3)
        req, ctx = chooser.parse({"messages": CODE, "metadata": {"expected_output_tokens": 999}})
        self.assertEqual(chooser.choose(market(), req, ctx)["assumptions"]["output_estimate"], {"tokens": 999, "basis": "client"})

    def test_max_output_tokens_caps_the_learned_estimate(self):
        req, ctx = chooser.parse({"messages": CODE, "metadata": {"max_output_tokens": 200}})
        ctx["answer_history"] = {"calls": 50, "tokens": 5000}
        est = chooser.choose(market(), req, ctx)["assumptions"]["output_estimate"]
        self.assertEqual((est["tokens"], est["capped_by_max_output_tokens"]), (200, True))


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.env = helpers.Env("selfhost")
        self.ws = tenants.selfhost_workspace()["id"]

    def tearDown(self):
        self.env.stop()

    def call(self, now, cached=36_000, out=300):
        return W.observe(self.ws, STD, cache={"cached_tokens": cached, "seconds_since_last_request": 5},
                         conversation={"prefix_tokens": 38_000, "new_tokens": 2_000, "cache_ttl_seconds": 300},
                         answer_tokens=400, last_call={"model": "coder/pro", "prompt_tokens": 40_000, "output_tokens": out}, now=now)

    def test_published_after_enough_calls_then_only_on_material_moves(self):
        t = 1_000_000.0
        got = [self.call(t + i) for i in range(W.MIN_CALLS)]
        self.assertTrue(all(g is None for g in got[:-1]))
        first = got[-1]
        self.assertEqual(W.published(self.ws), W.normalise(first))
        # half the workspace's own 90% cached share, half the default's 0%
        self.assertAlmostEqual(W.describe(first)["cached_share"], 0.45, delta=0.01)
        t1, R = t + W.MIN_CALLS - 1, W.REPUBLISH_SECONDS
        # the same workload an hour later: nothing material moved, nothing republished
        self.assertIsNone(self.call(t1 + R + 1))
        # the workload changes (no more cache hits, longer answers): the first material move publishes...
        got = [(t1 + R + 2 + i, self.call(t1 + R + 2 + i, cached=0, out=4000)) for i in range(40)]
        t2, second = next((at, g) for at, g in got if g)
        self.assertTrue(W.moved(first, second))
        self.assertGreater(second["output"], first["output"])     # longer answers moved first (the 10% ratio rule)
        # ...then further moves wait out the hour
        self.assertTrue(all(g is None for at, g in got if at > t2))
        for i in range(200):
            self.assertIsNone(self.call(t2 + 100 + i, cached=0, out=4000))
        third = self.call(t2 + R + 1, cached=0, out=4000)
        self.assertIsNotNone(third)
        self.assertLess(third["cached"], second["cached"])
        st = W.state(self.ws, STD, now=t2 + R + 1)
        self.assertEqual(st["published"], third)
        self.assertGreater(st["live"]["calls"], 200)

    def test_the_beta_key_learns_nothing(self):
        self.assertIsNone(W.observe(None, STD, conversation={"prefix_tokens": 5000, "new_tokens": 10}))
        self.assertIsNone(W.session_before(None, "s", None))

    def test_a_sessions_answers_teach_it_and_the_workspace(self):
        self.assertIsNone(W.session_before(self.ws, "s1", None))
        W.session_after(self.ws, "s1", 800, "medium")
        hist = W.session_before(self.ws, "s1", {"model": "coder/pro", "prompt_tokens": 9000, "output_tokens": 200})
        self.assertEqual(hist, {"calls": 1, "tokens": 200})
        r, n = calibration.load(self.ws)["output"]["medium"]
        self.assertEqual((round(r, 4), n), (0.25, 1))
        # usage with no prediction pending updates the session but not the workspace factor
        hist = W.session_before(self.ws, "s1", {"model": "coder/pro", "prompt_tokens": 9000, "output_tokens": 800})
        self.assertEqual(hist, {"calls": 2, "tokens": 400})
        self.assertEqual(calibration.load(self.ws)["output"]["medium"][1], 1)
        self.assertEqual(W.prune_sessions(now=10 ** 12), 1)


class ViewTests(unittest.TestCase):
    """A workspace's view of the market is priced on its cost basis; the snapshot itself stays on the standard one."""

    def setUp(self):
        self.env = helpers.Env("selfhost")
        self.ws = tenants.selfhost_workspace()

    def tearDown(self):
        self.env.stop()

    def publish(self, mix):
        db.run("INSERT INTO workload_mix (workspace_id, data, published, published_at, updated_at) VALUES (?,?,?,?,?) "
               "ON CONFLICT(workspace_id) DO UPDATE SET published=excluded.published", self.ws["id"], "{}", json.dumps(mix), 1.0, 1.0)

    def test_the_standard_basis_is_the_snapshot_itself(self):
        snap = tenants.snapshot()
        self.assertIs(tenants.view_for(self.ws, snap), snap)
        self.assertEqual(tenants.cost_basis(self.ws, snap)[1]["source"], "standard")

    def test_a_learned_basis_reprices_the_workspace_view(self):
        snap = tenants.snapshot()
        self.publish(AGENT)
        v = tenants.view_for(self.ws, snap)
        self.assertIsNot(v, snap)
        self.assertEqual(v["config"]["blend"], AGENT)
        self.assertEqual(v["config"]["cost_basis"]["source"], "usage")
        self.assertEqual(tenants.standard_blend(v), snap["config"]["blend"])
        self.assertIs(tenants.view_for(self.ws, snap), v)          # cached per basis
        for m in v["models"]:
            c = m["cost"]["lowest"]
            self.assertAlmostEqual(c["blended"], min(sc.offer_blended(x, AGENT) for xs in m["cost"]["channels"].values() for x in xs), places=5)
        tenants.set_cost_basis(self.ws, {"basis": "standard"})
        self.assertIs(tenants.view_for(self.ws, snap), snap)
        tenants.set_cost_basis(self.ws, {"basis": "custom", "custom": {"input": 1, "output": 1}})
        self.assertEqual(tenants.view_for(self.ws, snap)["config"]["blend"], {"input": 0.5, "cached": 0.0, "output": 0.5})


class ServerTests(ServerCase):
    def setUp(self):
        super().setUp()
        self.ws = tenants.selfhost_workspace()["id"]
        W.reset(self.ws)
        chooserlog.clear(self.ws)
        tenants.set_cost_basis(tenants.selfhost_workspace(), None)

    def choose(self, i, last_call=None):
        meta = {"session_id": "sess-1", "input_tokens": 40_000, "prefix_tokens": 38_000, "cached_tokens": 37_000,
                "seconds_since_last_request": 4}
        if last_call:
            meta["last_call"] = last_call
        st, out, _ = self.c.call("POST", "/v1/choose", {"messages": CODE, "incumbent": "coder/pro", "metadata": meta},
                                 headers={"X-Requested-With": ""})
        self.assertEqual(st, 200, out)
        return out

    def test_agents_calls_teach_the_workspace_its_cost_basis(self):
        st, out, _ = self.c.call("GET", "/api/cost-basis")
        self.assertEqual((st, out["basis"]["source"], out["learned"]["published"]), (200, "standard", None))
        first = self.choose(0)
        self.assertEqual(first["assumptions"]["output_estimate"]["basis"], "triage")
        last = None
        for i in range(W.MIN_CALLS + 2):
            last = self.choose(i + 1, {"model": "coder/pro", "prompt_tokens": 41_000, "output_tokens": 350, "reasoning_tokens": 50})
        self.assertEqual(last["assumptions"]["output_estimate"]["basis"], "learned")
        self.assertLess(last["assumptions"]["output_tokens"], first["assumptions"]["output_tokens"])
        st, out, _ = self.c.call("GET", "/api/cost-basis")
        self.assertEqual(out["basis"]["source"], "usage")
        self.assertGreater(out["basis"]["cached_share"], 0.45)    # 92.5% observed, shrunk toward the default's 0%
        self.assertIn("% of input cached", out["basis"]["label"])
        self.assertAlmostEqual(out["learned"]["live"]["observed"]["billed_output_per_input"], 300 / 41_000, places=5)
        snap = self.c.call("GET", "/api/snapshot")[1]
        self.assertEqual(snap["config"]["blend"], out["blend"])
        st, v1, _ = self.c.call("GET", "/v1/cost-basis")
        self.assertEqual((st, v1["blend"]), (200, out["blend"]))
        self.assertNotIn("editable", v1)

    def test_the_log_a_workspace_already_has_is_learned_once_and_exports_can_be_analysed(self):
        for i in range(5):
            self.choose(i, {"model": "coder/pro", "prompt_tokens": 41_000, "output_tokens": 350})
        W.reset(self.ws)
        self.assertTrue(W.needs_backfill(self.ws))
        self.assertEqual(W.backfill(self.ws, STD), 5)
        self.assertFalse(W.needs_backfill(self.ws))
        self.assertEqual(W.backfill(self.ws, STD), 0)
        live = W.state(self.ws, STD)["live"]
        self.assertAlmostEqual(live["calls"], 5, delta=0.01)
        self.assertAlmostEqual(live["observed"]["cached_share"], 37_000 / 40_000, places=3)
        self.assertAlmostEqual(live["observed"]["billed_output_per_input"], 350 / 41_000, places=5)
        doc, _ = chooserlog.export(self.ws)
        got = W.analyse(json.loads(json.dumps(doc, default=str)))
        self.assertGreaterEqual(got["calls_used"], 5)
        self.assertEqual(got["standard"], "3:1 input:output")
        self.assertIn("% of input cached", got["label"])

    def test_the_preference_is_saved_and_validated(self):
        st, out, _ = self.c.call("PUT", "/api/cost-basis", {"basis": "custom", "custom": {"input": 10, "cached": 0, "output": 1}})
        self.assertEqual((st, out["basis"]["source"], out["basis"]["label"]), (200, "custom", "10:1 input:output"))
        st, out, _ = self.c.call("PUT", "/api/cost-basis", {"basis": "custom", "custom": {"input": 1, "output": 0}})
        self.assertEqual(st, 400)
        st, out, _ = self.c.call("PUT", "/api/cost-basis", {"basis": "standard"})
        self.assertEqual((st, out["basis"]["source"]), (200, "standard"))


if __name__ == "__main__":
    unittest.main()
