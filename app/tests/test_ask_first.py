"""Ask-first triage (triage.classify_call): the current ask decides how much the earlier conversation counts."""

import unittest

from lom import chooser, triage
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


# a realistic agent system prompt: persona, tool rules, skills index, memory. Several KB of words like tool, terminal,
# browser, execute, agent that say what the agent is for, not what any one call asks (docs/CHOOSER_REVIEW.md, #1)
AGENT_SYSTEM = (
    "You are Hermes, an autonomous agent built by Nous Research. You run on the user's machine and act through tools.\n"
    "## Tools\nYou have access to these tools: terminal (run shell commands and execute code), read_file, write_file, "
    "patch (apply a diff to a file), search_files, browser_navigate, browser_click, browser_type, browser_screenshot, "
    "web_search, web_extract, send_message, memory, todo, delegate_task (spawn a sub-agent), cronjob.\n"
    "Use the terminal tool to run tests and scripts. Prefer patch over write_file for edits. Always verify your work "
    "by running it. When you need information from the web, use web_search, then browser tools to navigate.\n"
    "Never run destructive commands (rm -rf, force push, dropping tables) without explicit confirmation.\n"
    "## Skills\nSkills are reusable procedures: github-pr-workflow, deploy-to-staging, data-analysis-notebook, "
    "pdf-extraction, spreadsheet-cleanup, debugging-playbook, code-review-checklist, api-integration, docker-build.\n"
    "Load a skill with skill_view before following it.\n## Memory\nThe user's projects: a Python monorepo with a "
    "FastAPI service and a React dashboard. Preferred style: type hints, small functions, pytest.\n"
) * 3

TOOLS = [{"type": "function", "function": {"name": n, "description": d}} for n, d in
         (("terminal", "Run a shell command"), ("patch", "Apply a diff"), ("web_search", "Search the web"),
          ("browser_navigate", "Open a URL"), ("delegate_task", "Spawn a sub-agent"))]


def first_call(text):
    return [{"role": "system", "content": AGENT_SYSTEM}, ask(text)]


class StandingInstructionsTests(unittest.TestCase):
    """The system prompt and the tools on offer are standing instructions: a small, fixed prior, never the conversation."""

    def test_chit_chat_and_questions_are_not_agentic(self):
        for text, want in (("hi", "conversation"), ("thanks!", "conversation"), ("What's the capital of France?", "conversation"),
                           ("Write a haiku about autumn.", "creative"),
                           ("Prove that there are infinitely many primes.", "math"),
                           ("Summarize this:\n" + "The quarterly meeting covered budget, hiring and the roadmap. " * 120,
                            "summarization")):
            t = triage.classify_call(None, first_call(text), tools=TOOLS)
            self.assertEqual(t["task_types"][0]["type"], want, (text[:40], t["task_types"]))
            self.assertLess(t["confidence"], 0.95, text[:40])
            self.assertEqual(t["scope"]["dependence"], "no_context")      # the system prompt is not a conversation
            self.assertEqual(t["scope"]["context_weight"], 0.0)
            self.assertIn("standing", {s["signal"] for s in t["signals"]})
            self.assertEqual(t["scope"]["evidence_share"]["standing"], triage.STANDING_WEIGHT)
        self.assertEqual(triage.classify_call(None, first_call("hi"), tools=TOOLS)["complexity"], "low")

    def test_the_standing_prior_still_nudges_toward_the_agents_job(self):
        bare = triage.classify_call(None, [ask("Write a haiku about autumn.")])
        agent = triage.classify_call(None, first_call("Write a haiku about autumn."), tools=TOOLS)
        self.assertGreater(agent["dimensions"]["agentic"], bare["dimensions"]["agentic"])
        self.assertLess(agent["dimensions"]["agentic"], 0.2)
        self.assertEqual(agent["scope"]["standing"]["lean"], "agentic")
        self.assertEqual(agent["scope"]["standing"]["tools"], len(TOOLS))

    def test_a_short_ask_on_the_first_call_is_not_dependent(self):
        t = triage.classify_call(None, first_call("Is P = NP?"), tools=TOOLS)
        self.assertEqual((t["scope"]["dependence"], t["scope"]["context_weight"]), ("no_context", 0.0))

    def test_the_conversation_counts_relative_to_the_ask(self):
        # a related ask in a long conversation: the conversation's evidence is bounded by the ask's, not by a fixed 60 units
        msgs = [{"role": "system", "content": AGENT_SYSTEM}] + session(6)[1:] + [ask("What's the capital of France?")]
        t = triage.classify_call(None, msgs, tools=TOOLS)
        share = t["scope"]["evidence_share"]
        self.assertGreater(share["ask"], share["context"])
        self.assertEqual(t["task_types"][0]["type"], "conversation")

    def test_the_chooser_buys_chit_chat_cheaply_inside_an_agent(self):
        snap = market()
        bare = run(snap, {"messages": [ask("What's the capital of France?")], "tools": TOOLS})
        agent = run(snap, {"messages": first_call("What's the capital of France?"), "tools": TOOLS})
        self.assertEqual(agent["model"], bare["model"])
        self.assertEqual(agent["task"]["complexity"], "low")
        self.assertIn(agent["reasoning"]["effort"], ("minimal", "low"))
        self.assertLess(agent["cost"]["expected_request_usd"], 2 * bare["cost"]["expected_request_usd"])


class SignalTests(unittest.TestCase):
    def rx(self, name):
        return next(r for n, r, _, _ in triage.SIGNALS if n == name)

    def test_stack_trace_needs_structure(self):
        st = self.rx("stack_trace")
        for text in ("Traceback (most recent call last):\n  File \"a.py\", line 3, in f", "TypeError: cannot read properties of undefined",
                     "error[E0499]: cannot borrow `x` as mutable", "    at com.acme.Parser.parse(Parser.java:42)",
                     "thread 'main' panicked at src/main.rs:4:5", "Uncaught ReferenceError: foo is not defined"):
            self.assertTrue(st.search(text), text)
        for text in ("src/errors.py  # class ValidationError(Exception)", "Error handling is covered in chapter 3",
                     "def raise_for_status(self): raise HTTPError(self.status)"):
            self.assertFalse(st.search(text), text)

    def test_a_listing_in_a_tool_loop_is_not_debugging(self):
        msgs = [ask("List the files in the repo and tell me what the project does."),
                {"role": "assistant", "content": "", "tool_calls": [{"type": "function"}]},
                {"role": "tool", "content": "README.md\nsrc/errors.py  # class ValidationError(Exception)\nsrc/app.py\n"}]
        t = triage.classify_call(None, msgs, tools=TOOLS)
        self.assertNotIn("stack_trace", {s["signal"] for s in t["signals"]})

    def test_small_talk(self):
        sm = self.rx("smalltalk")
        for text in ("hi", "thanks!", "thank you so much!", "ok", "perfect.", "hey there", "how are you?"):
            self.assertTrue(sm.search(text), text)
        for text in ("great, now add tests", "hi, can you refactor the parser", "ok do it", "thanks, now deploy it"):
            self.assertFalse(sm.search(text), text)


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


def tool_call(*names):
    return {"role": "assistant", "content": "", "tool_calls": [
        {"id": f"c{i}", "type": "function", "function": {"name": n, "arguments": '{"secret": "never sent"}'}}
        for i, n in enumerate(names)]}


class ToolKindTests(unittest.TestCase):
    """Which tools are called says what the work is (docs/CHOOSER_REVIEW.md, #6)."""

    def test_kinds(self):
        self.assertEqual(triage.tool_kinds(["terminal", "patch", "browser_click", "web_search", "send_email", "run_sql"]),
                         {"code": 2, "browser": 1, "research": 1, "workplace": 1, "data": 1})

    def test_the_turns_tool_calls_steer_the_task_type(self):
        def tri(*names):
            return triage.classify_call(None, [ask("take care of it please"), tool_call(*names),
                                               {"role": "tool", "content": "done"}], tools=TOOLS)
        self.assertIn(tri("web_search", "web_extract")["task_types"][0]["type"], ("research",))
        self.assertIn(tri("patch", "terminal")["task_types"][0]["type"], ("code_generation", "agentic"))
        self.assertGreater(tri("patch", "terminal")["dimensions"]["coding"], tri("web_search")["dimensions"]["coding"])
        self.assertIn("tools_called", {s["signal"] for s in tri("patch")["signals"]})

    def test_the_window_keeps_tool_names_but_never_arguments(self):
        win = chooser._window([ask("go"), tool_call("terminal", "patch"), {"role": "tool", "content": "ok"}])
        calls = win[1]["tool_calls"]
        self.assertEqual([c["function"]["name"] for c in calls], ["terminal", "patch"])
        self.assertNotIn("never sent", str(win))

    def test_many_tools_on_offer_raise_the_bar(self):
        few = triage.classify_call(None, first_call("Rename the config loader."), tools=TOOLS)
        many_tools = TOOLS + [{"type": "function", "function": {"name": f"mcp_tool_{i}"}} for i in range(60)]
        many = triage.classify_call(None, first_call("Rename the config loader."), tools=many_tools)
        self.assertEqual(many["needs"]["tool_count"], 65)
        self.assertGreater(many["complexity_score"], few["complexity_score"])
        from lom import ranker
        self.assertGreater(ranker.sufficiency_share("auto", many)[2], ranker.sufficiency_share("auto", few)[2])


class EscalationTests(unittest.TestCase):
    """A retry or a failing tool loop escalates (docs/CHOOSER_REVIEW.md, #7)."""

    CONV = [ask("Write a regex that matches ISO dates."), {"role": "assistant", "content": "Use ^\\d{4}-\\d{2}-\\d{2}$"}]

    def test_retry_cues(self):
        for text in ("That's wrong, it still accepts 2023-13-45. Try again.", "still fails with the same error",
                     "no, that's not what I asked", "it doesn't work", "you broke the build"):
            self.assertTrue(triage.RETRY.search(text), text)
        for text in ("works great, thanks", "now add a test", "try a different color scheme for the header"):
            self.assertFalse(triage.RETRY.search(text), text)

    def test_a_retry_raises_complexity_and_repeated_retries_more(self):
        plain = triage.classify_call(None, self.CONV + [ask("Now make it accept times too.")])
        once = triage.classify_call(None, self.CONV + [ask("That's wrong, it still accepts 2023-13-45. Try again.")])
        twice = triage.classify_call(None, self.CONV + [ask("That's wrong, it accepts 2023-13-45."),
                                                       {"role": "assistant", "content": "Use ^\\d{4}-(0[1-9]|1[0-2])-\\d{2}$"},
                                                       ask("Still wrong: 2023-02-31 passes. Try again.")])
        self.assertEqual((plain["escalation"]["level"], once["escalation"]["level"], twice["escalation"]["level"]), (0, 1, 2))
        self.assertGreater(once["complexity_score"], plain["complexity_score"])
        self.assertIn("retry", {s["signal"] for s in once["signals"]})
        from lom import ranker
        self.assertGreater(ranker.sufficiency_share("auto", twice)[2], ranker.sufficiency_share("auto", plain)[2])

    def test_a_failing_tool_loop_escalates(self):
        loop = [ask("run the tests and fix what fails"), tool_call("terminal"),
                {"role": "tool", "content": "FAILED tests/test_a.py::test_x - AssertionError\n3 failed, 41 passed"},
                tool_call("patch"), {"role": "tool", "content": "patched"}, tool_call("terminal"),
                {"role": "tool", "content": "Traceback (most recent call last):\n  File \"a.py\", line 3\nKeyError: 'x'\nexit code 1"}]
        t = triage.classify_call(None, loop, tools=TOOLS)
        self.assertEqual((t["escalation"]["tool_failures"], t["escalation"]["level"]), (2, 1))

    def test_after_a_failure_an_upgrade_needs_half_the_bar(self):
        snap = market()

        def go(text):
            return run(snap, {"messages": self.CONV + [ask(text)], "incumbent": "chatty/lite",
                              "constraints": {"providers": ["openrouter", "nous"]}, "metadata": {"seconds_since_last_request": 20}})
        plain, retry = go("Now make it accept times too."), go("That's wrong, it still accepts 2023-13-45. Try again.")
        self.assertEqual(plain["switching"]["threshold"], 2.0)
        self.assertEqual(retry["switching"]["threshold"], 1.0)           # the better model needs half the bar
        self.assertEqual(retry["decision"], "switch")
        self.assertIn("did not work", retry["reason"])
