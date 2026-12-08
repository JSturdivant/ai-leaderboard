"""The Chooser's stay/switch decision in dollars: the cost score anchored to staying, the hop (one call, then back) and
move (the session moves) pricing, the per-model cache ledger, the quality gate, and the ledger in the response."""

import copy
import unittest

from modelfit import chooser, ranker
from tests.test_chooser import _model, market, run

CODE_BLOB = ("```python\ndef handler(evt):\n    for k, v in evt.items():\n        if not v: raise ValueError(k)\n"
             "    return {k: str(v) for k, v in evt.items()}\n```\n") * 40


def convo(pairs):
    m = [{"role": "system", "content": "You are Hermes, a coding agent working in a large Rust + Python monorepo."}]
    for i in range(pairs):
        m.append({"role": "user", "content": f"Refactor module {i}: the async scheduler deadlocks under load, trace:\n" + CODE_BLOB})
        m.append({"role": "assistant", "content": "Here is the fix with a lock-free queue and tests:\n" + CODE_BLOB})
    return m


EASY = {"role": "user", "content": "write a loop that lists every year since 100 AD"}
HARD = ("Prove that the scheduler's lock-free MPMC queue is linearizable under the C11 memory model, find the ABA bug in "
        "the attached implementation, and write a corrected version with a formal argument and loom tests.")
COST_HEAVY = {"performance": 0.2, "cost": 0.7, "speed": 0.1}
PERF_HEAVY = {"performance": 0.85, "cost": 0.1, "speed": 0.05}


def rank_all(snap, body):
    """Every candidate's ranker row for a Chooser request, keyed by model."""
    req, _ = chooser.parse(body)
    req["limit"] = 50
    tri, _ = chooser.classify(req)                                       # the Chooser's ask-first triage
    return {x["model"]: x for x in ranker.rank(snap, req, tri)["results"]}


def snap_with(*extra):
    snap = market()
    snap["models"] += list(extra)
    return snap


SMALL_CODER = _model("small/coder", (76, 66, 60, 55, 60, 30, 55), (0.1, 0.4), cache=(0.01, None))   # cheap, decent at code
TWIN = _model("twin/general", (79, 75, 79, 75, 83, 65, 77), (0.5, 2.0), cache=(0.05, None))           # mid/general, +5


class YourExamplesTests(unittest.TestCase):
    """The three cases in the Chooser's design notes."""

    def test_1_an_easy_call_in_a_hard_session_hops_to_a_cheap_model_when_the_mode_favours_cost(self):
        snap = snap_with(SMALL_CODER)
        body = {"messages": convo(30) + [EASY], "incumbent": "coder/pro", "metadata": {"seconds_since_last_request": 20}}
        cheap = run(snap, {**body, "tradeoff": COST_HEAVY})
        self.assertEqual(cheap["task"]["complexity"], "low")                  # judged on the ask, not the session
        self.assertEqual((cheap["decision"], cheap["model"]), ("switch", "small/coder"))
        L = cheap["switching"]["ledger"]
        self.assertGreater(L["net_usd"], 0)
        self.assertGreater(L["score"]["cost"], 0)
        self.assertIn("porting the conversation costs", cheap["reason"])
        quality = run(snap, {**body, "tradeoff": PERF_HEAVY})                  # same call, a quality-first mode
        self.assertEqual((quality["decision"], quality["model"]), ("stay", "coder/pro"))

    def test_2_a_hard_call_on_a_cheap_model_moves_up_when_the_mode_favours_performance(self):
        r = run(market(), {"messages": convo(3) + [{"role": "user", "content": HARD}], "incumbent": "chatty/lite",
                           "metadata": {"seconds_since_last_request": 20}, "tradeoff": PERF_HEAVY})
        self.assertEqual(r["task"]["complexity"], "high")
        self.assertEqual(r["decision"], "switch")
        self.assertIn(r["model"], ("coder/pro", "frontier/max"))
        L = r["switching"]["ledger"]
        self.assertLess(L["net_usd"], 0)                                       # it costs more, and that is worth it
        self.assertGreater(L["score"]["quality"], -L["score"]["cost"])

    def test_3_a_slightly_better_model_is_not_worth_porting_a_long_warm_context(self):
        snap = snap_with(TWIN)
        body = {"messages": convo(40) + [{"role": "user", "content": "Add a unit test for the retry path in module 3."}],
                "incumbent": "mid/general", "tradeoff": {"performance": 0.6, "cost": 0.4},
                "constraints": {"models": ["mid/general", "twin/general"]}, "options": {"sufficiency": "off"}}
        warm = run(snap, {**body, "metadata": {"seconds_since_last_request": 20}})
        self.assertEqual((warm["decision"], warm["model"]), ("stay", "mid/general"))
        L = warm["switching"]["ledger"]
        self.assertGreater(L["score"]["quality"], 0)                            # it is better ...
        self.assertLess(L["score"]["total"], L["score"]["threshold"])           # ... but porting 100k+ tokens costs more
        self.assertAlmostEqual(L["transport_usd"], 10 * L["stay"]["context_usd"], delta=L["stay"]["context_usd"] * 0.05)
        cold = run(snap, {**body, "metadata": {"seconds_since_last_request": 3600}})   # nothing warm to lose
        self.assertEqual((cold["decision"], cold["model"]), ("switch", "twin/general"))


class LedgerTests(unittest.TestCase):
    def test_the_rough_math_cache_reads_on_the_incumbent_vs_input_on_the_alternative(self):
        snap = snap_with(SMALL_CODER)
        r = run(snap, {"messages": convo(30) + [EASY], "incumbent": "coder/pro", "tradeoff": COST_HEAVY,
                       "metadata": {"seconds_since_last_request": 20}})
        L = r["switching"]["ledger"]
        n = L["context_tokens"]
        self.assertEqual(L["stay"]["cached_tokens"], n)
        self.assertAlmostEqual(L["stay"]["context_usd"], n * 0.1 / 1e6, places=6)        # coder/pro cache reads $0.10/M
        self.assertAlmostEqual(L["transport_usd"], n * 0.1 / 1e6, places=6)              # small/coder input $0.10/M
        self.assertAlmostEqual(L["context_delta_usd"], L["transport_usd"] - L["stay"]["context_usd"], places=6)
        self.assertAlmostEqual(L["net_usd"], L["stay_usd"] - L["switch_usd"], places=6)
        self.assertAlmostEqual(sum(v for k, v in L["score"].items() if k not in ("total", "threshold")),
                               L["score"]["total"], delta=0.05)
        self.assertEqual(r["switching"]["threshold"], 2.0)

    def test_the_cost_gap_depends_only_on_the_two_models(self):
        snap = snap_with(TWIN)
        base = {"messages": convo(20) + [{"role": "user", "content": "add type hints to the handler"}], "incumbent": "mid/general",
                "metadata": {"seconds_since_last_request": 20}, "tradeoff": {"performance": 0.5, "cost": 0.5}}
        savings = []
        for excl in (None, ["chatty/lite", "tiny/notools"], ["frontier/max"]):
            body = dict(base, constraints={"exclude_models": excl}) if excl else base
            f = {k: x["factors"]["savings"] for k, x in rank_all(snap, body).items()}
            savings.append((f["mid/general"], f["twin/general"]))
        self.assertTrue(all(s == savings[0] for s in savings), savings)
        self.assertEqual(savings[0][0], 50.0)                                  # staying is the anchor

    def test_anchored_scale(self):
        for x in rank_all(market(), {"messages": convo(2) + [EASY], "incumbent": "coder/pro", "weights": {"cost": 1}}).values():
            ratio = x["cost"]["vs_stay"]
            expect = max(0.0, min(100.0, 50 - 25 * __import__("math").log10(ratio)))
            self.assertAlmostEqual(x["factors"]["savings"], round(expect, 1), delta=0.11)
        rel = ranker.rank(market(), ranker.parse({"messages": convo(2) + [EASY], "current_model": "coder/pro"}))
        self.assertNotIn("basis", rel["results"][0]["cost"])                    # /v1/rank keeps the relative scale


class ReturnTripTests(unittest.TestCase):
    """After a hop, the model the session left still holds its cache: coming back re-sends only what was added."""

    def body(self, ledger=None, **kw):
        msgs = convo(30) + [EASY, {"role": "assistant", "content": "for y in range(100, 2027): print(y)"},
                            {"role": "user", "content": "ok, back to the scheduler: fix the deadlock in that trace, it still hangs"}]
        meta = {"seconds_since_last_request": 15}
        if ledger:
            meta["model_caches"] = ledger
        return {"messages": msgs, "incumbent": "small/coder", "metadata": meta, "tradeoff": {"performance": 0.65, "cost": 0.35},
                "constraints": {"models": ["small/coder", "coder/pro"]}, **kw}

    def test_a_cached_earlier_model_is_priced_warm(self):
        snap = snap_with(SMALL_CODER)
        cold = run(snap, self.body())
        warm = run(snap, self.body([{"model": "coder/pro", "cached_tokens": 88_000, "seconds_since_last_request": 40}]))
        lc, lw = cold["switching"]["ledger"], warm["switching"]["ledger"]
        self.assertEqual(lc["switch"]["model"], "coder/pro")
        self.assertEqual(lc["switch"]["cached_tokens"], 0)
        self.assertEqual(lw["switch"]["cached_tokens"], 88_000)
        self.assertLess(lw["transport_usd"], lc["transport_usd"] / 5)
        self.assertGreater(lw["score"]["total"], lc["score"]["total"] + 0.5)
        self.assertIn("still cached there from earlier", warm["reason"])
        # the hard follow-up is worth going back for only because coder/pro still holds the conversation
        self.assertEqual(cold["decision"], "stay")
        self.assertEqual((warm["decision"], warm["model"]), ("switch", "coder/pro"))

    def test_an_expired_cache_counts_for_nothing(self):
        snap = snap_with(SMALL_CODER)
        old = run(snap, self.body([{"model": "coder/pro", "cached_tokens": 88_000, "seconds_since_last_request": 4000}]))
        self.assertEqual(old["switching"]["ledger"]["switch"]["cached_tokens"], 0)

    def test_validation(self):
        for bad, field in [("x", "metadata.model_caches"), ([{"model": "nope"}], "metadata.model_caches[0]"),
                           ([{"model": "a/b", "cached_tokens": 5}], "metadata.model_caches[0].seconds_since_last_request"),
                           ([{"model": "a/b", "cached_tokens": 5, "seconds_since_last_request": 1, "x": 1}], "metadata.model_caches[0].x")]:
            with self.assertRaises(chooser.ChooseError) as e:
                chooser.parse({"messages": [EASY], "metadata": {"model_caches": bad}})
            self.assertEqual(e.exception.field, field)


class HopTests(unittest.TestCase):
    def test_a_hop_pays_for_re_syncing_the_model_it_leaves(self):
        snap = snap_with(SMALL_CODER)
        body = {"messages": convo(30) + [EASY], "incumbent": "coder/pro", "tradeoff": COST_HEAVY,
                "constraints": {"models": ["coder/pro", "small/coder"]}}
        alive = rank_all(snap, {**body, "metadata": {"seconds_since_last_request": 20}})["small/coder"]["cost"]
        dying = rank_all(snap, {**body, "metadata": {"seconds_since_last_request": 295}})["small/coder"]["cost"]  # expires mid-hop
        self.assertGreater(alive["return_usd"], 0)
        self.assertGreater(dying["return_usd"], 20 * alive["return_usd"])      # the whole conversation, not the delta
        self.assertIn(alive["basis"], ("hop", "move"))

    def test_one_turn_left_means_no_return(self):
        snap = snap_with(SMALL_CODER)
        rows = rank_all(snap, {"messages": convo(5) + [EASY], "incumbent": "coder/pro", "options": {"horizon_turns": 1},
                               "metadata": {"seconds_since_last_request": 20}})
        self.assertEqual(rows["small/coder"]["cost"]["return_usd"], 0.0)


class QualityGateTests(unittest.TestCase):
    def test_a_cost_heavy_mode_never_switches_to_a_model_below_the_floor(self):
        r = run(market(), {"messages": [EASY], "incumbent": "coder/pro", "tradeoff": {"performance": 0.1, "cost": 0.9}})
        self.assertNotIn(r["model"], ("tiny/notools", "chatty/lite"))          # coding 30 / 45 against a best of 96
        floor = r["constraints"]["auto_quality_floor"]
        self.assertIsNotNone(floor)
        self.assertGreaterEqual(r["fit"]["sufficiency"]["chosen_performance"], floor)

    def test_staying_is_always_allowed(self):
        snap = copy.deepcopy(market())
        r = run(snap, {"messages": convo(3) + [{"role": "user", "content": HARD}], "incumbent": "chatty/lite",
                       "tradeoff": {"performance": 0.05, "cost": 0.95}, "metadata": {"seconds_since_last_request": 20}})
        self.assertTrue(r["incumbent"]["eligible"])                             # below the floor, but not excluded
        self.assertNotEqual(r["incumbent"]["excluded_reason"], "below_auto_quality_floor")


if __name__ == "__main__":
    unittest.main()
