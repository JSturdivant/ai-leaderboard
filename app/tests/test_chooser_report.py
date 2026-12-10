"""The Chooser performance report: per-decision outcomes against the baseline, the totals, and its endpoints."""

import copy
import time
import unittest

from lom import chooserreport as R
from lom import ranker, timetax
from tests.test_chooser import CHAT, CODE, market, run
from tests.test_server import Client, ServerCase

HARD = [{"role": "system", "content": "You are Hermes, an autonomous coding agent with tools."},
        {"role": "user", "content": "Debug this failing distributed lock implementation: the race condition only appears "
                                    "under load. Prove the invariant, then refactor the retry logic and write property-based tests."}]
# a fixed bar, so the upgrade's outcome does not hinge on a tenth of a point of the request's mix
HARD_OPTIONS = {"sufficiency": 0.6}


def _row(i, at=None, status=200):
    return {"id": i, "at": at if at is not None else time.time(), "status": status, "agent": "hermes", "session_id": "s1",
            "profile": None}


class FactsTests(unittest.TestCase):
    """One decision against its baseline, from real Chooser answers on the test market."""

    def setUp(self):
        self.snap = market()

    def facts(self, body):
        r = run(self.snap, body)
        return r, R.facts(_row(1), r, self.snap)

    def test_easy_request_off_an_expensive_default_is_cheaper(self):
        r, f = self.facts({"messages": CHAT, "default_model": "frontier/max"})
        self.assertEqual((f["outcome"], f["baseline_kind"], f["baseline_model"]), ("cheaper", "default", "frontier/max"))
        self.assertAlmostEqual(f["saved_usd"], r["default"]["expected_request_usd"] - r["cost"]["expected_request_usd"], places=9)
        self.assertGreater(f["saved_usd"], 0)
        self.assertEqual(f["performance_source"], "logged")
        self.assertLess(f["performance_delta"], 0)           # gave up headroom it did not need
        self.assertTrue(f["traded_down"])
        self.assertTrue(f["baseline_meets_target"])

    def test_hard_request_off_a_cheap_default_is_an_upgrade(self):
        r, f = self.facts({"messages": HARD, "default_model": "chatty/lite", "options": HARD_OPTIONS})
        self.assertEqual(r["task"]["complexity"], "high")
        self.assertEqual(f["outcome"], "upgraded")
        self.assertLess(f["saved_usd"], 0)                    # it cost more...
        self.assertGreater(f["performance_delta"], 10)        # ...and bought capability
        self.assertFalse(f["baseline_meets_target"])          # the default was not up to it
        self.assertTrue(f["meets_target"])

    def test_staying_on_the_default_is_kept(self):
        _, f = self.facts({"messages": CHAT, "default_model": "chatty/lite"})
        self.assertEqual((f["outcome"], f["saved_usd"], f["performance_delta"]), ("kept", 0.0, 0.0))

    def test_no_default_and_no_incumbent_has_no_baseline(self):
        _, f = self.facts({"messages": CODE})
        self.assertIsNone(f["outcome"])
        self.assertIsNone(f["saved_usd"])

    def test_incumbent_is_the_baseline_without_a_default(self):
        _, f = self.facts({"messages": CHAT, "incumbent": "frontier/max"})
        self.assertEqual((f["baseline_kind"], f["baseline_model"], f["outcome"]), ("incumbent", "frontier/max", "cheaper"))

    def test_errors_and_none_decisions_contribute_nothing(self):
        self.assertIsNone(R.facts(_row(1, status=400), {"error": "x"}))
        self.assertIsNone(R.facts(_row(1), {"decision": "none", "model": None}))

    def test_baseline_performance_is_recomputed_for_old_log_rows(self):
        r = run(self.snap, {"messages": CHAT, "default_model": "frontier/max"})
        old = copy.deepcopy(r)
        del old["default"]["performance"]                     # logged before baselines carried it
        f = R.facts(_row(1), old, self.snap)
        self.assertEqual(f["performance_source"], "recomputed")
        self.assertEqual(f["baseline_performance"], r["default"]["performance"])
        self.assertIsNone(R.facts(_row(1), old)["baseline_performance"])   # no market data: left out, not guessed

    def test_pricier_without_a_gain_is_other(self):
        resp = {"decision": "switch", "model": "b/x", "cost": {"expected_request_usd": 0.02},
                "default": {"model": "a/y", "expected_request_usd": 0.01, "performance": 80.0},
                "fit": {"sufficiency": {"chosen_performance": 78.0}}, "task": {"category": "coding", "complexity": "low"}}
        self.assertEqual(R.facts(_row(1), resp)["outcome"], "other")
        resp["fit"]["sufficiency"]["chosen_performance"] = 85.0
        self.assertEqual(R.facts(_row(1), resp)["outcome"], "upgraded")
        resp["cost"]["expected_request_usd"] = 0.01
        self.assertEqual(R.facts(_row(1), resp)["outcome"], "other")   # a different model at the same cost


class ChooserBaselineTests(unittest.TestCase):
    def setUp(self):
        self.snap = market()

    def test_baselines_carry_performance_on_the_requests_mix(self):
        r = run(self.snap, {"messages": CODE, "default_model": "frontier/max", "incumbent": "mid/general"})
        fit = r["fit"]
        cover = fit["mode_mix"] if fit["mix_basis"] == "blend" else None
        self.assertEqual(r["default"]["performance"], ranker.performance_of(self.snap, "frontier/max", fit["blended_mix"], cover))
        self.assertIsNotNone(r["incumbent"]["performance"])
        same = run(self.snap, {"messages": CHAT, "default_model": "chatty/lite"})
        self.assertEqual(same["default"]["performance"], same["fit"]["sufficiency"]["chosen_performance"])

    def test_default_baseline_is_priced_with_a_warm_cache(self):
        long_conv = [{"role": "system", "content": "You are Hermes. " + "context " * 6000}] + CODE[1:] + \
                    [{"role": "assistant", "content": "def parse(): ..."}, {"role": "user", "content": "now add type hints"}]
        body = {"messages": long_conv, "incumbent": "mid/general", "default_model": "frontier/max",
                "metadata": {"seconds_since_last_request": 20, "cached_tokens": 8000}}
        r = run(self.snap, body)
        from lom import chooser
        req, ctx = chooser.parse(body)
        tri, _ = chooser.classify(req)
        # priced like the baseline: the same reasoning level, so the cache is the only difference
        req = {**req, "_think": chooser.thinking_estimator(tri, ctx, req["expected_output_tokens"] or tri["suggested_output_tokens"])}
        cold = ranker.quote(self.snap, req, tri, "frontier/max")
        warm = ranker.quote(self.snap, req, tri, "frontier/max", warm=True)
        self.assertLess(warm["estimated_request_usd"], cold["estimated_request_usd"])
        # the same tokens priced without the cache read discount would overstate what the default costs
        self.assertLess(r["default"]["expected_request_usd"], cold["estimated_request_usd"])
        self.assertGreater(r["default"]["expected_request_usd"], 0)


class AggregateTests(unittest.TestCase):
    def setUp(self):
        self.snap = market()
        now = time.time()
        bodies = [{"messages": CHAT, "default_model": "frontier/max"}] * 4 + \
                 [{"messages": CODE, "default_model": "frontier/max"}] * 2 + \
                 [{"messages": HARD, "default_model": "chatty/lite", "options": HARD_OPTIONS}] + \
                 [{"messages": CHAT, "default_model": "chatty/lite"}] + [{"messages": CODE}]
        self.fs = []
        for i, b in enumerate(bodies):
            r = run(self.snap, {**b, "metadata": {"session_id": f"s{i % 3}"}})
            f = R.facts({**_row(i, at=now - (len(bodies) - i) * 3600), "session_id": f"s{i % 3}"}, r, self.snap)
            self.fs.append(f)
        self.rep = R.aggregate(self.fs, {"total": 11, "errors": 1, "none": 1, "avg_took_ms": 3.0}, days=7,
                               since=now - 7 * 86400, until=now)

    def test_totals_add_up(self):
        rep, c, o = self.rep, self.rep["cost"], self.rep["outcomes"]
        self.assertEqual(rep["requests"]["decided"], 9)
        self.assertEqual(rep["requests"]["baselined"], 8)
        self.assertEqual(rep["requests"]["unbaselined"], 1)
        self.assertEqual((o["cheaper"]["count"], o["upgraded"]["count"], o["kept"]["count"]), (6, 1, 1))
        self.assertAlmostEqual(c["net_saved_usd"], c["baseline_usd"] - c["chooser_usd"], places=5)
        self.assertAlmostEqual(c["net_saved_usd"], c["gross_saved_usd"] - c["upgrade_cost_usd"] + c["other_usd"] + c["kept_usd"], places=5)
        self.assertGreater(c["gross_saved_usd"], 0)
        self.assertGreater(c["upgrade_cost_usd"], 0)
        self.assertAlmostEqual(c["net_saved_pct"], round(100 * c["net_saved_usd"] / c["baseline_usd"], 1), places=1)
        self.assertGreater(c["projected_30d_usd"], 0)

    def test_where_the_tokens_go(self):
        t = self.rep["tokens"]
        self.assertEqual((t["requests"], t["measured"]), (9, 0))
        keys = [c["key"] for c in t["categories"]]
        self.assertEqual(keys, ["system", "tools", "history", "ask", "tool_results", "output"])
        self.assertAlmostEqual(sum(c["token_share"] for c in t["categories"]), 1.0, delta=0.01)
        self.assertAlmostEqual(sum(c["usd_share"] for c in t["categories"]), 1.0, delta=0.01)
        self.assertAlmostEqual(t["total_usd"], self.rep["cost"]["expected_spend_usd"], delta=0.02 * t["total_usd"])
        out = t["categories"][-1]
        self.assertIsNone(out["cached_share"])
        self.assertGreater(out["usd_share"], out["token_share"])   # answers and thinking are priced at the output rate
        old = [{**f, "context": None} for f in self.fs]             # rows logged before the context block
        self.assertIsNone(R.aggregate(old, {"total": 9, "errors": 0, "none": 0}, days=7, since=0, until=time.time())["tokens"])

    def test_upgrades_go_to_hard_tasks_and_buy_performance(self):
        up = self.rep["outcomes"]["upgraded"]
        self.assertEqual(up["by_complexity"]["high"], 1)
        self.assertGreater(up["avg_performance_gain"], 0)
        self.assertGreater(up["usd_per_point"], 0)
        high = next(b for b in self.rep["by_complexity"] if b["key"] == "high")
        low = next(b for b in self.rep["by_complexity"] if b["key"] == "low")
        self.assertEqual(high["upgraded"], 1)
        self.assertGreater(low["net_saved_usd"], 0)
        keys = [b["key"] for b in self.rep["by_complexity"]]
        self.assertEqual(keys, [k for k in ("low", "medium", "high") if k in keys])  # in difficulty order
        p = self.rep["performance"]
        self.assertEqual(p["rescued"], 1)                     # the cheap default fell short; the upgrade cleared the bar
        self.assertEqual(p["missed"], sum(1 for f in self.fs if f["outcome"] and f["meets_target"] is False))
        self.assertEqual(p["right_sized"], sum(1 for f in self.fs if f["outcome"] == "cheaper" and f["meets_target"]
                                               and f["baseline_meets_target"]))
        self.assertEqual(p["compared"], 8)
        self.assertLess(p["avg_baseline"] - p["avg_chooser"], 20)
        self.assertAlmostEqual(p["as_good_or_better_share"] + p["worse_share"], 1.0, places=3)
        self.assertEqual(self.rep["by_mode"][0]["key"], "(no mode)")

    def test_days_moves_and_headline(self):
        rep = self.rep
        self.assertEqual(len(rep["by_day"]), 8)               # every day of the window, gaps included
        self.assertAlmostEqual(sum(d["net_saved_usd"] for d in rep["by_day"]), rep["cost"]["net_saved_usd"], places=5)
        top = rep["moves"][0]
        self.assertEqual((top["from"], top["outcome"]), ("frontier/max", "cheaper"))
        self.assertEqual(set(top), {"from", "to", "count", "net_saved_usd", "avg_performance_delta", "outcome"})
        self.assertEqual(rep["requests"]["sessions"], 3)
        self.assertEqual(len(rep["examples"]["biggest_upgrades"]), 1)
        self.assertIn("saved $", rep["headline"])
        self.assertIn("upgraded for harder tasks", rep["headline"])

    def test_empty_and_unbaselined(self):
        now = time.time()
        empty = R.aggregate([], {"total": 0, "errors": 0, "none": 0}, days=1, since=now - 86400, until=now)
        self.assertEqual(empty["headline"], "No Chooser decisions in the last 24 hours.")
        self.assertIsNone(empty["cost"]["net_saved_pct"])
        only = [f for f in self.fs if f["outcome"] is None]
        rep = R.aggregate(only, {"total": 1, "errors": 0, "none": 0}, days=7, since=now - 7 * 86400, until=now)
        self.assertIn("default_model", rep["headline"])


class TimeTaxTests(unittest.TestCase):
    """The time tax from logged calls: the agent's time where it reported one, else the server's."""

    def test_parse_last_choice(self):
        self.assertIsNone(timetax.parse_last_choice(None))
        self.assertEqual(timetax.parse_last_choice({"id": "cho_ab", "ms": 12.345}), {"id": "cho_ab", "ms": 12.3})
        self.assertEqual(timetax.parse_last_choice({"ms": 3000}), {"id": None, "ms": 3000.0})
        for bad, field in (([], "metadata.last_choice"), ({"ms": -1}, "metadata.last_choice.ms"),
                           ({"ms": True}, "metadata.last_choice.ms"), ({}, "metadata.last_choice.ms"),
                           ({"ms": 5, "id": "x1"}, "metadata.last_choice.id"),
                           ({"ms": 5, "took": 1}, "metadata.last_choice.took")):
            with self.assertRaises(timetax.TimingError) as e:
                timetax.parse_last_choice(bad)
            self.assertEqual(e.exception.field, field)

    def test_block_sums_calls_turns_sessions_and_days(self):
        day = 86400
        since, until = 10 * day, 13 * day - 1          # three whole days
        rows = [  # day 1: a turn of three calls (tool loop) in s1, measured by the agent
            {"at": since + 10, "session_id": "s1", "call_index": 1, "client_ms": 120.0, "server_ms": 40.0},
            {"at": since + 20, "session_id": "s1", "call_index": 2, "client_ms": 100.0, "server_ms": 30.0},
            {"at": since + 30, "session_id": "s1", "call_index": 3, "client_ms": 80.0, "server_ms": 20.0},
            # day 2: two turns in s2, server time only (an older plugin), one after a call that got no answer
            {"at": since + day + 5, "session_id": "s2", "call_index": None, "server_ms": 50.0},
            {"at": since + day + 9, "session_id": "s2", "call_index": 1, "server_ms": 70.0, "failed_ms": 3000.0},
            # day 3: a row logged before server_ms, with only the decision's own time
            {"at": since + 2 * day + 1, "session_id": None, "call_index": None, "took_ms": 9.0},
        ]
        t = timetax.block(rows, since, until)
        self.assertEqual((t["calls"], t["failed_calls"], t["turns"], t["sessions"]), (6, 1, 4, 2))
        self.assertEqual(t["total_ms"], 120 + 100 + 80 + 50 + 70 + 3000 + 9)
        self.assertEqual(t["avg_ms_per_call"], round(3429 / 7, 1))
        self.assertEqual(t["avg_ms_per_turn"], round(3429 / 4, 1))
        self.assertEqual(t["avg_ms_per_session"], round((300 + 3120) / 2, 1))
        self.assertEqual(t["calls_per_turn"], 1.5)
        self.assertEqual((t["measured_by_agent"], t["agent_share"]), (3, 0.5))
        self.assertEqual(t["avg_network_ms"], 70.0)                   # (80 + 70 + 60) / 3
        self.assertEqual((t["failed_ms"], t["max_ms"]), (3000.0, 3000.0))
        self.assertEqual([d["day"] for d in t["by_day"]], ["1970-01-11", "1970-01-12", "1970-01-13"])
        d1, d2, d3 = t["by_day"]
        self.assertEqual((d1["calls"], d1["turns"], d1["total_ms"], d1["avg_ms_per_call"], d1["avg_ms_per_turn"]),
                         (3, 1, 300.0, 100.0, 300.0))
        self.assertEqual((d2["calls"], d2["failed_calls"], d2["turns"], d2["total_ms"]), (2, 1, 2, 3120.0))
        self.assertEqual(d3["avg_ms_per_call"], 9.0)

    def test_empty(self):
        t = timetax.block([], 0, 86399)
        self.assertEqual((t["calls"], t["total_ms"], t["avg_ms_per_call"], t["avg_ms_per_turn"]), (0, 0, None, None))
        self.assertEqual(len(t["by_day"]), 1)


class ReportEndpointTests(ServerCase):
    MODE = "cloud"

    def test_report_csv_and_api(self):
        self.c.call("POST", "/api/auth/signup", {"email": f"r{time.time_ns()}@example.com", "password": "correcthorse"})
        key = self.c.call("POST", "/api/keys", {"name": "hermes"})[1]["key"]
        agent, hdrs = Client(self.port), {"Authorization": f"Bearer {key}", "X-Requested-With": ""}
        empty = self.c.call("GET", "/api/chooser/report")[1]
        self.assertEqual((empty["object"], empty["requests"]["total"]), ("chooser.report", 0))
        msgs = [{"role": "user", "content": "write a python function to merge two sorted lists"}]
        for i in range(3):
            st, out, _ = agent.call("POST", "/v1/choose", {"messages": msgs, "default_model": "acme/alpha-1",
                                                            "metadata": {"session_id": f"s{i}"}, "agent": "hermes"}, headers=hdrs)
            self.assertEqual(st, 200, out)
        agent.call("POST", "/v1/choose", {"incumbent": 3}, headers=hdrs)          # an error: counted, not compared
        rep = self.c.call("GET", "/api/chooser/report?days=7")[1]
        self.assertEqual((rep["requests"]["total"], rep["requests"]["errors"], rep["requests"]["decided"]), (4, 1, 3))
        self.assertEqual(rep["window"]["days"], 7)
        self.assertEqual(rep["requests"]["baseline_kinds"]["default"], rep["requests"]["baselined"])
        self.assertEqual(self.c.call("GET", "/api/chooser/report?days=0")[0], 400)
        self.assertEqual(self.c.call("GET", "/api/chooser/report?days=abc")[0], 400)
        self.assertEqual(self.c.call("GET", "/api/chooser/report?agent=nobody")[1]["requests"]["total"], 0)
        self.assertEqual(self.c.call("GET", "/api/chooser/report?mode=NoSuchMode")[1]["requests"]["total"], 0)
        st, v1, _ = agent.call("GET", "/v1/choose/report?days=7", headers=hdrs)
        self.assertEqual((st, v1["requests"]["decided"]), (200, 3))
        st, _, _ = Client(self.port).call("GET", "/v1/choose/report", headers={"Authorization": "Bearer mf_beta_public", "X-Requested-With": ""})
        self.assertEqual(st, 403)
        tax = rep["time_tax"]                                  # every call is timed by the server, the rejected one too
        self.assertEqual((tax["calls"], tax["turns"], tax["sessions"], tax["measured_by_agent"]), (4, 4, 3, 0))
        self.assertGreater(tax["total_ms"], 0)
        self.assertEqual(sum(d["calls"] for d in tax["by_day"]), 4)
        self.assertIn("Time tax:", rep["headline"])
        st, csv_text, r = self.c.call("GET", "/api/chooser/report.csv")
        self.assertEqual(st, 200)
        self.assertIn("text/csv", r.getheader("Content-Type"))
        lines = csv_text.strip().splitlines() if isinstance(csv_text, str) else csv_text.decode().strip().splitlines()
        self.assertEqual(lines[0].split(","), list(R.CSV_COLUMNS))
        self.assertEqual(len(lines), 4)
        self.assertEqual(lines[0].split(",")[-2:], ["time_ms", "time_source"])
        other = Client(self.port)                              # another workspace sees none of it
        other.call("POST", "/api/auth/signup", {"email": f"o{time.time_ns()}@example.com", "password": "correcthorse"})
        self.assertEqual(other.call("GET", "/api/chooser/report")[1]["requests"]["total"], 0)
        self.assertEqual(Client(self.port).call("GET", "/api/chooser/report")[0], 401)

    def test_the_agent_reports_its_time_with_the_next_request(self):
        self.c.call("POST", "/api/auth/signup", {"email": f"t{time.time_ns()}@example.com", "password": "correcthorse"})
        key = self.c.call("POST", "/api/keys", {"name": "hermes"})[1]["key"]
        agent, hdrs = Client(self.port), {"Authorization": f"Bearer {key}", "X-Requested-With": ""}
        msgs = [{"role": "user", "content": "write a python function to merge two sorted lists"}]

        def ask(**meta):
            return agent.call("POST", "/v1/choose", {"messages": msgs, "default_model": "acme/alpha-1",
                                                     "metadata": {"session_id": "s1", **meta}}, headers=hdrs)

        st, a, _ = ask(api_call_index=1)
        self.assertEqual(st, 200, a)
        self.assertGreater(a["server_ms"], 0)                  # tells the agent this server takes last_choice
        self.assertEqual(ask(api_call_index=2, last_choice={"id": a["id"], "ms": 250})[0], 200)
        self.assertEqual(ask(api_call_index=1, last_choice={"ms": 3000})[0], 200)    # the call before got no answer
        st, err, _ = ask(last_choice={"ms": "slow"})
        self.assertEqual((st, err["error"].get("field") if isinstance(err.get("error"), dict) else err.get("field")),
                         (400, "metadata.last_choice.ms"))
        ask(last_choice={"id": a["id"], "ms": 999})            # reported twice: the first report stands
        rows = self.c.call("GET", "/api/chooser/log")[1]["items"][::-1]
        self.assertEqual((rows[0]["client_ms"], rows[0]["call_index"]), (250.0, 1))
        self.assertEqual((rows[2]["failed_ms"], rows[1]["call_index"]), (3000.0, 2))
        self.assertTrue(all(r["server_ms"] is not None for r in rows))
        tax = self.c.call("GET", "/api/chooser/report")[1]["time_tax"]
        self.assertEqual((tax["calls"], tax["failed_calls"], tax["measured_by_agent"], tax["turns"]), (5, 1, 1, 4))
        server = sum(r["server_ms"] for r in rows[1:])
        self.assertAlmostEqual(tax["total_ms"], 250 + 3000 + server, delta=0.2)
        self.assertEqual(tax["failed_ms"], 3000.0)


if __name__ == "__main__":
    unittest.main()
