"""Best fit: the price limit is a hard filter; the mode's priorities rank what is left by fit, cost and latency."""

import unittest
from unittest import mock

from lom import picks, router, scoring as sc, tenants

CATS = {"coding": {"metrics": {"m1": 1}}}
SC_CFG = {"min_coverage": 0.35, "confident_coverage": 0.6, "priors": None}


def row(mid, fit, cost, speed=50.0):
    return {"id": mid, "base": mid, "cost": {"lowest": {"blended": cost}}, "scores": {"coding": {"s": fit}}, "metrics": {},
            "latency": {"index": speed}, "free": cost == 0, "tools": True, "reasoning": True, "ctx": 128_000}


ROWS = [row("v/smart", 90, 10.0, speed=30), row("v/thrifty", 80, 0.5, speed=60), row("v/fast", 70, 1.0, speed=95)]


def top(alias):
    return picks.score_alias(ROWS, {"weights": {"coding": 1}, **alias}, CATS, {"m1"}, SC_CFG)[1]


class PriorityMathTests(unittest.TestCase):
    def test_priorities_normalise_and_default_to_auto(self):
        self.assertEqual(sc.priorities({"performance": 2, "cost": 1, "speed": 1}), {"performance": 0.5, "cost": 0.25, "speed": 0.25})
        auto = sc.priorities(None)
        self.assertEqual(auto, sc.priorities({}))
        self.assertAlmostEqual(sum(auto.values()), 1.0, places=3)
        self.assertGreater(auto["performance"], auto["cost"])
        self.assertGreater(auto["cost"], auto["speed"])

    def test_cost_points_are_a_fixed_log_scale(self):
        self.assertEqual(sc.cost_points(0), 100.0)
        self.assertEqual(sc.cost_points(sc.COST_LO), 100.0)
        self.assertEqual(sc.cost_points(sc.COST_HI), 0.0)
        self.assertEqual(sc.cost_points(500), 0.0)
        self.assertIsNone(sc.cost_points(None))
        # the same ratio is worth the same points anywhere on the scale (~27 per 10x)
        self.assertAlmostEqual(sc.cost_points(0.1) - sc.cost_points(1), sc.cost_points(1) - sc.cost_points(10), places=6)
        self.assertAlmostEqual(sc.cost_points(1) - sc.cost_points(10), 27.0, delta=0.1)

    def test_speed_points_fall_back_to_neutral(self):
        self.assertEqual(sc.speed_points({"latency": {"index": 80}}), 80.0)
        self.assertEqual(sc.speed_points({}), sc.NEUTRAL_POINTS)

    def test_score_is_the_weighted_mix(self):
        pri = {"performance": 0.5, "cost": 0.3, "speed": 0.2}
        self.assertEqual(sc.best_fit_score(80, sc.COST_LO, 40, pri), round(0.5 * 80 + 0.3 * 100 + 0.2 * 40, 1))
        self.assertIsNone(sc.best_fit_score(None, 1, 50, pri))
        self.assertEqual(sc.best_fit_score(80, 1, 50, {"performance": 1, "cost": 0, "speed": 0}), 80)


class BestFitTests(unittest.TestCase):
    def test_performance_only_priorities_rank_by_fit(self):
        p = top({"tradeoff": {"performance": 1, "cost": 0, "speed": 0}})
        self.assertEqual(p["ranked"], ["v/smart", "v/thrifty", "v/fast"])
        self.assertEqual(p["score_of"]["v/smart"], 90)

    def test_priorities_choose_the_best_mix(self):
        self.assertEqual(top({"tradeoff": {"performance": 0.2, "cost": 0.7, "speed": 0.1}})["top"], "v/thrifty")
        self.assertEqual(top({"tradeoff": {"performance": 0.3, "cost": 0.2, "speed": 0.5}})["top"], "v/fast")
        self.assertEqual(top({"tradeoff": {"performance": 0.8, "cost": 0.1, "speed": 0.1}})["top"], "v/smart")

    def test_the_price_limit_is_a_hard_filter(self):
        # a performance-only mode still never picks a model over the limit
        p = top({"max_cost": 1.0, "tradeoff": {"performance": 1, "cost": 0, "speed": 0}})
        self.assertEqual(p["ranked"], ["v/thrifty", "v/fast"])
        self.assertNotIn("v/smart", p["score_of"])

    def test_automatic_priorities_are_reported(self):
        p = top({})
        self.assertTrue(p["priorities_auto"])
        self.assertEqual(p["priorities"], sc.priorities(None))
        self.assertFalse(top({"tradeoff": {"performance": 1}})["priorities_auto"])

    def test_equal_scores_go_to_the_cheaper_model(self):
        rows = [row("v/a", 80, 2.0), row("v/b", 80, 1.0)]
        p = picks.score_alias(rows, {"weights": {"coding": 1}, "tradeoff": {"performance": 1}}, CATS, {"m1"}, SC_CFG)[1]
        self.assertEqual(p["top"], "v/b")

    def test_current_model_is_judged_by_score(self):
        p = picks.score_alias(ROWS, {"weights": {"coding": 1}, "tradeoff": {"performance": 0.2, "cost": 0.7, "speed": 0.1}},
                              CATS, {"m1"}, SC_CFG, current_id="v/smart")[1]
        cur = p["current"]
        self.assertEqual((cur["status"], cur["rank"]), ("ok", 3))
        self.assertIn("v/thrifty", cur["better"])          # cheaper and a better mix, though its fit is lower
        self.assertIn("score", cur)


class FallbackTests(unittest.TestCase):
    CATS2 = {"coding": {"metrics": {"m1": 1}}, "chat": {"metrics": {"m2": 1}}}

    def free_row(self, mid, with_chat):
        r = row(mid, 60, 0.0)
        r["scores"] = {"coding": {"s": 60}, **({"chat": {"s": 70}} if with_chat else {})}
        return r

    def test_free_mode_falls_back_when_no_model_meets_min_share(self):
        # every free model is missing a use case: coding alone is 40% of the weight, below min_share 0.6
        rows = [self.free_row("f/a", False), self.free_row("f/b", False), row("v/paid", 90, 5.0)]
        rows[2]["scores"]["chat"] = {"s": 90}
        alias = {"weights": {"coding": 0.4, "chat": 0.6}, "max_cost": 0, "require": ["free"], "min_share": 0.6}
        _, p = picks.score_alias(rows, alias, self.CATS2, {"m1", "m2"}, SC_CFG)
        self.assertTrue(p["fallback"])
        self.assertEqual(sorted(p["ranked"]), ["f/a", "f/b"])
        self.assertIsNotNone(p["top"])

    def test_no_fallback_when_a_model_already_qualifies(self):
        rows = [self.free_row("f/a", True), self.free_row("f/b", False)]
        alias = {"weights": {"coding": 0.4, "chat": 0.6}, "max_cost": 0, "require": ["free"], "min_share": 0.6}
        _, p = picks.score_alias(rows, alias, self.CATS2, {"m1", "m2"}, SC_CFG)
        self.assertFalse(p["fallback"])
        self.assertEqual(p["ranked"], ["f/a"])


class RouterTests(unittest.TestCase):
    def test_the_route_is_the_best_fit_with_no_switch_threshold(self):
        # candidates arrive ranked by best-fit score; the route takes the #1 however small its lead
        cfg, by = dict(router.DEFAULTS), {"a/top": {}, "a/old": {}}
        model, why = router._choose(cfg, ["a/top", "a/old"], {"model": "a/old"}, by)
        self.assertEqual((model, why), ("a/top", "switched to the new top pick"))


class EffectiveDefsTests(unittest.TestCase):
    def test_saved_priorities_reach_scoring(self):
        cfg = {"aliases": {"Cheap": {"weights": {"coding": 1}, "max_cost": 1.0, "tradeoff": {"performance": 0.2, "cost": 0.6, "speed": 0.2}}}}
        d = {"weights": {"coding": 1}, "max_cost": 1.0, "preset": "Cheap"}
        with mock.patch.object(tenants, "presets", return_value=cfg["aliases"]):
            self.assertEqual(tenants.mode_tradeoff("Cheap", d, {}), {"performance": 0.2, "cost": 0.6, "speed": 0.2})
            self.assertEqual(tenants.mode_tradeoff("Cheap", d, {"tradeoff": {"performance": 1, "cost": 0, "speed": 0}}),
                             {"performance": 1.0, "cost": 0.0, "speed": 0.0})
            self.assertIsNone(tenants.mode_tradeoff("Cheap", d, {"tradeoff": None}))   # saved as automatic

if __name__ == "__main__":
    unittest.main()
