"""The Hermes Agent plugin (integrations/hermes/modelfit-router): payloads, decisions, fail-open, savings, end to end."""

import importlib.util
import sys
import unittest
from pathlib import Path

from tests.test_server import ServerCase

PLUGIN_DIR = Path(__file__).resolve().parents[2] / "integrations" / "hermes" / "modelfit-router"


def load_plugin():
    name = "modelfit_router_under_test"  # a top-level package, as Hermes imports it under hermes_plugins.*
    spec = importlib.util.spec_from_file_location(name, PLUGIN_DIR / "__init__.py", submodule_search_locations=[str(PLUGIN_DIR)])
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


plugin = load_plugin()
rc = plugin.rc


class FakeCtx:
    def __init__(self):
        self.middleware, self.hooks, self.commands, self.skills = {}, {}, {}, {}

    def register_middleware(self, kind, cb):
        self.middleware[kind] = cb

    def register_hook(self, name, cb):
        self.hooks[name] = cb

    def register_command(self, name, handler, description="", args_hint=""):
        self.commands[name] = handler

    def register_skill(self, name, path, description=""):
        self.skills[name] = path


class StubClient:
    def __init__(self, decisions):
        self.decisions, self.payloads, self.last_error, self.last_latency_ms = list(decisions), [], None, 3.0

    def select(self, payload):
        self.payloads.append(payload)
        d = self.decisions.pop(0) if self.decisions else None
        self.last_error = None if d else "timeout"
        return d


def decision(model, kind="switch", provider="openrouter", default_prices=None):
    return {"decision": kind, "model": model, "request_model": model, "provider": provider, "upstream": "FastHost",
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
        self.assertIn("router", ctx.commands)
        self.assertTrue(Path(ctx.skills["model-router"]).exists())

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
        self.cfg.route_every_call = False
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
        plugin.on_session_end(session_id="s1")
        self.assertEqual(plugin._state["sessions"].get("s1").ledger.calls, 0)

    def test_pin_upstream_on_openrouter(self):
        self.cfg.pin_upstream = True
        new = rc.apply_decision(self.cfg, dict(REQ), decision("coder/pro"), "openrouter")
        self.assertEqual(new["extra_body"]["provider"], {"order": ["FastHost"], "allow_fallbacks": True})

    def test_env_overrides_config(self):
        c = rc.Config({"mode": "advise", "providers": ["nous"], "constraints": {"max_cost_per_request": 1}},
                      env={"MODELFIT_API_KEY": "k", "MODELFIT_ROUTER_MODE": "route", "MODELFIT_ROUTER_PROVIDERS": "openrouter,nous",
                           "MODELFIT_ROUTER_DENY_MODELS": "a/b", "MODELFIT_ROUTER_SESSION_BUDGET_USD": "3"})
        self.assertEqual((c.mode, c.providers), ("route", ["openrouter", "nous"]))
        self.assertEqual(c.constraints, {"max_cost_per_request": 1, "exclude_models": ["a/b"], "session_budget_usd": 3.0})


class PluginEndToEndTests(ServerCase):
    """The real client against the real /v1/select on a local server (beta key)."""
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
        self.assertEqual(d["object"], "model.selection")
        self.assertEqual(d["constraints"]["providers"], ["openrouter"])
        if d["model"] != "acme/delta-3" and d["decision"] != "none":
            self.assertEqual(out["request"]["model"], d["model"])
        self.assertIn(cfg.mode, rc.MODES)


if __name__ == "__main__":
    unittest.main()
