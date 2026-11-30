import unittest

from modelfit import scoring as sc


class ScaleTests(unittest.TestCase):
    def test_quantile_interpolates(self):
        self.assertEqual(sc.quantile([0, 10], 0.5), 5)
        self.assertEqual(sc.quantile([1, 2, 3, 4, 5], 0), 1)
        self.assertEqual(sc.quantile([1, 2, 3, 4, 5], 1), 5)

    def test_scale_needs_population_and_range(self):
        self.assertIsNone(sc.scale_for([1, 2, 3], 0.05, 0.99, min_n=6))
        self.assertIsNone(sc.scale_for([5] * 10, 0.05, 0.99, min_n=6))
        lo, hi = sc.scale_for(range(101), 0.05, 0.95, min_n=6)
        self.assertEqual((lo, hi), (5, 95))

    def test_normalize_clamps(self):
        self.assertEqual(sc.normalize(50, (0, 100)), 50)
        self.assertEqual(sc.normalize(-5, (0, 100)), 0)
        self.assertEqual(sc.normalize(500, (0, 100)), 100)


class CompositeTests(unittest.TestCase):
    W = {"a": 3, "b": 1}

    def test_weighted_mean_over_available(self):
        r = sc.composite({"a": 80, "b": 40}, self.W, 0.35, 0.6)
        self.assertEqual(r["s"], 70.0)
        self.assertTrue(r["confident"])

    def test_missing_metric_renormalises_but_lowers_coverage(self):
        r = sc.composite({"b": 40}, self.W, 0.2, 0.6)
        self.assertEqual((r["s"], r["cov"], r["confident"]), (40.0, 0.25, False))

    def test_below_min_coverage_is_none(self):
        self.assertIsNone(sc.composite({"b": 40}, self.W, 0.35, 0.6))
        self.assertIsNone(sc.composite({}, self.W, 0.35, 0.6))


class ZeroWeightTests(unittest.TestCase):
    def test_composite_ignores_zero_weight_metrics(self):
        r = sc.composite({"a": 80, "b": 40}, {"a": 3, "b": 0}, 0.35, 0.6)
        self.assertEqual((r["s"], r["cov"], r["n"]), (80.0, 1.0, 1))
        self.assertIsNone(sc.composite({"a": 80}, {"a": 0}, 0.35, 0.6))

    def test_fit_ignores_zero_weight_categories(self):
        self.assertEqual(sc.fit_score({"chat": 80, "coding": 10}, {"chat": 1, "coding": 0}), (80.0, 1.0))


class ValueTests(unittest.TestCase):
    def test_usd_per_100(self):
        self.assertAlmostEqual(sc.usd_per_100(0.5, 50, 5), 1.0)
        self.assertEqual(sc.usd_per_100(0, 70, 5), 0.0)
        self.assertIsNone(sc.usd_per_100(1.0, None, 5))

    def test_floor_prevents_blowup_for_tiny_scores(self):
        self.assertAlmostEqual(sc.usd_per_100(1.0, 0.1, 5), 20.0)

    def test_blended(self):
        self.assertEqual(sc.blended(1, 5, {"input": 3, "output": 1}), 2.0)
        self.assertEqual(sc.blended(1, 5, {"input": 0, "output": 1}), 5.0)

    def test_pareto(self):
        pts = [("cheap-bad", 1, 10), ("mid", 2, 50), ("dominated", 3, 40), ("top", 5, 90), ("free", 0, 5)]
        self.assertEqual(sc.pareto(pts), ["free", "cheap-bad", "mid", "top"])

    def test_pareto_same_cost_keeps_best(self):
        self.assertEqual(sc.pareto([("a", 1, 10), ("b", 1, 20)]), ["b"])


class AliasTests(unittest.TestCase):
    def test_fit_score_share(self):
        w = {"chat": 0.5, "coding": 0.5}
        self.assertEqual(sc.fit_score({"chat": 80, "coding": 60}, w), (70.0, 1.0))
        self.assertEqual(sc.fit_score({"chat": 80}, w, min_share=0.4), (80.0, 0.5))
        self.assertEqual(sc.fit_score({"chat": 80}, w, min_share=0.6), (None, 0.5))

    def test_eligible_constraints(self):
        row = {"free": False, "tools": True, "reasoning": False, "ctx": 200000}
        self.assertTrue(sc.eligible(row, {"max_cost": 1.0, "require": ["tools"]}, 0.5))
        self.assertFalse(sc.eligible(row, {"max_cost": 0.4}, 0.5))
        self.assertTrue(sc.eligible(row, {"max_cost": None}, 99))
        self.assertFalse(sc.eligible(row, {"require": ["reasoning"]}, 0.1))
        self.assertFalse(sc.eligible(row, {"require": ["free"]}, 0.1))
        self.assertFalse(sc.eligible(row, {"min_context": 500000}, 0.1))
        self.assertFalse(sc.eligible(row, {}, None))

    def test_picks_rank_by_fit_and_report_the_frontier(self):
        c = [{"id": "cheap", "cost": 0.1, "fit": 60}, {"id": "big", "cost": 10, "fit": 95}, {"id": "near", "cost": 1, "fit": 90}]
        p = sc.alias_picks(c)
        self.assertEqual((p["top"], p["ranked"], p["n"]), ("big", ["big", "near", "cheap"], 3))
        self.assertEqual(p["frontier"], ["cheap", "near", "big"])
        self.assertNotIn("best_value", p)  # removed: the UI shows the top 3 by fit instead

    def test_shortlist_is_three_different_models(self):
        c = [{"id": "m:free", "base": "m", "cost": 0, "fit": 80}, {"id": "m", "base": "m", "cost": 1, "fit": 80},
             {"id": "a", "base": "a", "cost": 2, "fit": 79}, {"id": "b", "base": "b", "cost": 3, "fit": 78}, {"id": "c", "base": "c", "cost": 4, "fit": 77}]
        p = sc.alias_picks(c)
        self.assertEqual(p["shortlist"], ["m:free", "a", "b"])  # the paid twin is skipped, only three entries
        self.assertEqual(p["ranked"][:2], ["m:free", "m"])      # the full ranking still lists every row

    def test_shortlist_without_base_uses_the_id(self):
        c = [{"id": "x", "cost": 1, "fit": 50}, {"id": "y", "cost": 1, "fit": 40}]
        self.assertEqual(sc.alias_picks(c)["shortlist"], ["x", "y"])

    def test_equal_fit_goes_to_the_cheaper_model(self):
        c = [{"id": "dear", "cost": 5, "fit": 80}, {"id": "cheap", "cost": 1, "fit": 80}]
        self.assertEqual(sc.alias_picks(c)["ranked"], ["cheap", "dear"])

    def test_empty(self):
        p = sc.alias_picks([])
        self.assertEqual((p["top"], p["ranked"], p["n"]), (None, [], 0))

    def test_validate_current(self):
        allc = [{"id": "a", "cost": 1, "fit": 50}, {"id": "b", "cost": 1, "fit": 70}, {"id": "c", "cost": 5, "fit": 90}]
        ok = allc[:2]
        picks = sc.alias_picks(ok)
        v = sc.validate_current("a", ok, allc, picks)
        self.assertEqual((v["status"], v["rank"], v["of"], v["better"]), ("ok", 2, 2, ["b"]))
        self.assertEqual(sc.validate_current("c", ok, allc, picks)["status"], "ineligible")
        self.assertEqual(sc.validate_current("zzz", ok, allc, picks)["status"], "no_data")
        self.assertIsNone(sc.validate_current(None, ok, allc, picks))



class PriorTests(unittest.TestCase):
    """Untested benchmarks / missing categories count at the market prior instead of being skipped."""
    W = {"a": 3, "b": 1}

    def test_untested_metric_counts_at_the_prior(self):
        r = sc.composite({"b": 40}, self.W, 0.2, 0.6, prior=60)
        self.assertEqual((r["s"], r["raw"], r["cov"]), (55.0, 40.0, 0.25))  # (40*1 + 60*3) / 4

    def test_full_coverage_is_unaffected_by_the_prior(self):
        r = sc.composite({"a": 80, "b": 40}, self.W, 0.35, 0.6, prior=10)
        self.assertEqual((r["s"], r["raw"]), (70.0, 70.0))

    def test_min_coverage_still_applies(self):
        self.assertIsNone(sc.composite({"b": 40}, self.W, 0.35, 0.6, prior=60))

    def test_no_prior_keeps_the_skip_behaviour(self):
        self.assertEqual(sc.composite({"b": 40}, self.W, 0.2, 0.6)["s"], 40.0)

    def test_thin_data_no_longer_outranks_broad_data(self):
        """A model tested only on the benchmark it is good at used to beat one tested on everything."""
        w = {"gpqa": 1, "hle": 1, "frontiermath": 1}
        broad = {"gpqa": 80, "hle": 70, "frontiermath": 50}  # tested on the elite benchmarks too
        thin = {"gpqa": 85}                                  # only the easy one
        skip = [sc.composite(m, w, 0.3, 0.6)["s"] for m in (broad, thin)]
        self.assertGreater(skip[1], skip[0])                 # 85 vs 66.7: the old bias
        prior = [sc.composite(m, w, 0.3, 0.6, prior=50)["s"] for m in (broad, thin)]
        self.assertGreater(prior[0], prior[1])               # 66.7 vs 61.7

    def test_fit_counts_a_missing_category_at_its_prior(self):
        w = {"chat": 0.5, "coding": 0.25, "reasoning": 0.25}
        self.assertEqual(sc.fit_score({"chat": 80, "coding": 60}, w, priors={"reasoning": 40}), (65.0, 0.75))
        self.assertEqual(sc.fit_score({"chat": 80, "coding": 60}, w), (73.3, 0.75))           # skip: re-spread
        self.assertEqual(sc.fit_score({"chat": 80}, w, priors={"coding": 0, "reasoning": 0}), (None, 0.5))  # min_share holds
        self.assertEqual(sc.fit_score({"chat": 80, "coding": 60}, w, priors={}), (73.3, 0.75))  # no prior known: skip

    def test_median(self):
        self.assertEqual(sc.median([3, None, 1, 2]), 2)
        self.assertEqual(sc.median([4, 1, 2, 3]), 2.5)
        self.assertIsNone(sc.median([None]))


class FloorTests(unittest.TestCase):
    ROW = {"free": False, "tools": True, "reasoning": False, "ctx": 200000}

    def test_min_cost_excludes_cheaper_models(self):
        a = {"max_cost": 1.0, "min_cost": 0.25}
        self.assertFalse(sc.eligible(self.ROW, a, 0.05))
        self.assertTrue(sc.eligible(self.ROW, a, 0.25))
        self.assertTrue(sc.eligible(self.ROW, a, 1.0))
        self.assertFalse(sc.eligible(self.ROW, a, 1.01))
        self.assertTrue(sc.eligible(self.ROW, {"min_cost": None}, 0))
        self.assertTrue(sc.eligible(self.ROW, {"min_cost": 0}, 0))

    def test_a_floor_stops_a_premium_alias_collapsing_onto_the_cheap_pick(self):
        """Nested caps alone give every alias the cheapest strong model; a floor gives Big its own band."""
        rows = {"flash": 0.05, "glm": 0.86, "pro": 0.6}
        fit = {"flash": 74.2, "glm": 70.8, "pro": 70.0}
        def top(alias):
            ok = [{"id": i, "cost": c, "fit": fit[i]} for i, c in rows.items() if sc.eligible(self.ROW, alias, c)]
            return sc.alias_picks(ok)["top"]
        self.assertEqual(top({"max_cost": 0.25}), "flash")                      # Daily
        self.assertEqual(top({"max_cost": 1.0}), "flash")                       # Big without a floor: same pick
        self.assertEqual(top({"max_cost": 1.0, "min_cost": 0.25}), "glm")       # Big with a floor


if __name__ == "__main__":
    unittest.main()
