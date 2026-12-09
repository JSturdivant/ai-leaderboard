"""Alias config download (/v1/aliases/config) and the MCP server: protocol, tools, HTTP endpoint and stdio bridge."""

import json
import os
import subprocess
import sys
import time
import unittest

from tests import helpers
from modelfit import aliasconfig, db, mcp
from tests.test_server import Client, ServerCase

BRIDGE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "web", "downloads", "modelfit_mcp.py")
CFG = {"object": "alias_config", "schema": 1, "workspace": "w", "version": 3, "etag": "abc", "generated_at": "2026-11-30T00:00:00+00:00",
       "ttl_seconds": 300, "api": {"base_url": "https://x/v1", "usage": "…"},
       "aliases": {"Coding": {"model": "a/b", "name": "B", "mode": "auto", "reason": "top pick", "fit": 91.25, "since": None,
                              "fallbacks": ["c/d", "e/f"], "context": 1, "tools": True, "reasoning": False, "cost": {},
                              "requirements": {}},
                   "Cheap & fast": {"model": None, "name": None, "mode": "auto", "reason": "none", "fit": None, "since": None,
                                    "fallbacks": [], "context": None, "tools": None, "reasoning": None, "cost": None, "requirements": {}}}}


class FakeBackend:
    def __init__(self):
        self.calls = []

    def config(self, only=None):
        self.calls.append(("config", only))
        if only and "nope" in [a.lower() for a in only]:
            raise KeyError("no alias called 'nope' in this workspace")
        return CFG

    def resolve(self, alias, needs):
        self.calls.append(("resolve", alias, needs))
        return {"alias": "Coding", "model": "a/b", "reason": "top pick", "mode": "auto", "fit": 91.2, "details": {"model": "a/b"},
                "fallbacks": [{"model": "c/d"}], "version": 3, "ttl_seconds": 300}


def rpc(method, params=None, mid=1):
    msg = {"jsonrpc": "2.0", "id": mid, "method": method}
    if params is not None:
        msg["params"] = params
    return json.dumps(msg)


class ProtocolTests(unittest.TestCase):
    def setUp(self):
        self.b = FakeBackend()

    def call(self, method, params=None):
        return mcp.handle(rpc(method, params), self.b)

    def test_initialize_negotiates_the_protocol_version(self):
        out = self.call("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}})["result"]
        self.assertEqual((out["protocolVersion"], out["serverInfo"]["name"]), ("2025-06-18", "modelfit"))
        self.assertIn("tools", out["capabilities"])
        self.assertIn("alias", out["instructions"])
        self.assertEqual(self.call("initialize", {"protocolVersion": "1999-01-01"})["result"]["protocolVersion"], mcp.PROTOCOL_VERSIONS[0])

    def test_notifications_and_ping(self):
        self.assertIsNone(mcp.handle(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}), self.b))
        self.assertEqual(self.call("ping"), {"jsonrpc": "2.0", "id": 1, "result": {}})

    def test_lists(self):
        self.assertEqual([t["name"] for t in self.call("tools/list")["result"]["tools"]], ["list_aliases", "get_alias_model", "get_alias_config"])
        self.assertEqual(len(self.call("resources/list")["result"]["resources"]), 2)
        self.assertEqual(self.call("prompts/list")["result"], {"prompts": []})

    def test_list_aliases_tool(self):
        out = self.call("tools/call", {"name": "list_aliases", "arguments": {}})["result"]
        self.assertFalse(out["isError"])
        self.assertEqual(out["structuredContent"]["aliases"]["Coding"], {"model": "a/b", "fallbacks": ["c/d", "e/f"], "fit": 91.25, "mode": "auto"})
        self.assertEqual(json.loads(out["content"][0]["text"]), out["structuredContent"])

    def test_get_alias_model_passes_request_needs(self):
        out = self.call("tools/call", {"name": "get_alias_model", "arguments": {"alias": "coding", "tools": True, "context": 50000}})["result"]
        self.assertEqual((out["structuredContent"]["model"], out["structuredContent"]["fallbacks"]), ("a/b", ["c/d"]))
        self.assertEqual(self.b.calls[-1], ("resolve", "coding", {"tools": True, "context": 50000}))

    def test_get_alias_config_json_and_env(self):
        out = self.call("tools/call", {"name": "get_alias_config", "arguments": {"aliases": ["Coding"]}})["result"]
        self.assertEqual(out["structuredContent"]["etag"], "abc")
        self.assertEqual(self.b.calls[-1], ("config", ["Coding"]))
        env = self.call("tools/call", {"name": "get_alias_config", "arguments": {"format": "env"}})["result"]
        text = env["content"][0]["text"]
        self.assertIn("MODELFIT_ALIAS_CODING=a/b\nMODELFIT_ALIAS_CODING_FALLBACKS=c/d,e/f", text)
        self.assertIn("MODELFIT_ALIAS_CHEAP_FAST=\n", text)
        self.assertNotIn("structuredContent", env)

    def test_backend_failures_are_tool_errors_bad_input_is_a_protocol_error(self):
        out = self.call("tools/call", {"name": "get_alias_config", "arguments": {"aliases": ["nope"]}})["result"]
        self.assertTrue(out["isError"])
        self.assertIn("no alias called 'nope'", out["content"][0]["text"])
        for params in ({"name": "nope"}, {"name": "get_alias_model", "arguments": {}},
                       {"name": "get_alias_config", "arguments": {"format": "xml"}},
                       {"name": "get_alias_model", "arguments": {"alias": "x", "context": -1}},
                       {"name": "list_aliases", "arguments": {"extra": 1}}):
            self.assertEqual(self.call("tools/call", params)["error"]["code"], mcp.INVALID_PARAMS, params)

    def test_resources_read(self):
        out = self.call("resources/read", {"uri": "modelfit://aliases/config.env"})["result"]["contents"][0]
        self.assertTrue(out["text"].startswith("# Modelfit alias config"))
        self.assertEqual(json.loads(self.call("resources/read", {"uri": "modelfit://aliases/config.json"})["result"]["contents"][0]["text"])["version"], 3)
        self.assertEqual(self.call("resources/read", {"uri": "file:///etc/passwd"})["error"]["code"], mcp.INVALID_PARAMS)

    def test_malformed_messages_and_batches(self):
        self.assertEqual(mcp.handle(b"{nope", self.b)["error"]["code"], mcp.PARSE_ERROR)
        self.assertEqual(mcp.handle("[]", self.b)["error"]["code"], mcp.INVALID_REQUEST)
        self.assertEqual(mcp.handle('{"id": 1, "method": "ping"}', self.b)["error"]["code"], mcp.INVALID_REQUEST)
        self.assertEqual(self.call("nope/nope")["error"]["code"], mcp.METHOD_NOT_FOUND)
        batch = mcp.handle(json.dumps([json.loads(rpc("ping", mid=1)), {"jsonrpc": "2.0", "method": "notifications/initialized"},
                                       json.loads(rpc("tools/list", mid=2))]), self.b)
        self.assertEqual([r["id"] for r in batch], [1, 2])


class EnvFormatTests(unittest.TestCase):
    def test_env_names(self):
        self.assertEqual(aliasconfig.env_name("Coding"), "MODELFIT_ALIAS_CODING")
        self.assertEqual(aliasconfig.env_name("long-context v2"), "MODELFIT_ALIAS_LONG_CONTEXT_V2")
        self.assertEqual(aliasconfig.env_name("!!"), "MODELFIT_ALIAS_X")

    def test_render(self):
        self.assertEqual(aliasconfig.render(CFG, "json")[1], "application/json")
        self.assertIn(b"MODELFIT_BASE_URL=https://x/v1", aliasconfig.render(CFG, "env")[0])
        with self.assertRaises(ValueError):
            aliasconfig.render(CFG, "yaml")


def mcp_call(client, method, params=None, headers=None, mid=1):
    return client.call("POST", "/mcp", raw=rpc(method, params, mid), headers={"X-Requested-With": "", **(headers or {})})


class SelfhostHttpTests(ServerCase):
    def test_alias_config_download(self):
        st, cfg, r = self.c.call("GET", "/v1/aliases/config")
        self.assertEqual((st, cfg["object"], cfg["schema"]), (200, "alias_config", 1))
        self.assertEqual(cfg["aliases"]["Cheap"]["model"], "acme/alpha-1")
        self.assertEqual(cfg["api"]["base_url"], f"http://127.0.0.1:{self.port}/v1")
        self.assertEqual(r.getheader("X-Modelfit-Config-Version"), str(cfg["version"]))
        etag = r.getheader("ETag")
        st, body, r = self.c.call("GET", "/v1/aliases/config", headers={"If-None-Match": etag})
        self.assertEqual((st, body), (304, b""))
        st, env, r = self.c.call("GET", "/v1/aliases/config?format=env&download=1")
        self.assertEqual((st, r.getheader("Content-Type")), (200, "text/plain; charset=utf-8"))
        self.assertIn(b"MODELFIT_ALIAS_CHEAP=acme/alpha-1\n", env)
        self.assertIn('filename="modelfit-aliases.env"', r.getheader("Content-Disposition"))
        self.assertNotEqual(r.getheader("ETag"), etag)
        self.assertEqual(self.c.call("GET", "/v1/aliases/config?aliases=cheap")[1]["aliases"].keys(), {"Cheap"})
        self.assertEqual(self.c.call("GET", "/v1/aliases/config?aliases=Nope")[0], 404)
        self.assertEqual(self.c.call("GET", "/v1/aliases/config?format=xml")[0], 400)

    def test_mcp_over_http(self):
        st, out, r = mcp_call(self.c, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}})
        self.assertEqual((st, out["result"]["serverInfo"]["name"]), (200, "modelfit"))
        st, body, _ = self.c.call("POST", "/mcp", raw=json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}))
        self.assertEqual((st, body), (202, b""))
        out = mcp_call(self.c, "tools/call", {"name": "list_aliases", "arguments": {}})[1]["result"]
        self.assertEqual(out["structuredContent"]["aliases"]["Cheap"]["model"], "acme/alpha-1")
        out = mcp_call(self.c, "tools/call", {"name": "get_alias_model", "arguments": {"alias": "cheap", "context": 999999999}})[1]["result"]
        self.assertIsNone(out["structuredContent"]["model"])
        out = mcp_call(self.c, "tools/call", {"name": "get_alias_model", "arguments": {"alias": "Nope"}})[1]["result"]
        self.assertTrue(out["isError"])
        self.assertEqual(mcp_call(self.c, "tools/list", headers={"Origin": "https://evil.example"})[0], 403)
        self.assertEqual(self.c.call("GET", "/mcp")[0], 405)
        self.assertEqual(self.c.call("POST", "/mcp", raw="{oops")[1]["error"]["code"], mcp.PARSE_ERROR)
        st, _, _ = self.c.call("POST", "/mcp", raw=rpc("ping"), headers={"Content-Type": "text/plain", "X-Requested-With": ""})
        self.assertEqual(st, 403)  # a cross-site form post cannot reach it

    def test_stdio_bridge(self):
        lines = [rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}}, 1),
                 json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
                 rpc("tools/call", {"name": "get_alias_config", "arguments": {"format": "env"}}, 2), ""]
        env = {**os.environ, "MODELFIT_URL": f"http://127.0.0.1:{self.port}", "MODELFIT_API_KEY": "", "NO_PROXY": "*", "no_proxy": "*"}
        p = subprocess.run([sys.executable, "-I", BRIDGE], input="\n".join(lines), capture_output=True, text=True, env=env, timeout=30)
        out = [json.loads(x) for x in p.stdout.splitlines()]
        self.assertEqual([o["id"] for o in out], [1, 2], p.stderr)
        self.assertIn("MODELFIT_ALIAS_CHEAP=acme/alpha-1", out[1]["result"]["content"][0]["text"])

    def test_stdio_bridge_reports_unreachable_servers_as_rpc_errors(self):
        env = {**os.environ, "MODELFIT_URL": "http://127.0.0.1:9", "NO_PROXY": "*", "no_proxy": "*"}
        p = subprocess.run([sys.executable, "-I", BRIDGE], input=rpc("tools/list", mid=7) + "\n", capture_output=True, text=True, env=env, timeout=30)
        out = json.loads(p.stdout)
        self.assertEqual(out["id"], 7)
        self.assertIn("could not reach", out["error"]["message"])

    def test_bridge_is_downloadable(self):
        st, body, r = self.c.call("GET", "/downloads/modelfit_mcp.py")
        self.assertEqual(st, 200)
        self.assertIn(b"MODELFIT_API_KEY", body)


class CloudHttpTests(ServerCase):
    MODE = "cloud"

    def setUp(self):
        super().setUp()
        self.c.call("POST", "/api/auth/signup", {"email": f"m{time.time_ns()}@example.com", "password": "correcthorse"})
        self.key = self.c.call("POST", "/api/keys", {"name": "agent"})[1]["key"]
        self.ws = self.c.call("GET", "/api/me")[1]["workspace"]["id"]
        self.agent = Client(self.port)

    def test_needs_a_key(self):
        self.assertEqual(self.agent.call("GET", "/v1/aliases/config")[0], 401)
        self.assertEqual(mcp_call(self.agent, "tools/list")[0], 401)
        self.assertEqual(mcp_call(self.agent, "tools/list", headers={"Authorization": "Bearer mf_live_bad"})[0], 401)

    @helpers.capped_free
    def test_key_access_and_metering(self):
        h = {"Authorization": f"Bearer {self.key}"}
        st, cfg, r = self.agent.call("GET", "/v1/aliases/config", headers=h)
        self.assertEqual((st, r.getheader("X-RateLimit-Remaining")), (200, "999"))
        self.assertIn("Cheap", cfg["aliases"])
        mcp_call(self.agent, "initialize", {"protocolVersion": "2025-06-18"}, headers=h)
        mcp_call(self.agent, "tools/list", headers=h)
        self.assertEqual(db.usage_today(self.ws, "api"), 1)  # discovery is free; data reads are metered
        out = mcp_call(self.agent, "tools/call", {"name": "list_aliases", "arguments": {}}, headers=h)[1]["result"]
        self.assertFalse(out["isError"])
        self.assertEqual(db.usage_today(self.ws, "api"), 2)
        db.run("UPDATE usage SET count=1000 WHERE workspace_id=?", self.ws)
        out = mcp_call(self.agent, "tools/call", {"name": "list_aliases", "arguments": {}}, headers=h)[1]["result"]
        self.assertTrue(out["isError"])
        self.assertIn("daily limit", out["content"][0]["text"])
        self.assertEqual(self.agent.call("GET", "/v1/aliases/config", headers=h)[0], 429)


if __name__ == "__main__":
    unittest.main()
