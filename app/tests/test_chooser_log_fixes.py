"""Fixes from the Dec 2026 review of a week of Chooser decisions (docs/CHOOSER_LOG_REVIEW.md): the tokenizer applied
once to provider-reported caches, the default baseline priced warm, price limits on the call's own cache state, user
pins, avoiding a model whose call just failed, the agent's housekeeping calls, and landing on the mode's default."""

import copy
import unittest

from lom import chooser, chooserreport, db, sessionstate, tenants
from tests.test_chooser import CHAT, CODE, market
from tests.test_hermes_plugin import KW, REQ, StubClient, decision, plugin, rc
from tests.test_server import ServerCase

LONG = [{"role": "system", "content": "You are Hermes. " + "context " * 6000}] + CODE[1:] + \
       [{"role": "assistant", "content": "def parse(): ..."}, {"role": "user", "content": "now add type hints"}]
HOUSEKEEPING = [{"role": "system", "content": "You are Hermes."},
                {"role": "user", "content": "Review the conversation above and consider saving to memory anything worth "
                                            "remembering about the user. " + "Details follow. " * 200}]


def go(body, state=None, snap=None, calibration=None):
    req, ctx = chooser.parse(body)
    ctx["session_state"], ctx["calibration"] = state, calibration
    return chooser.choose(snap or market(), req, ctx)


class CostTests(unittest.TestCase):
    def test_a_provider_reported_cache_is_not_scaled_by_the_tokenizer_again(self):
        # coder's tokenizer bills 1.5x this plugin's count: the provider's 18,069 cached tokens are the whole prompt
        cal = {"tokenizer": {"coder": (1.5, 10 ** 6)}, "reasoning": {}}
        base = {"messages": LONG, "incumbent": "coder/pro", "metadata": {"seconds_since_last_request": 20}}
        inferred = go(base, calibration=cal)
        reported = go({**base, "metadata": {**base["metadata"], "cached_tokens": 18_069}}, calibration=cal)
        self.assertEqual(reported["incumbent"]["cache"]["cached_tokens"], 18_069)
        self.assertAlmostEqual(reported["incumbent"]["expected_request_usd"], inferred["incumbent"]["expected_request_usd"],
                               places=5)   # was ~9,000 phantom uncached tokens dearer

    def test_the_default_is_priced_with_a_warm_cache_of_its_own(self):
        body = {"messages": LONG, "incumbent": "mid/general", "default_model": "frontier/max"}
        warm = go({**body, "metadata": {"seconds_since_last_request": 20}})["default"]["expected_request_usd"]
        cold = go({**body, "metadata": {"seconds_since_last_request": 3600}})["default"]["expected_request_usd"]
        self.assertLess(warm, cold - 12_000 * 4.0 / 1e6)   # 12k prompt tokens read at $0.5/M, not written at $5/M

    def test_a_price_limit_holds_on_the_calls_own_cache_state(self):
        snap = market()
        snap["config"] = copy.deepcopy(snap["config"])
        snap["config"]["blend"] = {"input": 1, "cached": 18, "output": 1}   # a workspace whose calls are mostly cached
        lim = {"models": ["frontier/max"], "max_blended_cost": 3}
        cold = go({"messages": CODE, "constraints": lim}, snap=snap)
        self.assertEqual(cold["decision"], "none")        # cold, this call costs $6/M on that blend
        self.assertIn("over_cost_limit", cold["constraints"]["excluded"])
        warm = go({"messages": LONG, "incumbent": "frontier/max", "metadata": {"seconds_since_last_request": 20},
                   "constraints": lim}, snap=snap)
        self.assertEqual((warm["decision"], warm["model"]), ("stay", "frontier/max"))   # warm, it is $1.7/M


    def test_a_model_within_the_limit_only_while_warm_does_not_set_the_quality_bar(self):
        snap = market()
        snap["config"] = copy.deepcopy(snap["config"])
        snap["config"]["blend"] = {"input": 1, "cached": 18, "output": 1}
        r = go({"messages": LONG, "incumbent": "frontier/max", "metadata": {"seconds_since_last_request": 20},
                "constraints": {"max_blended_cost": 3}, "options": {"min_switch_gain": 0}}, snap=snap)
        suf = r["fit"]["sufficiency"]
        self.assertNotEqual(suf["best_performance_model"], "frontier/max")
        self.assertLess(suf["best_performance"], r["incumbent"]["performance"])   # the bar comes from the price class
        self.assertTrue(r["alternatives"])


class ReportTests(unittest.TestCase):
    def test_moving_off_a_model_the_user_switched_to_is_not_a_saving(self):
        snap, now, fs = market(), 1_000_000.0, []
        calls = [("frontier/max", None), ("chatty/lite", None), ("frontier/max", {"pinned_model": "frontier/max",
                 "pin_source": "default_changed", "avoid": {}, "retry_of": None})]
        for i, (default, state) in enumerate([("mid/general", None)] + calls):
            r = go({"messages": CODE, "default_model": default, "metadata": {"session_id": "s"}}, state=state, snap=snap)
            fs.append(chooserreport.facts({"id": i, "at": now + i, "status": 200, "agent": "hermes", "session_id": "s",
                                           "profile": None}, r, snap))
        chooserreport.mark_overrides(fs)
        self.assertEqual([f["override"] for f in fs], [False, True, False, False])
        self.assertNotEqual(fs[2]["outcome"], "cheaper")   # moving up from a cheap model the user chose still counts
        self.assertEqual((fs[3]["outcome"], fs[3]["pinned"]), ("kept", True))
        rep = chooserreport.aggregate(fs, {"total": 4, "errors": 0, "none": 0}, days=1, since=now - 3600, until=now + 60)
        self.assertEqual(rep["requests"]["overridden"], 1)
        self.assertGreater(rep["cost"]["overridden_claimed_usd"], 0)
        self.assertEqual(rep["requests"]["baselined"], 3)
        self.assertIn("Not counted: 1 calls", rep["headline"])


class PinTests(unittest.TestCase):
    PIN = {"pinned_model": "frontier/max", "pin_source": "default_changed", "avoid": {}, "retry_of": None}

    def test_a_pinned_session_keeps_the_users_model_over_limits_and_reports_its_own_pick(self):
        for inc, want in (("coder/pro", "switch"), ("frontier/max", "stay"), (None, "choose")):
            r = go({"messages": CODE, "incumbent": inc, "constraints": {"max_blended_cost": 1.0}}, state=self.PIN)
            self.assertEqual((r["decision"], r["model"]), (want, "frontier/max"), inc)
            self.assertTrue(r["pin"]["applied"])
            self.assertNotEqual(r["pin"]["chooser_pick"], "frontier/max")
            self.assertLess(r["pin"]["chooser_pick_usd"], r["pin"]["pinned_usd"])
            self.assertIn("Pinned", r["reason"])
            self.assertIn("pinned", r["calculation"]["conclusion"])

    def test_a_pin_the_call_cannot_use_is_reported_and_ignored(self):
        r = go({"messages": CODE, "constraints": {"providers": ["nous"]}}, state=self.PIN)
        self.assertNotEqual(r["model"], "frontier/max")
        self.assertFalse(r["pin"]["applied"])
        self.assertIn("Pinned to frontier/max, but", r["reason"])

    def test_the_agent_can_pin_a_call_itself(self):
        r = go({"messages": CHAT, "metadata": {"pinned_model": "coder/pro"}})
        self.assertEqual((r["model"], r["pin"]["source"]), ("coder/pro", "client"))
        with self.assertRaises(chooser.ChooseError):
            go({"messages": CHAT, "metadata": {"pinned_model": 3}})


class FailureTests(unittest.TestCase):
    def test_a_model_whose_call_just_failed_is_avoided(self):
        state = {"avoid": {"coder/pro": {"seconds_ago": 5, "failures": 1}}, "retry_of": "coder/pro"}
        r = go({"messages": CODE, "incumbent": "coder/pro"}, state=state)
        self.assertNotEqual(r["model"], "coder/pro")
        self.assertEqual(r["incumbent"]["excluded_reason"], "recent_failure")
        self.assertEqual(r["recent_failures"]["retry_of"], "coder/pro")
        self.assertIn("failed on its last call", r["reason"])

    def test_when_every_model_that_fits_failed_the_failures_are_ignored(self):
        state = {"avoid": {"coder/pro": {"seconds_ago": 5, "failures": 1}}}
        r = go({"messages": CODE, "constraints": {"models": ["coder/pro"]}}, state=state)
        self.assertEqual(r["model"], "coder/pro")
        self.assertTrue(r["recent_failures"]["ignored"])


class HousekeepingAndLandingTests(unittest.TestCase):
    def test_housekeeping_is_light_and_never_moved_to_a_dearer_model(self):
        body = {"messages": HOUSEKEEPING, "incumbent": "chatty/lite", "weights": {"performance": 1.0},
                "options": {"min_switch_gain": 0}}
        usual = go({**body, "metadata": {"background": False}})
        self.assertEqual(usual["decision"], "switch")
        r = go(body)
        self.assertEqual((r["decision"], r["model"]), ("stay", "chatty/lite"))
        self.assertEqual(r["background"], {"applied": True, "source": "ask"})
        self.assertIn(r["task"]["complexity"], ("low", "medium"))
        self.assertIn((r["reasoning"] or {}).get("effort"), (None, "none", "minimal", "low"))
        with self.assertRaises(chooser.ChooseError):
            go({**body, "metadata": {"background": "yes"}})

    def test_leaving_an_unknown_model_lands_on_the_default_unless_another_clearly_beats_it(self):
        r = go({"messages": CODE, "incumbent": "gone/model", "default_model": "mid/general"})
        self.assertEqual((r["decision"], r["model"]), ("switch", "mid/general"))
        self.assertIn("default model", r["reason"])
        self.assertLess(max(a["score"] for a in r["alternatives"]) - r["score"], chooser.DEFAULT_LANDING_GAIN)
        old, chooser.DEFAULT_LANDING_GAIN = chooser.DEFAULT_LANDING_GAIN, 0.5
        try:
            r = go({"messages": CODE, "incumbent": "gone/model", "default_model": "mid/general"})
        finally:
            chooser.DEFAULT_LANDING_GAIN = old
        self.assertNotEqual(r["model"], "mid/general")


class SessionStateTests(ServerCase):
    def setUp(self):
        super().setUp()
        self.ws = tenants.selfhost_workspace()["id"]
        db.run("DELETE FROM chooser_session_state WHERE workspace_id=?", self.ws)

    def before(self, sid="s", **kw):
        return sessionstate.before(self.ws, sid, **kw)

    def test_a_change_of_the_agents_model_pins_until_it_goes_back_or_is_cleared(self):
        self.assertIsNone(self.before(default_model="a/one", now=0)["pinned_model"])
        st = self.before(default_model="b/two", now=1)
        self.assertEqual((st["pinned_model"], st["pin_source"]), ("b/two", "default_changed"))
        self.assertEqual(self.before(default_model="b/two", now=2)["pinned_model"], "b/two")
        self.assertIsNone(self.before(default_model="a/one", now=3)["pinned_model"])   # back to where it started
        self.before(default_model="c/three", now=4)
        self.assertIsNone(self.before(default_model="c/three", pin=False, now=5)["pinned_model"])   # /chooser unpin
        self.before(default_model="b/two", now=6)
        self.assertIsNone(self.before(default_model="b/two", mode_changed=True, now=7)["pinned_model"])
        self.assertEqual(self.before(default_model="b/two", pin="x/y", now=8)["pin_source"], "client")

    def test_a_repeated_call_without_usage_is_a_retry_and_its_model_is_avoided_for_a_while(self):
        self.before(fp="f1", now=0)
        sessionstate.after(self.ws, "s", "f1", "a/one", now=0)
        st = self.before(fp="f1", reported_usage=True, now=5)
        self.assertIsNone(st["retry_of"])                    # the answer came back: not a retry
        st = self.before(fp="f1", now=10)
        self.assertEqual(st["retry_of"], "a/one")
        self.assertEqual(st["avoid"]["a/one"]["failures"], 1)
        self.assertIn("a/one", self.before(fp="f2", now=20)["avoid"])
        self.assertEqual(self.before(fp="f2", now=10 + sessionstate.FAILURE_COOLDOWN)["avoid"], {})
        sessionstate.after(self.ws, "s", "f3", "b/two", now=1000)
        self.assertEqual(self.before(fp="f9", retry=True, now=1001)["retry_of"], "b/two")   # the client says so
        self.assertEqual(sessionstate.prune(10 ** 9), 1)

    def test_the_endpoint_moves_a_retried_call_off_the_model_that_failed(self):
        body = {"messages": CODE, "metadata": {"session_id": "retry-s", "api_call_index": 1}}
        st, first, _ = self.c.call("POST", "/v1/choose", body, headers={"X-Requested-With": ""})
        self.assertEqual(st, 200, first)
        st, again, _ = self.c.call("POST", "/v1/choose", body, headers={"X-Requested-With": ""})
        self.assertEqual(st, 200, again)
        self.assertEqual(again["recent_failures"]["retry_of"], first["model"])
        self.assertNotEqual(again["model"], first["model"])

    def test_the_endpoint_keeps_a_model_the_user_switched_to(self):
        h = {"X-Requested-With": ""}
        meta = {"session_id": "pin-s"}
        st, first, _ = self.c.call("POST", "/v1/choose", {"messages": CODE, "metadata": meta}, headers=h)
        self.assertEqual(st, 200, first)
        other = next(m["id"] for m in tenants.snapshot()["models"] if m["id"] != first["model"] and not m.get("free"))
        st, out, _ = self.c.call("POST", "/v1/choose", {"messages": CODE, "default_model": other, "incumbent": first["model"],
                                                        "metadata": meta}, headers=h)
        self.assertEqual(st, 200, out)
        self.assertIsNone(out["pin"])     # the first default it saw: nothing to pin
        st, out, _ = self.c.call("POST", "/v1/choose", {"messages": CHAT, "default_model": first["model"],
                                                        "incumbent": other, "metadata": meta}, headers=h)
        self.assertEqual(st, 200, out)
        self.assertEqual((out["model"], out["pin"]["source"]), (first["model"], "default_changed"))


class ReplayTests(ServerCase):
    def test_a_log_replays_through_todays_chooser(self):
        import replay_log
        snap, entries = market(), []
        bodies = [{"messages": CODE, "default_model": "frontier/max", "metadata": {"session_id": "r", "api_call_index": 1}}] * 2
        for i, b in enumerate(bodies):
            entries.append({"id": i, "at": 1000.0 + i, "status": 200, "session_id": "r", "request": b,
                            "response": go(b, snap=snap) if i == 0 else {"model": "chatty/lite", "decision": "switch"}})
        rows = replay_log.replay(entries, snap, ws=tenants.selfhost_workspace()["id"])
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[1]["retry_of"], entries[0]["response"]["model"])   # same call again, no usage: a retry
        self.assertNotEqual(rows[1]["new_model"], rows[1]["retry_of"])
        summary = replay_log.summarize(rows)
        self.assertEqual((summary["calls"], summary["retries"]["detected"]), (2, 1))
        self.assertIsNotNone(summary["cost"]["replayed_picks_usd"])


class PluginRetryTests(unittest.TestCase):
    def setUp(self):
        self.cfg = plugin.configure(rc.Config({}, env={"LOM_API_KEY": "mf_test"}))

    def test_the_same_call_sent_again_without_an_answer_is_flagged_as_a_retry(self):
        self.cfg.every_call = False
        cl = plugin._state["client"] = StubClient([decision("a/one"), decision("b/two"), decision("c/three")])
        plugin.on_llm_request(request=dict(REQ), api_call_count=2, api_request_id="r1", **KW)
        out = plugin.on_llm_request(request=dict(REQ), api_call_count=2, api_request_id="r2", **KW)
        self.assertEqual(len(cl.payloads), 2)            # asked again even inside a once-per-turn tool loop
        self.assertNotIn("retry", cl.payloads[0]["metadata"])
        self.assertTrue(cl.payloads[1]["metadata"]["retry"])
        self.assertEqual(out["request"]["model"], "b/two")
        plugin.on_post_api_request(session_id="s1", api_request_id="r2", response={"usage": {"prompt_tokens": 10}})
        plugin.on_llm_request(request=dict(REQ), api_call_count=1, api_request_id="r3", **KW)
        self.assertNotIn("retry", cl.payloads[2]["metadata"])

    def test_unpin_is_sent_once(self):
        cl = plugin._state["client"] = StubClient([decision("a/one"), decision("a/one"), decision("a/one")])
        plugin.on_llm_request(request=dict(REQ), api_call_count=1, api_request_id="r1", **KW)
        self.assertIn("unpinned", plugin.handle_command("unpin"))
        plugin.on_post_api_request(session_id="s1", api_request_id="r1", response={})
        plugin.on_llm_request(request=dict(REQ), api_call_count=1, api_request_id="r2", **KW)
        plugin.on_post_api_request(session_id="s1", api_request_id="r2", response={})
        plugin.on_llm_request(request=dict(REQ), api_call_count=1, api_request_id="r3", **KW)
        self.assertIs(cl.payloads[1]["metadata"].get("pinned_model"), False)
        self.assertNotIn("pinned_model", cl.payloads[2]["metadata"])


if __name__ == "__main__":
    unittest.main()
