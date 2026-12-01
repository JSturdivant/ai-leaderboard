"""Collectors for LiveBench, Artificial Analysis, HF Open LLM Leaderboard, BenchLM, Vellum and HELM (parsers on fixture
payloads, no network), and how build() joins their records to purchasable models."""

import copy
import unittest
from unittest import mock

from modelfit import build as B
from modelfit import store
from modelfit.names import suffix_mode_label
from modelfit.sources import artificialanalysis as aa_src, benchlm, helm, hf_openllm, livebench, vellum
from tests.test_build import NOW, RAW, cfg


class SuffixModeLabelTests(unittest.TestCase):
    def test_effort_and_budget_suffixes_become_parentheticals(self):
        cases = {
            "claude-opus-4-5-20251101-thinking-64k-high-effort": "claude-opus-4-5-20251101 (high)",
            "claude-opus-4-6-thinking-auto-high-effort": "claude-opus-4-6 (high)",
            "claude-fable-5-max-effort": "claude-fable-5 (max)",
            "gemini-3.1-pro-preview-high": "gemini-3.1-pro-preview (high)",
            "claude-sonnet-4-20250514-thinking-10k": "claude-sonnet-4-20250514 (10k)",
        }
        for raw, want in cases.items():
            self.assertEqual(suffix_mode_label(raw), want, raw)

    def test_names_that_merely_end_like_a_mode_are_kept(self):
        for raw in ("qwen3.7-max", "kimi-k2.6-thinking", "gpt-5.5", "grok-build-0.1"):
            self.assertEqual(suffix_mode_label(raw), raw)


class LiveBenchTests(unittest.TestCase):
    CATS = {"Long Agentic": ["long_agentic"], "Coding": ["coding"], "Reasoning": ["reasoning"],
            "_overall_weights": {"Long Agentic": 2.0, "Coding": 1.5}}
    CSV = "model,long_agentic,coding,reasoning\nacme-alpha-1-xhigh-effort,40,80,90\nacme-gamma-2,10,,70\n"

    def test_newest_release_id_from_the_bundle(self):
        js = 'x=["2024-06-24","2026-06-25"].map(e=>e),Yt=["20261014","20261025","20261106"],Jt=Yt'
        self.assertEqual(livebench.latest_release(js), "20261106")
        with self.assertRaises(ValueError):
            livebench.latest_release("nothing here")

    def test_suites_and_weighted_overall(self):
        recs = livebench.parse(self.CSV, self.CATS, "20261106")
        by = {(r["name"], r["metric"]): r for r in recs}
        self.assertEqual(by[("acme-alpha-1 (xhigh)", "livebench_coding")]["value"], 80)
        self.assertEqual(by[("acme-alpha-1 (xhigh)", "livebench_coding")]["date"], "2026-11-06")
        # (40*2 + 80*1.5 + 90*1) / 4.5
        self.assertAlmostEqual(by[("acme-alpha-1 (xhigh)", "livebench_global")]["value"], 64.444, places=3)
        # a missing suite is left out of the overall, as on the site
        self.assertNotIn(("acme-gamma-2", "livebench_coding"), by)
        self.assertAlmostEqual(by[("acme-gamma-2", "livebench_global")]["value"], (10 * 2 + 70) / 3, places=3)


class ArtificialAnalysisTests(unittest.TestCase):
    MODELS = [{"slug": "alpha-1", "name": "Alpha 1", "release_date": "2026-10-01",
               "evaluations": {"artificial_analysis_intelligence_index": 70.5, "artificial_analysis_coding_index": None},
               "performance_v3": {"mean_output_tokens_per_second": 140.0, "mean_time_to_first_token_seconds": 0.6},
               "performance": {"median_output_tokens_per_second": 99.0}}]

    def test_skipped_without_a_key(self):
        raw = aa_src.fetch({}, None, env={})
        self.assertEqual((raw["records"], raw["perf"]), ([], []))
        self.assertIn("ARTIFICIALANALYSIS_API_KEY", raw["note"])

    def test_indices_and_measured_speed(self):
        recs, perf = aa_src.parse(self.MODELS)
        self.assertEqual([(r["metric"], r["name"], r["value"], r["aliases"]) for r in recs],
                         [("aa_intelligence", "alpha-1", 70.5, ["Alpha 1"])])
        self.assertEqual((perf[0]["tokens_per_s"], perf[0]["ttft_s"]), (140.0, 0.6))  # performance_v3 wins

    def test_paginates_with_the_key_header(self):
        pages = [{"data": self.MODELS, "pagination": {"has_more": True}}, {"data": [], "pagination": {"has_more": False}}]
        with mock.patch.object(aa_src, "fetch_json", side_effect=pages) as fj:
            raw = aa_src.fetch({}, None, env={"ARTIFICIALANALYSIS_API_KEY": "k"})
        self.assertEqual(fj.call_count, 2)
        self.assertEqual(fj.call_args.kwargs["headers"], {"x-api-key": "k"})
        self.assertEqual(len(raw["records"]), 1)


class OtherParserTests(unittest.TestCase):
    def test_hf_rows_keyed_by_repository_id(self):
        rows = [{"fullname": "Acme/Alpha-1-Instruct", "Average ⬆️": 41.2, "IFEval": 80.0, "MMLU-PRO": None,
                 "Official Providers": True, "Flagged": False},
                {"fullname": "x/flagged", "Average ⬆️": 99.0, "Flagged": True}]
        recs = hf_openllm.parse(rows)
        self.assertEqual(sorted((r["metric"], r["hf_id"]) for r in recs),
                         [("hf_ifeval", "acme/alpha-1-instruct"), ("hf_openllm", "acme/alpha-1-instruct")])

    def test_benchlm_uses_verified_scores_only(self):
        items = [{"slug": "alpha-1", "model": "Alpha 1", "evidenceStatus": "supported",
                  "coverage": {"verifiedBenchmarkCount": 12, "generatedBenchmarkCount": 3},
                  "scores": {"displayScore": 90, "verifiedDisplayScore": 81,
                             "displayCategoryScores": {"coding": 95},
                             "verifiedDisplayCategoryScores": {"coding": 88.9, "agentic": None}}}]
        recs = benchlm.parse(items)
        self.assertEqual(sorted((r["metric"], r["value"]) for r in recs), [("benchlm_coding", 88.9), ("benchlm_verified", 81)])
        self.assertEqual((recs[0]["verified_benchmarks"], recs[0]["generated_benchmarks"]), (12, 3))

    def test_vellum_keeps_ranked_rows(self):
        data = {"scores": [{"modelId": "alpha-1", "model": "Alpha 1", "score": 77.1, "rank": 1, "status": "ranked"},
                           {"modelId": "gamma-2", "model": "Gamma 2", "score": None, "status": "incomplete"}]}
        self.assertEqual([(r["name"], r["value"]) for r in vellum.parse(data)], [("alpha-1", 77.1)])

    def test_helm_maps_display_names_to_model_ids(self):
        schema = {"models": [{"name": "acme/alpha-1-20260101", "display_name": "Alpha 1 (20260101)", "release_date": "2026-01-01"}]}
        tables = [{"title": "Accuracy", "header": [{"value": "Model"}, {"value": "Mean score"}, {"value": "BBQ - BBQ accuracy"}],
                   "rows": [[{"value": "Alpha 1 (20260101)"}, {"value": 0.812}, {"value": 0.95}]]},
                  {"title": "Efficiency", "header": [{"value": "Model"}, {"value": "Mean score"}], "rows": [[{"value": "Alpha 1 (20260101)"}, {"value": 9.0}]]}]
        recs = helm.parse(tables, schema, {"helm_safety": "Mean score", "helm_bbq": "BBQ - BBQ accuracy"}, "v1.17.0")
        self.assertEqual(sorted((r["metric"], r["name"], r["value"]) for r in recs),
                         [("helm_bbq", "acme/alpha-1-20260101", 95.0), ("helm_safety", "acme/alpha-1-20260101", 81.2)])

    def test_helm_picks_the_highest_semantic_version(self):
        with mock.patch.object(helm, "fetch_json", return_value={"prefixes": [
                "safety/benchmark_output/releases/v1.9.0/", "safety/benchmark_output/releases/v1.17.0/",
                "safety/benchmark_output/releases/v1.10.0/", "safety/benchmark_output/releases/latest/"]}):
            self.assertEqual(helm.latest_release("safety"), "v1.17.0")


def _raw():
    raw = copy.deepcopy(RAW)
    # alpha-1 publishes a Hugging Face id; gamma-2 does not
    for m in raw["openrouter"]["models"]:
        if m["id"] == "acme/alpha-1":
            m["hf"] = "Acme/Alpha-1"
    raw["aa"] = {"records": [{"metric": "aa_coding", "name": "alpha-1", "aliases": ["Alpha 1"], "value": 91.0},
                             {"metric": "aa_coding", "name": "gamma-2", "aliases": [], "value": 45.0}],
                 "perf": [{"name": "gamma-2", "aliases": [], "tokens_per_s": 150.0, "ttft_s": 0.5}]}
    raw["hf_openllm"] = {"records": [{"metric": "hf_openllm", "hf_id": "acme/alpha-1", "name": "Acme/Alpha-1", "value": 40.0},
                                     {"metric": "hf_openllm", "hf_id": "someone/gamma-2", "name": "someone/gamma-2", "value": 99.0},
                                     {"metric": "hf_openllm", "hf_id": "acme/delta-3", "name": "acme/delta-3", "value": 20.0}]}
    raw["livebench"] = {"records": [{"metric": "livebench_coding", "name": "alpha-1 (xhigh)", "value": 85.0},
                                    {"metric": "livebench_coding", "name": "alpha-1 (high)", "value": 80.0},
                                    {"metric": "livebench_coding", "name": "gamma-2", "value": 50.0}],
                        "published": {"livebench_coding": "2026-11-06"}}
    return raw


def _cfg():
    c = cfg()
    c["categories"]["coding"]["metrics"].update({"livebench_coding": 1, "hf_openllm": 1})
    return c


class BuildJoinTests(unittest.TestCase):
    def build(self, c=None, raw=None):
        raw = raw or _raw()
        with mock.patch.object(B, "load_raw", side_effect=lambda n: raw.get(n)), mock.patch.object(B, "load_status", return_value={}):
            d = B.build(c or _cfg(), now=NOW)
        return d, {m["id"]: m for m in d["models"]}

    def test_direct_aa_values_replace_the_openrouter_copy(self):
        _, by = self.build()
        self.assertEqual(by["acme/alpha-1"]["metrics"]["aa_coding"]["v"], 91.0)   # OpenRouter said 80
        self.assertEqual(by["acme/delta-3"]["metrics"]["aa_coding"]["v"], 60.0)   # no AA row: OpenRouter's value stays

    def test_aa_measured_speed_is_used_when_openrouter_has_none(self):
        _, by = self.build()
        lat = by["acme/gamma-2"]["latency"]
        self.assertEqual((lat["basis"], lat["source"], lat["tokens_per_s"], lat["ttft_s"]), ("measured", "Artificial Analysis", 150, 0.5))
        self.assertEqual(by["acme/alpha-1"]["latency"]["basis"], "estimated")

    def test_hf_leaderboard_matches_exact_repository_ids_only(self):
        _, by = self.build()
        self.assertEqual(by["acme/alpha-1"]["metrics"]["hf_openllm"]["v"], 40.0)
        self.assertNotIn("hf_openllm", by["acme/gamma-2"]["metrics"])   # same name, different repository
        self.assertNotIn("hf_openllm", by["acme/delta-3"]["metrics"])   # OpenRouter gave delta-3 no HF id

    def test_livebench_keeps_the_best_effort_level_and_its_release_date(self):
        d, by = self.build()
        self.assertEqual(by["acme/alpha-1"]["metrics"]["livebench_coding"]["v"], 85.0)
        self.assertEqual(d["metrics"]["livebench_coding"]["as_of"], "2026-11-06")
        self.assertEqual(d["metrics"]["livebench_coding"]["source_label"], "LiveBench")

    def test_a_disabled_source_is_neither_fetched_nor_used(self):
        c = _cfg()
        c["refresh"]["disabled_sources"] = ["livebench"]
        d, by = self.build(c)
        self.assertNotIn("livebench_coding", by["acme/alpha-1"]["metrics"])
        self.assertTrue(d["sources"]["livebench"]["disabled"])
        self.assertNotIn("livebench", store.stale_sources(c, status={}, now=NOW))
        self.assertNotIn("livebench", store.forceable_sources(c, status={}, now=NOW))
        self.assertIn("helm", store.stale_sources(c, status={}, now=NOW))

    def test_without_the_new_sources_the_build_is_unchanged(self):
        raw = copy.deepcopy(RAW)
        _, by = self.build(cfg(), raw)
        self.assertEqual(by["acme/alpha-1"]["metrics"]["aa_coding"]["v"], 80.0)
        self.assertEqual(by["acme/gamma-2"]["latency"]["basis"], "estimated")


if __name__ == "__main__":
    unittest.main()
