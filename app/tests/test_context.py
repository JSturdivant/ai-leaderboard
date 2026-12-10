"""Context composition (lom/context.py): what a call is made of, the window it needs, and the response's context block."""

import unittest

from lom import chooser, context
from tests.test_chooser import CODE, market, run

AGENT = [{"role": "system", "content": "You are a coding agent. " * 200},
         {"role": "user", "content": "Add a retry to the HTTP client."},
         {"role": "assistant", "content": "", "tool_calls": [{"id": "1", "type": "function",
                                                               "function": {"name": "read_file", "arguments": "{\"path\": \"secret.py\"}"}}]},
         {"role": "tool", "tool_call_id": "1", "content": "def get(url):\n    return http.get(url)\n" * 100}]


class ParseTests(unittest.TestCase):
    def test_absent_is_none_and_counts_are_ints(self):
        self.assertIsNone(context.parse(None))
        c = context.parse({"system": 1200.0, "tools_called": ["terminal", "terminal", "read_file"]})
        self.assertEqual((c["system"], c["history"], c["tools_called"]), (1200, None, ["terminal", "read_file"]))

    def test_bad_fields_name_the_field(self):
        for v, field in (([], "metadata.composition"), ({"sistem": 1}, "metadata.composition.sistem"),
                         ({"ask": -1}, "metadata.composition.ask"), ({"ask": True}, "metadata.composition.ask"),
                         ({"tools_called": "terminal"}, "metadata.composition.tools_called"),
                         ({"tools_called": ["x"] * 51}, "metadata.composition.tools_called")):
            with self.assertRaises(context.CompositionError) as e:
                context.parse(v)
            self.assertEqual(e.exception.field, field)

    def test_the_chooser_rejects_a_bad_composition(self):
        with self.assertRaises(chooser.ChooseError) as e:
            chooser.parse({"messages": CODE, "metadata": {"composition": {"ask": "lots"}}})
        self.assertEqual(e.exception.field, "metadata.composition.ask")


class DeriveTests(unittest.TestCase):
    def test_messages_fall_into_categories(self):
        c = context.derive(AGENT, [{"type": "function", "function": {"name": "read_file"}}])
        self.assertGreater(c["system"], 500)
        self.assertGreater(c["tool_results"], c["ask"])
        self.assertGreater(c["tools"], 0)
        self.assertEqual((c["tools_count"], c["tools_called"]), (1, ["read_file"]))

    def test_a_trimmed_conversation_is_topped_up_with_history(self):
        c = context.derive(AGENT, None, input_tokens=50_000)
        self.assertEqual(sum(c[k] for k in context.CATEGORIES), 50_000)
        self.assertGreater(c["history"], 40_000)

    def test_a_client_composition_is_scaled_to_the_billed_total(self):
        derived = context.derive(AGENT)
        c = context.fill({"system": 1000, "history": 1000, "ask": 0, "tools": 0, "tool_results": 0}, derived, 4000)
        self.assertEqual((c["system"], c["history"]), (2000, 2000))
        same = context.fill({"system": 1000, "history": 3000, "ask": 0, "tools": 0, "tool_results": 0}, derived, 4100)
        self.assertEqual(same["history"], 3000)  # within 5%: kept as measured


class WindowTests(unittest.TestCase):
    def test_pressure_starts_at_half_the_window(self):
        self.assertEqual(context.window(200_000, 40_000, 2000, 0, 10, 2000)["pressure_points"], 0.0)
        full = context.window(200_000, 150_000, 2000, 0, 10, 5000)
        self.assertEqual(full["pressure_points"], context.PRESSURE_POINTS)
        self.assertGreater(full["utilization_at_horizon"], 1)
        half = context.window(200_000, 100_000, 2000, 2000, 1, 0)
        self.assertLess(half["pressure_points"], 0.5)

    def test_unknown_window_is_reported_not_penalised(self):
        w = context.window(None, 10_000, 1000, 0, 5, 1000)
        self.assertEqual((w["context_window"], w["pressure_points"]), (None, 0.0))

    def test_a_window_too_small_for_the_prompt_is_excluded(self):
        r = run(market(), {"messages": CODE, "metadata": {"input_tokens": 40_000}})
        self.assertIn("context_too_small", r["constraints"]["excluded"])
        self.assertTrue(r["triage"]["needs"]["long_context"])
        self.assertFalse(run(market(), {"messages": CODE})["triage"]["needs"]["long_context"])

    def test_a_filling_window_costs_points_and_a_large_one_does_not(self):
        body = {"messages": CODE, "weights": {"performance": 1.0},
                "metadata": {"input_tokens": 120_000, "composition": {"added_tokens_avg": 12_000}}}
        r = run(market(), body)
        rows = {c["model"]: c["parts"] for c in r["calculation"]["ranking"]}
        self.assertEqual(r["model"], "frontier/max")
        self.assertNotIn("headroom", rows["frontier/max"])
        self.assertLess(rows["coder/pro"]["headroom"], 0)
        self.assertLess(r["context"]["window"]["utilization_at_horizon"], context.PRESSURE_FROM)


class GrowthTests(unittest.TestCase):
    def test_the_measured_growth_is_the_growth_per_call(self):
        r = run(market(), {"messages": CODE, "metadata": {"composition": {"added_tokens_avg": 3456}}})
        self.assertEqual(r["context"]["growth_per_call"], 3456)
        explicit = run(market(), {"messages": CODE, "metadata": {"tokens_per_turn": 999,
                                                                  "composition": {"added_tokens_avg": 3456}}})
        self.assertEqual(explicit["context"]["growth_per_call"], 999)

    def test_a_tool_loop_grows_by_at_least_its_new_tokens(self):
        r = run(market(), {"messages": AGENT, "metadata": {"api_call_index": 2}})
        self.assertGreaterEqual(r["context"]["growth_per_call"], 0.9 * r["context"]["composition"]["tool_results"]["tokens"])


class BlockTests(unittest.TestCase):
    def test_estimated_block_prices_each_category(self):
        r = run(market(), {"messages": AGENT})
        b = r["context"]
        self.assertEqual(b["source"], "estimated")
        self.assertEqual(list(b["composition"]), list(context.CATEGORIES))
        self.assertAlmostEqual(sum(v["share"] for v in b["composition"].values()), 1.0, delta=0.01)
        self.assertEqual(b["tools_called"], ["read_file"])
        self.assertAlmostEqual(sum(b["evidence_share"].values()), 1.0, delta=0.01)
        self.assertIsNotNone(b["window"]["context_window"])
        usd = sum(v["usd"] for v in b["composition"].values()) + b["output"]["usd"]
        self.assertAlmostEqual(usd, r["cost"]["expected_request_usd"], delta=max(1e-6, 0.02 * usd))

    def test_client_block_matches_the_billed_total(self):
        comp = {"system": 3000, "tools": 2000, "history": 10_000, "ask": 50, "tool_results": 4950, "tools_count": 12,
                "tools_called": ["terminal"], "added_tokens": 5000, "added_tokens_avg": 4000}
        r = run(market(), {"messages": AGENT, "metadata": {"input_tokens": 20_000, "composition": comp}})
        b = r["context"]
        self.assertEqual((b["source"], b["total_tokens"], b["tools_count"], b["added_tokens"]), ("client", 20_000, 12, 5000))
        self.assertEqual(b["composition"]["history"]["tokens"], 10_000)

    def test_a_warm_cache_covers_the_prefix_first(self):
        body = {"messages": AGENT, "incumbent": "coder/pro", "constraints": {"models": ["coder/pro"]}}
        first = run(market(), body)
        n = first["context"]["composition"]["system"]["tokens"] + first["context"]["composition"]["history"]["tokens"]
        r = run(market(), {**body, "metadata": {"cached_tokens": n, "seconds_since_last_request": 5}})
        self.assertEqual(r["model"], "coder/pro")
        b = r["context"]["composition"]
        self.assertTrue(b["system"]["cached"])
        self.assertFalse(b["tool_results"]["cached"])
        cold = run(market(), {"messages": AGENT, "constraints": {"models": ["coder/pro"]}})["context"]["composition"]
        self.assertFalse(cold["system"]["cached"])
        self.assertLess(b["system"]["usd"], cold["system"]["usd"])

    def test_tool_arguments_never_reach_the_block(self):
        r = run(market(), {"messages": AGENT})
        self.assertNotIn("secret.py", repr(r["context"]))
        self.assertNotIn("secret.py", repr(r["triage"]))


if __name__ == "__main__":
    unittest.main()


class StructuredOutputTests(unittest.TestCase):
    """docs/CHOOSER_REVIEW.md #10: a response_format needs JSON mode; an ask for JSON favours it."""

    def snap(self):
        s = market()
        for m in s["models"]:
            m["structured"] = {"frontier/max": True, "coder/pro": False, "mid/general": True}.get(m["id"])
        return s

    def test_response_format_drops_models_without_json_mode(self):
        r = run(self.snap(), {"messages": CODE, "response_format": {"type": "json_object"}, "options": {"alternatives": 10}})
        self.assertIn("needs_structured_output", r["constraints"]["excluded"])
        self.assertNotIn("coder/pro", [r["model"]] + [a["model"] for a in r["alternatives"]])
        self.assertTrue(r["triage"]["needs"]["structured_output"])

    def test_an_ask_for_json_costs_a_model_without_it_points(self):
        ask = [{"role": "user", "content": "Write a function that validates an order, then respond in JSON with the code and tests"}]
        r = run(self.snap(), {"messages": ask, "weights": {"performance": 1.0}})
        self.assertTrue(r["triage"]["needs"]["structured_output"])
        rows = {x["model"]: x["parts"] for x in r["calculation"]["ranking"]}
        self.assertLess(rows.get("coder/pro", {}).get("JSON mode", -2), 0)
        self.assertNotIn("JSON mode", rows["frontier/max"])
        plain = run(self.snap(), {"messages": [{"role": "user", "content": "what is json?"}]})
        self.assertFalse(plain["triage"]["needs"]["structured_output"])

    def test_unknown_support_is_not_penalised(self):
        r = run(market(), {"messages": CODE, "response_format": {"type": "json_object"}})
        self.assertNotIn("needs_structured_output", r["constraints"]["excluded"])


class MinComplexityTests(unittest.TestCase):
    def test_the_caller_can_raise_the_complexity(self):
        chat = [{"role": "user", "content": "hey, how was your weekend?"}]
        base = run(market(), {"messages": chat})
        hard = run(market(), {"messages": chat, "options": {"min_complexity": "high"}})
        self.assertEqual((base["task"]["complexity"], hard["task"]["complexity"]), ("low", "high"))
        self.assertEqual(hard["triage"]["complexity_drivers"]["min_complexity"], "high")
        self.assertGreater(hard["fit"]["sufficiency"]["required_share"], base["fit"]["sufficiency"]["required_share"])
        same = run(market(), {"messages": chat, "options": {"min_complexity": "low"}})
        self.assertNotIn("min_complexity", same["triage"]["complexity_drivers"])
        with self.assertRaises(chooser.ChooseError):
            chooser.parse({"messages": chat, "options": {"min_complexity": "extreme"}})
