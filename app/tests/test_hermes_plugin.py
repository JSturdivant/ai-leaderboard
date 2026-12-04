"""The Hermes Agent plugin (integrations/hermes/modelfit-chooser): payloads, decisions, reasoning, profiles and session
preferences, fail-open, savings, end to end."""

import importlib.util
import json
import sys
import unittest
from pathlib import Path

from tests.test_server import ServerCase

PLUGIN_DIR = Path(__file__).resolve().parents[2] / "integrations" / "hermes" / "modelfit-chooser"


def load_plugin():
    name = "modelfit_chooser_under_test"  # a top-level package, as Hermes imports it under hermes_plugins.*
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
        self.cfg = plugin.configure(rc.Config({}, env={"MODELFIT_API_KEY": "mf_test"}))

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
        self.assertEqual(ctx.tools["chooser_preferences"]["toolset"], "modelfit-chooser")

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
        plugin.configure(rc.Config({"mode": "off"}, env={"MODELFIT_API_KEY": "k"}))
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

    def test_pin_upstream_on_openrouter(self):
        self.cfg.pin_upstream = True
        new = rc.apply_decision(self.cfg, dict(REQ), decision("coder/pro"), "openrouter")
        self.assertEqual(new["extra_body"]["provider"], {"order": ["FastHost"], "allow_fallbacks": True})

    def test_env_overrides_config(self):
        c = rc.Config({"mode": "advise", "providers": ["nous"], "constraints": {"max_cost_per_request": 1}},
                      env={"MODELFIT_API_KEY": "k", "MODELFIT_CHOOSER_MODE": "apply", "MODELFIT_CHOOSER_PROVIDERS": "openrouter,nous",
                           "MODELFIT_CHOOSER_DENY_MODELS": "a/b", "MODELFIT_ROUTER_SESSION_BUDGET_USD": "3",
                           "MODELFIT_CHOOSER_REASONING": "low"})
        self.assertEqual((c.mode, c.providers), ("apply", ["openrouter", "nous"]))
        self.assertEqual(c.constraints, {"max_cost_per_request": 1, "exclude_models": ["a/b"], "session_budget_usd": 3.0})
        self.assertEqual(c.options["reasoning_effort"], "low")
        self.assertEqual(rc.Config({"mode": "route"}, env={}).mode, "apply")      # 1.0 config keeps working


class ReasoningAndPreferenceTests(unittest.TestCase):
    def setUp(self):
        self.cfg = plugin.configure(rc.Config({"constraints": {"max_cost_per_request": 0.05, "exclude_countries": ["CN"]},
                                               "providers": ["openrouter", "nous"],
                                               "profiles": {"frugal": {"weights": {"cost": 0.8}, "options": {"max_reasoning_effort": "low"}}}},
                                              env={"MODELFIT_API_KEY": "mf_test"}))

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
        self.assertNotIn("profile", cl.payloads[0])                       # default: the config as is
        self.assertIn("set profile=Cheap for session a", plugin.handle_command("profile Cheap"))
        self.call("a", 2)
        self.assertEqual(cl.payloads[1]["profile"], "Cheap")             # resolved by the server from Picks
        self.assertEqual(cl.payloads[1]["constraints"]["exclude_countries"], ["CN"])  # config constraints still apply
        self.call("b")
        self.assertNotIn("profile", cl.payloads[2])                       # another session is untouched
        self.assertIn("unknown profile", plugin.handle_command("profile Nope"))

    def test_local_profiles_and_custom_overrides_layer_in_order(self):
        cl = self.stub(decision("coder/pro"), decision("coder/pro"))
        self.call("s1")
        plugin.handle_command("profile frugal")
        plugin.handle_command("set weights.cost=0.6 latency=0.3 options.reasoning_effort=high constraints.min_context=64000")
        self.call("s1", 2)
        p = cl.payloads[1]
        self.assertNotIn("profile", p)                                    # local profiles are applied client-side
        self.assertEqual(p["weights"], {"cost": 0.6, "latency": 0.3})     # session override beats the profile
        self.assertEqual(p["options"]["max_reasoning_effort"], "low")    # from the profile
        self.assertEqual(p["options"]["reasoning_effort"], "high")
        self.assertEqual(p["constraints"]["min_context"], 64000)
        shown = plugin.handle_command("show")
        self.assertIn("profile 'frugal'", shown)
        self.assertIn("cost=0.6 *", shown)
        self.assertIn("cleared weights.cost", plugin.handle_command("unset weights.cost"))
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


class PluginEndToEndTests(ServerCase):
    """The real client against the real /v1/choose on a local server (beta key)."""
    MODE = "cloud"

    def test_plugin_routes_through_the_api(self):
        cfg = plugin.configure(rc.Config({"options": {"alternatives": 1}},
                                         env={"MODELFIT_API_KEY": "mf_beta_public", "MODELFIT_BASE_URL": f"http://127.0.0.1:{self.port}"}))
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


if __name__ == "__main__":
    unittest.main()
