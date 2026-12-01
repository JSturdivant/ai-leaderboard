"""build() on small synthetic raw data: price selection, name matching, scoring wiring."""

import time
import copy
import unittest
from unittest import mock

from modelfit import build as B
from modelfit import picks
from modelfit.scoring import median as sc_median
from modelfit.weights import merge_alias

NOW = time.mktime((2026, 11, 16, 12, 0, 0, 0, 0, 0))
TS = NOW - 20 * 86400


def cfg():
    return {
        "refresh": {"intervals_minutes": {"openrouter": 30, "nous": 30, "litellm": 360, "arena": 720, "epoch": 1440}},
        "cost": {
            "blend": {"input": 3, "output": 1}, "exclude_variants": ["batch", "US"], "min_uptime_pct": 80,
            "include_service_tiers": [], "exclude_quantizations": ["int4", "fp4"],
            "primary_litellm_providers": {"acme_direct": ["acme"]},
            "primary_openrouter_providers": {},
        },
        "scoring": {"low_quantile": 0.0, "high_quantile": 1.0, "min_metric_population": 2, "min_coverage": 0.3,
                    "confident_coverage": 0.6, "score_floor_for_ratio": 5},
        "categories": {
            "coding": {"label": "Coding", "short": "Coding", "metrics": {"aa_coding": 3, "swe_bench_verified": 2}},
            "reasoning": {"label": "Reasoning", "short": "Reasoning", "metrics": {"gpqa_diamond": 2}},
        },
        "aliases": {
            "Cheap": {"max_cost": 1.0, "weights": {"coding": 0.5, "reasoning": 0.5}},
            "Free": {"max_cost": 0, "require": ["free"], "min_share": 0.4, "weights": {"coding": 0.5, "reasoning": 0.5}},
        },
        "current_models": {"Cheap": "acme/gamma-2"},
        "age": {"fresh_days": 90, "faded_days": 450, "min_opacity": 0.12},
        "name_overrides": {},
    }


def orm(mid, bench=None, tools=True, **kw):
    m = {"id": mid, "canonical_slug": None, "name": f"Acme: {mid.split('/')[1]}", "created": TS, "context_length": 200000,
         "in": 1.0, "out": 4.0, "cache_read": None, "input_modalities": ["text"], "output_modalities": ["text"],
         "tools": tools, "reasoning": False, "expiration": None, "benchmarks": bench}
    m.update(kw)
    return m


def ep(provider, i, o, quant=None, tier=None, status=0, uptime=99.0):
    return {"provider": provider, "tag": None, "tier": tier, "quant": quant, "status": status, "uptime": uptime,
            "in": i, "out": o, "cache_read": None, "ctx": 200000}


def aa(v):
    return {"artificial_analysis": {"intelligence_index": None, "coding_index": v, "agentic_index": None}}


RAW = {
    "openrouter": {"models": [
        orm("acme/alpha-1", aa(80)), orm("acme/alpha-1:batch", aa(80)), orm("~acme/alpha-latest"),
        orm("acme/gamma-2", aa(40)), orm("acme/delta-3", aa(60)),
        orm("acme/beta-free:free", aa(30), **{"in": 0.0, "out": 0.0}),
        orm("acme/expired-9", aa(50), expiration="2026-01-01"),
    ], "endpoints": {
        "acme/alpha-1": [
            ep("Acme", 1.0, 4.0),                                  # first party, $1.75 blended
            ep("OkHost", 0.5, 2.0, quant="fp8"),                   # best legitimate third party: $0.875
            ep("CheapHost", 0.2, 0.8, quant="fp4"),                # 4-bit third party: excluded
            ep("FlexHost", 0.1, 0.1, tier="flex"),                 # non-default tier: excluded
            ep("DownHost", 0.01, 0.01, status=-2),                 # unhealthy: excluded
            ep("FlakyHost", 0.02, 0.02, uptime=40.0),              # low uptime: excluded
        ],
        "acme/gamma-2": [ep("Acme", 0.2, 0.8)],
        "acme/delta-3": [ep("Acme", 2.0, 8.0, quant="fp4"), ep("Other", 1.0, 3.0, quant="fp8")],  # first-party fp4 is the reference
    }},
    "nous": {"models": [
        {"id": "acme/alpha-1", "name": "Acme: alpha-1", "created": TS, "context_length": 200000, "in": 0.4, "out": 1.6,
         "orig_in": 0.8, "orig_out": 3.2, "output_modalities": ["text"], "tools": True, "reasoning": False, "frontier": True},
        {"id": "acme/nous-only", "name": "Acme: nous-only", "created": TS, "context_length": 64000, "in": 0.3, "out": 0.3,
         "orig_in": None, "orig_out": None, "output_modalities": ["text"], "tools": False, "reasoning": False, "frontier": False},
        {"id": "acme/embed-1", "name": "embed", "created": TS, "in": 0.1, "out": 0, "output_modalities": [], "tools": False, "reasoning": False},
    ]},
    "litellm": {"entries": [
        {"key": "alpha-1", "provider": "acme_direct", "in": 1.0, "out": 4.0, "cache_read": None, "deprecated": None},
        {"key": "tencent/alpha-1", "provider": "reseller", "in": 0.01, "out": 0.01, "cache_read": None, "deprecated": None},
    ]},
    "arena": {"records": [], "published": {}},
    "epoch": {"records": [
        {"metric": "gpqa_diamond", "name": "alpha-1_high", "value": 90.0, "date": None, "agent": None},
        {"metric": "gpqa_diamond", "name": "alpha-1_max", "value": 92.0, "date": None, "agent": None},
        {"metric": "gpqa_diamond", "name": "gamma-2_low", "value": 50.0, "date": None, "agent": None},
        {"metric": "gpqa_diamond", "name": "unknown-model", "value": 99.0, "date": None, "agent": None},
    ]},
}


class BuildTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with mock.patch.object(B, "load_raw", side_effect=lambda n: RAW.get(n)), mock.patch.object(B, "load_status", return_value={}):
            cls.d = B.build(cfg(), now=NOW)
        cls.by = {m["id"]: m for m in cls.d["models"]}

    def test_excluded_rows(self):
        for gone in ("acme/alpha-1:batch", "~acme/alpha-latest", "acme/expired-9", "acme/embed-1"):
            self.assertNotIn(gone, self.by)
        self.assertIn("acme/nous-only", self.by)  # Nous-only models are still purchasable

    def test_openrouter_channel_filters(self):
        provs = [c["provider"] for c in self.by["acme/alpha-1"]["cost"]["channels"]["openrouter"]]
        self.assertEqual(provs, ["OkHost"])  # fp4, flex tier, down, low-uptime all excluded; Acme dominated by OkHost

    def test_primary_is_the_labs_own_price_only(self):
        prim = self.by["acme/alpha-1"]["cost"]["channels"]["primary"]
        # the lab's own endpoint and its direct list price (kept apart: they are different providers); never the reseller's $0.01
        self.assertEqual({c["provider"] for c in prim}, {"Acme", "acme_direct (list price)"})
        self.assertEqual({c["via"] for c in prim}, {"openrouter", "acme_direct"})

    def test_first_party_quantisation_is_kept(self):
        prim = self.by["acme/delta-3"]["cost"]["channels"]["primary"]
        self.assertEqual((prim[0]["provider"], prim[0]["note"]), ("Acme", "fp4"))
        self.assertEqual([c["provider"] for c in self.by["acme/delta-3"]["cost"]["channels"]["openrouter"]], ["Other"])

    def test_lowest_across_channels(self):
        low = self.by["acme/alpha-1"]["cost"]["lowest"]
        self.assertEqual((low["channel"], round(low["blended"], 3)), ("nous", 0.7))  # nous 0.4/1.6 beats OR 0.875 and primary 1.75
        self.assertIn("promo", self.by["acme/alpha-1"]["cost"]["channels"]["nous"][0]["note"])

    def test_free_variant(self):
        r = self.by["acme/beta-free:free"]
        self.assertTrue(r["free"])
        self.assertEqual(r["cost"]["lowest"]["blended"], 0)
        self.assertFalse(self.by["acme/alpha-1"]["free"])

    def test_metrics_matched_with_best_effort_level(self):
        m = self.by["acme/alpha-1"]["metrics"]
        self.assertEqual(m["aa_coding"]["v"], 80)
        self.assertEqual((m["gpqa_diamond"]["v"], m["gpqa_diamond"]["how"], m["gpqa_diamond"]["n"]), (92.0, "exact", 2))
        self.assertNotIn("gpqa_diamond", self.by["acme/delta-3"]["metrics"])  # no fuzzy matching

    def test_free_row_shares_base_model_benchmarks(self):
        self.assertEqual(self.by["acme/beta-free:free"]["metrics"]["aa_coding"]["v"], 30)

    def test_scores_and_value(self):
        a = self.by["acme/alpha-1"]
        self.assertEqual(a["scores"]["coding"]["s"], 100.0)  # top of the population
        self.assertEqual(a["usd_per_100"]["coding"], round(0.7 / 100 * 100, 4))
        self.assertNotIn("reasoning", self.by["acme/delta-3"]["scores"])

    def test_alias_picks_respect_caps(self):
        cheap = self.d["alias_picks"]["Cheap"]
        self.assertTrue(cheap["top"] in self.by and self.by[cheap["top"]]["cost"]["lowest"]["blended"] <= 1.0)
        self.assertEqual(self.d["alias_picks"]["Free"]["top"], None if self.by["acme/beta-free:free"]["fit"]["Free"] is None else "acme/beta-free:free")
        self.assertEqual(cheap["current"]["id"], "acme/gamma-2")

    def test_config_echo_carries_what_the_fit_dialog_explains(self):
        sc = self.d["config"]["scoring"]
        self.assertEqual((sc["low_quantile"], sc["high_quantile"], sc["min_coverage"]), (0.0, 1.0, 0.3))
        self.assertEqual(self.d["config"]["categories"]["coding"]["short"], "Coding")
        self.assertIn("min_share", self.d["config"]["aliases"]["Free"])

    def test_fit_is_the_weighted_mean_of_category_scores(self):
        a = self.by["acme/alpha-1"]
        w = self.d["config"]["aliases"]["Cheap"]["weights"]
        have = {c: w[c] for c in w if c in a["scores"]}
        expect = sum(a["scores"][c]["s"] * wt for c, wt in have.items()) / sum(have.values())
        self.assertAlmostEqual(a["fit"]["Cheap"], expect, places=1)

    def test_unmatched_diagnostics_lists_unknown_names(self):
        self.assertIn("unknown-model", [u["name"] for u in self.d["diagnostics"]["unmatched"]])


class AliasScoringTests(unittest.TestCase):
    """Preset fits in the snapshot, and the per-workspace re-scoring path (picks.py) that overlays tuning."""

    @staticmethod
    def run_build(mutate=lambda c: None, raw=RAW):
        c = cfg()
        mutate(c)
        with mock.patch.object(B, "load_raw", side_effect=lambda n: raw.get(n)), mock.patch.object(B, "load_status", return_value={}):
            return B.build(c, now=NOW)

    @staticmethod
    def raw_with_swe():
        """RAW plus SWE-bench for two models, so gamma-2 (AA coding only) has a thin coding score."""
        raw = copy.deepcopy(RAW)
        raw["epoch"]["records"] += [{"metric": "swe_bench_verified", "name": n, "value": v, "date": None, "agent": None}
                                    for n, v in (("alpha-1", 70.0), ("delta-3", 40.0))]
        return raw

    @staticmethod
    def rescore(d, alias_def):
        return picks.score_alias(d["models"], alias_def, d["config"]["categories"], picks.scaled_metrics(d), d["config"]["scoring"])

    def test_zeroing_a_benchmark_changes_only_that_alias(self):
        def zero_gpqa(c):
            c["aliases"]["Cheap"].update(min_share=0.4, metric_weights={"reasoning": {"gpqa_diamond": 0}})
        base = {m["id"]: m for m in self.run_build()["models"]}
        tuned = {m["id"]: m for m in self.run_build(zero_gpqa)["models"]}
        a0, a1 = base["acme/gamma-2"], tuned["acme/gamma-2"]
        self.assertEqual(a1["fit"]["Cheap"], a1["scores"]["coding"]["s"])
        self.assertEqual((a0["fit"]["Cheap"], a1["fit"]["Cheap"]), (10.0, 20.0))
        self.assertEqual(a0["fit"]["Free"], a1["fit"]["Free"])
        self.assertEqual(a0["scores"], a1["scores"])

    def test_untested_benchmarks_count_at_the_category_prior(self):
        d = self.run_build(raw=self.raw_with_swe())
        priors = d["config"]["scoring"]["priors"]
        self.assertEqual(set(priors), {"coding", "reasoning"})
        for m in d["models"]:
            for cat, r in m["scores"].items():
                expect = r["raw"] * r["cov"] + priors[cat] * (1 - r["cov"])
                self.assertAlmostEqual(r["s"], expect, delta=0.11, msg=(m["id"], cat))
        thin = next(m for m in d["models"] if m["id"] == "acme/gamma-2")["scores"]["coding"]
        self.assertEqual(thin["cov"], 0.6)
        self.assertNotEqual(thin["s"], thin["raw"])

    def test_priors_are_the_median_over_distinct_models(self):
        d = self.run_build(raw=self.raw_with_swe())
        raws = {}
        for m in d["models"]:
            if "coding" in m["scores"]:
                raws[m["base"]] = m["scores"]["coding"]["raw"]
        self.assertEqual(d["config"]["scoring"]["priors"]["coding"], round(sc_median(raws.values()), 1))

    def test_impute_missing_can_be_switched_off(self):
        d = self.run_build(lambda c: c["scoring"].update(impute_missing=False), raw=self.raw_with_swe())
        self.assertEqual(d["config"]["scoring"]["priors"], {})
        for m in d["models"]:
            for r in m["scores"].values():
                self.assertEqual(r["s"], r["raw"])

    def test_rescoring_with_thin_data_matches_the_build(self):
        """The prior is applied identically by the build and by the per-workspace re-scoring path."""
        tweak = {"coding": {"swe_bench_verified": 5}}
        built = self.run_build(lambda c: c["aliases"]["Cheap"].update(metric_weights=tweak), raw=self.raw_with_swe())
        d = self.run_build(raw=self.raw_with_swe())
        fits, _ = self.rescore(d, merge_alias(cfg()["aliases"]["Cheap"], {"metrics": tweak}))
        self.assertEqual({i: f for i, (f, _) in fits.items()}, {m["id"]: m["fit"]["Cheap"] for m in built["models"]})
        self.assertIsNotNone(fits["acme/gamma-2"][0])

    def test_a_cost_floor_limits_the_candidates(self):
        d = self.run_build(lambda c: c["aliases"]["Cheap"].update(min_cost=0.5))
        p = d["alias_picks"]["Cheap"]
        by = {m["id"]: m for m in d["models"]}
        self.assertEqual(p["floor"], 0.5)
        self.assertTrue(p["ranked"])
        for mid in p["ranked"]:
            self.assertGreaterEqual(by[mid]["cost"]["lowest"]["blended"], 0.5)
        _, rescored = self.rescore(d, d["config"]["aliases"]["Cheap"])
        self.assertEqual(rescored["ranked"], p["ranked"])

    def test_rescoring_a_snapshot_matches_the_build_for_the_same_definition(self):
        """A workspace overlay re-scored from the snapshot equals the same weights baked into the build."""
        def via_config(c):
            c["aliases"]["Cheap"].update(min_share=0.4, metric_weights={"reasoning": {"gpqa_diamond": 0}})
        built = {m["id"]: m["fit"]["Cheap"] for m in self.run_build(via_config)["models"]}
        d = self.run_build()
        alias = merge_alias({**cfg()["aliases"]["Cheap"], "min_share": 0.4}, {"metrics": {"reasoning": {"gpqa_diamond": 0}}})
        fits, _ = self.rescore(d, alias)
        self.assertEqual({i: f for i, (f, _) in fits.items()}, built)

    def test_dimension_overlay_and_preset_defaults_kept_for_reset(self):
        d = self.run_build()
        fits, _ = self.rescore(d, merge_alias(cfg()["aliases"]["Cheap"], {"cats": {"coding": 1.0, "reasoning": 0.0}}))
        g = next(m for m in d["models"] if m["id"] == "acme/gamma-2")
        self.assertEqual(fits["acme/gamma-2"][0], g["scores"]["coding"]["s"])
        self.assertEqual(d["config"]["aliases"]["Cheap"]["weights"], {"coding": 0.5, "reasoning": 0.5})
        self.assertNotIn("user_weights", d["config"])

    def test_caps_limit_the_candidates(self):
        d = self.run_build()
        _, base = self.rescore(d, cfg()["aliases"]["Cheap"])
        _, capped = self.rescore(d, merge_alias(cfg()["aliases"]["Cheap"], None, 0.2))
        by = {m["id"]: m for m in d["models"]}
        self.assertEqual((base["cap"], capped["cap"]), (1.0, 0.2))
        for mid in capped["ranked"]:
            self.assertLessEqual(by[mid]["cost"]["lowest"]["blended"], 0.2)
        self.assertLessEqual(capped["n"], base["n"])
        _, uncapped = self.rescore(d, merge_alias(cfg()["aliases"]["Cheap"], None, None))
        self.assertIsNone(uncapped["cap"])
        self.assertGreaterEqual(uncapped["n"], base["n"])

    def test_picks_record_their_limits_and_carry_fits(self):
        d = self.run_build(lambda c: c["aliases"]["Cheap"].update(require=["tools"], min_context=100000))
        p = d["alias_picks"]["Cheap"]
        self.assertEqual((p["require"], p["min_context"]), (["tools"], 100000))
        for mid in p["shortlist"]:
            self.assertEqual(p["fit_of"][mid], next(m for m in d["models"] if m["id"] == mid)["fit"]["Cheap"])

    def test_default_fit_unchanged_without_overrides(self):
        a = next(m for m in self.run_build()["models"] if m["id"] == "acme/alpha-1")
        w = {"coding": 0.5, "reasoning": 0.5}
        expect = round(sum(a["scores"][c]["s"] * wt for c, wt in w.items()) / sum(w.values()), 1)
        self.assertAlmostEqual(a["fit"]["Cheap"], expect, places=1)


def build_with(approved):
    c = cfg()
    if approved is not None:
        c["approved_providers"] = approved
    with mock.patch.object(B, "load_raw", side_effect=lambda n: RAW.get(n)), mock.patch.object(B, "load_status", return_value={}):
        d = B.build(c, now=NOW)
    return d, {m["id"]: m for m in d["models"]}


class ApprovedProviderTests(unittest.TestCase):
    def test_unset_approves_everything_and_tags_where_each_price_is_bought(self):
        d, by = build_with(None)
        self.assertTrue(d["config"]["providers"]["all"])
        ch = by["acme/alpha-1"]["cost"]["channels"]
        self.assertEqual({c["via"] for c in ch["openrouter"]}, {"openrouter"})
        self.assertEqual([c["via"] for c in ch["nous"]], ["nous"])
        self.assertEqual(by["acme/alpha-1"]["cost"]["lowest"]["via"], "nous")
        self.assertEqual(build_with(["*"])[1].keys(), by.keys())

    def test_openrouter_only(self):
        d, by = build_with(["openrouter"])
        self.assertNotIn("acme/nous-only", by)  # sold only on Nous Portal
        alpha = by["acme/alpha-1"]["cost"]
        self.assertNotIn("nous", alpha["channels"])
        self.assertEqual((alpha["lowest"]["channel"], alpha["lowest"]["provider"], alpha["lowest"]["via"]), ("openrouter", "OkHost", "openrouter"))
        # the lab's own serving on OpenRouter is still bought through OpenRouter
        self.assertEqual({c["via"] for c in alpha["channels"]["primary"]}, {"openrouter"})
        self.assertEqual(d["config"]["providers"]["approved"], ["openrouter"])
        self.assertFalse(d["config"]["providers"]["all"])

    def test_direct_lab_only_keeps_models_with_a_list_price(self):
        # alpha-1's direct list price ties with the lab's own OpenRouter endpoint; the tie survives pruning (different
        # providers), so approving only the lab's direct API still finds it
        d, by = build_with(["acme_direct"])
        self.assertEqual(set(by), {"acme/alpha-1"})
        low = by["acme/alpha-1"]["cost"]["lowest"]
        self.assertEqual((low["channel"], low["provider"], low["via"]), ("primary", "acme_direct (list price)", "acme_direct"))
        self.assertEqual(list(by["acme/alpha-1"]["cost"]["channels"]), ["primary"])

    def test_picks_are_limited_to_approved_models(self):
        d, by = build_with(["nous"])
        self.assertEqual(set(by), {"acme/alpha-1", "acme/nous-only"})
        for picks in d["alias_picks"].values():
            self.assertTrue(set(picks["ranked"]) <= set(by))
            self.assertTrue(set(picks["shortlist"]) <= set(by))
        self.assertNotIn("acme/gamma-2", d["alias_picks"]["Cheap"]["ranked"])  # only sold via OpenRouter

    def test_empty_list_approves_nothing(self):
        d, by = build_with([])
        self.assertEqual(by, {})
        self.assertEqual(d["alias_picks"]["Cheap"]["shortlist"], [])


if __name__ == "__main__":
    unittest.main()
