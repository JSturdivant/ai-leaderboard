"""Chooser Modes (docs/CHOOSER_MODES.md): storage and validation, /v1/choose/modes, the plugin download and the installer."""

import gzip
import hashlib
import inspect
import io
import json
import os
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import server
from lom import chooser, tenants, weights as W
from tests.test_server import Client, ServerCase

DEFAULT_PRESET = {"note": "Balanced.", "max_cost": 2.0, "weights": {"coding": 0.5, "reasoning": 0.5},
                  "tradeoff": {"performance": 0.5, "cost": 0.3, "speed": 0.2}}


def with_default_preset(cls):
    """Give the test config the `Default` preset (the real config.json has it)."""
    cls.env.cfg["aliases"] = {"Default": DEFAULT_PRESET, **cls.env.cfg["aliases"]}


class SettingsValidationTests(unittest.TestCase):
    def test_tradeoff_is_normalised(self):
        self.assertEqual(W.parse_tradeoff({"performance": 2, "cost": 1, "speed": 1}), {"performance": 0.5, "cost": 0.25, "speed": 0.25})
        self.assertEqual(W.parse_tradeoff({"cost": 1}), {"performance": 0.0, "cost": 1.0, "speed": 0.0})
        self.assertIsNone(W.parse_tradeoff(None))
        for bad in ({"performance": -1}, {"performance": 0, "cost": 0, "speed": 0}, {"quality": 1}, {"cost": "x"}, [1]):
            with self.assertRaises(ValueError, msg=bad):
                W.parse_tradeoff(bad)

    def test_alias_def_keeps_a_valid_tradeoff(self):
        d = W.parse_alias_def("X", {"weights": {"coding": 1}, "tradeoff": {"performance": 1, "cost": 1}}, {"coding": {}})
        self.assertEqual(d["tradeoff"], {"performance": 0.5, "cost": 0.5, "speed": 0.0})
        with self.assertRaises(ValueError):
            W.parse_alias_def("X", {"weights": {"coding": 1}, "tradeoff": {"cost": -1}}, {"coding": {}})

    def test_mode_settings(self):
        ok = tenants.parse_mode_settings({
            "tradeoff": {"performance": 3, "cost": 1},
            "constraints": {"exclude_models": ["a/b", "a/b", " c/d "], "max_cost_per_request": 0.05, "providers": ["OpenRouter"],
                            "max_blended_cost": 9},  # alias-level: ignored here
            "options": {"reasoning_effort": "high", "max_reasoning_effort": "xhigh", "min_switch_gain": 5, "sufficiency": 0.5}},
            universe={"openrouter", "anthropic"})
        self.assertEqual(ok["tradeoff"], {"performance": 0.75, "cost": 0.25, "speed": 0.0})
        self.assertEqual(ok["constraints"], {"exclude_models": ["a/b", "c/d"], "max_cost_per_request": 0.05, "providers": ["openrouter"]})
        self.assertEqual(ok["options"]["sufficiency"], 0.5)
        self.assertEqual(tenants.parse_mode_settings({"options": {"sufficiency": "auto", "reasoning_effort": "off"}})["options"],
                         {"sufficiency": "auto", "reasoning_effort": "off"})

    def test_mode_settings_reject_bad_input(self):
        bad = [({"nope": 1}, "nope"), ({"tradeoff": {"cost": -2}}, "tradeoff"), ({"constraints": {"wat": 1}}, "wat"),
               ({"constraints": {"models": "a/b"}}, "models"), ({"constraints": {"max_cost_per_request": -1}}, "max_cost_per_request"),
               ({"constraints": {"providers": ["openai"]}}, "openai"), ({"options": {"reasoning_effort": "max"}}, "reasoning_effort"),
               ({"options": {"max_reasoning_effort": "auto"}}, "max_reasoning_effort"), ({"options": {"min_switch_gain": 101}}, "min_switch_gain"),
               ({"options": {"sufficiency": 2}}, "sufficiency"), ({"options": {"whatever": 1}}, "whatever"), ("x", "object")]
        for raw, word in bad:
            with self.assertRaises(ValueError, msg=raw) as cm:
                tenants.parse_mode_settings(raw, universe={"openrouter"})
            self.assertIn(word, str(cm.exception))
        # stored data is cleaned, never raising
        kept = tenants.parse_mode_settings({"constraints": {"wat": 1, "models": ["a/b"]}, "options": {"sufficiency": 9}}, strict=False)
        self.assertEqual(kept, {"constraints": {"models": ["a/b"]}, "options": {}})


class SelfhostModesTests(ServerCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        with_default_preset(cls)
        cls.env.cfg["aliases"]["Cheap"] = {**cls.env.cfg["aliases"]["Cheap"], "tradeoff": {"performance": 0.2, "cost": 0.6, "speed": 0.2}}
        cls.auth = {"X-Requested-With": ""}

    def setUp(self):
        super().setUp()
        ws = tenants.selfhost_workspace()
        # reset the chooser settings and any saved modes between tests
        data, _, _ = tenants.get_settings(ws["id"])
        for n in list(data["alias_defs"]):
            if n not in ("Default", "Cheap", "Free"):
                tenants.remove_alias(ws, n)
        data, _, _ = tenants.get_settings(ws["id"])
        data["chooser"] = {"default_mode": None, "modes": {}}
        tenants._put(ws["id"], data)

    def modes(self):
        st, out, _ = self.c.call("GET", "/v1/choose/modes")
        self.assertEqual(st, 200, out)
        return out, {m["name"]: m for m in out["data"]}

    def test_listing_shape(self):
        body, by = self.modes()
        self.assertEqual((body["object"], body["default_mode"], body["poll_seconds"]), ("list", "Default", 900))
        self.assertEqual(body["client"]["manifest_url"], "/v1/choose/client")
        self.assertEqual(set(by), {"Default", "Cheap", "Free"})
        m = by["Cheap"]
        self.assertEqual((m["source"], m["is_default"]), ("workspace", False))
        self.assertTrue(by["Default"]["is_default"])
        self.assertEqual(m["tradeoff"], {"performance": 0.2, "cost": 0.6, "speed": 0.2})
        self.assertEqual(set(m["constraints"]), set(tenants.CONSTRAINT_DEFAULTS))
        self.assertEqual(m["constraints"]["max_blended_cost"], 1.0)
        self.assertEqual(m["options"], tenants.OPTION_DEFAULTS)
        self.assertTrue(set(m["performance"]) <= {"coding", "reasoning"})
        self.assertIn(by["Free"]["constraints"]["free"], (True,))
        dm = m["default_model"]
        if dm:
            self.assertEqual(set(dm), {"model", "provider", "request_model", "pinned"})
            self.assertFalse(dm["pinned"])

    def test_etag_and_304(self):
        st, _, r = self.c.call("GET", "/v1/choose/modes")
        etag = r.getheader("ETag")
        self.assertTrue(etag)
        st, body, r2 = self.c.call("GET", "/v1/choose/modes", headers={"If-None-Match": etag})
        self.assertEqual((st, body), (304, b""))
        self.assertEqual(r2.getheader("ETag"), etag)
        self.assertEqual(self.c.call("PUT", "/api/workspace/chooser", {"modes": {"Cheap": {"tradeoff": {"cost": 1}}}})[0], 200)
        st, _, r3 = self.c.call("GET", "/v1/choose/modes", headers={"If-None-Match": etag})
        self.assertEqual(st, 200)
        self.assertNotEqual(r3.getheader("ETag"), etag)

    def test_web_endpoint_matches(self):
        a = self.c.call("GET", "/api/chooser/modes")[1]
        b = self.modes()[0]
        self.assertEqual(a, b)

    def test_put_chooser_stores_and_replaces_groups(self):
        st, out, _ = self.c.call("PUT", "/api/workspace/chooser", {
            "default_mode": "cheap",
            "modes": {"Cheap": {"tradeoff": {"performance": 1, "cost": 1, "speed": 2},
                                "constraints": {"exclude_models": ["x/y"], "max_cost_per_request": 0.01},
                                "options": {"reasoning_effort": "low"}}}})
        self.assertEqual(st, 200, out)
        by = {m["name"]: m for m in out["data"]}
        self.assertEqual(out["default_mode"], "Cheap")
        self.assertTrue(by["Cheap"]["is_default"])
        self.assertEqual(by["Cheap"]["tradeoff"], {"performance": 0.25, "cost": 0.25, "speed": 0.5})
        self.assertEqual(by["Cheap"]["constraints"]["exclude_models"], ["x/y"])
        self.assertEqual(by["Cheap"]["options"]["reasoning_effort"], "low")
        # only the groups given are replaced
        out = self.c.call("PUT", "/api/workspace/chooser", {"modes": {"Cheap": {"options": {"sufficiency": 0.8}}}})[1]
        cheap = {m["name"]: m for m in out["data"]}["Cheap"]
        self.assertEqual((cheap["options"]["reasoning_effort"], cheap["options"]["sufficiency"]), ("auto", 0.8))
        self.assertEqual(cheap["constraints"]["exclude_models"], ["x/y"])
        # tradeoff null = automatic
        out = self.c.call("PUT", "/api/workspace/chooser", {"modes": {"Cheap": {"tradeoff": None}}})[1]
        self.assertIsNone({m["name"]: m for m in out["data"]}["Cheap"]["tradeoff"])
        ws = self.c.call("GET", "/api/workspace")[1]
        self.assertEqual(ws["chooser"]["default_mode"], "Cheap")
        self.assertIn("Cheap", ws["chooser"]["modes"])
        # null default_mode goes back to Default
        out = self.c.call("PUT", "/api/workspace/chooser", {"default_mode": None})[1]
        self.assertEqual(out["default_mode"], "Default")

    def test_saved_priorities_rank_best_fit(self):
        self.assertEqual(self.c.call("PUT", "/api/workspace/chooser", {"modes": {"Cheap": {"tradeoff": {"cost": 1}}}})[0], 200)
        cheap = self.c.call("GET", "/api/workspace")[1]["recommendations"]["aliases"]["Cheap"]
        self.assertEqual(cheap["priorities"], {"performance": 0.0, "cost": 1.0, "speed": 0.0})
        costs = [p["cost"]["blended"] for p in cheap["picks"]]
        self.assertEqual(costs, sorted(costs))                       # cost-only priorities: cheapest first
        self.assertTrue(all(c <= 1.0 for c in costs))               # never past the price limit
        self.assertTrue(all(p["score"] is not None for p in cheap["picks"]))
        self.assertEqual(self.c.call("PUT", "/api/workspace/chooser", {"modes": {"Cheap": {"tradeoff": {"performance": 1}}}})[0], 200)
        cheap = self.c.call("GET", "/api/workspace")[1]["recommendations"]["aliases"]["Cheap"]
        self.assertEqual([p["score"] for p in cheap["picks"]], [p["fit"] for p in cheap["picks"]])  # performance only: score = fit

    def test_put_chooser_validates(self):
        for bad in ({"default_mode": "Nope"}, {"modes": {"Nope": {}}}, {"modes": {"Cheap": {"tradeoff": {"cost": -1}}}},
                    {"modes": {"Cheap": {"constraints": {"providers": ["nonesuch"]}}}}, {"modes": []}, {"other": 1}, {"modes": {"Cheap": {"options": {"sufficiency": 5}}}}):
            st, out, _ = self.c.call("PUT", "/api/workspace/chooser", bad)
            self.assertEqual(st, 400, bad)
        st, out, _ = self.c.call("PUT", "/api/workspace/chooser", {"modes": {"Cheap": {"options": {"sufficiency": 5}}}})
        self.assertIn("modes.Cheap", out["error"])
        self.assertIn("sufficiency", out["error"])

    def test_save_mode_create_conflict_overwrite_and_base(self):
        st, m, _ = self.c.call("POST", "/v1/choose/modes", {
            "name": "Review", "note": "Code review", "performance": {"coding": 3, "reasoning": 1},
            "tradeoff": {"performance": 0.6, "cost": 0.2, "speed": 0.2},
            "constraints": {"max_blended_cost": 2, "min_context": 64000, "require_tools": True, "exclude_vendors": ["bad"]},
            "options": {"min_switch_gain": 3}}, headers=self.auth)
        self.assertEqual(st, 201, m)
        self.assertEqual((m["name"], m["source"], m["note"]), ("Review", "workspace", "Code review"))
        self.assertEqual(m["constraints"]["max_blended_cost"], 2)
        self.assertEqual((m["constraints"]["min_context"], m["constraints"]["require_tools"]), (64000, True))
        self.assertEqual(m["constraints"]["exclude_vendors"], ["bad"])
        self.assertEqual(m["options"]["min_switch_gain"], 3)
        self.assertEqual(m["tradeoff"], {"performance": 0.6, "cost": 0.2, "speed": 0.2})
        self.assertIn("Review", self.modes()[1])
        st, out, _ = self.c.call("POST", "/v1/choose/modes", {"name": "review", "performance": {"coding": 1}}, headers=self.auth)
        self.assertEqual(st, 409, out)
        st, m2, _ = self.c.call("POST", "/v1/choose/modes", {"name": "review", "performance": {"coding": 1}, "overwrite": True}, headers=self.auth)
        self.assertEqual((st, m2["name"], m2["performance"]), (201, "Review", {"coding": 1}))
        # copy from a base mode and tweak
        st, m3, _ = self.c.call("POST", "/v1/choose/modes", {"name": "Cheap2", "base": "cheap", "tradeoff": {"cost": 1}}, headers=self.auth)
        self.assertEqual(st, 201, m3)
        self.assertEqual(m3["constraints"]["max_blended_cost"], 1.0)
        self.assertEqual(m3["tradeoff"], {"performance": 0.0, "cost": 1.0, "speed": 0.0})
        self.assertEqual(m3["performance"], {k: v for k, v in self.modes()[1]["Cheap"]["performance"].items()})
        # validation
        for bad in ({"name": "!!"}, {"name": "NoMix"}, {"name": "X", "performance": {"nope": 1}}, {"name": "X", "base": "zzz"},
                    {"name": "X", "performance": {"coding": 1}, "tradeoff": {"cost": -1}}):
            self.assertEqual(self.c.call("POST", "/v1/choose/modes", bad, headers=self.auth)[0], 400, bad)

    def test_removing_an_alias_drops_its_mode_and_default(self):
        self.c.call("POST", "/v1/choose/modes", {"name": "Tmp", "performance": {"coding": 1}}, headers=self.auth)
        self.c.call("PUT", "/api/workspace/chooser", {"default_mode": "Tmp", "modes": {"Tmp": {"options": {"reasoning_effort": "high"}}}})
        self.assertEqual(self.modes()[0]["default_mode"], "Tmp")
        self.assertEqual(self.c.call("DELETE", "/api/workspace/aliases/Tmp")[0], 200)
        body, by = self.modes()
        self.assertEqual(body["default_mode"], "Default")
        self.assertNotIn("Tmp", by)
        ws = tenants.selfhost_workspace()
        self.assertNotIn("Tmp", tenants.get_settings(ws["id"])[0]["chooser"]["modes"])

    @unittest.skipUnless("modes" in inspect.signature(chooser.parse).parameters, "the mode-aware chooser has not landed")
    def test_choose_reports_the_mode(self):
        st, out, _ = self.c.call("POST", "/v1/choose", {"prompt": "write a sorting function", "mode": "cheap"}, headers=self.auth)
        self.assertEqual(st, 200, out)
        self.assertEqual(out["mode"]["name"], "Cheap")


class CloudModesTests(ServerCase):
    MODE = "cloud"

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        with_default_preset(cls)

    def key(self):
        c = Client(self.port)
        st, out, _ = c.call("POST", "/api/auth/signup", {"email": f"m{os.urandom(4).hex()}@example.com", "password": "correcthorse", "name": "Ada"})
        self.assertEqual(st, 201, out)
        st, k, _ = c.call("POST", "/api/keys", {"name": "agent"})
        self.assertEqual(st, 201, k)
        return c, {"Authorization": f"Bearer {k['key']}", "X-Requested-With": ""}

    def test_install_code_is_single_use_and_becomes_a_key(self):
        c, _ = self.key()
        st, out, _ = c.call("POST", "/api/hermes/install-code", {})
        self.assertEqual(st, 201, out)
        self.assertTrue(out["code"].startswith("mfi_"))
        self.assertIn(f"/install/hermes | sh -s -- --code {out['code']}", out["command"])
        self.assertEqual(out["expires_in"], 900)
        anon = Client(self.port)
        hdrs = {"X-Requested-With": ""}                                     # what curl sends: JSON, no CSRF header
        st, k, _ = anon.call("POST", "/v1/choose/install", {"code": out["code"], "profile": "work", "host": "box;rm -rf"}, headers=hdrs)
        self.assertEqual(st, 200, k)
        self.assertTrue(k["key"].startswith("mf_live_"))
        self.assertEqual(k["name"], "Hermes · work · boxrm-rf")
        keys = c.call("GET", "/api/keys")[1]["keys"]
        self.assertIn("Hermes · work · boxrm-rf", [x["name"] for x in keys])
        st, modes, _ = anon.call("GET", "/v1/choose/modes", headers={"Authorization": f"Bearer {k['key']}", **hdrs})
        self.assertEqual(st, 200, modes)
        st, again, _ = anon.call("POST", "/v1/choose/install", {"code": out["code"]}, headers=hdrs)
        self.assertEqual(st, 400)
        self.assertIn("already used or expired", again["error"])
        self.assertEqual(anon.call("POST", "/v1/choose/install", {"code": "mfi_nope"}, headers=hdrs)[0], 400)
        self.assertEqual(anon.call("POST", "/api/hermes/install-code", {})[0], 401)

    def test_install_code_expires(self):
        c, _ = self.key()
        code = c.call("POST", "/api/hermes/install-code", {})[1]["code"]
        from lom import db
        db.run("UPDATE auth_tokens SET expires_at=? WHERE kind='install'", 1.0)
        st, out, _ = Client(self.port).call("POST", "/v1/choose/install", {"code": code}, headers={"X-Requested-With": ""})
        self.assertEqual(st, 400, out)

    def test_beta_key_gets_presets_only_and_cannot_save(self):
        hdrs = {"Authorization": "Bearer mf_beta_public", "X-Requested-With": ""}
        st, out, _ = Client(self.port).call("GET", "/v1/choose/modes", headers=hdrs)
        self.assertEqual(st, 200, out)
        self.assertEqual(out["default_mode"], "Default")
        self.assertTrue(out["data"] and all(m["source"] == "preset" for m in out["data"]))
        self.assertEqual([m["name"] for m in out["data"] if m["is_default"]], ["Default"])
        st, out, _ = Client(self.port).call("POST", "/v1/choose/modes", {"name": "X", "performance": {"coding": 1}}, headers=hdrs)
        self.assertEqual(st, 403, out)

    def test_workspace_without_default_lists_the_preset_and_adds_it_on_save(self):
        c, hdrs = self.key()
        st, out, _ = c.call("GET", "/v1/choose/modes", headers=hdrs)
        by = {m["name"]: m for m in out["data"]}
        self.assertEqual(out["default_mode"], "Default")
        self.assertEqual(by["Default"]["source"], "preset")
        self.assertEqual(by["Cheap"]["source"], "workspace")
        self.assertEqual(by["Default"]["tradeoff"], DEFAULT_PRESET["tradeoff"])
        self.assertEqual(c.call("GET", "/api/workspace")[1]["alias_defs"].keys(), {"Cheap"})
        st, out, _ = c.call("PUT", "/api/workspace/chooser", {"modes": {"Default": {"tradeoff": {"performance": 1}}}})
        self.assertEqual(st, 200, out)
        by = {m["name"]: m for m in out["data"]}
        self.assertEqual(by["Default"]["source"], "workspace")
        self.assertEqual(by["Default"]["tradeoff"], {"performance": 1.0, "cost": 0.0, "speed": 0.0})
        self.assertIn("Default", c.call("GET", "/api/workspace")[1]["alias_defs"])
        # removing it makes the preset virtual again
        c.call("DELETE", "/api/workspace/aliases/Default")
        by = {m["name"]: m for m in c.call("GET", "/api/chooser/modes")[1]["data"]}
        self.assertEqual(by["Default"]["source"], "preset")

    def test_workspace_key_saves_modes_with_etag(self):
        c, hdrs = self.key()
        anon = Client(self.port)
        st, _, r = anon.call("GET", "/v1/choose/modes", headers=hdrs)
        etag = r.getheader("ETag")
        self.assertEqual(anon.call("GET", "/v1/choose/modes", headers={**hdrs, "If-None-Match": etag})[0], 304)
        st, m, _ = anon.call("POST", "/v1/choose/modes", {"name": "Mine", "performance": {"coding": 1}}, headers=hdrs)
        self.assertEqual(st, 201, m)
        self.assertEqual(anon.call("POST", "/v1/choose/modes", {"name": "Mine", "performance": {"coding": 1}}, headers=hdrs)[0], 409)
        st, out, r2 = anon.call("GET", "/v1/choose/modes", headers={**hdrs, "If-None-Match": etag})
        self.assertEqual(st, 200)
        self.assertIn("Mine", [x["name"] for x in out["data"]])

    def test_providers_must_be_approved_by_the_workspace(self):
        c, hdrs = self.key()
        self.assertEqual(c.call("PUT", "/api/providers", {"approved": ["openrouter"]})[0], 200)
        st, out, _ = c.call("PUT", "/api/workspace/chooser", {"modes": {"Cheap": {"constraints": {"providers": ["anthropic"]}}}})
        self.assertEqual(st, 400, out)
        st, out, _ = c.call("PUT", "/api/workspace/chooser", {"modes": {"Cheap": {"constraints": {"providers": ["openrouter"]}}}})
        self.assertEqual(st, 200, out)

    def test_guest_gets_the_presets_in_the_app(self):
        st, out, _ = Client(self.port).call("GET", "/api/chooser/modes")
        self.assertEqual(st, 200)
        self.assertTrue(all(m["source"] == "preset" for m in out["data"]))
        self.assertEqual(Client(self.port).call("PUT", "/api/workspace/chooser", {})[0], 401)


class PluginDeliveryTests(ServerCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.plugin = tempfile.TemporaryDirectory()
        d = Path(cls.plugin.name) / "lom-chooser"
        (d / "skills" / "x").mkdir(parents=True)
        (d / "__pycache__").mkdir()
        (d / ".cache").mkdir()
        (d / "plugin.yaml").write_text('name: lom-chooser\nversion: "9.8.7"\n')
        (d / "__init__.py").write_text("print('hi')\n")
        (d / "skills" / "x" / "SKILL.md").write_text("# x\n")
        (d / "__pycache__" / "a.cpython-39.pyc").write_bytes(b"junk")
        (d / ".cache" / "modes.json").write_text("{}")
        cls.dir = d
        cls.patch = mock.patch.dict(os.environ, {"LOM_PLUGIN_DIR": str(d)})
        cls.patch.start()

    @classmethod
    def tearDownClass(cls):
        cls.patch.stop()
        cls.plugin.cleanup()
        super().tearDownClass()

    def test_tarball_is_deterministic_and_matches_the_manifest(self):
        st, man, _ = self.c.call("GET", "/v1/choose/client")
        self.assertEqual(st, 200, man)
        self.assertEqual((man["name"], man["version"], man["tarball"]["url"]), ("lom-chooser", "9.8.7", "/downloads/lom-chooser.tar.gz"))
        st, tar1, r = self.c.call("GET", "/downloads/lom-chooser.tar.gz")
        self.assertEqual(st, 200)
        self.assertEqual(hashlib.sha256(tar1).hexdigest(), man["tarball"]["sha256"])
        # a cold cache rebuilds the identical bytes
        server._plugin_cache.update(sig=None, tar=None, files=None)
        tar2 = self.c.call("GET", "/downloads/lom-chooser.tar.gz")[1]
        self.assertEqual(tar1, tar2)
        with tarfile.open(fileobj=io.BytesIO(gzip.decompress(tar1))) as t:
            names = t.getnames()
            self.assertTrue(all(n == "lom-chooser" or n.startswith("lom-chooser/") for n in names), names)
            self.assertFalse([n for n in names if "__pycache__" in n or ".cache" in n or n.endswith(".pyc")], names)
            self.assertIn("lom-chooser/skills/x/SKILL.md", names)
            self.assertTrue(all(m.mtime == 0 and m.uid == 0 and m.gid == 0 for m in t.getmembers()))
            body = t.extractfile("lom-chooser/__init__.py").read()
        self.assertEqual(sorted(f["path"] for f in man["files"]), ["__init__.py", "plugin.yaml", "skills/x/SKILL.md"])
        self.assertEqual({f["path"]: f["sha256"] for f in man["files"]}["__init__.py"], hashlib.sha256(body).hexdigest())

    def test_a_changed_file_changes_the_bundle(self):
        before = self.c.call("GET", "/v1/choose/client")[1]["tarball"]["sha256"]
        (self.dir / "__init__.py").write_text("print('changed, and longer')\n")
        try:
            self.assertNotEqual(self.c.call("GET", "/v1/choose/client")[1]["tarball"]["sha256"], before)
        finally:
            (self.dir / "__init__.py").write_text("print('hi')\n")

    def test_latest_version_is_advertised_in_the_mode_list(self):
        self.assertEqual(self.c.call("GET", "/v1/choose/modes", headers={"X-Requested-With": ""})[1]["client"]["latest_version"], "9.8.7")

    def test_installer_gets_the_base_url(self):
        with tempfile.TemporaryDirectory() as t:
            script = Path(t) / "install-hermes.sh"
            script.write_text('#!/bin/sh\nBASE="__LOM_BASE_URL__"\necho "$BASE" "__LOM_BASE_URL__"\n')
            with mock.patch.object(server, "INSTALLER", script):
                st, body, r = self.c.call("GET", "/install/hermes")
            self.assertEqual(st, 200)
            self.assertTrue(r.getheader("Content-Type").startswith("text/x-shellscript"))
            self.assertNotIn(b"__LOM_BASE_URL__", body)
            self.assertIn(f"http://127.0.0.1:{self.port}".encode(), body)
            with mock.patch.object(server, "INSTALLER", Path(t) / "missing.sh"):
                st, body, _ = self.c.call("GET", "/install/hermes")
            self.assertEqual(st, 404)
            self.assertIn(b"not available", body)

    def test_missing_plugin_says_how_to_fix_it(self):
        with mock.patch.dict(os.environ, {"LOM_PLUGIN_DIR": "/nonexistent/plugin"}), \
                mock.patch.object(server, "plugin_dir", return_value=None):
            st, body, _ = self.c.call("GET", "/v1/choose/client")
            self.assertEqual(st, 404)
            self.assertIn("LOM_PLUGIN_DIR", body["error"])
            self.assertIn("integrations/hermes/lom-chooser", body["error"])

    def test_missing_plugin_is_a_404(self):
        with mock.patch.dict(os.environ, {"LOM_PLUGIN_DIR": "/nonexistent/plugin"}), \
                mock.patch.object(server, "plugin_dir", return_value=None):
            self.assertEqual(self.c.call("GET", "/v1/choose/client")[0], 404)
            self.assertEqual(self.c.call("GET", "/downloads/lom-chooser.tar.gz")[0], 404)


class PluginDirResolutionTests(unittest.TestCase):
    """Where server.plugin_dir() looks: a stale LOM_PLUGIN_DIR must never hide a deployed plugin."""

    def test_env_dir_wins_when_it_exists(self):
        with tempfile.TemporaryDirectory() as t:
            d = Path(t) / "plugin-here"
            d.mkdir()
            with mock.patch.dict(os.environ, {"LOM_PLUGIN_DIR": str(d)}):
                self.assertEqual(server.plugin_dir(), d)

    def test_stale_env_dir_falls_back_to_a_deployed_integrations_tree(self):
        with tempfile.TemporaryDirectory() as t:
            d = Path(t) / "integrations" / "hermes" / "lom-chooser"
            d.mkdir(parents=True)
            (d / "plugin.yaml").write_text('name: lom-chooser\nversion: "1.0.0"\n')
            with mock.patch.dict(os.environ, {"LOM_PLUGIN_DIR": str(Path(t) / "gone")}), \
                    mock.patch.object(server, "ROOT", Path(t) / "app"):
                self.assertEqual(server.plugin_dir(), d)

    def test_bundle_served_from_the_fallback_dir(self):
        with tempfile.TemporaryDirectory() as t:
            d = Path(t) / "integrations" / "hermes" / "lom-chooser"
            d.mkdir(parents=True)
            (d / "__init__.py").write_text("print('hi')\n")
            (d / "plugin.yaml").write_text('name: lom-chooser\nversion: "1.0.0"\n')
            with mock.patch.dict(os.environ, {"LOM_PLUGIN_DIR": str(Path(t) / "gone")}), \
                    mock.patch.object(server, "ROOT", Path(t) / "app"):
                server._plugin_cache.update(sig=None, tar=None, files=None)
                tar, files, version = server.plugin_bundle()
            self.assertEqual(version, "1.0.0")
            self.assertEqual(sorted(f["path"] for f in files), ["__init__.py", "plugin.yaml"])


if __name__ == "__main__":
    unittest.main()
