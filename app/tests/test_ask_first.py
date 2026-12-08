"""Ask-first triage (triage.classify_call): the current ask decides how much the earlier conversation counts."""

import unittest

from modelfit import chooser, triage
from tests.test_chooser import market, run

TRACE = ("The async scheduler deadlocks under load. Traceback (most recent call last):\n  File \"sched.py\", line 88, in run\n"
         "    await self._lock.acquire()\nRuntimeError: deadlock detected in parse_rows worker pool\n")
CODE_BLOB = ("```python\ndef parse_rows(evt):\n    for k, v in evt.items():\n        if not v: raise ValueError(k)\n"
             "    return {k: str(v) for k, v in evt.items()}\n```\n") * 30


def session(pairs=12):
    msgs = [{"role": "system", "content": "You are Hermes, a coding agent working in a large Rust + Python monorepo."}]
    for i in range(pairs):
        msgs.append({"role": "user", "content": f"Refactor module {i} for concurrency and production scale, edge cases too: {TRACE}"})
        msgs.append({"role": "assistant", "content": "Here is the lock-free rewrite with tests:\n" + CODE_BLOB})
    return msgs


def ask(text):
    return {"role": "user", "content": text}


class DependenceTests(unittest.TestCase):
    CTX = "We refactored parse_rows in parser.py; module 3 has the retry path. " + TRACE

    def dep(self, text):
        return triage.context_dependence(text, self.CTX)

    def test_explicit_references_give_the_context_equal_weight(self):
        for text in ("fix it", "continue", "Now do the same for the second function", "Use your previous version instead",
                     "why does parse_rows() still fail on empty input?", "explain that error"):
            d = self.dep(text)
            self.assertEqual((d["label"], d["weight"]), ("dependent", 1.0), (text, d))
            self.assertTrue(d["reasons"])

    def test_independent_asks_leave_the_ask_in_charge(self):
        for text in ("write a loop that lists every year since 100 AD", "btw, what is the capital of Peru?",
                     "hey, how was your weekend?", "Unrelated: draft a haiku about autumn leaves"):
            d = self.dep(text)
            self.assertEqual(d["label"], "independent", (text, d))
            self.assertLessEqual(d["weight"], 0.1, (text, d))

    def test_in_between_is_partial(self):
        d = self.dep("Add a unit test for the retry path in module 3.")
        self.assertEqual(d["label"], "related")
        self.assertTrue(0.1 < d["weight"] < 1.0)

    def test_no_context(self):
        self.assertEqual(triage.context_dependence("fix it", "")["label"], "no_context")
        self.assertEqual(triage.context_weight(0.0), (0.0, "independent"))
        self.assertEqual(triage.context_weight(0.9), (1.0, "dependent"))


class ClassifyCallTests(unittest.TestCase):
    def test_an_independent_ask_in_a_hard_session_is_judged_on_its_own(self):
        msgs = session() + [ask("write a loop that lists every year since 100 AD")]
        whole = triage.classify(None, msgs)              # the old reading: the whole window as one text
        call = triage.classify_call(None, msgs)
        self.assertEqual(whole["complexity"], "high")
        self.assertEqual(call["complexity"], "low")
        self.assertEqual(call["scope"]["dependence"], "independent")
        self.assertLessEqual(call["scope"]["context_weight"], 0.1)
        self.assertEqual(call["task_types"][0]["type"], "code_generation")
        self.assertEqual(call["category"], "coding")

    def test_a_follow_up_inherits_the_sessions_difficulty(self):
        msgs = session() + [ask("fix it")]
        call = triage.classify_call(None, msgs)
        alone = triage.classify_call(None, [ask("fix it")])
        self.assertEqual(call["scope"]["dependence"], "dependent")
        self.assertEqual(call["scope"]["context_weight"], 1.0)
        self.assertNotEqual(call["complexity"], "low")
        self.assertGreater(call["complexity_score"], alone["complexity_score"])
        self.assertIn(call["task_types"][0]["type"], ("debugging", "code_generation", "code_review"))

    def test_tools_on_offer_do_not_make_every_ask_agentic(self):
        tools = [{"type": "function", "function": {"name": "terminal", "description": "run a shell command"}}]
        call = triage.classify_call(None, [ask("write a loop that lists every year since 100 AD")], tools=tools)
        self.assertEqual(call["task_types"][0]["type"], "code_generation")
        self.assertTrue(call["needs"]["tools"])            # still only tool-capable models are eligible
        loop = triage.classify_call(None, [ask("run the test suite and fix what fails"),
                                           {"role": "assistant", "content": "", "tool_calls": [{"type": "function"}]},
                                           {"role": "tool", "content": "3 failed, 41 passed"}], tools=tools)
        self.assertTrue(loop["scope"]["in_tool_loop"])
        self.assertIn("tool_loop", {s["signal"] for s in loop["signals"]})

    def test_signals_report_their_scope(self):
        call = triage.classify_call(None, session(2) + [ask("fix it")])
        scopes = {s["signal"]: s["scope"] for s in call["signals"]}
        self.assertEqual(scopes.get("stack_trace"), "context")
        indep = triage.classify_call(None, session(2) + [ask("btw, write a haiku about autumn")])
        self.assertNotIn("stack_trace", {s["signal"] for s in indep["signals"]})
        self.assertEqual(indep["task_types"][0]["type"], "creative")

    def test_prompt_is_the_ask(self):
        call = triage.classify_call("fix it", session(2))
        self.assertEqual(call["scope"]["dependence"], "dependent")
        self.assertEqual(call["scope"]["ask_preview"], "fix it")

    def test_single_message_matches_the_whole_text_reading(self):
        msgs = [ask("Prove rigorously that sqrt(2) is irrational, step by step.")]
        a, b = triage.classify(None, msgs), triage.classify_call(None, msgs)
        self.assertEqual((a["task_types"][0]["type"], a["complexity"]), (b["task_types"][0]["type"], b["complexity"]))
        self.assertEqual(b["scope"]["dependence"], "no_context")


class WindowTests(unittest.TestCase):
    def test_the_ask_survives_a_long_tool_loop(self):
        loop = [{"role": "tool" if i % 2 else "assistant", "content": f"step {i} output"} for i in range(30)]
        msgs = [{"role": "system", "content": "sys"}, ask("refactor the scheduler")] + loop
        win = chooser._window(msgs)
        self.assertEqual(sum(1 for m in win if m.get("role") == "user"), 1)
        self.assertEqual(len(win), 1 + 1 + chooser.TRIAGE_MESSAGES)
        tri = triage.classify_call(None, win)
        self.assertEqual(tri["scope"]["ask_preview"], "refactor the scheduler")
        self.assertTrue(tri["scope"]["in_tool_loop"])


class ChooserUsesAskFirstTests(unittest.TestCase):
    def test_reasoning_level_follows_the_ask(self):
        snap = market()
        body = {"messages": session() + [ask("write a loop that lists every year since 100 AD")],
                "constraints": {"providers": ["openrouter"]}, "incumbent": "coder/pro"}
        r = run(snap, body)
        self.assertEqual(r["task"]["complexity"], "low")
        self.assertIn(r["reasoning"]["effort"], ("minimal", "low"))


if __name__ == "__main__":
    unittest.main()
