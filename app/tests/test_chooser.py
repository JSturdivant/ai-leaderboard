"""The Chooser (POST /v1/choose): decisions, constraints, switching and savings, reasoning levels, profiles, speed,
the endpoint and its audit log."""

import copy
import time
import unittest

from modelfit import chooser
from tests import helpers
from tests.test_server import Client, ServerCase

DIMS = ("coding", "agentic", "reasoning", "math", "chat", "multimodal", "enterprise")


def _model(mid, scores, price, via=("openrouter",), country="US", ctx=200_000, tools=True, vision=False, cache=None,
           open_weights=False, age=60, reasoning=True):
    p_in, p_out = price
    cr, cw = cache if cache else (None, None)
    chan = {}
    for v in via:
        c = {"in": p_in, "out": p_out, "provider": "Nous Portal" if v == "nous" else f"{mid.split('/')[0].title()}Host",
             "note": None, "via": v, "cr": cr, "cw": cw, "long_tier": None}
        chan.setdefault("nous" if v == "nous" else "openrouter" if v == "openrouter" else "primary", []).append(c)
    return {"id": mid, "base": mid, "name": mid, "vendor": mid.split("/")[0], "released": "2026-10-01", "ctx": ctx,
            "tools": tools, "reasoning": reasoning, "vision": vision, "open_weights": open_weights, "country": country,
            "reliability": 95.0, "providers": len(via), "age_days": age,
            "latency": {"basis": "measured", "ttft_s": 0.5, "tokens_per_s": 80, "index": 60.0},
            "scores": {d: {"s": float(s)} for d, s in zip(DIMS, scores) if s is not None},
            "cost": {"lowest": None, "channels": chan}}


def market(extra=0):
    snap = helpers.snapshot()
    cfg = copy.deepcopy(snap["config"])
    cfg["categories"] = {d: {"label": d.title()} for d in DIMS}
    cfg["scoring"] = {**(cfg.get("scoring") or {}), "priors": {d: 50.0 for d in DIMS}}
    #                        coding agentic reasoning math chat multimodal enterprise
    models = [
        _model("frontier/max", (96, 95, 96, 95, 92, 94, 93), (5.0, 25.0), via=("openrouter", "frontier"), cache=(0.5, 6.25),
               ctx=1_000_000, vision=True),
        _model("coder/pro", (93, 88, 78, 70, 62, 50, 60), (1.0, 4.0), via=("openrouter", "nous"), cache=(0.1, None)),
        _model("chatty/lite", (45, 40, 55, 40, 86, 40, 60), (0.1, 0.4), country="CN", cache=(0.01, None)),
        _model("nous/hermes-5", (72, 75, 72, 65, 82, 50, 70), (0.3, 1.2), via=("nous",), open_weights=True),
        _model("mid/general", (74, 70, 74, 70, 78, 60, 72), (0.5, 2.0), country="FR", cache=(0.05, None)),
        _model("tiny/notools", (30, 20, 35, 30, 60, 20, 40), (0.02, 0.05), tools=False, ctx=32_000, reasoning=False),
    ]
    for i in range(extra):  # filler for the speed test: a market the size of the real one
        q = 40 + (i * 37) % 55
        models.append(_model(f"fill{i % 40}/m{i}", tuple(q + (j * 7 + i) % 10 for j in range(7)),
                             (0.05 + (i % 50) * 0.2, 0.2 + (i % 50) * 0.8), via=("openrouter",) if i % 3 else ("openrouter", "nous"),
                             cache=(0.01 + (i % 50) * 0.02, None) if i % 2 else None, country=("US", "CN", "FR", "DE")[i % 4]))
    return {**snap, "config": cfg, "models": models, "generated_at": "2026-12-04T00:00:00Z"}


CODE = [{"role": "system", "content": "You are Hermes, a coding agent."},
        {"role": "user", "content": "Write a Python function that parses a CSV file and returns a list of dicts, with unit tests."}]
CHAT = [{"role": "user", "content": "hey, how was your weekend? any fun plans?"}]


def run(snap, body, profiles=None):
    req, ctx = chooser.parse(body, profiles)
    return chooser.choose(snap, req, ctx)


class ChooseTests(unittest.TestCase):
    def setUp(self):
        self.snap = market()

    def test_first_call_chooses_a_task_fit_and_prices_it(self):
        r = run(self.snap, {"messages": CODE, "weights": {"performance": 0.7, "cost": 0.3}})
        self.assertEqual((r["object"], r["decision"]), ("model.choice", "choose"))
        self.assertEqual(r["task"]["category"], "coding")
        self.assertEqual(r["model"], "coder/pro")  # near-frontier coding at a fifth of the price
        c = r["cost"]
        self.assertAlmostEqual(sum(c["breakdown"].values()), c["expected_request_usd"], places=6)
        self.assertGreater(c["expected_horizon_usd"], 0)
        self.assertEqual(r["request_model"], r["model"])
        self.assertIn(r["provider"], ("openrouter", "nous"))
        self.assertLessEqual(len(r["alternatives"]), 3)
        self.assertNotIn(r["model"], [a["model"] for a in r["alternatives"]])

    def test_task_changes_the_pick(self):
        w = {"performance": 0.6, "cost": 0.4}
        code = run(self.snap, {"messages": CODE, "weights": w})["model"]
        chat = run(self.snap, {"messages": CHAT, "weights": w})["model"]
        self.assertNotEqual(code, chat)

    def test_savings_against_an_expensive_default(self):
        r = run(self.snap, {"messages": CODE, "default_model": "frontier/max", "weights": {"performance": 0.5, "cost": 0.5}})
        self.assertEqual(r["decision"], "switch")
        self.assertNotEqual(r["model"], "frontier/max")
        sv = r["savings"]["vs_incumbent"]
        self.assertGreater(sv["request_usd"], 0)
        self.assertGreater(sv["percent"], 50)
        self.assertEqual(r["incumbent"]["model"], "frontier/max")
        self.assertIsNotNone(r["incumbent"]["prices_per_m"])

    def test_warm_cache_keeps_the_incumbent_unless_a_switch_pays(self):
        long_conv = [{"role": "system", "content": "You are Hermes. " + "context " * 6000}] + CODE[1:] + \
                    [{"role": "assistant", "content": "def parse(): ..."}, {"role": "user", "content": "now add type hints"}]
        base = {"messages": long_conv, "incumbent": "mid/general", "weights": {"performance": 0.9, "cost": 0.1},
                "metadata": {"seconds_since_last_request": 20, "cached_tokens": 8000}}
        warm = run(self.snap, {**base, "options": {"min_switch_gain": 50}})
        self.assertEqual((warm["decision"], warm["model"]), ("stay", "mid/general"))
        self.assertTrue(warm["incumbent"]["cache"]["warm"])
        self.assertEqual(warm["savings"]["vs_incumbent"]["request_usd"], 0.0)
        go = run(self.snap, {**base, "options": {"min_switch_gain": 0}})
        self.assertEqual(go["decision"], "switch")
        self.assertGreater(go["savings"]["switching_cost_usd"], 0)  # the cache it throws away

    def test_mid_tool_loop_raises_the_switch_bar(self):
        body = {"messages": CODE, "incumbent": "mid/general", "options": {"min_switch_gain": 0, "mid_turn_switch_gain": 90}}
        self.assertEqual(run(self.snap, body)["decision"], "switch")
        mid = run(self.snap, {**body, "metadata": {"api_call_index": 3}})
        self.assertEqual(mid["decision"], "stay")
        self.assertEqual(mid["constraints"]["switch_gain_threshold"], 90)

    def test_excluded_incumbent_is_always_left(self):
        r = run(self.snap, {"messages": CODE, "incumbent": "coder/pro", "constraints": {"exclude_models": ["coder/pro"]}})
        self.assertEqual(r["decision"], "switch")
        self.assertFalse(r["incumbent"]["eligible"])
        self.assertEqual(r["incumbent"]["excluded_reason"], "excluded_model")
        self.assertIsNotNone(r["incumbent"]["expected_request_usd"])  # still priced, as the savings baseline

    def test_providers_constraint_and_provider_aliases(self):
        r = run(self.snap, {"messages": CHAT, "constraints": {"providers": ["Nous-Portal"]}})
        self.assertEqual(r["provider"], "nous")
        self.assertEqual(r["constraints"]["providers"], ["nous"])
        self.assertTrue(all(a["provider"] == "nous" for a in r["alternatives"]))
        lab = run(self.snap, {"messages": CODE, "constraints": {"providers": ["frontier"]}})
        self.assertEqual((lab["model"], lab["request_model"]), ("frontier/max", "max"))

    def test_country_allowlist_and_denylist(self):
        r = run(self.snap, {"messages": CHAT, "weights": {"cost": 1}, "constraints": {"exclude_countries": ["CN"]}})
        self.assertNotEqual(r["model"], "chatty/lite")
        r = run(self.snap, {"messages": CHAT, "constraints": {"countries": ["FR"]}})
        self.assertEqual(r["model"], "mid/general")

    def test_session_budget_caps_the_request(self):
        big = [{"role": "user", "content": "Refactor this module: " + "x = 1\n" * 20000}]
        free_run = run(self.snap, {"messages": big, "weights": {"performance": 1}})
        capped = run(self.snap, {"messages": big, "weights": {"performance": 1},
                                 "constraints": {"session_budget_usd": 1.0}, "metadata": {"session_spend_usd": 0.995}})
        self.assertLess(capped["cost"]["expected_request_usd"], free_run["cost"]["expected_request_usd"])
        self.assertLessEqual(capped["cost"]["expected_request_usd"], 0.005 + 1e-9)
        self.assertAlmostEqual(capped["constraints"]["budget_remaining_usd"], 0.005, places=6)

    def test_tools_require_tool_capable_models_and_nothing_fits(self):
        tools = [{"type": "function", "function": {"name": "terminal", "description": "run a shell command"}}]
        r = run(self.snap, {"messages": CHAT, "tools": tools, "weights": {"cost": 1}})
        self.assertNotEqual(r["model"], "tiny/notools")
        none = run(self.snap, {"messages": CODE, "incumbent": "coder/pro", "constraints": {"models": ["tiny/notools"]},
                               "tools": tools})
        self.assertEqual((none["decision"], none["model"]), ("none", "coder/pro"))
        self.assertIn("needs_tool_use", none["reason"])

    def test_token_counts_cover_the_whole_conversation(self):
        msgs = [{"role": "system", "content": "s " * 20000}] + [{"role": "user" if i % 2 else "assistant", "content": "w " * 2000}
                                                                for i in range(30)] + [{"role": "user", "content": "go on"}]
        r = run(self.snap, {"messages": msgs})
        a = r["assumptions"]
        self.assertGreater(a["input_tokens"], 30_000)  # the triage window is clipped; the bill is not
        explicit = run(self.snap, {"messages": CODE, "metadata": {"input_tokens": 50_000, "prefix_tokens": 48_000}})
        self.assertEqual(explicit["assumptions"]["conversation"]["prefix_tokens"], 48_000)
        self.assertEqual(explicit["assumptions"]["input_tokens"], 50_000)

    def test_triage_is_cached_across_a_tool_loop(self):
        body = {"messages": CODE + [{"role": "user", "content": "unique %f" % time.time()}]}
        self.assertFalse(run(self.snap, body)["triage_cached"])
        self.assertTrue(run(self.snap, body)["triage_cached"])

    def test_validation(self):
        for body, field in [({"bogus": 1}, "bogus"), ({"constraints": {"providers": []}}, "constraints.providers"),
                            ({"constraints": {"color": "red"}}, "constraints.color"), ({"incumbent": "nomodel"}, "incumbent"),
                            ({"metadata": {"api_call_index": 0}}, "metadata.api_call_index"),
                            ({"options": {"alternatives": 99}}, "options.alternatives"), ({"weights": {"speedy": 1}}, "weights.speedy"),
                            ({"constraints": {"session_budget_usd": -1}}, "constraints.session_budget_usd"),
                            ({"options": {"reasoning_effort": "max"}}, "options.reasoning_effort"),
                            ({"options": {"max_reasoning_effort": "off"}}, "options.max_reasoning_effort"),
                            ({"profile": "Nope"}, "profile"), ({"profile": 3}, "profile")]:
            with self.assertRaises(chooser.ChooseError) as e:
                chooser.parse(body)
            self.assertEqual(e.exception.field, field, body)

    def test_fast_on_a_full_size_market(self):
        snap = market(extra=600)
        msgs = [{"role": "system", "content": "You are Hermes. " * 400}] + \
               [{"role": "user" if i % 2 else "assistant", "content": f"step {i}: ran the tests, 3 failures in parser.py " * 30}
                for i in range(40)] + [{"role": "user", "content": "fix the remaining failing test"}]
        tools = [{"type": "function", "function": {"name": f"tool{i}", "description": "does a thing " * 10,
                                                   "parameters": {"type": "object"}}} for i in range(25)]
        body = {"messages": msgs, "tools": tools, "incumbent": "coder/pro", "default_model": "frontier/max",
                "metadata": {"seconds_since_last_request": 5, "cached_tokens": 20000}}
        run(snap, body)  # warm the view cache
        times = []
        for i in range(5):
            b = dict(body, messages=msgs + [{"role": "user", "content": f"variant {i}"}])  # cold triage every time
            t0 = time.perf_counter()
            run(snap, b)
            times.append((time.perf_counter() - t0) * 1000)
        self.assertLess(sorted(times)[2], 150, times)  # median, generous for slow CI; ~20-40 ms on a laptop


class ReasoningTests(unittest.TestCase):
    def setUp(self):
        self.snap = market()

    def test_level_follows_the_task_and_is_priced_in(self):
        hard = run(self.snap, {"messages": [{"role": "user", "content": "Prove that there are infinitely many primes p "
                                                                        "such that p+2 is also prime is open; instead prove "
                                                                        "rigorously that sqrt(2) is irrational, step by step."}],
                               "constraints": {"providers": ["openrouter"]}})
        easy = run(self.snap, {"messages": CHAT, "constraints": {"providers": ["openrouter"]}})
        rh, re_ = hard["reasoning"], easy["reasoning"]
        if rh["supported"] and re_["supported"]:
            order = ("minimal", "low", "medium", "high", "xhigh")
            self.assertGreater(order.index(rh["effort"]), order.index(re_["effort"]))
            self.assertEqual(rh["parameters"], {"reasoning": {"effort": rh["effort"]}})   # OpenRouter's shape
            self.assertEqual(rh["source"], "auto")
            c = hard["cost"]
            self.assertGreater(c["reasoning_usd"], 0)
            self.assertEqual(c["breakdown"]["reasoning"], c["reasoning_usd"])
            self.assertAlmostEqual(sum(c["breakdown"].values()), c["expected_request_usd"], places=6)

    def test_fixed_capped_and_off(self):
        body = {"messages": CODE, "constraints": {"providers": ["openrouter"]}}
        fixed = run(self.snap, {**body, "options": {"reasoning_effort": "high"}})["reasoning"]
        self.assertEqual((fixed["effort"], fixed["source"]), ("high", "request"))
        capped = run(self.snap, {**body, "options": {"reasoning_effort": "high", "max_reasoning_effort": "low"}})["reasoning"]
        self.assertEqual(capped["effort"], "low")
        off = run(self.snap, {**body, "options": {"reasoning_effort": "off"}})
        self.assertIsNone(off["reasoning"]["effort"])
        self.assertEqual(off["cost"]["reasoning_usd"], 0.0)

    def test_provider_levels_and_parameters(self):
        self.assertEqual(chooser.reasoning_parameters("openai", "low"), {"reasoning_effort": "low"})
        self.assertEqual(chooser.reasoning_parameters("anthropic", "high")["thinking"]["budget_tokens"], 24576)
        self.assertEqual(chooser.reasoning_parameters("nous", "medium"), {"reasoning": {"effort": "medium"}})
        self.assertEqual(chooser._nearest("medium", ("low", "high")), "high")   # xAI: low or high, ties go up
        self.assertEqual(chooser._nearest("minimal", ("low", "high")), "low")

    def test_models_without_reasoning_get_none(self):
        r = run(self.snap, {"messages": CHAT, "constraints": {"models": ["tiny/notools"]}})
        self.assertEqual(r["model"], "tiny/notools")
        self.assertEqual((r["reasoning"]["supported"], r["reasoning"]["effort"]), (False, None))
        self.assertEqual(r["cost"]["reasoning_usd"], 0.0)


PICKS = {"Cheap": {"max_cost": 0.1, "weights": {"chat": 0.4, "agentic": 0.3, "reasoning": 0.15, "coding": 0.15}},
         "Coding": {"max_cost": None, "require": ["tools"], "min_context": 128000, "weights": {"coding": 0.75, "agentic": 0.25}},
         "Thinking": {"max_cost": None, "require": ["reasoning"], "weights": {"reasoning": 0.55, "math": 0.15}}}


class ProfileTests(unittest.TestCase):
    def setUp(self):
        self.snap = market()

    def test_a_picks_alias_supplies_mix_cap_and_requirements(self):
        r = run(self.snap, {"messages": CODE, "profile": "cheap"}, PICKS)   # any case
        self.assertEqual(r["profile"]["name"], "Cheap")
        self.assertEqual(r["profile"]["applied"]["max_blended_cost"], 0.1)
        self.assertEqual(r["model"], "tiny/notools")                       # the only model under $0.10/M blended
        coding = run(self.snap, {"messages": CODE, "profile": "Coding"}, PICKS)
        self.assertEqual(coding["profile"]["applied"]["require_tools"], True)
        self.assertEqual(coding["profile"]["applied"]["performance"], {"coding": 0.75, "agentic": 0.25})
        self.assertNotEqual(coding["model"], "tiny/notools")

    def test_the_request_wins_over_the_profile(self):
        r = run(self.snap, {"messages": CODE, "profile": "Cheap", "constraints": {"max_blended_cost": 50}}, PICKS)
        self.assertNotIn("max_blended_cost", r["profile"]["applied"])
        self.assertNotEqual(r["model"], "tiny/notools")

    def test_default_and_unknown(self):
        self.assertEqual(run(self.snap, {"messages": CODE, "profile": "default"}, PICKS)["profile"]["source"], "default")
        self.assertIsNone(run(self.snap, {"messages": CODE})["profile"])
        with self.assertRaises(chooser.ChooseError) as e:
            chooser.parse({"profile": "Jumbo"}, PICKS)
        self.assertIn("Cheap", str(e.exception))


class ChooseApiTests(ServerCase):
    MODE = "cloud"

    def test_endpoint_with_the_beta_key(self):
        hdrs = {"Authorization": "Bearer mf_beta_public", "X-Requested-With": ""}
        for path in ("/v1/choose", "/v1/select"):                       # the original name still answers
            st, out, _ = Client(self.port).call("POST", path, {"prompt": "write a sorting function in python"}, headers=hdrs)
            self.assertEqual(st, 200, out)
            self.assertEqual(out["object"], "model.choice")
            self.assertIn(out["decision"], ("choose", "none"))
        st, out, _ = Client(self.port).call("POST", "/v1/choose", {"incumbent": 3}, headers=hdrs)
        self.assertEqual((st, out.get("field")), (400, "incumbent"))
        self.assertEqual(Client(self.port).call("POST", "/v1/choose", {}, headers={"X-Requested-With": ""})[0], 401)
        st, out, _ = Client(self.port).call("GET", "/v1/choose/profiles", headers=hdrs)   # beta: the preset aliases
        self.assertEqual(out["data"][0]["name"], "default")
        self.assertIn("Cheap", [p["name"] for p in out["data"]])

    def test_every_request_is_logged_for_the_workspace(self):
        self.c.call("POST", "/api/auth/signup", {"email": f"c{time.time_ns()}@example.com", "password": "correcthorse"})
        key = self.c.call("POST", "/api/keys", {"name": "hermes"})[1]["key"]
        agent = Client(self.port)
        hdrs = {"Authorization": f"Bearer {key}", "X-Requested-With": ""}
        body = {"messages": [{"role": "user", "content": "write a python function to merge two sorted lists"}],
                "metadata": {"session_id": "sess-1"}, "agent": {"name": "hermes", "version": "0.19.0"},
                "default_model": "acme/alpha-1"}
        st, out, _ = agent.call("POST", "/v1/choose", body, headers=hdrs)
        self.assertEqual(st, 200, out)
        names = [p["name"] for p in agent.call("GET", "/v1/choose/profiles", headers=hdrs)[1]["data"]]
        st, out2, _ = agent.call("POST", "/v1/choose", {**body, "profile": names[1]}, headers=hdrs)
        self.assertEqual(out2["profile"]["name"], names[1])
        self.assertEqual(agent.call("POST", "/v1/choose", {**body, "profile": "NoSuchAlias"}, headers=hdrs)[0], 400)

        log = self.c.call("GET", "/api/chooser/log")[1]
        self.assertEqual(len(log["items"]), 3)
        bad, second, first = log["items"]
        self.assertEqual((bad["status"], bad["decision"]), (400, None))
        self.assertIn("profile", bad["error"])
        self.assertEqual((first["agent"], first["session_id"], first["decision"], first["model"]),
                         ("hermes", "sess-1", out["decision"], out["model"]))
        self.assertEqual(second["profile"], names[1])
        self.assertEqual(log["stats"]["last_24h"]["requests"], 3)
        self.assertEqual(log["stats"]["sessions"][0]["session_id"], "sess-1")
        entry = self.c.call("GET", f"/api/chooser/log/{first['id']}")[1]
        self.assertEqual(entry["request"]["messages"], body["messages"])     # the payload as received
        self.assertEqual(entry["response"]["model"], out["model"])           # and the full answer
        self.assertEqual(self.c.call("GET", "/api/chooser/log?session=nope")[1]["items"], [])
        self.assertEqual(len(self.c.call("GET", "/api/chooser/log?decision=error")[1]["items"]), 1)
        self.assertEqual(self.c.call("GET", "/api/chooser/log/999999")[0], 404)
        # another workspace sees none of it
        other = Client(self.port)
        other.call("POST", "/api/auth/signup", {"email": f"o{time.time_ns()}@example.com", "password": "correcthorse"})
        self.assertEqual(other.call("GET", "/api/chooser/log")[1]["items"], [])
        self.assertEqual(other.call("GET", f"/api/chooser/log/{first['id']}")[0], 404)
        self.assertEqual(self.c.call("DELETE", "/api/chooser/log")[0], 200)
        self.assertEqual(self.c.call("GET", "/api/chooser/log")[1]["items"], [])

    def test_large_payloads_are_trimmed_for_storage(self):
        from modelfit import chooserlog
        msgs = [{"role": "user" if i % 2 else "assistant", "content": "x" * 20_000} for i in range(30)]
        text, size, cut = chooserlog._stored_request({"messages": msgs})
        self.assertTrue(cut)
        self.assertGreater(size, chooserlog.MAX_STORED)
        self.assertLessEqual(len(text.encode()), chooserlog.MAX_STORED)


class ChooseSelfhostTests(ServerCase):
    MODE = "selfhost"

    def test_any_key_works_self_hosted_and_is_logged(self):
        hdrs = {"Authorization": "Bearer anything", "X-Requested-With": ""}
        st, out, r = Client(self.port).call("POST", "/v1/choose", {"prompt": "write a sorting function"}, headers=hdrs)
        self.assertEqual((st, out["object"], r.getheader("X-RateLimit-Limit")), (200, "model.choice", "unlimited"))
        items = Client(self.port).call("GET", "/api/chooser/log")[1]["items"]
        self.assertEqual(items[0]["model"], out["model"])


if __name__ == "__main__":
    unittest.main()
