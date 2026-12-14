"""The HTTP layer end to end: guards, accounts, workspace API, plan gates, API keys, /v1, billing webhook."""

import hashlib
import hmac
import http.client
import json
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from unittest import mock

import server
from lom import db, ratelimit
from tests import helpers


class Client:
    def __init__(self, port):
        self.port, self.cookie = port, None

    def call(self, method, path, body=None, headers=None, raw=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        data = raw if raw is not None else (json.dumps(body) if body is not None else None)
        hdrs = {"X-Requested-With": "lom", "Content-Type": "application/json", "Host": f"127.0.0.1:{self.port}", **(headers or {})}
        if self.cookie:
            hdrs["Cookie"] = self.cookie
        conn.request(method, path, body=data, headers=hdrs)
        resp = conn.getresponse()
        payload = resp.read()
        sc = resp.getheader("Set-Cookie")
        if sc:
            self.cookie = sc.split(";")[0] if "Max-Age=0" not in sc else None
        conn.close()
        out = json.loads(payload) if payload[:1] in (b"{", b"[") else payload
        return resp.status, out, resp


class ServerCase(unittest.TestCase):
    MODE = "selfhost"
    ENV = {}

    @classmethod
    def setUpClass(cls):
        cls.env = helpers.Env(cls.MODE, cls.ENV)
        cls.cfg_patch = mock.patch.object(server, "load_config", return_value=cls.env.cfg)
        cls.cfg_patch.start()
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        cls.port = cls.srv.server_address[1]
        server.Handler.allowed_hosts = {f"127.0.0.1:{cls.port}"}
        server.Handler.scheduler = None
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        cls.cfg_patch.stop()
        cls.env.stop()

    def setUp(self):
        self.c = Client(self.port)
        ratelimit.AUTH._b.clear()


class SelfhostTests(ServerCase):
    def test_pages_and_redirects(self):
        st, _, r = self.c.call("GET", "/")
        self.assertEqual((st, r.getheader("Location")), (302, "/app"))
        self.assertEqual(self.c.call("GET", "/app")[0], 200)
        self.assertEqual(self.c.call("GET", "/nope")[0], 404)
        self.assertEqual(self.c.call("GET", "/api/nope")[0], 404)
        st, _, r = self.c.call("GET", "/app")
        self.assertIn("frame-ancestors 'none'", r.getheader("Content-Security-Policy"))

    def test_app_has_both_products_and_their_explainers(self):
        html = self.c.call("GET", "/app")[1].decode()
        for section in ("modes", "chooser", "chooser-report", "auto-alias", "deals", "matrix", "leaderboard", "methodology"):
            self.assertIn(f'data-section="{section}"', html)
        for nav in ("modes", "chooser", "alias", "league", "methodology"):
            self.assertIn(f'data-nav="{nav}"', html)
        self.assertIn("data-chooser-flow", html)
        self.assertIn("data-alias-flow", html)
        for path, kind in (("/assets/alias-flow.js", "javascript"), ("/assets/alias-flow.css", "css"), ("/assets/chooser-flow.js", "javascript")):
            st, body, r = self.c.call("GET", path)
            self.assertEqual(st, 200, path)
            self.assertIn(kind, r.getheader("Content-Type"))

    def test_no_sign_in_and_every_feature(self):
        st, me, _ = self.c.call("GET", "/api/me")
        self.assertEqual((st, me["authenticated"], me["workspace"]["effective_plan"]), (200, True, "selfhost"))
        self.assertTrue(me["workspace"]["entitlements"]["features"]["custom_weights"])
        st, ws, _ = self.c.call("GET", "/api/workspace")
        self.assertEqual(list(ws["alias_defs"]), ["Cheap", "Free"])  # every preset

    def test_tuning_saves_validates_and_rescored(self):
        good = {"weights": {"Cheap": {"cats": {"coding": 1.0}}}, "caps": {"Cheap": 0.5, "Free": None}}
        st, out, _ = self.c.call("PUT", "/api/workspace/tuning", good)
        self.assertEqual((st, out["weights"], out["caps"]), (200, good["weights"], good["caps"]))
        self.assertTrue(out["recommendations"]["aliases"]["Cheap"]["custom_weights"])
        for bad in ({"weights": {"Nope": {"cats": {"coding": 1}}}}, {"weights": {"Cheap": {"cats": {"coding": -1}}}}, {"nothing": 1}):
            self.assertEqual(self.c.call("PUT", "/api/workspace/tuning", bad)[0], 400, bad)
        self.assertEqual(self.c.call("GET", "/api/workspace")[1]["weights"], good["weights"])

    def test_body_limits(self):
        self.assertEqual(self.c.call("PUT", "/api/workspace/tuning", raw="{nope")[0], 400)
        self.assertEqual(self.c.call("PUT", "/api/workspace/tuning", raw=json.dumps({"weights": {}, "pad": "x" * 70000}))[0], 413)

    def test_csrf_and_host_guards(self):
        body = {"weights": {}}
        self.assertEqual(self.c.call("PUT", "/api/workspace/tuning", body, headers={"X-Requested-With": "nope"})[0], 403)
        self.assertEqual(self.c.call("PUT", "/api/workspace/tuning", body, headers={"Host": "evil.example"})[0], 403)
        self.assertEqual(self.c.call("PUT", "/api/workspace/tuning", body, headers={"Origin": "http://evil.example"})[0], 403)
        self.assertEqual(self.c.call("GET", "/api/workspace", headers={"Host": "evil.example"})[0], 403)

    def test_version_tracks_changes(self):
        v1 = self.c.call("GET", "/api/workspace/version")[1]["version"]
        self.c.call("PUT", "/api/workspace/current", {"alias": "Cheap", "model": "acme/gamma-2"})
        self.assertGreater(self.c.call("GET", "/api/workspace/version")[1]["version"], v1)
        recs = self.c.call("GET", "/v1/recommendations")[1]
        self.assertEqual(recs["aliases"]["Cheap"]["current"]["id"], "acme/gamma-2")

    def test_version_reports_the_cost_basis(self):
        # open pages compare it with the blend their prices were computed on, to follow a basis learned from usage
        self.assertEqual(self.c.call("GET", "/api/workspace/version")[1]["blend"], {"input": 3, "output": 1})
        self.c.call("PUT", "/api/cost-basis", {"basis": "custom", "custom": {"input": 1, "output": 1}})
        self.assertEqual(self.c.call("GET", "/api/workspace/version")[1]["blend"], {"input": 0.5, "cached": 0.0, "output": 0.5})

    def test_v1_works_without_a_key_locally(self):
        st, out, r = self.c.call("GET", "/v1/recommendations/Cheap")
        self.assertEqual((st, out["alias"]), (200, "Cheap"))
        self.assertEqual(r.getheader("X-RateLimit-Limit"), "unlimited")
        self.assertEqual(self.c.call("GET", "/v1/recommendations/Nope")[0], 404)
        st, models, _ = self.c.call("GET", "/v1/market?q=alpha&limit=5")
        self.assertTrue(all("alpha" in m["id"] for m in models["models"]))

    def test_accounts_and_billing_are_cloud_only(self):
        self.assertEqual(self.c.call("POST", "/api/auth/signup", {"email": "a@b.co", "password": "x" * 10})[0], 404)
        self.assertEqual(self.c.call("POST", "/api/billing/checkout", {"plan": "pro"})[0], 404)


class CloudTests(ServerCase):
    MODE = "cloud"
    ENV = {"STRIPE_WEBHOOK_SECRET": "whsec_stripe", "STRIPE_PRICE_PRO_MONTHLY": "price_pro_m"}

    def signup(self, email=None):
        email = email or f"u{time.time_ns()}@example.com"
        st, out, _ = self.c.call("POST", "/api/auth/signup", {"email": email, "password": "correcthorse", "name": "Ada"})
        self.assertEqual(st, 201, out)
        return email

    def test_landing_is_public_and_the_app_works_for_guests(self):
        self.assertEqual(self.c.call("GET", "/")[0], 200)
        st, me, _ = self.c.call("GET", "/api/me")
        self.assertFalse(me["authenticated"])
        st, ws, _ = self.c.call("GET", "/api/workspace")
        self.assertTrue(ws["guest"])
        self.assertEqual(self.c.call("PUT", "/api/workspace/tuning", {"weights": {}})[0], 401)
        self.assertEqual(self.c.call("GET", "/v1/recommendations")[0], 401)

    def test_signup_login_logout(self):
        email = self.signup()
        st, me, _ = self.c.call("GET", "/api/me")
        self.assertEqual((me["authenticated"], me["role"], me["workspace"]["plan"]), (True, "owner", "free"))
        self.assertEqual(list(self.c.call("GET", "/api/workspace")[1]["alias_defs"]), ["Cheap"])
        self.assertEqual(self.c.call("POST", "/api/auth/signup", {"email": email, "password": "correcthorse"})[0], 409)
        self.c.call("POST", "/api/auth/logout", {})
        self.assertFalse(self.c.call("GET", "/api/me")[1]["authenticated"])
        self.assertEqual(self.c.call("POST", "/api/auth/login", {"email": email, "password": "wrong-password"})[0], 401)
        self.assertEqual(self.c.call("POST", "/api/auth/login", {"email": email.upper(), "password": "correcthorse"})[0], 200)
        self.assertTrue(self.c.call("GET", "/api/me")[1]["authenticated"])

    def test_signup_validation_and_rate_limit(self):
        self.assertEqual(self.c.call("POST", "/api/auth/signup", {"email": "nope", "password": "correcthorse"})[0], 400)
        self.assertEqual(self.c.call("POST", "/api/auth/signup", {"email": "a@b.co", "password": "short"})[0], 400)
        codes = [self.c.call("POST", "/api/auth/login", {"email": "x@y.co", "password": "nopenope"})[0] for _ in range(12)]
        self.assertIn(429, codes)

    @helpers.capped_free
    def test_free_plan_gates_and_dev_upgrade(self):
        self.signup()
        self.assertEqual(self.c.call("PUT", "/api/workspace/tuning", {"weights": {"Cheap": {"cats": {"coding": 1}}}})[0], 200)  # Free tunes weights
        st, out, _ = self.c.call("PUT", "/api/workspace/webhook", {"url": "https://example.com/h"})
        self.assertEqual((st, out["upgrade"], out["feature"]), (402, "pro", "webhooks"))
        st, out, _ = self.c.call("POST", "/api/billing/checkout", {"plan": "pro"})
        self.assertTrue(out["dev"])
        self.assertEqual(self.c.call("GET", "/api/me")[1]["workspace"]["plan"], "pro")
        self.assertNotEqual(self.c.call("PUT", "/api/workspace/webhook", {"url": "https://example.com/h"})[0], 402)  # no longer gated

    @helpers.capped_free
    def test_api_keys_and_metering(self):
        self.signup()
        st, k, _ = self.c.call("POST", "/api/keys", {"name": "router"})
        self.assertEqual(st, 201)
        self.assertTrue(k["key"].startswith("mf_live_"))
        self.assertEqual(self.c.call("POST", "/api/keys", {"name": "second"})[0], 201)
        self.assertEqual(self.c.call("POST", "/api/keys", {"name": "third"})[0], 402)  # Free: 2 keys
        listed = self.c.call("GET", "/api/keys")[1]["keys"]
        self.assertNotIn("key", listed[0])
        anon = Client(self.port)
        st, recs, r = anon.call("GET", "/v1/recommendations", headers={"Authorization": f"Bearer {k['key']}"})
        self.assertEqual((st, r.getheader("X-RateLimit-Limit"), r.getheader("X-RateLimit-Remaining")), (200, "1000", "999"))
        self.assertIn("Cheap", recs["aliases"])
        onb = self.c.call("GET", "/api/me")[1]["onboarding"]
        self.assertEqual((onb["key"], onb["call"], onb["webhook"], onb["invite"]), (True, True, False, False))
        self.assertEqual(anon.call("GET", "/v1/recommendations", headers={"Authorization": "Bearer mf_live_wrong"})[0], 401)
        ws = self.c.call("GET", "/api/me")[1]["workspace"]["id"]
        db.run("UPDATE usage SET count=1000 WHERE workspace_id=?", ws)
        st, out, _ = anon.call("GET", "/v1/recommendations", headers={"Authorization": f"Bearer {k['key']}"})
        self.assertEqual(st, 429)
        self.c.call("DELETE", f"/api/keys/{k['id']}")
        self.assertEqual(anon.call("GET", "/v1/models", headers={"Authorization": f"Bearer {k['key']}"})[0], 401)

    @helpers.capped_free
    def test_key_scopes_expiry_and_usage(self):
        from lom import mail
        email = self.signup()
        bad = self.c.call("POST", "/api/keys", {"name": "none", "scopes": []})
        self.assertEqual(bad[0], 400)
        self.assertEqual(self.c.call("POST", "/api/keys", {"name": "x", "expires_days": 7})[0], 400)
        st, k, _ = self.c.call("POST", "/api/keys", {"name": "reader", "scopes": ["read"], "expires_days": 30})
        self.assertEqual((st, k["scopes"]), (201, ["read"]))
        self.assertAlmostEqual(k["expires_at"] - time.time(), 30 * 86400, delta=60)
        anon, hdr = Client(self.port), {"Authorization": f"Bearer {k['key']}"}
        self.assertEqual(anon.call("GET", "/v1/models", headers=hdr)[0], 200)
        st, out, _ = anon.call("POST", "/v1/rank", {"task": "write code"}, headers={**hdr, "Content-Type": "application/json"})
        self.assertEqual((st, out.get("scope")), (403, "choose"))
        listed = self.c.call("GET", "/api/keys")[1]["keys"][0]
        self.assertEqual((listed["scopes"], listed["created_by"], listed["expired"]), (["read"], email, False))
        self.assertTrue(listed["last_used_ip"])
        usage = self.c.call("GET", "/api/usage")[1]
        self.assertEqual((usage["days"], len(usage["series"]), usage["today"], usage["limit"]), (30, 30, 1, 1000))
        self.assertEqual(usage["per_key"][0]["requests"], 1)
        # quota warning at 80%: one email to the owner
        ws = self.c.call("GET", "/api/me")[1]["workspace"]["id"]
        db.run("UPDATE usage SET count=798 WHERE workspace_id=? AND metric='api'", ws)
        before = len([m for m in mail.OUTBOX if m["to"] == email])
        anon.call("GET", "/v1/models", headers=hdr)
        anon.call("GET", "/v1/models", headers=hdr)
        quota = [m for m in mail.OUTBOX if m["to"] == email][before:]
        self.assertEqual(len(quota), 1)
        self.assertIn("80%", quota[0]["subject"])
        # an expired key says so
        db.run("UPDATE api_keys SET expires_at=? WHERE id=?", time.time() - 1, k["id"])
        st, out, _ = anon.call("GET", "/v1/models", headers=hdr)
        self.assertEqual(st, 401)
        self.assertIn("expired", out["error"])
        self.assertTrue(self.c.call("GET", "/api/keys")[1]["keys"][0]["expired"])

    def test_sessions_list_and_revoke(self):
        email = self.signup()
        other = Client(self.port)
        self.assertEqual(other.call("POST", "/api/auth/login", {"email": email, "password": "correcthorse"})[0], 200)
        sessions = self.c.call("GET", "/api/me/sessions")[1]["sessions"]
        self.assertEqual(len(sessions), 2)
        self.assertEqual(sum(s["current"] for s in sessions), 1)
        theirs = next(s for s in sessions if not s["current"])
        self.assertEqual(self.c.call("DELETE", f"/api/me/sessions/{theirs['id']}")[0], 200)
        self.assertFalse(other.call("GET", "/api/me")[1]["authenticated"])
        self.assertTrue(self.c.call("GET", "/api/me")[1]["authenticated"])
        mine = next(s for s in sessions if s["current"])
        self.assertEqual(self.c.call("DELETE", f"/api/me/sessions/{mine['id']}")[0], 404)  # sign out instead
        third = Client(self.port)
        third.call("POST", "/api/auth/login", {"email": email, "password": "correcthorse"})
        self.assertEqual(self.c.call("POST", "/api/me/sessions/revoke-others")[1]["ended"], 1)
        self.assertFalse(third.call("GET", "/api/me")[1]["authenticated"])

    def test_webhook_delivery_log_and_redeliver(self):
        from lom import tenants
        self.signup()
        self.c.call("POST", "/api/billing/checkout", {"plan": "pro"})
        guard = mock.patch.object(tenants, "check_webhook_url")  # no DNS in tests
        guard.start()
        self.addCleanup(guard.stop)
        st, hook, _ = self.c.call("PUT", "/api/workspace/webhook", {"url": "https://example.com/hook"})
        self.assertEqual(st, 200)
        with mock.patch.object(tenants, "_post", side_effect=OSError("connection refused")):
            out = self.c.call("POST", "/api/workspace/webhook/test")[1]
        self.assertFalse(out["ok"])
        log = self.c.call("GET", "/api/workspace/webhook/deliveries")[1]["deliveries"]
        self.assertEqual((len(log), log[0]["event"], log[0]["ok"]), (1, "test", False))
        self.assertIn("connection refused", log[0]["error"])
        with mock.patch.object(tenants, "_post", return_value=(200, "OK")) as op:
            out = self.c.call("POST", f"/api/workspace/webhook/deliveries/{log[0]['id']}/redeliver")[1]
        self.assertTrue(out["ok"])
        url, body, headers = op.call_args[0][:3]
        ts = headers["X-LOM-Timestamp"]
        self.assertEqual(headers["X-LOM-Signature"], tenants.sign(hook["secret"], ts, body))  # signed with the plaintext secret
        with mock.patch.object(tenants, "_post", return_value=(302, "Found")):  # redirects are refused, not followed
            out = self.c.call("POST", "/api/workspace/webhook/test")[1]
        self.assertFalse(out["ok"])
        self.assertIn("redirects are not followed", out["error"])
        log = self.c.call("GET", "/api/workspace/webhook/deliveries")[1]["deliveries"]
        self.assertEqual([d["ok"] for d in log], [False, True, False])  # newest first: the redirect, the redelivery, the refusal
        self.assertEqual([log[0]["status"], log[1]["status"]], [302, 200])
        self.assertEqual(self.c.call("POST", "/api/workspace/webhook/deliveries/999999/redeliver")[0], 404)

    def test_workspaces_are_isolated(self):
        self.signup()
        self.c.call("PUT", "/api/workspace/tuning", {"weights": {}, "caps": {"Cheap": 0.2}})
        other = Client(self.port)
        other.call("POST", "/api/auth/signup", {"email": f"o{time.time_ns()}@example.com", "password": "correcthorse"})
        self.assertEqual(other.call("GET", "/api/workspace")[1]["caps"], {})
        self.assertEqual(self.c.call("GET", "/api/workspace")[1]["caps"], {"Cheap": 0.2})

    def test_stripe_webhook_signature_and_plan_sync(self):
        self.signup()
        ws = self.c.call("GET", "/api/me")[1]["workspace"]["id"]
        evt = {"id": f"evt_{time.time_ns()}", "type": "customer.subscription.updated", "data": {"object": {
            "id": "sub_1", "customer": "cus_1", "status": "active", "current_period_end": 1900000000, "metadata": {"workspace_id": ws},
            "items": {"data": [{"price": {"id": "price_pro_m"}, "quantity": 1}]}}}}
        body = json.dumps(evt).encode()
        anon = Client(self.port)
        self.assertEqual(anon.call("POST", "/api/billing/webhook", raw=body, headers={"Stripe-Signature": "t=1,v1=bad", "X-Requested-With": ""})[0], 400)
        ts = str(int(time.time()))
        sig = hmac.new(b"whsec_stripe", ts.encode() + b"." + body, hashlib.sha256).hexdigest()
        st, out, _ = anon.call("POST", "/api/billing/webhook", raw=body, headers={"Stripe-Signature": f"t={ts},v1={sig}", "X-Requested-With": ""})
        self.assertEqual((st, out["result"]), (200, "plan pro (active)"))
        self.assertEqual(self.c.call("GET", "/api/me")[1]["workspace"]["plan"], "pro")
        st, out, _ = anon.call("POST", "/api/billing/webhook", raw=body, headers={"Stripe-Signature": f"t={ts},v1={sig}", "X-Requested-With": ""})
        self.assertEqual(out["result"], "duplicate")
        evt2 = {**evt, "id": evt["id"] + "b", "type": "customer.subscription.deleted"}
        body2 = json.dumps(evt2).encode()
        sig2 = hmac.new(b"whsec_stripe", ts.encode() + b"." + body2, hashlib.sha256).hexdigest()
        anon.call("POST", "/api/billing/webhook", raw=body2, headers={"Stripe-Signature": f"t={ts},v1={sig2}", "X-Requested-With": ""})
        self.assertEqual(self.c.call("GET", "/api/me")[1]["workspace"]["plan"], "free")

    def test_team_members(self):
        teammate = self.signup()
        owner = Client(self.port)
        self.c = owner
        self.signup()
        self.assertEqual(owner.call("POST", "/api/members", {"email": teammate})[0], 402)
        owner.call("POST", "/api/billing/checkout", {"plan": "team"})
        self.assertEqual(owner.call("POST", "/api/members", {"email": teammate, "role": "viewer"})[0], 201)
        listed = owner.call("GET", "/api/members")[1]
        self.assertEqual((len(listed["members"]), [i["email"] for i in listed["invites"]]), (1, [teammate]))
        token = self.invite_token(teammate)
        # the invited account signs in and accepts: it joins as a viewer and its session moves to the workspace
        mate = Client(self.port)
        mate.call("POST", "/api/auth/login", {"email": teammate, "password": "correcthorse"})
        self.assertEqual(mate.call("GET", f"/api/invites/lookup?token={token}")[1]["role"], "viewer")
        self.assertEqual(mate.call("POST", "/api/invites/accept", {"token": token})[0], 200)
        self.assertEqual(len(owner.call("GET", "/api/members")[1]["members"]), 2)
        me = mate.call("GET", "/api/me")[1]
        self.assertEqual((me["role"], me["workspaces"]), ("viewer", 2))
        self.assertEqual(mate.call("POST", "/api/invites/accept", {"token": token})[0], 400)  # single use
        # viewers read but cannot change the workspace
        self.assertEqual(mate.call("GET", "/api/workspace")[0], 200)
        self.assertEqual(mate.call("PUT", "/api/workspace/tuning", {"weights": {}, "caps": {"Cheap": 0.2}})[0], 403)
        # role changes and ownership transfer
        mate_id = mate.call("GET", "/api/me")[1]["user"]["id"]
        self.assertEqual(owner.call("PUT", f"/api/members/{mate_id}", {"role": "admin"})[0], 200)
        self.assertEqual(mate.call("PUT", "/api/workspace/tuning", {"weights": {}, "caps": {"Cheap": 0.2}})[0], 200)
        self.assertEqual(owner.call("POST", f"/api/members/{mate_id}/owner")[0], 200)
        self.assertEqual(owner.call("GET", "/api/me")[1]["role"], "admin")
        # a new address gets an invitation it can use to sign up straight into the workspace
        self.assertEqual(owner.call("POST", "/api/members", {"email": "new.person@example.com"})[0], 201)
        tok2 = self.invite_token("new.person@example.com")
        newbie = Client(self.port)
        st, out, _ = newbie.call("POST", "/api/auth/signup", {"email": "other@example.com", "password": "correcthorse", "invite": tok2})
        self.assertEqual(st, 400)  # must sign up with the invited address
        self.assertEqual(newbie.call("POST", "/api/auth/signup", {"email": "new.person@example.com", "password": "correcthorse", "invite": tok2})[0], 201)
        me = newbie.call("GET", "/api/me")[1]
        self.assertEqual((me["role"], me["workspaces"], me["verified"]), ("member", 1, True))
        # the audit log records who did what
        events = [e["type"] for e in mate.call("GET", "/api/audit")[1]["events"]]
        for t in ("member.invited", "member.joined", "member.role_changed", "workspace.ownership_transferred"):
            self.assertIn(t, events)
        self.assertEqual(mate.call("GET", "/api/audit/export?format=csv")[0], 200)  # Team plan exports

    def invite_token(self, email):
        from lom import mail
        msg = next(m for m in reversed(mail.OUTBOX) if m["to"] == email and "/invite?token=" in m["text"])
        return msg["text"].split("/invite?token=")[1].split()[0]

    def test_password_reset_and_email_verification(self):
        from lom import mail
        email = self.signup()
        me = self.c.call("GET", "/api/me")[1]
        self.assertFalse(me["verified"])
        link = next(m for m in reversed(mail.OUTBOX) if m["to"] == email and "/verify?token=" in m["text"])["text"]
        token = link.split("/verify?token=")[1].split()[0]
        self.assertEqual(self.c.call("POST", "/api/auth/verify", {"token": token})[0], 200)
        self.assertTrue(self.c.call("GET", "/api/me")[1]["verified"])
        self.assertEqual(self.c.call("POST", "/api/auth/verify", {"token": token})[0], 400)
        # forgot password: same answer for unknown addresses; the link resets once and signs out other sessions
        anon = Client(self.port)
        st1, out1, _ = anon.call("POST", "/api/auth/forgot", {"email": "nobody@example.com"})
        st2, out2, _ = anon.call("POST", "/api/auth/forgot", {"email": email})
        self.assertEqual((st1, out1), (st2, out2))
        msg = next(m for m in reversed(mail.OUTBOX) if m["to"] == email and "/reset?token=" in m["text"])["text"]
        rtok = msg.split("/reset?token=")[1].split()[0]
        self.assertEqual(anon.call("POST", "/api/auth/reset", {"token": rtok, "password": "short"})[0], 400)
        self.assertEqual(anon.call("POST", "/api/auth/reset", {"token": rtok, "password": "a-new-password"})[0], 200)
        self.assertEqual(self.c.call("GET", "/api/me")[1]["authenticated"], False)  # the old session was signed out
        self.assertEqual(anon.call("POST", "/api/auth/reset", {"token": rtok, "password": "again-password"})[0], 400)
        self.assertEqual(Client(self.port).call("POST", "/api/auth/login", {"email": email, "password": "a-new-password"})[0], 200)
        # change password from Settings needs the current one
        ratelimit.AUTH._b.clear()
        self.assertEqual(anon.call("PUT", "/api/me/password", {"current": "wrong-one", "password": "third-password"})[0], 400)
        self.assertEqual(anon.call("PUT", "/api/me/password", {"current": "a-new-password", "password": "third-password"})[0], 200)

    def test_workspace_switcher(self):
        self.signup()
        st, out, _ = self.c.call("POST", "/api/workspaces", {"name": "Second"})
        self.assertEqual(st, 201)
        self.assertEqual(self.c.call("GET", "/api/me")[1]["workspace"]["name"], "Second")
        self.assertIn("workspace.created", [e["type"] for e in self.c.call("GET", "/api/audit")[1]["events"]])
        ws = self.c.call("GET", "/api/workspaces")[1]
        self.assertEqual(len(ws["workspaces"]), 2)
        first = next(w["id"] for w in ws["workspaces"] if w["name"] != "Second")
        self.assertEqual(self.c.call("POST", "/api/workspaces/switch", {"id": first})[0], 200)
        self.assertNotEqual(self.c.call("GET", "/api/me")[1]["workspace"]["name"], "Second")
        self.assertEqual(self.c.call("POST", "/api/workspaces/switch", {"id": "ws_nope"})[0], 403)
        self.assertEqual(self.c.call("GET", "/api/audit/export")[0], 402)  # Free: no audit export


if __name__ == "__main__":
    unittest.main()
