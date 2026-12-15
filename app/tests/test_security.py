"""Sensitive data at rest and in transit: sealing, credential scrubbing, webhook SSRF guards, trusted client IPs,
file permissions, retention, and the leaks one-time links must not have (logs, analytics, Referer)."""

import ipaddress
import json
import logging
import os
import socket
import stat
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import server
from lom import auth, chooserlog, chooserreport, db, housekeeping, mail, redact, secretbox, settings, tenants, tracking
from tests import helpers
from tests.test_server import Client, ServerCase


class SecretboxTests(unittest.TestCase):
    def setUp(self):
        self.env = helpers.Env()
        self.addCleanup(self.env.stop)

    def test_round_trip_and_randomised(self):
        for text in ("", "whsec_abc", "ünïcødé ✓", "x" * 200_000):
            sealed = secretbox.seal(text)
            self.assertTrue(secretbox.is_sealed(sealed))
            self.assertEqual(secretbox.open_(sealed), text)
        self.assertNotEqual(secretbox.seal("same"), secretbox.seal("same"))  # a fresh nonce every time
        self.assertNotIn("whsec_abc", secretbox.seal("whsec_abc"))

    def test_tampering_and_another_key_are_refused(self):
        sealed = secretbox.seal("secret value")
        flipped = sealed[:-2] + ("A" if sealed[-2] != "A" else "B") + sealed[-1]
        self.assertIsNone(secretbox.open_(flipped))
        self.assertIsNone(secretbox.open_("sb1.not base64!"))
        self.assertIsNone(secretbox.open_("sb1."))
        prev = settings.get()
        settings.set_current(settings.load({"LOM_DB": str(prev.db_path), "LOM_SECRET_KEY": "y" * 40}))
        try:
            self.assertIsNone(secretbox.open_(sealed))
        finally:
            settings.set_current(prev)
        self.assertEqual(secretbox.open_(sealed), "secret value")

    def test_reveal_passes_legacy_plaintext_through(self):
        self.assertEqual(secretbox.reveal("whsec_plain"), "whsec_plain")
        self.assertIsNone(secretbox.reveal(None))
        self.assertEqual(secretbox.reveal(secretbox.seal("x")), "x")


class RedactTests(unittest.TestCase):
    SECRETS = {
        "openai": "sk-proj-" + "a1B2c3D4" * 5, "anthropic": "sk-ant-api03-" + "Zz9_" * 8, "openrouter": "sk-or-v1-" + "ab12" * 10,
        "stripe": "sk_live_" + "4eC39HqLyjWDarjtT1zdp7dc", "aws": "AKIAIOSFODNN7EXAMPLE", "github": "ghp_" + "x1Y2" * 9,
        "slack": "xoxb-123456789012-abcdefABCDEF", "google": "AIza" + "S" * 35, "lom": "mf_live_" + "q" * 43,
        "hf": "hf_" + "abcDEF123" * 4, "jwt": "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N",
    }

    def test_known_formats_are_scrubbed_and_json_stays_valid(self):
        content = "\n".join(f"{k}={v}" for k, v in self.SECRETS.items())
        content += "\nAuthorization: Bearer abcdefghijklmnopqrstuvwxyz012345\n-----BEGIN RSA PRIVATE KEY-----\nMIIE\n-----END RSA PRIVATE KEY-----"
        body = {"messages": [{"role": "tool", "content": content},
                             {"role": "tool", "content": json.dumps({"api_key": "plainvalue123", "input_tokens": 7})}],
                "tools": [{"function": {"name": "deploy", "arguments": {"password": "hunter2hunter2"}}}],
                "metadata": {"input_tokens": 1234, "session_id": "sess-1"}, "default_model": "openai/gpt-6.2-sol"}
        out, n = redact.scrub(json.dumps(body))
        parsed = json.loads(out)  # still valid JSON
        for v in list(self.SECRETS.values()) + ["abcdefghijklmnopqrstuvwxyz012345", "MIIE", "plainvalue123", "hunter2hunter2"]:
            self.assertNotIn(v, out)
        self.assertGreaterEqual(n, len(self.SECRETS) + 4)
        self.assertEqual(parsed["metadata"], body["metadata"])          # counts and ids are not secrets
        self.assertEqual(parsed["default_model"], "openai/gpt-6.2-sol")
        self.assertIn('"input_tokens": 7', parsed["messages"][1]["content"])

    def test_ordinary_text_is_untouched(self):
        text = ("Write a basic internationalization module; max_tokens: 4096; the sk-classification-local-nlp model; "
                "use token: abc and a bearer bond; see https://example.com/path?x=1")
        self.assertEqual(redact.scrub(text), (text, 0))


class WebhookGuardTests(unittest.TestCase):
    def setUp(self):
        self.env = helpers.Env("cloud", {"LOM_BASE_URL": "https://lom.example"})
        self.addCleanup(self.env.stop)

    def resolve(self, *ips):
        return mock.patch.object(tenants.socket, "getaddrinfo", return_value=[(None, None, None, "", (ip, 443)) for ip in ips])

    def test_only_public_addresses_and_the_vetted_one_is_returned(self):
        with self.resolve("93.184.216.34"):
            self.assertEqual(tenants.check_webhook_url("https://hooks.example.com/x"), "93.184.216.34")
        for bad in ("127.0.0.1", "10.0.0.5", "169.254.169.254", "100.64.1.1", "0.0.0.0", "::1", "fd00::1",
                    "::ffff:127.0.0.1", "64:ff9b::a9fe:a9fe", "224.0.0.1"):
            with self.subTest(ip=bad), self.resolve("93.184.216.34", bad), self.assertRaises(ValueError):
                tenants.check_webhook_url("https://hooks.example.com/x")
        with self.assertRaises(ValueError):
            tenants.check_webhook_url("http://hooks.example.com/x")
        with self.resolve("93.184.216.34"), self.assertRaises(ValueError):
            tenants.check_webhook_url("https://user:pw@hooks.example.com/x")

    def test_public_ip_judges_embedded_ipv4(self):
        self.assertFalse(tenants._public_ip(ipaddress.ip_address("::ffff:10.1.2.3")))
        self.assertTrue(tenants._public_ip(ipaddress.ip_address("2606:4700::1111")))

    def test_post_never_follows_redirects_and_pins_the_address(self):
        seen = []

        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                seen.append((self.path, self.headers.get("Host"), self.rfile.read(int(self.headers["Content-Length"]))))
                self.send_response(302)
                self.send_header("Location", "http://169.254.169.254/latest/meta-data/")
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *a):
                pass

        srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        port = srv.server_address[1]
        # the URL names a host that does not resolve: the connection goes to the pinned address anyway
        status, _ = tenants._post(f"http://hooks.invalid:{port}/in?q=1", b"{}", {"Content-Type": "application/json"}, pin="127.0.0.1")
        self.assertEqual(status, 302)
        self.assertEqual(seen, [("/in?q=1", f"hooks.invalid:{port}", b"{}")])  # one request, nothing followed

    def test_secret_is_sealed_at_rest(self):
        ws = db.one("SELECT * FROM workspaces WHERE id=?", auth.signup("hook@example.com", "correcthorse")[1])
        with mock.patch.object(tenants, "check_webhook_url"), mock.patch.object(tenants.plans, "require"):
            hook, _ = tenants.set_webhook(ws, "https://hooks.example.com/x")
        raw = json.loads(db.one("SELECT data FROM ws_settings WHERE workspace_id=?", ws["id"])["data"])["webhook"]
        self.assertTrue(hook["secret"].startswith("whsec_"))
        self.assertTrue(secretbox.is_sealed(raw["secret"]))
        self.assertNotIn(hook["secret"], json.dumps(raw))
        self.assertEqual(tenants.webhook_secret(raw), hook["secret"])
        data, ver, _ = tenants.get_settings(ws["id"])
        self.assertEqual(tenants.public_settings(ws, data, ver)["webhook"]["secret_hint"], hook["secret"][-4:])
        # a secret stored before sealing still signs, and is sealed on the next save without changing
        data["webhook"]["secret"] = "whsec_legacyplaintext"
        tenants._put(ws["id"], data)
        with mock.patch.object(tenants, "check_webhook_url"), mock.patch.object(tenants.plans, "require"):
            again, _ = tenants.set_webhook(ws, "https://hooks.example.com/y")
        self.assertEqual(again["secret"], "whsec_legacyplaintext")
        raw = json.loads(db.one("SELECT data FROM ws_settings WHERE workspace_id=?", ws["id"])["data"])["webhook"]
        self.assertTrue(secretbox.is_sealed(raw["secret"]))


class ClientIpTests(unittest.TestCase):
    def ip(self, xff, env=None, peer="10.0.0.2"):
        prev = settings.get()
        settings.set_current(settings.load({"LOM_MODE": "cloud", "LOM_DB": str(prev.db_path), "LOM_SECRET_KEY": "x" * 40, **(env or {})}))
        try:
            fake = SimpleNamespace(headers={"X-Forwarded-For": xff} if xff else {}, client_address=(peer, 1234))
            return server.Handler.client_ip(fake)
        finally:
            settings.set_current(prev)

    def test_the_proxy_appended_entry_wins_not_the_client_supplied_one(self):
        self.assertEqual(self.ip("6.6.6.6, 203.0.113.9"), "203.0.113.9")       # 6.6.6.6 was sent by the client
        self.assertEqual(self.ip("203.0.113.9"), "203.0.113.9")
        self.assertEqual(self.ip("6.6.6.6, 203.0.113.9, 198.51.100.1", {"LOM_PROXY_HOPS": "2"}), "203.0.113.9")
        self.assertEqual(self.ip("6.6.6.6", {"LOM_PROXY_HOPS": "0"}), "10.0.0.2")
        self.assertEqual(self.ip("not-an-ip"), "10.0.0.2")
        self.assertEqual(self.ip(None), "10.0.0.2")


class FileTests(unittest.TestCase):
    def test_database_and_generated_secret_key_are_owner_only(self):
        with tempfile.TemporaryDirectory() as d:
            prev, old_umask = settings.get(), os.umask(0o022)
            try:
                s = settings.set_current(settings.load({"LOM_DB": str(Path(d) / "state" / "lom.db")}))
                db.conn()
                db.run("CREATE TABLE IF NOT EXISTS t (x)")
                for p in (s.db_path, s.db_path.parent / "secret_key"):
                    self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o600, p)
                self.assertEqual(stat.S_IMODE(s.db_path.parent.stat().st_mode), 0o700)
                wal = s.db_path.with_name(s.db_path.name + "-wal")
                if wal.exists():
                    self.assertEqual(stat.S_IMODE(wal.stat().st_mode) & 0o077, 0)
            finally:
                os.umask(old_umask)
                db.release()
                settings.set_current(prev)

    def test_an_existing_world_readable_database_is_tightened(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "old.db"
            p.write_bytes(b"")
            os.chmod(p, 0o644)
            db._private(p)
            self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o600)


class LeakTests(unittest.TestCase):
    def test_mail_bodies_with_one_time_links_stay_out_of_production_logs(self):
        for env, logged in (({"LOM_ENV": "development"}, True), ({"LOM_BASE_URL": "https://lom.example"}, False)):
            e = helpers.Env("cloud", env)
            try:
                with self.assertLogs("mail", level="WARNING") as cm:
                    mail.send("a@example.com", "Reset", "https://lom.example/reset?token=SECRET123")
                self.assertEqual(any("SECRET123" in line for line in cm.output), logged, env)
                self.assertTrue(any("a@example.com" in line for line in cm.output))
            finally:
                e.stop()

    def test_analytics_never_loads_on_a_url_with_a_token(self):
        with mock.patch.object(tracking, "gtm_id", return_value="GTM-TEST"):
            js = tracking.script()
        self.assertTrue(js.startswith("(function(){var t=/[?&](token|code)=/i;"))
        guard = js.index("return;")
        self.assertLess(guard, js.index("dataLayer"))
        self.assertLess(guard, js.index("googletagmanager"))
        self.assertIn("document.referrer", js[:guard])

    def test_api_keys_are_256_bit(self):
        e = helpers.Env("cloud")
        try:
            ws = auth.signup("k@example.com", "correcthorse")[1]
            k = auth.create_key(ws, "k")
            self.assertEqual(len(k["key"]), len("mf_live_") + 43)
            self.assertEqual(auth.key_workspace(k["key"])["id"], ws)
        finally:
            e.stop()


class RetentionTests(unittest.TestCase):
    def setUp(self):
        self.env = helpers.Env("cloud")
        self.addCleanup(self.env.stop)

    def test_housekeeping_deletes_what_retention_promises(self):
        uid, ws = auth.signup("r@example.com", "correcthorse")
        now = time.time()
        live = auth.create_session(uid, ws)
        dead = auth.create_session(uid, ws)
        db.run("UPDATE sessions SET expires_at=? WHERE token_hash=?", now - 1, auth._token_hash(dead))
        old_tok, _ = auth.create_token("reset", user_id=uid)
        new_tok, _ = auth.create_token("reset", user_id=uid)
        db.run("UPDATE auth_tokens SET expires_at=? WHERE id=?", now - 31 * 86400, old_tok)
        chooserlog.record(ws, body={"prompt": "old"})
        chooserlog.record(ws, body={"prompt": "new"})
        db.run("UPDATE chooser_log SET at=? WHERE id=(SELECT MIN(id) FROM chooser_log)", now - (chooserlog.KEEP_DAYS + 1) * 86400)
        out = housekeeping.run(now)
        self.assertEqual(out, {"chooser_log": 1, "sessions": 1, "auth_tokens": 1, "chooser_sessions": 0,
                               "chooser_session_state": 0})
        self.assertIsNotNone(auth.session(live))
        self.assertIsNotNone(db.one("SELECT 1 AS ok FROM auth_tokens WHERE id=?", new_tok))
        self.assertEqual(db.one("SELECT COUNT(*) AS n FROM chooser_log")["n"], 1)

    def test_maybe_run_is_throttled_and_never_raises(self):
        housekeeping._last["at"] = 0
        self.assertIsNotNone(housekeeping.maybe_run(10_000.0))
        self.assertIsNone(housekeeping.maybe_run(10_001.0))
        with mock.patch.object(housekeeping, "run", side_effect=RuntimeError("boom")), self.assertLogs("lom", "ERROR"):
            self.assertIsNone(housekeeping.maybe_run(10_000.0 + housekeeping.EVERY + 1))


class ChooserLogAtRestTests(ServerCase):
    MODE = "cloud"

    def test_bodies_are_scrubbed_and_sealed_but_read_back_whole(self):
        self.c.call("POST", "/api/auth/signup", {"email": f"s{time.time_ns()}@example.com", "password": "correcthorse"})
        key = self.c.call("POST", "/api/keys", {"name": "agent"})[1]["key"]
        secret = "sk-proj-" + "Qw3rTy" * 7
        body = {"messages": [{"role": "user", "content": f"deploy it; my key is {secret} and the plan is ready"}],
                "metadata": {"session_id": "sess-at-rest"}, "default_model": "acme/alpha-1"}
        st, out, _ = Client(self.port).call("POST", "/v1/choose", body, headers={"Authorization": f"Bearer {key}", "X-Requested-With": ""})
        self.assertEqual(st, 200, out)
        row = db.one("SELECT id, request, response FROM chooser_log WHERE session_id='sess-at-rest'")
        for col in ("request", "response"):
            self.assertTrue(secretbox.is_sealed(row[col]), col)
            self.assertNotIn("deploy it", row[col])
            self.assertNotIn(secret, secretbox.open_(row[col]))  # scrubbed before sealing
        entry = self.c.call("GET", f"/api/chooser/log/{row['id']}")[1]
        self.assertEqual(entry["request"]["messages"][0]["content"], "deploy it; my key is [REDACTED:openai_key] and the plan is ready")
        self.assertEqual(entry["response"]["model"], out["model"])
        st, doc, _ = self.c.call("GET", "/api/chooser/log/export")
        self.assertNotIn(secret, json.dumps(doc))
        self.assertIn("[REDACTED:openai_key]", json.dumps(doc))
        self.assertEqual(self.c.call("GET", "/api/chooser/report?days=1")[0], 200)
        wsid = self.c.call("GET", "/api/me")[1]["workspace"]["id"]
        with mock.patch.object(chooserreport, "facts", wraps=chooserreport.facts) as f:
            chooserreport.load(wsid, 0, session="sess-at-rest", snapshot=tenants.snapshot())
        self.assertEqual(f.call_args[0][1]["id"], out["id"])  # the report reads the sealed response, opened

    def test_legacy_plaintext_rows_and_rows_under_an_old_key_still_list(self):
        self.c.call("POST", "/api/auth/signup", {"email": f"l{time.time_ns()}@example.com", "password": "correcthorse"})
        wsid = self.c.call("GET", "/api/me")[1]["workspace"]["id"]
        db.run("INSERT INTO chooser_log (workspace_id, at, status, request, response) VALUES (?,?,?,?,?)",
               wsid, time.time(), 200, json.dumps({"prompt": "legacy"}), json.dumps({"model": "m"}))
        db.run("INSERT INTO chooser_log (workspace_id, at, status, request, response) VALUES (?,?,?,?,?)",
               wsid, time.time(), 200, "sb1.AAAA", "sb1.AAAA")
        items = self.c.call("GET", "/api/chooser/log")[1]["items"]
        stale, legacy = items[0], items[1]
        self.assertEqual(self.c.call("GET", f"/api/chooser/log/{legacy['id']}")[1]["request"], {"prompt": "legacy"})
        self.assertIn("_unavailable", self.c.call("GET", f"/api/chooser/log/{stale['id']}")[1]["request"])


class HeaderAndRoleTests(ServerCase):
    MODE = "cloud"

    def test_pages_with_one_time_links_send_no_referrer(self):
        for path in ("/reset?token=abc", "/verify?token=abc", "/invite?token=abc", "/login"):
            self.assertEqual(self.c.call("GET", path)[2].getheader("Referrer-Policy"), "no-referrer", path)
        self.assertEqual(self.c.call("GET", "/pricing")[2].getheader("Referrer-Policy"), "strict-origin-when-cross-origin")

    def test_a_viewer_session_cannot_save_modes_through_the_agent_api(self):
        owner = Client(self.port)
        owner.call("POST", "/api/auth/signup", {"email": f"o{time.time_ns()}@example.com", "password": "correcthorse"})
        wsid = owner.call("GET", "/api/me")[1]["workspace"]["id"]
        viewer = Client(self.port)
        viewer.call("POST", "/api/auth/signup", {"email": f"v{time.time_ns()}@example.com", "password": "correcthorse"})
        vid = viewer.call("GET", "/api/me")[1]["user"]["id"]
        db.run("INSERT INTO members (workspace_id, user_id, role, created_at) VALUES (?,?,?,?)", wsid, vid, "viewer", time.time())
        self.assertEqual(viewer.call("POST", "/api/workspaces/switch", {"id": wsid})[0], 200)
        st, out, _ = viewer.call("POST", "/v1/choose/modes", {"name": "Sneaky", "base": "Cheap"})
        self.assertEqual(st, 403, out)
        self.assertEqual(owner.call("POST", "/v1/choose/modes", {"name": "Mine", "base": "Cheap"})[0], 201)


if __name__ == "__main__":
    unittest.main()
