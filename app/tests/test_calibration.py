"""Calibration from usage (lom/calibration.py, docs/CHOOSER_ALGORITHM.md "Calibration"): metadata.last_call, the
per-workspace ratios, the per-vendor tokenizer factor in the costs and the per-model reasoning factor."""

import math
import unittest

from lom import calibration as cal
from lom import chooser, db, tenants
from tests import helpers
from tests.test_chooser import CODE, market
from tests.test_server import ServerCase

CALL = {"model": "coder/pro", "estimated_input_tokens": 1000, "prompt_tokens": 1300, "output_tokens": 400,
        "reasoning_tokens": 900, "predicted_reasoning_tokens": 600, "reasoning_effort": "medium"}


def run(body, calibration=None):
    req, ctx = chooser.parse(body)
    ctx["calibration"] = calibration
    return chooser.choose(market(), req, ctx)


class ParseTests(unittest.TestCase):
    def test_last_call_is_validated_and_kept_in_the_context(self):
        _, ctx = chooser.parse({"messages": CODE, "metadata": {"last_call": CALL}})
        self.assertEqual(ctx["last_call"], CALL)
        self.assertIsNone(chooser.parse({"messages": CODE})[1]["last_call"])
        for bad, field in (({"model": "x", "prompt": 1}, "metadata.last_call.prompt"),
                           ({"prompt_tokens": 10}, "metadata.last_call.model"),
                           ({"model": "x", "prompt_tokens": -1}, "metadata.last_call.prompt_tokens"),
                           ({"model": "x", "prompt_tokens": True}, "metadata.last_call.prompt_tokens"),
                           ("x", "metadata.last_call")):
            with self.assertRaises(chooser.ChooseError) as e:
                chooser.parse({"messages": CODE, "metadata": {"last_call": bad}})
            self.assertEqual(e.exception.field, field)


class ObservationTests(unittest.TestCase):
    def test_a_call_gives_a_tokenizer_ratio_per_vendor_and_a_reasoning_ratio_per_model(self):
        self.assertEqual(cal.observations({**CALL, "model": "coder/pro:free"}),
                         [("tokenizer", "coder", 1.3), ("reasoning", "coder/pro", 1.5)])

    def test_small_or_unpredicted_calls_and_outliers(self):
        self.assertEqual(cal.observations({**CALL, "estimated_input_tokens": 100}), [("reasoning", "coder/pro", 1.5)])
        self.assertEqual(cal.observations({**CALL, "predicted_reasoning_tokens": 32}), [("tokenizer", "coder", 1.3)])
        self.assertEqual(cal.observations({**CALL, "reasoning_tokens": None}), [("tokenizer", "coder", 1.3)])
        self.assertEqual(cal.observations({"model": "coder/pro", "estimated_input_tokens": 1000, "prompt_tokens": 9000}),
                         [("tokenizer", "coder", cal.TOKENIZER_RANGE[1])])
        self.assertEqual(cal.observations({"model": "bare-id", "estimated_input_tokens": 1000, "prompt_tokens": 1100}), [])


class FactorTests(unittest.TestCase):
    def test_the_prior_holds_until_measurements_outweigh_it(self):
        self.assertEqual(cal.tokenizer_factor(None, "anthropic"), (1.15, 0))
        self.assertEqual(cal.tokenizer_factor(None, "openai"), (1.0, 0))
        learned = {"tokenizer": {"anthropic": (1.3, cal.PRIOR_N)}, "reasoning": {"coder/pro": (2.0, 3 * cal.PRIOR_N)}}
        self.assertAlmostEqual(cal.tokenizer_factor(learned, "Anthropic")[0], math.sqrt(1.15 * 1.3), places=3)
        f, n = cal.reasoning_factor(learned, "coder/pro:nitro")
        self.assertEqual(n, 3 * cal.PRIOR_N)
        self.assertAlmostEqual(f, 2.0 ** 0.75, places=3)
        self.assertEqual(cal.reasoning_factor(learned, "other/x"), (1.0, 0))


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.env = helpers.Env("selfhost")
        self.ws = tenants.selfhost_workspace()["id"]

    def tearDown(self):
        self.env.stop()

    def test_observations_accumulate_per_workspace(self):
        self.assertEqual(cal.load(self.ws), {"tokenizer": {}, "reasoning": {}, "output": {}})
        cal.observe(self.ws, CALL)
        cal.observe(self.ws, {**CALL, "prompt_tokens": 1100, "reasoning_tokens": 300})
        got = cal.load(self.ws)
        r, n = got["tokenizer"]["coder"]
        self.assertEqual(n, 2)
        self.assertAlmostEqual(r, math.sqrt(1.3 * 1.1), places=6)       # a running geometric mean
        self.assertAlmostEqual(got["reasoning"]["coder/pro"][0], math.sqrt(1.5 * 0.5), places=6)
        self.assertEqual(cal.load("another-workspace"), {"tokenizer": {}, "reasoning": {}, "output": {}})
        self.assertEqual(cal.observe(None, CALL), [])

    def test_the_newest_call_keeps_a_minimum_weight(self):
        for _ in range(cal.MAX_N + 20):
            cal.observe(self.ws, {**CALL, "predicted_reasoning_tokens": None})
        cal.observe(self.ws, {**CALL, "prompt_tokens": 2000, "predicted_reasoning_tokens": None})
        r, n = cal.load(self.ws)["tokenizer"]["coder"]
        self.assertAlmostEqual(math.log(r), (1 - 1 / cal.MAX_N) * math.log(1.3) + math.log(2.0) / cal.MAX_N, places=6)


class CostTests(unittest.TestCase):
    """A vendor whose tokenizer counts more tokens costs more for the same conversation; the reasoning ratio scales the
    thinking estimate of one model."""

    def test_the_tokenizer_factor_scales_a_models_tokens_and_cost(self):
        body = {"messages": CODE, "constraints": {"models": ["coder/pro"]}}
        plain = run(body)
        learned = run(body, {"tokenizer": {"coder": (1.5, 1000)}, "reasoning": {}})
        self.assertGreater(learned["cost"]["expected_request_usd"], plain["cost"]["expected_request_usd"])
        self.assertEqual(learned["cost"]["tokens"].get("reasoning"), plain["cost"]["tokens"].get("reasoning"))  # its own tokens
        a, b = plain["cost"]["tokens"]["input"], learned["cost"]["tokens"]["input"]
        self.assertAlmostEqual(b / a, 1.5 * (1000 / 1010), delta=0.03)
        self.assertEqual(learned["cost"]["tokenizer_factor"], round(math.exp((1000 * math.log(1.5)) / 1010), 4))
        self.assertEqual(plain["cost"]["tokenizer_factor"], 1.0)

    def test_the_reasoning_factor_scales_one_models_thinking(self):
        body = {"messages": CODE, "constraints": {"models": ["frontier/max"]}, "options": {"reasoning_effort": "medium"}}
        plain = run(body)["reasoning"]
        learned = run(body, {"tokenizer": {}, "reasoning": {"frontier/max": (2.0, 1_000_000)}})["reasoning"]
        self.assertEqual(plain["calibration"], {"factor": 1.0, "observations": 0})
        self.assertEqual(learned["calibration"]["observations"], 1_000_000)
        self.assertEqual(plain["expected_tokens_base"], learned["expected_tokens_base"])
        self.assertAlmostEqual(learned["expected_tokens"], 2 * plain["expected_tokens"], delta=2)


class ServerCalibrationTests(ServerCase):
    def test_choose_learns_from_the_reported_usage_of_the_last_call(self):
        ws = tenants.selfhost_workspace()["id"]
        db.run("DELETE FROM chooser_calibration WHERE workspace_id=?", ws)
        body = {"messages": CODE, "metadata": {"last_call": {**CALL, "model": "anthropic/claude-x", "prompt_tokens": 1400}}}
        for _ in range(2):
            st, out, _ = self.c.call("POST", "/v1/choose", body, headers={"X-Requested-With": ""})
            self.assertEqual(st, 200, out)
        r, n = cal.load(ws)["tokenizer"]["anthropic"]
        self.assertEqual((round(r, 4), n), (1.4, 2))
        st, out, _ = self.c.call("POST", "/v1/choose", {"messages": CODE, "metadata": {"last_call": {"model": 3}}},
                                 headers={"X-Requested-With": ""})
        self.assertEqual((st, out.get("field")), (400, "metadata.last_call.model"))


if __name__ == "__main__":
    unittest.main()
