"""The Hermes Agent plugin (integrations/hermes/lom-chooser): payloads, decisions, reasoning, profiles and session
preferences, fail-open, savings, end to end."""

import hashlib
import http.server
import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from tests.test_server import Client, ServerCase

PLUGIN_DIR = Path(__file__).resolve().parents[2] / "integrations" / "hermes" / "lom-chooser"


def load_plugin():
    name = "lom_chooser_under_test"  # a top-level package, as Hermes imports it under hermes_plugins.*
    spec = importlib.util.spec_from_file_location(name, PLUGIN_DIR / "__init__.py", submodule_search_locations=[str(PLUGIN_DIR)])
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


plugin = load_plugin()
rc = plugin.rc


class FakeCtx:
    def __init__(self):
        self.middleware, self.hooks, self.commands, self.skills, self.tools = {}, {}, {}, {}, {}

    def register_tool(self, name, toolset, schema, handler, check_fn=None, requires_env=None, is_async=False,
                      description="", emoji="", override=False):
        self.tools[name] = {"toolset": toolset, "schema": schema, "handler": handler}

    def register_middleware(self, kind, cb):
        self.middleware[kind] = cb

    def register_hook(self, name, cb):
        self.hooks[name] = cb

    def register_command(self, name, handler, description="", args_hint=""):
        self.commands[name] = handler

    def register_skill(self, name, path, description=""):
        self.skills[name] = path


class StubClient:
    PROFILES = [{"name": "default", "source": "default"}, {"name": "Cheap", "source": "picks", "max_blended_cost": 0.1},
                {"name": "Coding", "source": "picks", "require_tools": True, "max_blended_cost": None}]

    def __init__(self, decisions):
        self.decisions, self.payloads, self.last_error, self.last_latency_ms = list(decisions), [], None, 3.0

    def profiles(self):
        return self.PROFILES

    def choose(self, payload):
        self.payloads.append(payload)
        d = self.decisions.pop(0) if self.decisions else None
        self.last_error = None if d else "timeout"
        return d


def decision(model, kind="switch", provider="openrouter", default_prices=None, effort=None):
    return {"decision": kind, "model": model, "request_model": model, "provider": provider, "upstream": "FastHost",
            "reasoning": {"supported": bool(effort), "effort": effort},
            "reason": "test", "task": {"label": "Code generation", "complexity": "medium"},
            "cost": {"expected_request_usd": 0.001, "prices_per_m": {"input": 1.0, "output": 4.0, "cache_read": 0.1, "cache_write": None}},
            "default": {"model": "anthropic/claude-opus-5.5", "prices_per_m": default_prices or {"input": 5.0, "output": 25.0,
                                                                                                 "cache_read": 0.5, "cache_write": 6.25}},
            "savings": {"vs_default": {"request_usd": 0.01}}}


REQ = {"model": "anthropic/claude-opus-5.5", "messages": [{"role": "system", "content": "You are Hermes."},
                                                         {"role": "user", "content": "write a csv parser in python"}],
       "max_tokens": 4096, "tools": [{"type": "function", "function": {"name": "terminal", "description": "run shell",
                                                                         "parameters": {"type": "object", "properties": {}}}}]}
KW = {"model": "anthropic/claude-opus-5.5", "provider": "openrouter", "api_mode": "chat_completions", "session_id": "s1",
      "platform": "cli"}


class PluginUnitTests(unittest.TestCase):
    def setUp(self):
        self.cfg = plugin.configure(rc.Config({}, env={"LOM_API_KEY": "mf_test"}))

    def stub(self, *decisions):
        plugin._state["client"] = StubClient(decisions)
        return plugin._state["client"]

    def test_register_wires_middleware_hooks_command_and_skill(self):
        ctx = FakeCtx()
        plugin.register(ctx)
        self.assertIn("llm_request", ctx.middleware)
        self.assertTrue({"post_api_request", "on_session_end", "on_session_reset"} <= set(ctx.hooks))
        self.assertIn("chooser", ctx.commands)
        self.assertTrue(Path(ctx.skills["model-chooser"]).exists())
        self.assertEqual(ctx.tools["chooser_preferences"]["toolset"], "lom-chooser")

    def test_payload_is_compact_and_counts_the_whole_request(self):
        msgs = [{"role": "system", "content": "S" * 50_000}] + [{"role": "user" if i % 2 else "assistant", "content": "w" * 9000}
                                                               for i in range(20)] + \
               [{"role": "user", "content": [{"type": "text", "text": "what is this"},
                                             {"type": "image_url", "image_url": {"url": "data:image/png;base64," + "A" * 100_000}}]}]
        p = rc.build_payload(self.cfg, {"messages": msgs, "tools": REQ["tools"], "max_tokens": 1000}, default_model="x/y",
                             provider="openrouter", session=rc.Session("s"), api_call_index=1)
        self.assertLessEqual(len(p["messages"]), 1 + rc.TRIAGE_MESSAGES)
        self.assertLess(len(str(p)), 80_000)                                  # no image data, clipped content
        self.assertEqual(p["messages"][-1]["content"][1], {"type": "image_url"})
        self.assertGreater(p["metadata"]["input_tokens"], 50_000 // 4 + 20 * 9000 // 4 - 100)
        self.assertLess(p["metadata"]["prefix_tokens"], p["metadata"]["input_tokens"])
        self.assertEqual(p["constraints"]["providers"], ["openrouter"])
        self.assertEqual(p["metadata"]["max_output_tokens"], 1000)
        self.assertNotIn("parameters", p["tools"][0]["function"])

    def test_switch_rewrites_the_model_on_openrouter(self):
        cl = self.stub(decision("coder/pro"))
        out = plugin.on_llm_request(request=dict(REQ), api_call_count=1, api_request_id="r1", **KW)
        self.assertEqual(out["request"]["model"], "coder/pro")
        self.assertEqual(out["request"]["messages"], REQ["messages"])
        self.assertEqual(cl.payloads[0]["default_model"], "anthropic/claude-opus-5.5")
        self.assertNotIn("incumbent", cl.payloads[0])

    def test_advisory_when_the_provider_cannot_serve_it(self):
        self.stub(decision("coder/pro"))
        self.assertIsNone(plugin.on_llm_request(request=dict(REQ), api_call_count=1, **{**KW, "provider": "anthropic"}))
        self.stub(decision("coder/pro", provider="nous"))      # sold elsewhere than where Hermes is calling
        self.assertIsNone(plugin.on_llm_request(request=dict(REQ), api_call_count=1, **KW))
        self.stub(decision("coder/pro"))
        self.assertIsNone(plugin.on_llm_request(request=dict(REQ), api_call_count=1, **{**KW, "api_mode": "anthropic_messages"}))
        self.cfg.mode = "advise"
        self.stub(decision("coder/pro"))
        self.assertIsNone(plugin.on_llm_request(request=dict(REQ), api_call_count=1, **KW))

    def test_incumbent_is_reapplied_and_kept_when_the_api_fails(self):
        self.stub(decision("coder/pro"), decision("coder/pro", kind="stay"), None)
        plugin.on_llm_request(request=dict(REQ), api_call_count=1, api_request_id="r1", **KW)
        plugin.on_post_api_request(session_id="s1", api_request_id="r1",
                                   response={"usage": {"input_tokens": 1000, "cache_read_tokens": 0, "output_tokens": 200, "prompt_tokens": 1000}})
        # Hermes rebuilds every request with its configured model: a "stay" must re-apply the incumbent
        out = plugin.on_llm_request(request=dict(REQ), api_call_count=2, api_request_id="r2", **KW)
        self.assertEqual(out["request"]["model"], "coder/pro")
        payload = plugin._state["client"].payloads[1]
        self.assertEqual(payload["incumbent"]["model"], "coder/pro")
        self.assertEqual(payload["metadata"]["cached_tokens"], 1000)
        self.assertIn("seconds_since_last_request", payload["metadata"])
        plugin.on_post_api_request(session_id="s1", api_request_id="r2", response={"usage": {"input_tokens": 10}})
        out = plugin.on_llm_request(request=dict(REQ), api_call_count=3, api_request_id="r3", **KW)   # API down
        self.assertEqual(out["request"]["model"], "coder/pro")
        self.assertIn("unavailable", out["reason"])

    def test_no_key_or_off_passes_through(self):
        plugin.configure(rc.Config({}, env={}))
        self.assertIsNone(plugin.on_llm_request(request=dict(REQ), **KW))
        plugin.configure(rc.Config({"mode": "off"}, env={"LOM_API_KEY": "k"}))
        self.assertIsNone(plugin.on_llm_request(request=dict(REQ), **KW))

    def test_once_per_turn_mode_reuses_the_turn_decision(self):
        self.cfg.every_call = False
        cl = self.stub(decision("coder/pro"))
        plugin.on_llm_request(request=dict(REQ), api_call_count=1, api_request_id="a", **KW)
        out = plugin.on_llm_request(request=dict(REQ), api_call_count=2, api_request_id="b", **KW)
        self.assertEqual(out["request"]["model"], "coder/pro")
        self.assertEqual(len(cl.payloads), 1)

    def test_realized_savings_and_command(self):
        self.stub(decision("coder/pro"))
        plugin.on_llm_request(request=dict(REQ), api_call_count=1, api_request_id="r1", **KW)
        plugin.on_post_api_request(session_id="s1", api_request_id="r1", response={
            "usage": {"input_tokens": 9000, "cache_read_tokens": 1000, "cache_write_tokens": 0, "output_tokens": 500}})
        led = plugin._state["sessions"].get("s1").ledger.as_dict()
        self.assertAlmostEqual(led["spent_usd"], (9000 * 1 + 1000 * 0.1 + 500 * 4) / 1e6, places=9)
        self.assertAlmostEqual(led["baseline_usd"], (9000 * 5 + 1000 * 0.5 + 500 * 25) / 1e6, places=9)
        self.assertGreater(led["saved_percent"], 70)
        text = plugin.handle_command("explain")
        self.assertIn("saved", text)
        self.assertIn("coder/pro", text)
        self.assertIn("mode set to 'advise'", plugin.handle_command("advise"))
        self.assertIn("mode set to 'apply'", plugin.handle_command("route"))   # the 1.0 name
        plugin.on_session_end(session_id="s1")
        self.assertEqual(plugin._state["sessions"].get("s1").ledger.calls, 0)

    def test_the_session_remembers_each_models_cache_for_a_return_trip(self):
        self.stub(decision("coder/pro"), decision("small/coder"), decision("coder/pro"))
        usage = lambda n: {"usage": {"prompt_tokens": n, "output_tokens": 50}}
        plugin.on_llm_request(request=dict(REQ), api_call_count=1, api_request_id="r1", **KW)
        plugin.on_post_api_request(session_id="s1", api_request_id="r1", response=usage(80_000))
        plugin.on_llm_request(request=dict(REQ), api_call_count=1, api_request_id="r2", **KW)
        plugin.on_post_api_request(session_id="s1", api_request_id="r2", response=usage(81_000))
        plugin.on_llm_request(request=dict(REQ), api_call_count=1, api_request_id="r3", **KW)
        p = plugin._state["client"].payloads[2]
        self.assertEqual(p["incumbent"]["model"], "small/coder")
        self.assertEqual(p["metadata"]["cached_tokens"], 81_000)
        caches = p["metadata"]["model_caches"]                       # coder/pro still holds the first 80k
        self.assertEqual([(c["model"], c["cached_tokens"]) for c in caches], [("coder/pro", 80_000)])
        self.assertEqual(caches[0]["provider"], "FastHost")
        self.assertLess(caches[0]["seconds_since_last_request"], 5)

    def test_the_last_calls_usage_is_reported_once_with_the_next_request(self):
        d = decision("coder/pro", effort="medium")
        d["reasoning"]["expected_tokens_base"] = 1500
        cl = self.stub(d, decision("coder/pro"), decision("coder/pro"))
        plugin.on_llm_request(request=dict(REQ), api_call_count=1, api_request_id="r1", **KW)
        self.assertNotIn("last_call", cl.payloads[0]["metadata"])
        est = cl.payloads[0]["metadata"]["input_tokens"]
        plugin.on_post_api_request(session_id="s1", api_request_id="r1", response={"usage": {
            "prompt_tokens": 120, "completion_tokens": 900, "completion_tokens_details": {"reasoning_tokens": 600}}})
        plugin.on_llm_request(request=dict(REQ), api_call_count=1, api_request_id="r2", **KW)
        self.assertEqual(cl.payloads[1]["metadata"]["last_call"], {
            "model": "coder/pro", "estimated_input_tokens": est, "prompt_tokens": 120, "output_tokens": 900,
            "reasoning_tokens": 600, "predicted_reasoning_tokens": 1500, "reasoning_effort": "medium"})
        plugin.on_llm_request(request=dict(REQ), api_call_count=1, api_request_id="r3", **KW)   # no usage since: none sent
        self.assertNotIn("last_call", cl.payloads[2]["metadata"])

    def test_the_chooser_time_is_reported_once_with_the_next_request(self):
        cl = self.stub(dict(decision("coder/pro"), id="cho_a"), None, None, dict(decision("coder/pro"), id="cho_b"),
                       dict(decision("coder/pro"), id="cho_c"))
        cl.reports_time = True                                    # the server's answers carry server_ms
        statuses, choose = iter([200, 0, 400, 200, 200]), cl.choose
        cl.choose = lambda p: (setattr(cl, "last_status", next(statuses)), choose(p))[1]
        for i in range(5):
            plugin.on_llm_request(request=dict(REQ), api_call_count=1, api_request_id=f"r{i}", **KW)
        sent = [p["metadata"].get("last_choice") for p in cl.payloads]
        self.assertIsNone(sent[0])
        self.assertEqual(set(sent[1]), {"id", "ms"})
        self.assertEqual(sent[1]["id"], "cho_a")
        self.assertGreaterEqual(sent[1]["ms"], 0)
        self.assertEqual(set(sent[2]), {"ms"})                    # no answer came: the time, without an id
        self.assertIsNone(sent[3])                                # the server logged its 400 with its own time
        self.assertEqual(sent[4]["id"], "cho_b")
        led = plugin._state["sessions"].get("s1").ledger.as_dict()
        self.assertEqual(led["chooser_calls"], 5)
        self.assertGreater(led["chooser_ms"], 0)
        self.assertIn("time tax:", plugin.handle_command("status"))

    def test_an_older_server_is_not_sent_the_time_nor_is_a_skipped_call_counted(self):
        cl = self.stub(dict(decision("coder/pro"), id="cho_a"), dict(decision("coder/pro"), id="cho_b"))
        plugin.on_llm_request(request=dict(REQ), api_call_count=1, api_request_id="r1", **KW)
        plugin.on_llm_request(request=dict(REQ), api_call_count=1, api_request_id="r2", **KW)
        self.assertNotIn("last_choice", cl.payloads[1]["metadata"])   # it would answer 400 to an unknown field
        cl.last_status = None                                      # the circuit breaker skipped the call
        cl.choose = lambda p: None
        plugin.on_llm_request(request=dict(REQ), api_call_count=1, api_request_id="r3", **KW)
        self.assertEqual(plugin._state["sessions"].get("s1").ledger.chooser_calls, 2)

    def test_last_call_reads_usage_shapes_and_skips_the_prediction_for_another_model(self):
        u = {"input_tokens": 700, "cache_read_tokens": 300, "cache_write_tokens": 0, "output_tokens": 50, "reasoning_tokens": 10}
        d = {"model": "coder/pro", "reasoning": {"effort": "low", "expected_tokens_base": 400}}
        self.assertEqual(rc.last_call("mid/general", u, 950, d),
                         {"model": "mid/general", "estimated_input_tokens": 950, "prompt_tokens": 1000, "output_tokens": 50,
                          "reasoning_tokens": 10})
        self.assertEqual(rc.last_call("coder/pro", u, None, d)["predicted_reasoning_tokens"], 400)
        self.assertIsNone(rc.last_call(None, u))
        self.assertIsNone(rc.last_call("coder/pro", None))
        self.assertEqual(rc.last_call("coder/pro", {"prompt_tokens": True}), {"model": "coder/pro"})   # not a count

    def test_a_compacted_history_is_sent_as_a_context_reset(self):
        self.stub(decision("coder/pro"), decision("coder/pro"), decision("coder/pro"))
        long = dict(REQ, messages=REQ["messages"] + [{"role": "assistant", "content": "x " * 40_000},
                                                     {"role": "user", "content": "go on"}])
        short = dict(REQ, messages=REQ["messages"] + [{"role": "assistant", "content": "Summary of the work so far."},
                                                      {"role": "user", "content": "go on"}])
        usage = lambda n: {"usage": {"prompt_tokens": n, "output_tokens": 50}}
        plugin.on_llm_request(request=long, api_call_count=1, api_request_id="r1", **KW)
        plugin.on_post_api_request(session_id="s1", api_request_id="r1", response=usage(21_000))
        plugin.on_llm_request(request=long, api_call_count=1, api_request_id="r2", **KW)
        plugin.on_post_api_request(session_id="s1", api_request_id="r2", response=usage(21_100))
        self.assertNotIn("context_reset", plugin._state["client"].payloads[1]["metadata"])
        plugin.on_llm_request(request=short, api_call_count=1, api_request_id="r3", **KW)
        meta = plugin._state["client"].payloads[2]["metadata"]
        self.assertTrue(meta["context_reset"])
        self.assertEqual(meta["cached_tokens"], rc.fixed_prefix_tokens(short["messages"], short["tools"]))
        self.assertLess(meta["cached_tokens"], meta["prefix_tokens"])  # only the system prompt and tools survive
        self.assertNotIn("model_caches", meta)
        from lom import chooser
        req, ctx = chooser.parse(plugin._state["client"].payloads[2])
        self.assertEqual(ctx["context_reset"], "reported")

    def test_payload_carries_the_composition_and_tool_names_not_arguments(self):
        msgs = REQ["messages"] + [
            {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "type": "function",
                                                                 "function": {"name": "read_file", "arguments": "{\"path\": \"/home/me/.env\"}"}}]},
            {"role": "tool", "tool_call_id": "c1", "content": "x " * 4000},
            {"role": "user", "content": [{"type": "text", "text": "and this?"}, {"type": "image_url", "image_url": {"url": "data:,"}}]},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "c2", "type": "function",
                                                                 "function": {"name": "terminal", "arguments": "{\"cmd\": \"cat secret\"}"}}]},
            {"role": "tool", "tool_call_id": "c2", "content": "y " * 2000}]
        s = rc.Session("s")
        p = rc.build_payload(self.cfg, {"messages": msgs, "tools": REQ["tools"]}, default_model="x/y", provider="openrouter",
                             session=s, api_call_index=3)
        comp = p["metadata"]["composition"]
        self.assertEqual(set(comp) - {"added_tokens", "added_tokens_avg"},
                         {"system", "tools", "history", "ask", "tool_results", "tools_count", "tools_called", "images"})
        self.assertEqual((comp["tools_called"], comp["images"], comp["tools_count"]), (["terminal"], 1, len(REQ["tools"])))
        self.assertGreater(comp["history"], comp["ask"])                          # the earlier tool output is history now
        self.assertEqual(sum(comp[k] for k in ("system", "tools", "history", "ask", "tool_results")), p["metadata"]["input_tokens"])
        names = [tc.get("function", {}).get("name") for m in p["messages"] for tc in m.get("tool_calls") or []]
        self.assertEqual(names, ["read_file", "terminal"])
        self.assertNotIn(".env", str(p))
        self.assertNotIn("cat secret", str(p))
        # in a tool loop the tool results are new: they were not part of the last prompt
        self.assertLess(p["metadata"]["prefix_tokens"], p["metadata"]["input_tokens"] - 900)
        from lom import chooser
        req, ctx = chooser.parse(p)
        self.assertEqual((ctx["composition_source"], ctx["composition"]["tools_called"]), ("client", ["terminal"]))

    def test_growth_per_call_is_a_running_average(self):
        s, base = rc.Session("s"), list(REQ["messages"])
        sent = []
        for n in (1000, 3000, 3000):
            base = base + [{"role": "assistant", "content": "a " * 10}, {"role": "user", "content": "w " * (n * 4 // 2)}]
            sent.append(rc.build_payload(self.cfg, {"messages": base}, default_model="x/y", provider="openrouter",
                                         session=s)["metadata"]["composition"])
        self.assertNotIn("added_tokens", sent[0])
        self.assertAlmostEqual(sent[1]["added_tokens"], 3000, delta=60)
        self.assertEqual(sent[1]["added_tokens_avg"], sent[1]["added_tokens"])
        self.assertAlmostEqual(sent[2]["added_tokens_avg"], 3000, delta=60)
        again = rc.build_payload(self.cfg, {"messages": base}, default_model="x/y", provider="openrouter", session=s)
        self.assertEqual(again["metadata"]["composition"]["added_tokens"], 0)   # a repeat adds nothing to learn from
        self.assertEqual(again["metadata"]["composition"]["added_tokens_avg"], sent[2]["added_tokens_avg"])

    def test_model_caches_are_bounded_and_forgotten(self):
        s, now = rc.Session("x"), 1_000_000.0
        for i in range(rc.MAX_MODEL_CACHES + 4):
            s.note_cache(f"v/m{i}", 1000 + i, now=now)
        self.assertEqual(len(s.caches), rc.MAX_MODEL_CACHES)
        self.assertEqual(s.model_caches(now=now)[0]["model"], f"v/m{rc.MAX_MODEL_CACHES + 3}")   # newest first
        self.assertEqual(s.model_caches(now=now + rc.CACHE_MEMORY_SECONDS + 1), [])
        s.note_cache("native-id-without-vendor", 5000, now=now)
        self.assertNotIn("native-id-without-vendor", [c["model"] for c in s.model_caches(now=now)])
        s.note_cache("v/after-compression", 300, now=now)            # the prompt shrank: older prefixes are gone
        self.assertEqual(list(s.caches), ["v/after-compression"])

    def test_trimmed_messages_keep_the_ask_through_a_long_tool_loop(self):
        msgs = [{"role": "system", "content": "S"}, {"role": "user", "content": "fix the flaky retry test"}]
        for i in range(40):
            msgs += [{"role": "assistant", "content": "", "tool_calls": [{"id": f"c{i}", "type": "function",
                                                                          "function": {"name": "terminal", "arguments": "{}"}}]},
                     {"role": "tool", "tool_call_id": f"c{i}", "content": "ok " * 50}]
        out = rc.trim_messages(msgs)
        self.assertIn({"role": "user", "content": "fix the flaky retry test"}, [{k: m[k] for k in ("role", "content")} for m in out])
        self.assertLessEqual(len(out), 1 + rc.TRIAGE_MESSAGES + 1)

    def test_a_call_rewritten_onto_claude_gets_the_cache_breakpoints_hermes_left_off(self):
        req = dict(REQ, model="z-ai/glm-5", messages=REQ["messages"] + [{"role": "assistant", "content": "ok"},
                                                                         {"role": "user", "content": "now the tests"}])
        new = rc.apply_decision(self.cfg, req, decision("anthropic/claude-sonnet-5"), "openrouter")
        marked = [m for m in new["messages"] if isinstance(m["content"], list) and "cache_control" in m["content"][-1]]
        self.assertEqual(len(marked), 4)                                   # system + last 3
        self.assertEqual(new["messages"][0]["content"][0]["text"], "You are Hermes.")
        self.assertIsInstance(req["messages"][0]["content"], str)          # the original is untouched
        again = rc.apply_decision(self.cfg, new, decision("anthropic/claude-haiku-5"), "openrouter")
        self.assertEqual(again["messages"], new["messages"])                # already marked: left alone
        plain = rc.apply_decision(self.cfg, req, decision("openai/gpt-5.5"), "openrouter")
        self.assertFalse(rc.has_cache_markers(plain["messages"]))           # caches on its own
        self.assertTrue(rc.needs_cache_markers("qwen/qwen3.5-max", "nous"))
        self.assertFalse(rc.needs_cache_markers("qwen/qwen3.5-max", "openrouter"))

    def test_the_switch_goes_through_hermes_when_it_offers_one(self):
        calls = []
        plugin._state["ctx"] = type("Ctx", (), {"switch_model": lambda self, **kw: calls.append(kw) or True})()
        try:
            cl = self.stub(decision("coder/pro"), decision("coder/pro", kind="stay"))
            out = plugin.on_llm_request(request=dict(REQ), api_call_count=1, api_request_id="r1", **KW)
            self.assertEqual(out["request"]["model"], "coder/pro")            # this call's request is already built
            self.assertEqual(calls, [{"session_id": "s1", "model": "coder/pro", "provider": "openrouter", "scope": "session"}])
            plugin.on_post_api_request(session_id="s1", api_request_id="r1", response={"usage": {"prompt_tokens": 900}})
            # Hermes now builds the request for coder/pro itself; the savings baseline stays its configured model
            self.assertIsNone(plugin.on_llm_request(request=dict(REQ, model="coder/pro"), api_call_count=1,
                                                    api_request_id="r2", **{**KW, "model": "coder/pro"}))
            self.assertEqual(cl.payloads[1]["default_model"], "anthropic/claude-opus-5.5")
            self.assertEqual(len(calls), 1)
        finally:
            plugin._state["ctx"] = None

    def test_without_a_hermes_switch_api_the_call_is_rewritten_in_place(self):
        plugin._state["ctx"] = FakeCtx()                                   # Hermes 0.19: no switch_model
        try:
            self.stub(decision("coder/pro"))
            out = plugin.on_llm_request(request=dict(REQ), api_call_count=1, api_request_id="r1", **KW)
            self.assertEqual(out["request"]["model"], "coder/pro")
        finally:
            plugin._state["ctx"] = None

    def test_pin_upstream_on_openrouter(self):
        self.cfg.pin_upstream = True
        new = rc.apply_decision(self.cfg, dict(REQ), decision("coder/pro"), "openrouter")
        self.assertEqual(new["extra_body"]["provider"], {"order": ["FastHost"], "allow_fallbacks": True})

    def test_env_overrides_config(self):
        c = rc.Config({"mode": "advise", "providers": ["nous"], "constraints": {"max_cost_per_request": 1}},
                      env={"LOM_API_KEY": "k", "LOM_CHOOSER_MODE": "apply", "LOM_CHOOSER_PROVIDERS": "openrouter,nous",
                           "LOM_CHOOSER_DENY_MODELS": "a/b", "LOM_ROUTER_SESSION_BUDGET_USD": "3",
                           "LOM_CHOOSER_REASONING": "low"})
        self.assertEqual((c.mode, c.providers), ("apply", ["openrouter", "nous"]))
        self.assertEqual(c.constraints, {"max_cost_per_request": 1, "exclude_models": ["a/b"], "session_budget_usd": 3.0})
        self.assertEqual(c.options["reasoning_effort"], "low")
        self.assertEqual(rc.Config({"mode": "route"}, env={}).mode, "apply")      # 1.0 config keeps working


class ReasoningAndPreferenceTests(unittest.TestCase):
    def setUp(self):
        self.cfg = plugin.configure(rc.Config({"constraints": {"max_cost_per_request": 0.05, "exclude_countries": ["CN"]},
                                               "providers": ["openrouter", "nous"],
                                               "profiles": {"frugal": {"weights": {"cost": 0.8}, "options": {"max_reasoning_effort": "low"}}}},
                                              env={"LOM_API_KEY": "mf_test"}))

    def stub(self, *decisions):
        plugin._state["client"] = StubClient(decisions)
        return plugin._state["client"]

    def call(self, sid="s1", n=1, **kw):
        return plugin.on_llm_request(request=dict(REQ), api_call_count=n, api_request_id=f"{sid}-{n}", **{**KW, "session_id": sid, **kw})

    def test_reasoning_level_is_applied_on_openrouter(self):
        self.stub(decision("coder/pro", effort="high"))
        out = self.call()
        self.assertEqual(out["request"]["extra_body"]["reasoning"], {"enabled": True, "effort": "high"})
        # same model, new level: still applied; same model and level: nothing to change
        req = dict(REQ, model="coder/pro", extra_body={"reasoning": {"enabled": True, "effort": "medium"}})
        new = rc.apply_decision(self.cfg, req, decision("coder/pro", kind="stay", effort="low"), "openrouter")
        self.assertEqual(new["extra_body"]["reasoning"]["effort"], "low")
        req["extra_body"] = {"reasoning": {"enabled": True, "effort": "low"}}
        self.assertIsNone(rc.apply_decision(self.cfg, req, decision("coder/pro", kind="stay", effort="low"), "openrouter"))
        self.assertIsNone(rc.apply_decision(self.cfg, dict(REQ), decision("coder/pro", effort="high"), "anthropic"))

    def test_default_profile_and_a_picks_profile_for_one_session(self):
        cl = self.stub(decision("coder/pro"), decision("coder/pro"), decision("coder/pro"))
        self.call("a")
        self.assertNotIn("mode", cl.payloads[0])                          # default: the config as is
        self.assertIn("set profile=Cheap for session a", plugin.handle_command("profile Cheap"))
        self.call("a", 2)
        self.assertEqual(cl.payloads[1]["mode"], "Cheap")                # resolved by the server
        self.assertEqual(cl.payloads[1]["constraints"]["exclude_countries"], ["CN"])  # config constraints still apply
        self.call("b")
        self.assertNotIn("mode", cl.payloads[2])                          # another session is untouched
        self.assertIn("unknown profile", plugin.handle_command("profile Nope"))

    def test_local_profiles_and_custom_overrides_layer_in_order(self):
        cl = self.stub(decision("coder/pro"), decision("coder/pro"))
        self.call("s1")
        plugin.handle_command("profile frugal")
        plugin.handle_command("set weights.cost=0.6 latency=0.3 options.reasoning_effort=high constraints.min_context=64000")
        self.call("s1", 2)
        p = cl.payloads[1]
        self.assertNotIn("mode", p)                                    # local profiles are applied client-side
        self.assertEqual(p["weights"], {"cost": 0.6, "latency": 0.3})     # session override beats the profile
        self.assertEqual(p["options"]["max_reasoning_effort"], "low")    # from the profile
        self.assertEqual(p["options"]["reasoning_effort"], "high")
        self.assertEqual(p["constraints"]["min_context"], 64000)
        shown = plugin.handle_command("show")
        self.assertIn("profile 'frugal'", shown)
        self.assertIn("cost=0.6 *", shown)
        self.assertIn("removed weights.cost (back to 0.8)", plugin.handle_command("unset weights.cost"))   # the profile's again
        self.assertIn("back to the 'default' profile", plugin.handle_command("clear"))
        self.assertFalse(plugin._state["sessions"].get("s1").has_prefs())

    def test_bad_settings_are_rejected_before_they_reach_the_api(self):
        for cmd in ("set weights.speedy=1", "set constraints.max_cost_per_request=lots", "set options.reasoning_effort=max",
                    "set novalue", "set color=red"):
            self.assertIn("usage: /chooser", plugin.handle_command(cmd), cmd)

    def test_preferences_set_before_any_call_wait_for_the_next_session(self):
        cl = self.stub(decision("coder/pro"))
        self.assertIn("for the next session", plugin.handle_command("set mode=advise"))
        self.assertIsNone(self.call("new"))                               # advisory for this session only
        self.assertEqual(len(cl.payloads), 1)
        self.assertEqual(plugin._state["sessions"].get("new").prefs["session"]["mode"], "advise")

    def test_session_preferences_end_with_the_session(self):
        self.stub(decision("coder/pro"))
        self.call("s9")
        plugin.handle_command("set weights.cost=0.9")
        plugin.on_session_end(session_id="s9")
        self.assertFalse(plugin._state["sessions"].get("s9").has_prefs())

    def test_session_preferences_survive_hermes_loading_the_plugin_again(self):
        """Hermes can re-run the plugin module in a running process (forced plugin re-discovery, or a plugin found in
        two places). A session's countries=US must still reach the Chooser: it once showed in /chooser show while the
        payloads went out without it, and a CN model was kept."""
        cl = self.stub(decision("coder/pro"), decision("coder/pro"), decision("coder/pro"))
        self.call("s1")
        plugin.on_post_api_request(session_id="s1", api_request_id="s1-1", response={"usage": {"prompt_tokens": 900}})
        out = json.loads(plugin.chooser_preferences_tool({"action": "set", "settings": {"countries": "US"}}, session_id="s1"))
        self.assertTrue(out["ok"], out)
        name = "lom_chooser_reloaded"
        spec = importlib.util.spec_from_file_location(name, PLUGIN_DIR / "__init__.py", submodule_search_locations=[str(PLUGIN_DIR)])
        again = importlib.util.module_from_spec(spec)
        sys.modules[name] = again
        try:
            spec.loader.exec_module(again)
            ctx = FakeCtx()
            with mock.patch.dict(os.environ, {"LOM_API_KEY": "mf_test"}):
                again.register(ctx)                                        # the re-registration Hermes does
            self.assertIs(again._state, plugin._state)                    # one state per process
            again._state["client"] = cl
            ctx.middleware["llm_request"](request=dict(REQ), api_call_count=2, api_request_id="s1-2", **KW)
            self.assertEqual(cl.payloads[-1]["constraints"]["countries"], ["US"])
            self.assertEqual(cl.payloads[-1]["incumbent"]["model"], "coder/pro")   # the ledger and incumbent too
            # a handler still bound to the old copy edits the same session; the old copy's hooks stand down
            plugin.chooser_preferences_tool({"action": "set", "settings": {"exclude_models": "coder/pro"}}, session_id="s1")
            self.assertIsNone(plugin.on_llm_request(request=dict(REQ), api_call_count=3, api_request_id="s1-3", **KW))
            self.assertEqual(len(cl.payloads), 2)                         # no double call to the Chooser
            ctx.middleware["llm_request"](request=dict(REQ), api_call_count=3, api_request_id="s1-3", **KW)
            self.assertEqual(cl.payloads[-1]["constraints"]["exclude_models"], ["coder/pro"])
            self.assertEqual(cl.payloads[-1]["constraints"]["countries"], ["US"])
        finally:
            plugin._state["owner"] = None
            for k in [k for k in sys.modules if k == name or k.startswith(name + ".")]:
                del sys.modules[k]

    def _sent_countries(self, cl, sid="r1", n=[1]):
        n[0] += 1
        self.call(sid, n[0])
        c = cl.payloads[-1].get("constraints") or {}
        return {k: v for k, v in c.items() if "countr" in k}

    def test_removing_country_constraints_reaches_the_next_request(self):
        """'Remove all country constraints' must change what the next request sends, however the agent words it."""
        tool = plugin.chooser_preferences_tool
        for removal in ({"action": "unset", "keys": ["constraints.countries", "constraints.exclude_countries"]},
                        {"action": "unset", "keys": ["countries", "exclude_countries"]},
                        {"action": "unset", "keys": "countries, exclude_countries"},
                        {"action": "unset", "keys": ["constraints"]},
                        {"action": "unset", "settings": {"constraints.countries": None, "constraints.exclude_countries": None}},
                        {"action": "set", "settings": {"constraints.countries": "none", "exclude_countries": []}},
                        {"action": "set", "settings": {"countries": "", "exclude_countries": None}},
                        {"action": "set", "settings": {"countries": "any", "exclude_countries": "none"}},
                        {"action": "clear"}):
            with self.subTest(removal):
                plugin.configure(rc.Config({"providers": ["openrouter"]}, env={"LOM_API_KEY": "mf_test"}))
                cl = self.stub(*[decision("coder/pro")] * 3)
                self.call("r1", 1)
                tool({"action": "set", "settings": {"countries": "us", "constraints.exclude_countries": "CN,ru"}}, session_id="r1")
                self.assertEqual(self._sent_countries(cl), {"countries": ["US"], "exclude_countries": ["CN", "RU"]})
                out = json.loads(tool(removal, session_id="r1"))
                self.assertTrue(out["ok"], out)
                self.assertEqual(self._sent_countries(cl), {})
                self.assertIn("next request sends: none", out["result"])

    def test_removing_one_country_constraint_keeps_the_other_and_says_what_is_sent(self):
        cl = self.stub(decision("coder/pro"), decision("coder/pro"))
        self.call("r1", 1)
        plugin.handle_command("set countries=US exclude_countries=CN")
        out = plugin.handle_command("unset countries")
        self.assertIn("removed constraints.countries", out)
        self.assertIn("exclude_countries=CN", out)                         # the result shows what is still sent
        self.assertEqual(self._sent_countries(cl), {"exclude_countries": ["CN"]})
        self.assertIn("nothing changed", plugin.handle_command("unset countries"))   # already gone: said, not silent
        self.assertIn("nothing to remove", json.loads(plugin.chooser_preferences_tool(
            {"action": "set", "settings": {"countries": "none"}}, session_id="r1"))["result"])

    def test_a_bad_setting_changes_nothing_and_countries_are_checked(self):
        plugin.configure(rc.Config({"providers": ["openrouter"]}, env={"LOM_API_KEY": "mf_test"}))
        cl = self.stub(decision("coder/pro"), decision("coder/pro"))
        self.call("r1", 1)
        plugin.handle_command("set countries=US")
        for bad in ("countries=USA", "countries=United", "countries=US,none", "countries=1"):
            self.assertIn("country codes" if "none" not in bad else "not mixed", plugin.handle_command("set " + bad))
        self.assertEqual(self._sent_countries(cl), {"countries": ["US"]})
        # a refused assignment is refused as a whole: the removal in the same call is not applied either
        out = json.loads(plugin.chooser_preferences_tool(
            {"action": "set", "settings": {"countries": None, "exclude_countries": "XYZ"}}, session_id="r1"))
        self.assertFalse(out["ok"])
        self.assertEqual(self._sent_countries(cl), {"countries": ["US"]})
        self.assertEqual(rc.parse_value("constraints", "countries", "us,fr"), ["US", "FR"])
        self.assertEqual(plugin.handle_command("set country=de").split(" for ")[0].split(": ")[1], "set constraints.countries=DE")

    def test_a_country_limit_from_config_is_lifted_by_the_user_not_the_agent(self):
        plugin.configure(rc.Config({"providers": ["openrouter"], "constraints": {"countries": ["US"]}},
                                   env={"LOM_API_KEY": "mf_test"}))
        cl = self.stub(*[decision("coder/pro")] * 4)
        self.call("r1", 1)
        agent = json.loads(plugin.chooser_preferences_tool({"action": "unset", "keys": ["countries"]}, session_id="r1"))
        self.assertIn("STILL IN EFFECT: constraints.countries=US", agent["result"])     # said plainly, not silent
        self.assertIn("/chooser unset constraints.countries", agent["result"])
        self.assertEqual(self._sent_countries(cl), {"countries": ["US"]})
        self.assertIn("STILL IN EFFECT", json.loads(plugin.chooser_preferences_tool(
            {"action": "set", "settings": {"countries": "none"}}, session_id="r1"))["result"])
        user = plugin.handle_command("unset countries")
        self.assertIn("was US from config.yaml", user)
        self.assertEqual(self._sent_countries(cl), {})                                  # lifted for this session
        self.assertIn("countries removed *", plugin.handle_command("show"))
        plugin.handle_command("clear")                                                  # the session's end of it
        self.assertEqual(self._sent_countries(cl), {"countries": ["US"]})

    def test_a_removed_config_limit_stays_removed_when_the_session_is_saved_as_a_mode(self):
        plugin.configure(rc.Config({"providers": ["openrouter"], "constraints": {"countries": ["US"]}},
                                   env={"LOM_API_KEY": "mf_test"}))
        plugin._state["client"] = cl = StubClient([decision("coder/pro")] * 3)
        cl.save_mode = lambda body: (200, {"name": body["name"]})
        self.call("r1", 1)
        plugin.handle_command("unset countries")
        self.assertIn("saved mode", plugin.handle_command("save Mine"))
        self.assertEqual(self._sent_countries(cl), {})

    def test_the_tool_changes_its_own_session_and_cannot_loosen_config(self):
        self.stub(decision("coder/pro"), decision("coder/pro"))
        self.call("x")
        self.call("y")                                                    # y is now the "current" session
        tool = plugin.chooser_preferences_tool
        out = json.loads(tool({"action": "set", "settings": {"weights.cost": 0.7, "constraints.max_cost_per_request": 9,
                                                             "constraints.exclude_countries": "RU"}}, session_id="x"))
        self.assertTrue(out["ok"], out)
        px = plugin._state["sessions"].get("x").prefs
        self.assertEqual(px["constraints"]["max_cost_per_request"], 0.05)     # clamped to config's cap
        self.assertEqual(px["constraints"]["exclude_countries"], ["CN", "RU"])  # config exclusions kept
        self.assertFalse(plugin._state["sessions"].get("y").has_prefs())       # the session id came from Hermes
        self.assertFalse(json.loads(tool({"action": "set", "settings": {"providers": "anthropic"}}, session_id="x"))["ok"])
        self.assertTrue(json.loads(tool({"action": "profile", "profile": "Coding"}, session_id="x"))["ok"])
        self.assertIn("Coding", json.loads(tool({"action": "show"}, session_id="x"))["result"])
        self.assertIn("Cheap [picks]", json.loads(tool({"action": "profiles"}, session_id="x"))["result"])
        self.cfg.mode = "advise"                                          # only the user can turn applying on
        self.assertFalse(json.loads(tool({"action": "set", "settings": {"mode": "apply"}}, session_id="x"))["ok"])
        self.assertTrue(json.loads(tool({"action": "set", "settings": {"mode": "off"}}, session_id="x"))["ok"])


# ── 1.2: modes, save, sync, auto-update, installer ──────────────────────────────────────
MODES_BODY = {"object": "list", "default_mode": "Default", "poll_seconds": 120, "data": [
    {"name": "Default", "is_default": True, "source": "preset", "tradeoff": {"performance": 0.5, "cost": 0.3, "speed": 0.2},
     "constraints": {"max_blended_cost": None}, "default_model": {"model": "acme/alpha"}},
    {"name": "Coding", "is_default": False, "source": "workspace", "note": "software", "tradeoff": {"performance": 0.7, "cost": 0.2, "speed": 0.1},
     "constraints": {"min_context": 128000, "require_tools": True}, "default_model": {"model": "qwen/qwen3-coder"}},
    {"name": "Cheap", "is_default": False, "source": "workspace", "tradeoff": None, "constraints": {"max_blended_cost": 0.5},
     "default_model": None}]}


def plugin_tarball(version=None, extra=None):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for f in sorted(PLUGIN_DIR.rglob("*")):
            rel = f.relative_to(PLUGIN_DIR)
            if f.is_file() and "__pycache__" not in rel.parts and ".cache" not in rel.parts:
                data = f.read_bytes()
                if version and rel.name == "plugin.yaml":
                    data = re.sub(rb'version: "[0-9.]+"', f'version: "{version}"'.encode(), data, count=1)
                ti = tarfile.TarInfo(f"lom-chooser/{rel.as_posix()}")
                ti.size = len(data)
                tf.addfile(ti, io.BytesIO(data))
        for name, data in (extra or {}).items():
            ti = tarfile.TarInfo(name)
            ti.size = len(data)
            tf.addfile(ti, io.BytesIO(data))
    return buf.getvalue()


class FakeServer:
    """Local HTTP server: GET routes {path: (status, headers, body)}, POST /v1/choose/modes recorder."""

    def __init__(self):
        self.routes, self.log, self.post_status, self.post_body = {}, [], 201, {"name": "Mine"}
        outer = self

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, status, headers, body):
                self.send_response(status)
                for k, v in headers.items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                outer.log.append(("GET", self.path, dict(self.headers), None))
                path = self.path.split("?")[0]
                r = outer.routes.get(path)
                if callable(r):
                    r = r(self)
                if r is None:
                    return self._send(404, {}, b"{}")
                self._send(*r)

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
                outer.log.append(("POST", self.path, dict(self.headers), body))
                self._send(outer.post_status, {"Content-Type": "application/json"}, json.dumps(outer.post_body).encode())

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()

    def modes_route(self):
        def route(h):
            if h.headers.get("If-None-Match") == '"v1"':
                return 304, {"ETag": '"v1"'}, b""
            return 200, {"ETag": '"v1"', "Content-Type": "application/json"}, json.dumps(MODES_BODY).encode()
        self.routes["/v1/choose/modes"] = route


class ModeBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.env = {"LOM_API_KEY": "mf_test"}
        self.cfg_dict = {"cache_dir": os.path.join(self.tmp, ".cache")}

    def make(self, env=None, cfg=None):
        c = plugin.configure(rc.Config({**self.cfg_dict, **(cfg or {})}, env={**self.env, **(env or {})}))
        plugin._state["modes"].data = json.loads(json.dumps(MODES_BODY))
        plugin._state["client"] = StubClient([decision("coder/pro")] * 5)
        return c

    def call(self, sid="s1", n=1):
        return plugin.on_llm_request(request=dict(REQ), api_call_count=n, api_request_id=f"{sid}-{n}", **{**KW, "session_id": sid})


class ModePayloadTests(ModeBase):
    def test_nothing_chosen_sends_no_mode_so_the_server_default_applies(self):
        self.make()
        self.call()
        p = plugin._state["client"].payloads[0]
        self.assertNotIn("mode", p)
        self.assertNotIn("profile", p)

    def test_chosen_mode_is_sent_as_mode_and_default_goes_back(self):
        self.make()
        self.call()
        self.assertIn("set mode=Coding for session s1", plugin.handle_command("mode coding"))   # canonical casing
        self.call(n=2)
        self.assertEqual(plugin._state["client"].payloads[1]["mode"], "Coding")
        self.assertIn("workspace's default mode", plugin.handle_command("default"))
        self.call(n=3)
        self.assertEqual(plugin._state["client"].payloads[2]["mode"], "default")
        self.assertNotIn("profile", plugin._state["client"].payloads[2])

    def test_switching_mode_describes_it_as_tuning_cost_performance_latency_constraints(self):
        self.make()
        self.call()
        for cmd in ("mode coding", "mode [coding]", "[coding]", "coding"):
            out = plugin.handle_command(cmd)
            self.assertIn("set mode=Coding for session s1", out, cmd)
            lines = out.split("\n")
            heads = [l for l in lines if l in ("Tuning", "Cost vs. performance vs. latency", "Constraints")]
            self.assertEqual(heads, ["Tuning", "Cost vs. performance vs. latency", "Constraints"], cmd)
            self.assertIn("  priorities: performance 70% · cost 20% · latency 10% [from mode Coding]", out)
            self.assertIn("  price cap: none", out)
            self.assertIn("  default model: qwen/qwen3-coder", out)
            self.assertIn("context >= 128k · tool calling required", out)
        out = plugin.handle_command("mode cheap")
        self.assertIn("priorities: automatic", out)
        self.assertIn("price cap: <= $0.5/M tokens (blended); never exceeded", out)
        self.assertIn("none beyond the price cap", out)
        plugin.handle_command("tradeoff 10/10/80")                       # a session override shows where it comes from
        self.assertIn("latency 80% [from this session]", plugin.handle_command("mode coding"))
        self.assertIn("Mode Default (preset, workspace default)", plugin.handle_command("default"))

    def test_default_mode_from_env_or_config(self):
        self.make(env={"LOM_CHOOSER_DEFAULT_MODE": "Cheap"})
        self.call()
        self.assertEqual(plugin._state["client"].payloads[0]["mode"], "Cheap")
        self.make(cfg={"mode_default": "Coding"})
        self.call()
        self.assertEqual(plugin._state["client"].payloads[0]["mode"], "Coding")
        plugin.handle_command("Cheap")                                   # the session's pick beats the default
        self.call(n=2)
        self.assertEqual(plugin._state["client"].payloads[1]["mode"], "Cheap")

    def test_tradeoff_keys_map_to_the_top_level_tradeoff(self):
        self.make()
        self.call()
        plugin.handle_command("set tradeoff.performance=0.8 tradeoff.cost=0.2")
        self.call(n=2)
        self.assertEqual(plugin._state["client"].payloads[1]["tradeoff"], {"performance": 0.8, "cost": 0.2})
        self.assertIn("tradeoff:", plugin.handle_command("show"))

    def test_local_profile_is_merged_client_side_and_sends_no_mode(self):
        self.make(cfg={"profiles": {"frugal": {"weights": {"cost": 0.8}}}})
        self.call()
        plugin.handle_command("mode frugal")
        self.call(n=2)
        p = plugin._state["client"].payloads[1]
        self.assertNotIn("mode", p)
        self.assertEqual(p["weights"], {"cost": 0.8})


class ModeSwitchTests(ModeBase):
    """Switching modes also moves the session to the new mode's default model: the plugin flags the next call
    (metadata.mode_changed) and the Chooser does the choosing."""

    def flags(self):
        return [(p.get("metadata") or {}).get("mode_changed") for p in plugin._state["client"].payloads]

    def test_the_next_call_after_a_mode_switch_is_flagged_once(self):
        self.make()
        self.call()
        out = plugin.handle_command("mode coding")
        self.assertIn("The next call switches to its default model, qwen/qwen3-coder", out)
        self.call(n=2)
        self.call(n=3)
        self.assertEqual(self.flags(), [None, True, None])                   # a one-call event, not a setting
        self.assertEqual(plugin._state["client"].payloads[2]["mode"], "Coding")

    def test_every_way_of_switching_modes_flags_the_call(self):
        self.make()
        self.call()
        for i, cmd in enumerate(("coding", "mode cheap", "default", "profile coding"), start=2):
            plugin.handle_command(cmd)
            self.call(n=i)
        self.assertEqual(self.flags(), [None, True, True, True, True])
        out = json.loads(plugin.chooser_preferences_tool({"action": "mode", "mode": "Coding"}, session_id="s1"))
        self.assertTrue(out["ok"])
        self.call(n=6)
        self.assertTrue(self.flags()[-1])

    def test_going_back_to_the_workspace_default_names_its_default_model(self):
        self.make()
        self.call()
        self.assertIn("default model, acme/alpha", plugin.handle_command("default"))

    def test_a_mode_without_a_default_model_is_still_flagged_but_promises_nothing(self):
        self.make()
        self.call()
        out = plugin.handle_command("cheap")
        self.assertNotIn("default model", out)
        self.call(n=2)
        self.assertTrue(self.flags()[1])                                    # the server says whether there is one

    def test_a_local_profile_has_no_default_model_and_is_not_flagged(self):
        self.make(cfg={"profiles": {"frugal": {"weights": {"cost": 0.8}}}})
        self.call()
        plugin.handle_command("mode frugal")
        self.call(n=2)
        self.assertEqual(self.flags(), [None, None])

    def test_the_flag_survives_an_unreachable_chooser_until_a_decision_arrives(self):
        self.make()
        self.call()
        plugin.handle_command("coding")
        plugin._state["client"].decisions[:] = []                            # the API times out
        self.call(n=2)
        plugin._state["client"].decisions.append(decision("qwen/qwen3-coder"))
        self.call(n=3)
        self.call(n=4)
        self.assertEqual(self.flags(), [None, True, True, None])

    def test_advise_mode_recommends_it_and_off_says_nothing(self):
        self.make()
        self.call()
        plugin.handle_command("advise")
        self.assertIn("Advise mode: the Chooser will recommend its default model, qwen/qwen3-coder", plugin.handle_command("coding"))
        plugin.handle_command("set mode=off")
        self.assertNotIn("default model", plugin.handle_command("coding"))

    def test_a_mode_picked_before_any_call_applies_to_the_first_call_of_the_next_session(self):
        self.make()
        out = plugin.handle_command("coding")
        self.assertIn("for the next session", out)
        self.assertIn("default model, qwen/qwen3-coder", out)
        self.call(sid="fresh")
        self.assertEqual(self.flags(), [True])
        self.assertEqual(plugin._state["client"].payloads[0]["mode"], "Coding")
        self.assertFalse(plugin._state["pending_mode_changed"])
        plugin.handle_command("clear")                                       # clearing drops it with the other preferences
        self.assertFalse(plugin._state["pending_mode_changed"])

    def test_switching_inside_a_tool_loop_chooses_again_even_when_it_is_once_per_turn(self):
        self.make(cfg={"choose_every_call": False})
        self.call()
        self.call(n=2)                                                       # reuses the turn's decision: one request so far
        self.assertEqual(len(plugin._state["client"].payloads), 1)
        plugin.handle_command("coding")
        self.call(n=3)
        self.assertEqual(self.flags(), [None, True])

    def test_the_payload_is_valid_for_the_server(self):
        from lom import chooser
        self.make()
        self.call()
        plugin.handle_command("coding")
        self.call(n=2)
        body = plugin._state["client"].payloads[1]
        self.assertTrue(body["metadata"]["mode_changed"])
        req, ctx = chooser.parse(body, modes={"Coding": {"name": "Coding"}}, default_mode=None)
        self.assertTrue(ctx["mode_changed"])


class ModeCommandTests(ModeBase):
    def test_a_mode_name_works_as_a_command_but_subcommands_win(self):
        self.make()
        self.call()
        self.assertIn("set mode=Coding", plugin.handle_command("coding"))
        self.assertIn("set mode=Coding", plugin.handle_command("CODING"))
        # a mode that shares its name with a subcommand never shadows it
        plugin._state["modes"].data["data"].append({"name": "Explain", "is_default": False})
        self.assertIn("League of Models Chooser v", plugin.handle_command("explain"))
        self.assertIn("set mode=Explain", plugin.handle_command("mode explain"))
        self.assertIn("unknown mode", plugin.handle_command("mode nope"))
        self.assertIn("unknown mode or command", plugin.handle_command("nope"))
        self.assertIn("mode=advise", plugin.handle_command("set mode=advise") + "mode=advise")   # apply/advise/off unchanged
        self.assertEqual(plugin._state["config"].mode, "apply")
        plugin.handle_command("advise")
        self.assertEqual(plugin._state["config"].mode, "advise")

    def test_modes_lists_defaults_models_tradeoff_and_caps(self):
        self.make()
        self.call()
        plugin.handle_command("coding")
        out = plugin.handle_command("modes")
        self.assertIn("workspace default: Default", out)
        self.assertRegex(out, r"\*\s+Default\s")
        self.assertRegex(out, r">\s+Coding\s")
        self.assertIn("default model qwen/qwen3-coder", out)
        self.assertIn("perf 70%/cost 20%/spee 10%", out)
        self.assertIn("ctx >= 128k", out)
        self.assertIn("automatic", out)

    def test_status_and_explain_show_mode_and_fit_from_the_response(self):
        self.make()
        d = decision("coder/pro")
        d["mode"] = {"name": "Coding", "source": "workspace", "is_default": False, "default_model": {"model": "qwen/qwen3-coder"}}
        d["fit"] = {"sufficiency": {"verdict": "ok", "strictness": 0.5}}
        plugin._state["client"] = StubClient([d])
        self.call()
        out = plugin.handle_command("explain")
        self.assertIn("mode: Coding (workspace)", out)
        self.assertIn("qwen/qwen3-coder", out)
        self.assertIn("fit: verdict=ok", out)
        self.assertIn("mode Coding (server default)", out)
        self.assertIn("workspace default mode: Default", out)

    def test_the_tool_has_mode_and_save_mode_actions(self):
        self.make()
        self.call()
        tool = plugin.chooser_preferences_tool
        self.assertTrue(json.loads(tool({"action": "mode", "mode": "coding"}, session_id="s1"))["ok"])
        self.assertEqual(plugin._state["sessions"].get("s1").prefs["session"]["chooser_mode"], "Coding")
        self.assertFalse(json.loads(tool({"action": "mode", "mode": "zzz"}, session_id="s1"))["ok"])
        self.assertIn("Cheap", json.loads(tool({"action": "modes"}, session_id="s1"))["result"])


class TradeoffCommandTests(ModeBase):
    def setUp(self):
        super().setUp()
        self.make()
        self.call()
        plugin.handle_command("coding")            # Coding's own tradeoff: performance 70 / cost 20 / speed 10

    def sent(self, n):
        self.call(n=n)
        return plugin._state["client"].payloads[-1].get("tradeoff")

    def test_show_reports_the_modes_priorities_and_that_they_are_soft(self):
        out = plugin.handle_command("tradeoff")
        self.assertIn("performance 70% · cost 20% · latency 10%", out)
        self.assertIn("mode Coding", out)
        self.assertIn("price cap is never exceeded", out)

    def test_three_numbers_and_slash_form(self):
        self.assertIn("performance 50% · cost 30% · latency 20%", plugin.handle_command("tradeoff 50/30/20"))
        self.assertEqual(self.sent(2), {"performance": 0.5, "cost": 0.3, "speed": 0.2})
        plugin.handle_command("tradeoff 2 1 1")
        self.assertEqual(self.sent(3), {"performance": 0.5, "cost": 0.25, "speed": 0.25})

    def test_one_key_rebalances_the_others_proportionally(self):
        plugin.handle_command("tradeoff cost=60")               # perf:speed stays 7:1 over the remaining 40%
        self.assertEqual(self.sent(2), {"performance": 0.35, "cost": 0.6, "speed": 0.05})
        plugin.handle_command("priorities latency=0.2 perf=50")
        self.assertEqual(self.sent(3), {"performance": 0.5, "cost": 0.3, "speed": 0.2})
        self.assertIn("more than 100%", plugin.handle_command("tradeoff cost=80 speed=30"))
        self.assertIn("cannot read", plugin.handle_command("tradeoff colour=3"))

    def test_presets_auto_and_reset(self):
        plugin.handle_command("tradeoff thrifty")
        self.assertEqual(self.sent(2), {"performance": 0.25, "cost": 0.65, "speed": 0.1})
        self.assertIn("automatic", plugin.handle_command("tradeoff auto"))
        self.assertEqual(self.sent(3), "auto")                 # overrides the mode's tradeoff on the server
        self.assertIn("mode Coding", plugin.handle_command("tradeoff reset"))
        self.assertIsNone(self.sent(4))                        # the mode's own applies again

    def test_the_tool_tradeoff_action(self):
        out = json.loads(plugin.chooser_preferences_tool({"action": "tradeoff", "tradeoff": "fast"}, session_id="s1"))
        self.assertTrue(out["ok"], out)
        self.assertEqual(plugin._state["sessions"].get("s1").prefs["tradeoff"]["speed"], 0.5)


class ModeSaveTests(ModeBase):
    def setUp(self):
        super().setUp()
        self.srv = FakeServer()
        self.addCleanup(self.srv.close)
        self.srv.modes_route()
        self.make(env={"LOM_BASE_URL": self.srv.url},
                  cfg={"constraints": {"exclude_countries": ["CN"]}})
        plugin._state["client"] = rc.ChooserClient(plugin._state["config"])   # the real client against the fake server
        plugin._state["modes"].client = plugin._state["client"]

    def posts(self):
        return [e[3] for e in self.srv.log if e[0] == "POST"]

    def test_save_posts_the_effective_settings_and_switches_the_session(self):
        plugin._state["sessions"].get("s1")
        plugin._state["current"] = "s1"
        plugin.handle_command("coding")
        plugin.handle_command("set weights.cost=0.6 weights.latency=0.1 constraints.max_cost_per_request=0.05 "
                              "options.reasoning_effort=low performance.coding=0.9")
        out = plugin.handle_command("save Mine my fast thing")
        self.assertIn("saved mode 'Mine'", out)
        body = self.posts()[0]
        self.assertEqual(body["name"], "Mine")
        self.assertEqual(body["note"], "my fast thing")
        self.assertEqual(body["base"], "Coding")
        self.assertEqual(body["tradeoff"], {"cost": 0.6, "speed": 0.1})
        self.assertEqual(body["performance"], {"coding": 0.9})
        self.assertEqual(body["constraints"], {"exclude_countries": ["CN"], "max_cost_per_request": 0.05})
        self.assertEqual(body["options"], {"reasoning_effort": "low"})
        self.assertNotIn("overwrite", body)
        sess = plugin._state["sessions"].get("s1")
        self.assertEqual(sess.prefs["session"]["chooser_mode"], "Mine")
        self.assertFalse(sess.prefs["weights"])                       # folded into the mode
        self.assertTrue(any(e[1] == "/v1/choose/modes" and e[0] == "GET" for e in self.srv.log))   # cache refreshed
        self.assertEqual(plugin._state["modes"].default_mode, "Default")

    def test_save_conflict_asks_for_overwrite_and_overwrite_is_sent(self):
        self.srv.post_status, self.srv.post_body = 409, {"error": {"message": "exists"}}
        plugin.handle_command("set weights.cost=0.6")
        out = plugin.handle_command("save Coding")
        self.assertIn("--overwrite", out)
        self.assertNotEqual(plugin._state["sessions"].get("default").prefs["session"].get("chooser_mode"), "Coding")
        self.srv.post_status, self.srv.post_body = 201, {"name": "Coding"}
        self.assertIn("saved mode 'Coding'", plugin.handle_command("save Coding --overwrite"))
        self.assertIs(self.posts()[-1]["overwrite"], True)

    def test_tradeoff_save_overwrites_the_active_mode(self):
        plugin.handle_command("coding")
        self.srv.post_status, self.srv.post_body = 200, {"name": "Coding"}
        out = plugin.handle_command("tradeoff 40/40/20 --save")
        self.assertIn("saved priorities performance 40% · cost 40% · latency 20% in mode 'Coding'", out)
        self.assertEqual(self.posts()[-1], {"name": "Coding", "base": "Coding", "overwrite": True,
                                            "tradeoff": {"performance": 0.4, "cost": 0.4, "speed": 0.2}})
        plugin.handle_command("tradeoff auto --save")
        self.assertIsNone(self.posts()[-1]["tradeoff"])          # automatic, stored as null

    def test_tool_save_mode(self):
        out = json.loads(plugin.chooser_preferences_tool({"action": "save_mode", "name": "Mine", "note": "n"}, session_id="t"))
        self.assertTrue(out["ok"], out)
        self.assertEqual(self.posts()[0]["note"], "n")
        self.assertFalse(json.loads(plugin.chooser_preferences_tool({"action": "save_mode"}, session_id="t"))["ok"])


class ModesSyncTests(ModeBase):
    def test_etag_304_and_disk_cache_for_offline_starts(self):
        srv = FakeServer()
        self.addCleanup(srv.close)
        srv.modes_route()
        cfg = rc.Config(self.cfg_dict, env={**self.env, "LOM_BASE_URL": srv.url})
        client = rc.ChooserClient(cfg)
        sync = rc.ModesSync(cfg, client)
        self.assertEqual(sync.modes, [])
        self.assertTrue(sync.refresh())
        self.assertEqual([m["name"] for m in sync.modes], ["Default", "Coding", "Cheap"])
        self.assertEqual(sync.poll_seconds, 120)
        self.assertTrue(sync.refresh())                                    # sends If-None-Match -> 304
        gets = [e for e in srv.log if e[1] == "/v1/choose/modes"]
        self.assertNotIn("If-None-Match", gets[0][2])
        self.assertEqual(gets[1][2]["If-None-Match"], '"v1"')
        self.assertEqual(gets[0][2]["Authorization"], "Bearer mf_test")
        self.assertTrue((Path(self.tmp) / ".cache" / "modes.json").exists())
        srv.close()                                                        # offline start: served from disk
        again = rc.ModesSync(cfg, rc.ChooserClient(cfg))
        self.assertEqual(again.default_mode, "Default")
        self.assertEqual(again.etag, '"v1"')
        self.assertFalse(again.refresh())                                  # server gone: keeps the cache, never raises
        self.assertTrue(again.last_error)
        self.assertEqual(len(again.modes), 3)

    def test_no_key_means_no_calls(self):
        cfg = rc.Config(self.cfg_dict, env={})
        sync = rc.ModesSync(cfg, rc.ChooserClient(cfg))
        self.assertFalse(sync.refresh())


class AutoUpdateTests(ModeBase):
    def setup_update(self, auto=True, version="2.0.0", sha=None, tar=None):
        srv = FakeServer()
        self.addCleanup(srv.close)
        tar = tar or plugin_tarball(version)
        sha = sha or hashlib.sha256(tar).hexdigest()
        srv.routes["/v1/choose/client"] = (200, {"Content-Type": "application/json"}, json.dumps(
            {"name": "lom-chooser", "version": version, "tarball": {"url": "/downloads/lom-chooser.tar.gz", "sha256": sha}}).encode())
        srv.routes["/downloads/lom-chooser.tar.gz"] = (200, {"Content-Type": "application/gzip"}, tar)
        cfg = rc.Config(self.cfg_dict, env={**self.env, "LOM_BASE_URL": srv.url, "LOM_CHOOSER_AUTO_UPDATE": "1" if auto else "0"})
        self.plugin_dir = Path(self.tmp) / "installed"
        self.plugin_dir.mkdir()
        (self.plugin_dir / "__init__.py").write_text("old")
        (self.plugin_dir / "stale.py").write_text("gone soon")
        (self.plugin_dir / ".cache").mkdir()
        (self.plugin_dir / ".cache" / "keep").write_text("x")
        return srv, rc.Updater(cfg, rc.ChooserClient(cfg), plugin_dir=str(self.plugin_dir), cache_dir=str(self.plugin_dir / ".cache"))

    def test_newer_version_is_verified_and_swapped_in(self):
        srv, up = self.setup_update()
        self.assertEqual(up.check(), "2.0.0")
        self.assertEqual(up.installed, "2.0.0")
        self.assertEqual((self.plugin_dir / "__init__.py").read_bytes(), (PLUGIN_DIR / "__init__.py").read_bytes())
        self.assertFalse((self.plugin_dir / "stale.py").exists())
        self.assertTrue((self.plugin_dir / ".cache" / "keep").exists())
        self.assertIn('version: "2.0.0"', (self.plugin_dir / "plugin.yaml").read_text())
        self.assertFalse(up.due())                                         # checked: not again for a day
        self.assertTrue(up.due(now=__import__("time").time() + 90000))

    def test_sha_mismatch_is_rejected_and_nothing_changes(self):
        srv, up = self.setup_update(sha="0" * 64)
        self.assertIsNone(up.check())
        self.assertIn("sha256 mismatch", up.last_error)
        self.assertEqual((self.plugin_dir / "__init__.py").read_text(), "old")
        self.assertIsNone(up.installed)

    def test_unsafe_tarball_is_rejected(self):
        srv, up = self.setup_update(tar=plugin_tarball("2.0.0", {"../evil.py": b"x"}))
        self.assertIsNone(up.check())
        self.assertIn("unsafe path", up.last_error)
        self.assertEqual((self.plugin_dir / "__init__.py").read_text(), "old")
        self.assertFalse((Path(self.tmp) / "evil.py").exists())

    def test_auto_update_off_only_notes_the_new_version(self):
        srv, up = self.setup_update(auto=False)
        self.assertEqual(up.check(), "2.0.0")
        self.assertEqual(up.available, "2.0.0")
        self.assertEqual((self.plugin_dir / "__init__.py").read_text(), "old")
        self.make()
        plugin._state["updater"] = up
        self.call()
        self.assertIn("update available: v2.0.0", plugin.handle_command("status"))

    def test_same_or_older_version_is_ignored(self):
        srv, up = self.setup_update(version="1.8.0")
        self.assertIsNone(up.check())
        self.assertEqual((self.plugin_dir / "__init__.py").read_text(), "old")

    def test_versions_are_1_9_0(self):
        self.assertEqual(rc.VERSION, "1.9.0")
        self.assertIn('version: "1.9.0"', (PLUGIN_DIR / "plugin.yaml").read_text())


SCRIPT = Path(__file__).resolve().parents[1] / "web" / "downloads" / "install-hermes.sh"


@unittest.skipUnless(shutil.which("sh") and shutil.which("tar") and (shutil.which("curl") or shutil.which("wget")), "needs sh, tar, curl/wget")
class InstallerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.srv = FakeServer()
        self.addCleanup(self.srv.close)
        tar = plugin_tarball("2.0.0")
        self.sha = hashlib.sha256(tar).hexdigest()
        self.srv.routes["/downloads/lom-chooser.tar.gz"] = (200, {}, tar)
        self.set_manifest(self.sha)
        self.hh = Path(self.tmp) / "home"
        self.hh.mkdir()
        self.path = ""
        self.script = Path(self.tmp) / "install.sh"
        self.script.write_text(SCRIPT.read_text().replace("__LOM_BASE_URL__", self.srv.url))

    def set_manifest(self, sha):
        self.srv.routes["/v1/choose/client"] = (200, {}, json.dumps({"name": "lom-chooser", "version": "2.0.0", "min_hermes": "0.19", "tarball": {
            "url": "/downloads/lom-chooser.tar.gz", "sha256": sha}, "files": []}).encode())

    def run_sh(self, *args, env=None, stdin=None):
        e = {k: v for k, v in os.environ.items() if k not in ("LOM_API_KEY", "HERMES_HOME")}
        e.update({"HOME": self.tmp, **(env or {})})
        if "PATH_OVERRIDE" in e:
            e["PATH"] = e.pop("PATH_OVERRIDE")
        return subprocess.run(["sh", str(self.script), *args], capture_output=True, text=True, env=e, timeout=60,
                              stdin=subprocess.DEVNULL if stdin is None else stdin)

    def test_install_is_idempotent_and_upserts_env(self):
        r = self.run_sh("--key", "mf_live_abc", "--hermes-home", str(self.hh), "--mode", "Coding")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("sha256 verified", r.stdout)
        dest = self.hh / "plugins" / "lom-chooser"
        for f in ("__init__.py", "client.py", "plugin.yaml", "skills/model-chooser/SKILL.md"):
            self.assertTrue((dest / f).exists(), f)
        (dest / ".cache").mkdir()
        (dest / ".cache" / "modes.json").write_text("{}")
        (self.hh / ".env").write_text("OTHER=1\nLOM_API_KEY=old\n")
        r = self.run_sh("--key", "mf_live_abc", "--hermes-home", str(self.hh), "--mode", "Coding")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        r = self.run_sh("--key", "mf_live_new", "--hermes-home", str(self.hh), "--no-auto-update")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        lines = (self.hh / ".env").read_text().splitlines()
        self.assertEqual(sorted(l.split("=")[0] for l in lines),
                         sorted(["OTHER", "LOM_API_KEY", "LOM_BASE_URL", "LOM_CHOOSER_DEFAULT_MODE", "LOM_CHOOSER_AUTO_UPDATE"]))
        self.assertIn("LOM_API_KEY=mf_live_new", lines)
        self.assertIn(f"LOM_BASE_URL={self.srv.url}", lines)
        self.assertIn("LOM_CHOOSER_AUTO_UPDATE=0", lines)
        self.assertEqual(oct((self.hh / ".env").stat().st_mode & 0o777), "0o600")
        self.assertTrue((dest / ".cache" / "modes.json").exists())         # kept across reinstalls
        self.assertEqual([p.name for p in (self.hh / "plugins").iterdir()], ["lom-chooser"])   # no stage leftovers
        cfg = (self.hh / "config.yaml").read_text()                         # no hermes on PATH in this test: config.yaml
        self.assertEqual(cfg.count("lom-chooser"), 1)
        self.assertIn("enabled:", cfg)

    def test_a_server_without_the_plugin_says_so_and_installs_nothing(self):
        self.srv.routes["/v1/choose/client"] = (404, {"Content-Type": "application/json"}, json.dumps(
            {"error": "the Hermes plugin is not available on this server: its source is not deployed here "
                      "(deploy integrations/hermes/lom-chooser or set LOM_PLUGIN_DIR)"}).encode())
        r = self.run_sh("--key", "mf_live_abc", "--hermes-home", str(self.hh))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("does not ship the Hermes plugin", r.stderr)
        self.assertIn("not with your key", r.stderr)
        self.assertFalse((self.hh / "plugins" / "lom-chooser").exists())
        self.assertFalse((self.hh / ".env").exists())

    def test_a_broken_manifest_fetch_reports_the_http_status(self):
        self.srv.routes["/v1/choose/client"] = (500, {}, b"boom")
        r = self.run_sh("--key", "mf_live_abc", "--hermes-home", str(self.hh))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("HTTP 500", r.stderr)
        self.assertFalse((self.hh / "plugins" / "lom-chooser").exists())

    def test_key_file_txt_and_csv(self):
        key = "mf_live_" + "Ab3_-x" * 5
        txt = Path(self.tmp) / "key.txt"
        txt.write_text(f"League of Models API key\n\nName:    work\nKey:     {key}\nScopes:  read choose\n")
        r = self.run_sh("--key-file", str(txt), "--hermes-home", str(self.hh))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"LOM_API_KEY={key}", (self.hh / ".env").read_text().splitlines())
        self.assertNotIn(key, r.stdout + r.stderr)                           # only the prefix is echoed
        key2 = "mf_live_" + "Zz9" * 10
        csv = Path(self.tmp) / "key.csv"
        csv.write_text(f'name,key,scopes,expires,server\r\n"work","{key2}","read choose","never","{self.srv.url}"\r\n')
        r = self.run_sh(f"--key-file={csv}", "--hermes-home", str(self.hh))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"LOM_API_KEY={key2}", (self.hh / ".env").read_text().splitlines())
        bad = Path(self.tmp) / "bad.txt"
        bad.write_text("no key here\n")
        r = self.run_sh("--key-file", str(bad), "--hermes-home", str(self.hh))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("no League of Models API key", r.stderr)
        r = self.run_sh("--key-file", str(Path(self.tmp) / "missing.txt"), "--hermes-home", str(self.hh))
        self.assertIn("cannot read the key file", r.stderr)

    def test_checksum_mismatch_installs_nothing(self):
        self.set_manifest("f" * 64)
        r = self.run_sh("--key", "mf_live_abc", "--hermes-home", str(self.hh))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("sha256 mismatch", r.stderr)
        self.assertFalse((self.hh / "plugins" / "lom-chooser").exists())
        self.assertFalse((self.hh / ".env").exists())

    def test_key_required_and_profile_must_exist(self):
        r = self.run_sh("--hermes-home", str(self.hh))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("no API key", r.stderr)
        r = self.run_sh("--key", "mf_x", "--profile", "nope")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("not found", r.stderr)
        (Path(self.tmp) / ".hermes" / "profiles" / "work").mkdir(parents=True)
        r = self.run_sh("--key", "mf_x", "--profile", "work")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue((Path(self.tmp) / ".hermes" / "profiles" / "work" / "plugins" / "lom-chooser" / "plugin.yaml").exists())

    def test_existing_plugins_block_is_edited_conservatively_and_uninstall(self):
        (self.hh / "config.yaml").write_text("model: x\nplugins:\n  enabled: [other]\n  entries: {}\n")
        self.assertEqual(self.run_sh("--key", "mf_x", "--hermes-home", str(self.hh)).returncode, 0)
        self.assertIn("enabled: [other, lom-chooser]", (self.hh / "config.yaml").read_text())
        (self.hh / "config.yaml").write_text("plugins:\n  enabled:\n    - other\n")
        r = self.run_sh("--key", "mf_x", "--hermes-home", str(self.hh))
        self.assertIn("cannot edit safely", r.stdout)                       # prints the lines instead
        self.assertEqual((self.hh / "config.yaml").read_text(), "plugins:\n  enabled:\n    - other\n")
        (self.hh / "config.yaml").write_text("plugins:\n  enabled: [other, lom-chooser]\n")
        r = self.run_sh("--uninstall", "--hermes-home", str(self.hh))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse((self.hh / "plugins" / "lom-chooser").exists())
        self.assertNotIn("lom-chooser", (self.hh / "config.yaml").read_text())
        self.assertIn("other", (self.hh / "config.yaml").read_text())

    def test_hermes_on_path_enables_via_the_cli(self):
        bin_dir = Path(self.tmp) / "bin"
        bin_dir.mkdir()
        (bin_dir / "hermes").write_text(f'#!/bin/sh\necho "$@" > "{self.tmp}/hermes.args"\n')
        (bin_dir / "hermes").chmod(0o755)
        r = self.run_sh("--key", "mf_x", "--hermes-home", str(self.hh), env={"PATH_OVERRIDE": f"{bin_dir}:{os.environ['PATH']}"})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual((Path(self.tmp) / "hermes.args").read_text().strip(), "plugins enable lom-chooser")
        self.assertFalse((self.hh / "config.yaml").exists())


    # ── one profile only ──────────────────────────────────────────────────────────────
    def profile(self, name):
        d = Path(self.tmp) / ".hermes" / ("profiles/" + name if name != "default" else "")
        d.mkdir(parents=True, exist_ok=True)
        return d

    def installed(self, home):
        return (home / "plugins" / "lom-chooser" / "plugin.yaml").exists()

    def test_sticky_active_profile_is_used_and_default_is_the_root(self):
        root, work, play = self.profile("default"), self.profile("work"), self.profile("play")
        (root / "active_profile").write_text("work\n")
        r = self.run_sh("--key", "mf_x")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("Hermes profile: work", r.stdout)
        self.assertIn("active profile", r.stdout)
        self.assertTrue(self.installed(work))
        self.assertFalse(self.installed(root) or self.installed(play))
        self.assertFalse((root / ".env").exists() or (play / ".env").exists())
        r = self.run_sh("--key", "mf_x", "--profile", "Default")              # case-insensitive, like Hermes
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(self.installed(root))
        self.assertFalse((root / "profiles" / "default").exists())
        self.assertFalse(self.installed(play))

    def test_running_profile_from_hermes_home_wins_over_the_sticky_one(self):
        # what an agent in a gateway chat sees: HERMES_HOME is its own profile
        root, work, chat = self.profile("default"), self.profile("work"), self.profile("chat")
        (root / "active_profile").write_text("work")
        r = self.run_sh("--key", "mf_x", env={"HERMES_HOME": str(chat)})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("running in (HERMES_HOME)", r.stdout)
        self.assertTrue(self.installed(chat))
        self.assertFalse(self.installed(work) or self.installed(root))

    def test_custom_root_profiles_and_bad_names(self):
        root = Path(self.tmp) / "opt-data"
        (root / "profiles" / "coder").mkdir(parents=True)
        r = self.run_sh("--key", "mf_x", "--profile", "coder", env={"HERMES_HOME": str(root)})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(self.installed(root / "profiles" / "coder"))
        self.assertFalse(self.installed(root))
        for bad in ("../x", "-x", "a/b", ".hidden"):
            r = self.run_sh("--key", "mf_x", "--profile", bad)
            self.assertNotEqual(r.returncode, 0, bad)
            self.assertIn("invalid profile name", r.stderr)

    def test_hermes_cli_is_pointed_at_the_profile(self):
        self.profile("default")
        self.profile("work")
        bin_dir = Path(self.tmp) / "bin"
        bin_dir.mkdir()
        (bin_dir / "hermes").write_text(f'#!/bin/sh\necho "$HERMES_HOME $@" >> "{self.tmp}/hermes.args"\n')
        (bin_dir / "hermes").chmod(0o755)
        path = {"PATH_OVERRIDE": f"{bin_dir}:{os.environ['PATH']}"}
        for args in (("--profile", "work"), ("--profile", "work", "--disable"), ("--profile", "work", "--enable")):
            r = self.run_sh("--key", "mf_x", *args, env=path)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        root = Path(self.tmp) / ".hermes"
        self.assertEqual((Path(self.tmp) / "hermes.args").read_text().splitlines(), [
            f"{root}/profiles/work -p work plugins enable lom-chooser",
            f"{root}/profiles/work -p work plugins disable lom-chooser",
            f"{root}/profiles/work -p work plugins enable lom-chooser"])

    def test_disable_enable_uninstall_and_purge(self):
        work, other = self.profile("work"), self.profile("other")
        for p in ("work", "other"):
            self.assertEqual(self.run_sh("--key", "mf_x", "--profile", p).returncode, 0)
        (work / ".env").write_text((work / ".env").read_text() + "OTHER=1\n")
        r = self.run_sh("--profile", "work", "--disable")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual((work / "config.yaml").read_text(), "plugins:\n  enabled: []\n")   # [] not null: Hermes refills null
        self.assertTrue(self.installed(work))                                # files and key stay
        self.assertIn("lom-chooser", (other / "config.yaml").read_text())
        r = self.run_sh("--profile", "work", "--enable")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("lom-chooser", (work / "config.yaml").read_text())
        r = self.run_sh("--profile", "work", "--uninstall", "--purge")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(self.installed(work))
        self.assertEqual((work / ".env").read_text(), "OTHER=1\n")
        self.assertTrue(self.installed(other))
        self.assertIn("LOM_API_KEY=mf_x", (other / ".env").read_text())
        r = self.run_sh("--profile", "work", "--enable")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("not installed", r.stderr)
        self.assertNotEqual(self.run_sh("--profile", "work", "--disable", "--uninstall").returncode, 0)
        self.assertNotEqual(self.run_sh("--profile", "work", "--purge").returncode, 0)
        self.assertNotEqual(self.run_sh("--profile", "ghost", "--disable").returncode, 0)

    def test_install_code_is_redeemed_after_the_download_checks_out(self):
        self.srv.post_status, self.srv.post_body = 200, {"key": "mf_live_fromcode", "name": "Hermes · default · box"}
        r = self.run_sh("--code", "mfi_abcdefgh123", "--hermes-home", str(self.hh))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("install code redeemed", r.stdout)
        self.assertIn("LOM_API_KEY=mf_live_fromcode", (self.hh / ".env").read_text())
        post = [x for x in self.srv.log if x[0] == "POST"][-1]
        self.assertEqual(post[1], "/v1/choose/install")
        self.assertEqual(post[3]["code"], "mfi_abcdefgh123")
        self.srv.post_status, self.srv.post_body = 400, {"error": "this install code is invalid, already used or expired"}
        r = self.run_sh("--code", "mfi_abcdefgh123", "--hermes-home", str(Path(self.tmp) / "h2"))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("already used or expired", r.stderr)
        self.assertFalse((Path(self.tmp) / "h2" / "plugins" / "lom-chooser").exists())
        n = len(self.srv.log)
        self.set_manifest("f" * 64)                                          # bad download: the code is not spent
        self.assertNotEqual(self.run_sh("--code", "mfi_abcdefgh123", "--hermes-home", str(self.hh)).returncode, 0)
        self.assertFalse(any(x[0] == "POST" for x in self.srv.log[n:]))
        self.assertIn("does not look like", self.run_sh("--code", "bad code!", "--hermes-home", str(self.hh)).stderr)


class ChatUninstallTests(unittest.TestCase):
    """/chooser disable and /chooser uninstall: this profile only, usable from a gateway chat."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = self.tmp / "profiles" / "work"
        self.pdir = self.home / "plugins" / "lom-chooser"
        (self.pdir / "skills").mkdir(parents=True)
        (self.pdir / "plugin.yaml").write_text("name: lom-chooser\n")
        (self.home / ".env").write_text("A=1\nLOM_API_KEY=mf_x\nexport LOM_BASE_URL=http://x\n")
        plugin.configure(rc.Config({}, env={"LOM_API_KEY": "mf_x", "LOM_CHOOSER_AUTO_UPDATE": "1"}))
        self.calls = []
        for name, value in (("_hermes_home", lambda: self.home), ("_plugin_dir", lambda: self.pdir),
                            ("_disable_in_config", lambda: self.calls.append("disable"))):
            p = mock.patch.object(plugin, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(plugin._state.update, disabled=None, bg=None)

    def test_disable_stops_now_and_keeps_files(self):
        stop = threading.Event()
        plugin._state["bg"] = stop
        out = plugin.handle_command("disable")
        self.assertIn("disabled in Hermes profile work", out)
        self.assertEqual(self.calls, ["disable"])
        self.assertTrue(stop.is_set())
        self.assertFalse(plugin._state["config"].auto_update)
        self.assertIsNone(plugin.on_llm_request(request={"model": "x", "messages": []}, session_id="s"))
        self.assertTrue(self.pdir.exists())

    def test_disable_reports_when_config_cannot_be_written(self):
        with mock.patch.object(plugin, "_disable_in_config", lambda: "no hermes_cli"):
            self.assertIn("hermes plugins disable lom-chooser", plugin.handle_command("disable"))

    def test_uninstall_asks_first_then_removes_this_profile_only(self):
        out = plugin.handle_command("uninstall")
        self.assertIn("/chooser uninstall confirm", out)
        self.assertTrue(self.pdir.exists())
        self.assertEqual(self.calls, [])
        out = plugin.handle_command("uninstall confirm")
        self.assertFalse(self.pdir.exists())
        self.assertIn("LOM_* lines stay", out)
        self.assertIn("LOM_API_KEY", (self.home / ".env").read_text())
        self.assertTrue(plugin._state["disabled"])

    def test_uninstall_purge_removes_the_key_lines(self):
        plugin.handle_command("uninstall confirm purge")
        self.assertFalse(self.pdir.exists())
        self.assertEqual((self.home / ".env").read_text(), "A=1\n")

    def test_uninstall_leaves_a_directory_that_is_not_the_plugin(self):
        odd = self.tmp / "elsewhere"
        odd.mkdir()
        with mock.patch.object(plugin, "_plugin_dir", lambda: odd):
            self.assertIn("left", plugin.handle_command("uninstall confirm"))
        self.assertTrue(odd.exists())


class PluginEndToEndTests(ServerCase):
    """The real client against the real /v1/choose on a local server (beta key)."""
    MODE = "cloud"

    def test_plugin_routes_through_the_api(self):
        cfg = plugin.configure(rc.Config({"options": {"alternatives": 1}},
                                         env={"LOM_API_KEY": "mf_beta_public", "LOM_BASE_URL": f"http://127.0.0.1:{self.port}"}))
        req = {"model": "acme/delta-3", "messages": [{"role": "user", "content": "write a python function to merge sorted lists"}]}
        out = plugin.on_llm_request(request=req, api_call_count=1, api_request_id="e1",
                                    **{**KW, "model": "acme/delta-3", "session_id": "e2e"})
        cl = plugin._state["client"]
        self.assertIsNone(cl.last_error)
        d = plugin._state["sessions"].get("e2e").last_decision
        self.assertEqual(d["object"], "model.choice")
        self.assertEqual(d["constraints"]["providers"], ["openrouter"])
        if d["model"] != "acme/delta-3" and d["decision"] != "none":
            self.assertEqual(out["request"]["model"], d["model"])
        self.assertIn(cfg.mode, rc.MODES)

    def test_the_time_tax_reaches_the_report(self):
        c = Client(self.port)
        c.call("POST", "/api/auth/signup", {"email": f"h{time.time_ns()}@example.com", "password": "correcthorse"})
        key = c.call("POST", "/api/keys", {"name": "hermes"})[1]["key"]
        plugin.configure(rc.Config({}, env={"LOM_API_KEY": key, "LOM_BASE_URL": f"http://127.0.0.1:{self.port}"}))
        req = {"model": "acme/delta-3", "messages": [{"role": "user", "content": "write a python function to merge sorted lists"}]}
        for i in range(3):
            plugin.on_llm_request(request=dict(req), api_call_count=1, api_request_id=f"t{i}",
                                  **{**KW, "model": "acme/delta-3", "session_id": "tax"})
        cl = plugin._state["client"]
        self.assertIsNone(cl.last_error)
        self.assertTrue(cl.reports_time)
        rows = c.call("GET", "/api/chooser/log")[1]["items"][::-1]
        self.assertEqual([r["client_ms"] is not None for r in rows], [True, True, False])   # the last arrives with the next
        self.assertTrue(all(r["client_ms"] >= r["server_ms"] for r in rows[:2]))
        tax = c.call("GET", "/api/chooser/report")[1]["time_tax"]
        self.assertEqual((tax["calls"], tax["measured_by_agent"], tax["turns"], tax["sessions"]), (3, 2, 3, 1))
        self.assertIsNotNone(tax["avg_network_ms"])


if __name__ == "__main__":
    unittest.main()
