"""The Chooser's stay/switch decision in dollars: the cost score anchored to staying, the hop (one call, then back) and
move (the session moves) pricing, the per-model cache ledger, the quality gate, and the ledger in the response."""

import copy
import unittest

from modelfit import chooser, ranker
from tests.test_chooser import MODES, _model, market, run, run_modes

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


class CalculationConclusionsTests(unittest.TestCase):
    """`calculation`: what the math came to, for every kind of decision (this is what the Chooser log shows)."""

    def setUp(self):
        self.snap = snap_with(SMALL_CODER)

    def calc(self, body):
        r = run(self.snap, body)
        return r, r["calculation"]

    def test_a_choice_says_why_it_won_and_the_parts_add_up(self):
        r, c = self.calc({"messages": [EASY]})
        self.assertEqual((r["decision"], c["decision"]), ("choose", "choose"))
        top = c["ranking"][0]
        self.assertEqual((top["model"], top["role"], top["score"]), (r["model"], "chosen", r["score"]))
        m = c["margin"]
        self.assertEqual(m["over"], c["ranking"][1]["model"])
        self.assertAlmostEqual(m["points"], r["score"] - c["ranking"][1]["score"], delta=0.02)
        self.assertAlmostEqual(sum(m["parts"].values()), m["points"], delta=0.1)       # quality + cost + speed ... = the margin
        self.assertIn(f"Chose {r['model']}", c["conclusion"])
        self.assertIn(f"{m['points']:.1f} ahead of {m['over']}", c["conclusion"])
        self.assertIn("this ask needs", c["conclusion"])
        q = c["quality"]
        self.assertEqual((q["target"], q["chosen"]), (r["fit"]["sufficiency"]["target"], r["fit"]["sufficiency"]["chosen_performance"]))
        self.assertEqual(c["weights"]["basis"], r["fit"]["weights_basis"])
        self.assertEqual(c["filters"]["candidates"], r["constraints"]["candidates"])

    def test_stay_and_switch_conclusions_carry_the_dollars_and_the_weighted_gap(self):
        base = {"messages": convo(30) + [EASY], "incumbent": "coder/pro", "metadata": {"seconds_since_last_request": 20}}
        stay, cs = self.calc({**base, "tradeoff": PERF_HEAVY})
        sw, csw = self.calc({**base, "tradeoff": COST_HEAVY})
        self.assertEqual((stay["decision"], sw["decision"]), ("stay", "switch"))
        self.assertTrue(cs["conclusion"].startswith("Stay on coder/pro: switching to "))
        self.assertIn("more per call", cs["conclusion"])                               # the dearer alternative
        self.assertTrue(csw["conclusion"].startswith("Switch to small/coder: it saves"))
        for r, c in ((stay, cs), (sw, csw)):
            L = r["switching"]["ledger"]
            self.assertIn(f"= {L['score']['total']:+.1f} against the {L['score']['threshold']:g}", c["conclusion"])
            self.assertEqual({x["role"] for x in c["ranking"]} & {"stay", "chosen", "incumbent"},
                             {"stay"} if r["decision"] == "stay" else {"chosen", "incumbent"})
            self.assertIsNone(c["margin"])                                             # the ledger is the comparison
        self.assertEqual([x["model"] for x in csw["ranking"][:2]], ["small/coder", "coder/pro"])
        self.assertEqual(csw["ranking"][1]["role"], "incumbent")

    def test_leaving_an_excluded_incumbent_is_explained(self):
        r, c = self.calc({"messages": [EASY], "incumbent": "chatty/lite", "constraints": {"exclude_models": ["chatty/lite"]}})
        self.assertEqual(r["decision"], "switch")
        self.assertTrue(c["conclusion"].startswith("Left chatty/lite: it fails this request's constraints (excluded_model)."))
        self.assertIn(f"Chose {r['model']}", c["conclusion"])
        self.assertEqual(c["filters"]["excluded"]["excluded_model"], 1)

    def test_nothing_passing_and_a_lone_incumbent(self):
        r, c = self.calc({"messages": [EASY], "constraints": {"models": ["nope/none"]}})
        self.assertEqual((r["decision"], c["ranking"], c["filters"]["candidates"]), ("none", [], 0))
        self.assertIn("No model passes the constraints (not_in_models_allowlist", c["conclusion"])
        r, c = self.calc({"messages": [EASY], "incumbent": "coder/pro", "constraints": {"models": ["coder/pro"]}})
        self.assertEqual(r["decision"], "stay")
        self.assertIn("no other model passes the constraints", c["conclusion"])
        self.assertEqual([x["role"] for x in c["ranking"]], ["stay"])

    def test_a_return_trip_shows_the_re_sync_in_the_conclusion_basis(self):
        body = {"messages": convo(30) + [EASY, {"role": "assistant", "content": "for y in range(100, 2027): print(y)"},
                                         {"role": "user", "content": "ok, back to the scheduler: fix the deadlock in that trace, it still hangs"}],
                "incumbent": "small/coder", "tradeoff": {"performance": 0.65, "cost": 0.35},
                "constraints": {"models": ["small/coder", "coder/pro"]},
                "metadata": {"seconds_since_last_request": 15,
                             "model_caches": [{"model": "coder/pro", "cached_tokens": 88_000, "seconds_since_last_request": 40}]}}
        r, c = self.calc(body)
        self.assertEqual((r["decision"], r["model"]), ("switch", "coder/pro"))
        self.assertIn("Switch to coder/pro", c["conclusion"])
        self.assertEqual(c["ranking"][0]["model"], "coder/pro")


if __name__ == "__main__":
    unittest.main()


class ModeSwitchTests(unittest.TestCase):
    """The user has just switched modes (metadata.mode_changed): the mode's default model is chosen outright."""

    def call(self, incumbent, changed=True, mode="Coding", pairs=10, **extra):
        meta = {"seconds_since_last_request": 20, **({"mode_changed": True} if changed else {})}
        body = {"messages": convo(pairs) + [EASY], "incumbent": incumbent, "mode": mode, "metadata": meta, **extra}
        return run_modes(market(), body)

    def test_the_mode_default_model_is_chosen_without_the_switch_bar(self):
        for inc in ("frontier/max", "mid/general"):
            usual = self.call(inc, changed=False)                       # a warm cache keeps the incumbent
            self.assertEqual((usual["decision"], usual["model"]), ("stay", inc))
            self.assertIsNone(usual["mode_switch"])
            r = self.call(inc)
            self.assertEqual((r["decision"], r["model"]), ("switch", "coder/pro"))
            self.assertEqual(r["reason"], "Mode changed to Coding: switching to its default model coder/pro.")
            self.assertEqual(r["mode_switch"], {"requested": True, "mode": "Coding", "default_model": "coder/pro",
                                                "applied": True, "note": None})
            self.assertEqual(r["provider"], "openrouter")
            self.assertEqual(r["request_model"], "coder/pro")

    def test_already_on_the_default_model_stays(self):
        r = self.call("coder/pro")
        self.assertEqual((r["decision"], r["model"]), ("stay", "coder/pro"))
        self.assertIn("already on its default model", r["reason"])
        self.assertTrue(r["mode_switch"]["applied"])

    def test_the_first_call_of_a_session_starts_on_the_default_model(self):
        r = run_modes(market(), {"messages": convo(1) + [EASY], "mode": "Coding", "metadata": {"mode_changed": True}})
        self.assertEqual((r["decision"], r["model"]), ("choose", "coder/pro"))
        self.assertIn("starting on its default model", r["reason"])

    def test_the_default_model_must_still_pass_the_constraints(self):
        r = self.call("mid/general", constraints={"exclude_models": ["coder/pro"]})
        self.assertNotEqual(r["model"], "coder/pro")
        self.assertFalse(r["mode_switch"]["applied"])
        self.assertIn("does not pass this request's constraints", r["mode_switch"]["note"])
        self.assertIn("Mode changed, but", r["reason"])                  # the usual rules decided; the reason says so
        self.assertIn("chose by the usual rules", r["reason"])

    def test_a_mode_without_a_default_model_or_no_mode_changes_nothing(self):
        for mode, note in (("Frugal", "Frugal has no default model"), ("none", None)):
            r = self.call("coder/pro", mode=mode)
            self.assertFalse(r["mode_switch"]["applied"], mode)
            self.assertEqual(r["mode_switch"]["note"], note)
            self.assertEqual(r["decision"], self.call("coder/pro", changed=False, mode=mode)["decision"])

    def test_leaving_an_excluded_incumbent_for_the_default_model(self):
        r = self.call("tiny/notools")                                   # excluded by the mode
        self.assertEqual((r["decision"], r["model"]), ("switch", "coder/pro"))
        self.assertIn("tiny/notools fails this request's constraints", r["calculation"]["conclusion"])

    def test_the_calculation_says_it_was_the_mode_not_the_math(self):
        r = self.call("frontier/max")
        c = r["calculation"]
        self.assertEqual(c["decision"], "switch")
        self.assertRegex(c["conclusion"], r"^Switched to coder/pro: the mode changed to Coding and this is its default model "
                                          r"\(score [\d.]+, rank \d+ of \d+\)\. Expected cost ≈?\$[\d.]+ for this call\. "
                                          r"frontier/max scored [\d.]+ and would cost ≈?\$[\d.]+\.")
        self.assertEqual([x["role"] for x in c["ranking"]][:2], ["chosen", "incumbent"])
        self.assertIsNone(c["margin"])                                   # nothing was "ahead of" anything
        # coder/pro is also the best alternative, so the ledger prices exactly this move, and says the math alone would stay
        self.assertEqual((r["switching"]["recommendation"], r["switching"]["decision"]), ("stay", "switch"))
        self.assertIn("The usual math alone would have stayed: switching saves", c["conclusion"])
        self.assertIn("against the 5 a switch needs", c["conclusion"])
        # a mode whose default model is not the best alternative: the ledger would price a different move, so it is left out
        modes = {**MODES, "Coding": {**MODES["Coding"], "default_model": {"model": "nous/hermes-5", "provider": "nous"}}}
        other = run_modes(market(), {"messages": convo(10) + [EASY], "incumbent": "frontier/max", "mode": "Coding",
                                     "metadata": {"seconds_since_last_request": 20, "mode_changed": True}}, modes=modes)
        self.assertEqual((other["decision"], other["model"]), ("switch", "nous/hermes-5"))
        self.assertIsNone(other["switching"])
        self.assertEqual(other["savings"]["switching_cost_usd"], 0.0)
        self.assertNotIn("usual math", other["calculation"]["conclusion"])
        stay = self.call("coder/pro")["calculation"]["conclusion"]
        self.assertTrue(stay.startswith("Stay on coder/pro: the mode changed to Coding and this is already its default model"), stay)

    def test_it_is_a_one_call_event_not_a_setting(self):
        r = self.call("coder/pro", changed=False, mode="Coding")         # the next call carries no flag: the usual rules
        self.assertIsNone(r["mode_switch"])
        self.assertNotIn("Mode changed", r["reason"])

    def test_the_flag_is_validated(self):
        for bad in ("yes", 1, [True]):
            with self.assertRaises(chooser.ChooseError) as cm:
                chooser.parse({"messages": convo(1) + [EASY], "metadata": {"mode_changed": bad}})
            self.assertEqual(cm.exception.field, "metadata.mode_changed")
