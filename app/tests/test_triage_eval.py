"""The triage eval set (tests/triage_eval.py) as CI floors: classification accuracy, complexity, calibration, and the
cost of the picks that follow. The floors sit a little under today's numbers, so a change that makes the triage worse
fails here; raise them when it gets better. `python3 -m tests.triage_eval -v` prints the report and the misses."""

import statistics
import unittest

from lom import triage
from tests.test_ask_first import AGENT_SYSTEM, TOOLS
from tests.test_chooser import market, run
from tests.triage_eval import CASES, classify_call, evaluate, variants

FLOORS = {  # variant: (task accuracy, complexity exact, complexity within one level, max ECE)
    "bare": (0.72, 0.58, 0.97, 0.08),
    "agent": (0.71, 0.60, 0.97, 0.09),
    "compacted": (0.66, 0.54, 0.97, 0.13),
    "tool_loop": (0.66, 0.50, 0.95, 0.09),
    "all": (0.70, 0.57, 0.97, 0.08),
}


class TriageEvalTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.res = evaluate(classify_call, AGENT_SYSTEM, TOOLS)

    def test_accuracy_and_calibration_floors(self):
        for name, (task, cx, near, ece) in FLOORS.items():
            r = self.res[name]
            with self.subTest(variant=name):
                self.assertGreaterEqual(r["task_accuracy"], task)
                self.assertGreaterEqual(r["complexity_accuracy"], cx)
                self.assertGreaterEqual(r["complexity_within_one"], near)
                self.assertLessEqual(r["ece"], ece)
                self.assertLessEqual(r["mean_confidence"], triage.CONF_CAP)

    def test_hard_work_is_not_called_easy(self):
        self.assertLessEqual(self.res["all"]["high_as_low"], 8)
        self.assertLessEqual(self.res["all"]["low_as_high"], 2)

    def test_the_review_cases(self):
        """The examples in docs/CHOOSER_REVIEW.md #3 and #1."""
        one = lambda text, system=False: classify_call(([{"role": "system", "content": AGENT_SYSTEM}] if system else [])
                                                       + [{"role": "user", "content": text}], TOOLS if system else None)
        self.assertEqual(one("Design a lock-free MPMC queue in C++.")["complexity"], "high")
        self.assertNotEqual(one("Why does my Rust borrow checker reject this self-referential struct?")["complexity"], "low")
        self.assertEqual(one("Find the minimum of f(x)=x^x for x>0.")["task_types"][0]["type"], "math")
        files = "Rename these files:\n" + "\n".join(f"- IMG_{i:03}.jpg -> photo{i}.jpg" for i in range(12))
        t = one(files)
        self.assertEqual((t["complexity"], t["complexity_drivers"]["constraints"]), ("low", 0))  # a list of data
        reqs = "Write the importer.\n- Handle empty files\n- Validate every row\n- Retry on timeouts\n- Log rejected rows"
        self.assertEqual(one(reqs)["complexity_drivers"]["constraints"], 4)                     # a list of requirements
        hi = one("hi", system=True)
        self.assertEqual((hi["task_types"][0]["type"], hi["complexity"]), ("conversation", "low"))
        self.assertLessEqual(hi["confidence"], triage.CONF_CAP)

    def test_picks_cost_more_as_the_work_gets_harder(self):
        """The cost of the resulting picks on the test market: what the triage is for."""
        snap, picks = market(), {}
        for text, _, cx, tool in CASES:
            for name, msgs, tools in variants(text, tool, AGENT_SYSTEM, TOOLS):
                if name in ("bare", "agent"):
                    r = run(snap, {"messages": msgs, **({"tools": tools} if tools else {})})
                    picks.setdefault(cx, []).append((r["model"], (r.get("cost") or {}).get("expected_request_usd")))
        med = {cx: statistics.median(u for _, u in v if u is not None) for cx, v in picks.items()}
        frontier = {cx: sum(m == "frontier/max" for m, _ in v) / len(v) for cx, v in picks.items()}
        self.assertLess(med["low"], med["medium"])
        self.assertLess(med["medium"], med["high"])
        self.assertLess(med["low"] * 20, med["high"])
        self.assertLessEqual(frontier["low"], 0.08)       # the priciest model, for a greeting or a lookup
        self.assertGreaterEqual(frontier["high"], 0.4)


if __name__ == "__main__":
    unittest.main()
