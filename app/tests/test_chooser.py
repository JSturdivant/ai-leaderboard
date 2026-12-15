"""The Chooser (POST /v1/choose): decisions, constraints, switching and savings, reasoning levels, profiles, speed,
the endpoint and its audit log."""

import copy
import time
import unittest

from lom import chooser, ranker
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
        self.assertEqual(r["constraints"]["applied"], {"countries": ["FR"]})

    def test_country_allowlist_moves_a_warm_incumbent_even_mid_tool_loop(self):
        body = {"messages": CODE, "incumbent": {"model": "chatty/lite", "provider": "openrouter"},
                "metadata": {"api_call_index": 3, "cached_tokens": 20000, "seconds_since_last_request": 1.5,
                             "input_tokens": 20000, "prefix_tokens": 20000},
                "constraints": {"providers": ["openrouter"], "countries": ["us"]}}
        r = run(self.snap, body)
        self.assertEqual(r["decision"], "switch")
        self.assertNotEqual(r["model"], "chatty/lite")
        self.assertEqual((r["incumbent"]["eligible"], r["incumbent"]["excluded_reason"]), (False, "country_filter"))
        self.assertEqual(r["constraints"]["applied"], {"countries": ["US"]})    # what the decision enforced, normalized
        self.assertNotIn("chatty/lite", [a["model"] for a in r["alternatives"]])
        del body["constraints"]["countries"]                              # not sent: the warm incumbent may stay
        r = run(self.snap, body)
        self.assertNotIn("countries", r["constraints"]["applied"])

    def test_session_budget_caps_the_request(self):
        big = [{"role": "user", "content": "Format this module: " + "x = 1\n" * 20000}]
        free_run = run(self.snap, {"messages": big, "weights": {"performance": 1}})
        capped = run(self.snap, {"messages": big, "weights": {"performance": 1},
                                 "constraints": {"session_budget_usd": 1.0}, "metadata": {"session_spend_usd": 0.99}})
        self.assertLess(capped["cost"]["expected_request_usd"], free_run["cost"]["expected_request_usd"])
        self.assertLessEqual(capped["cost"]["expected_request_usd"], 0.01 + 1e-9)
        self.assertAlmostEqual(capped["constraints"]["budget_remaining_usd"], 0.01, places=6)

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
                            ({"profile": "Nope"}, "profile"), ({"profile": 3}, "profile"),
                            ({"mode": "Nope"}, "mode"), ({"mode": 3}, "mode"), ({"tradeoff": {"quality": 1}}, "tradeoff.quality"),
                            ({"tradeoff": {"cost": 0}}, "tradeoff"), ({"tradeoff": {"cost": -1}}, "tradeoff.cost"),
                            ({"tradeoff": [1]}, "tradeoff"), ({"options": {"sufficiency": 2}}, "options.sufficiency"),
                            ({"options": {"sufficiency": "max"}}, "options.sufficiency")]:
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


def mode(name, performance=None, tradeoff=None, constraints=None, options=None, default_model=None, is_default=False):
    """A mode object as the server hands it to chooser.parse (docs/CHOOSER_MODES.md)."""
    con = {"max_blended_cost": None, "min_context": None, "require_tools": None, "reasoning": None, "free": None,
           "models": [], "exclude_models": [], "vendors": [], "exclude_vendors": [], "countries": [], "exclude_countries": [],
           "max_cost_per_request": None, "providers": None}
    opt = {"reasoning_effort": "auto", "max_reasoning_effort": None, "min_switch_gain": None, "sufficiency": "auto"}
    return {"name": name, "note": "", "source": "workspace", "is_default": is_default, "performance": performance or {},
            "tradeoff": tradeoff, "constraints": {**con, **(constraints or {})}, "options": {**opt, **(options or {})},
            "default_model": default_model}


MODES = {
    "Default": mode("Default", {"coding": 0.4, "reasoning": 0.3, "chat": 0.3}, is_default=True),
    "Coding": mode("Coding", {"coding": 0.75, "agentic": 0.25}, {"performance": 0.7, "cost": 0.2, "speed": 0.1},
                   {"min_context": 128000, "require_tools": True, "exclude_models": ["tiny/notools"], "max_cost_per_request": 0.05},
                   {"min_switch_gain": 5, "max_reasoning_effort": "medium"},
                   default_model={"model": "coder/pro", "provider": "openrouter", "request_model": "coder/pro", "pinned": False}),
    "Frugal": mode("Frugal", {"chat": 1}, {"performance": 0.2, "cost": 0.8},
                   {"models": ["chatty/lite", "mid/general", "nous/hermes-5"], "providers": ["openrouter", "Nous-Portal"],
                    "exclude_countries": ["CN"], "max_blended_cost": 1.0}, {"sufficiency": 0}),
}


def run_modes(snap, body, default_mode="Default", modes=MODES, profiles=None):
    req, ctx = chooser.parse(body, profiles, modes, default_mode)
    return chooser.choose(snap, req, ctx)


class ModeTests(unittest.TestCase):
    def setUp(self):
        self.snap = market()

    def test_a_named_mode_supplies_mix_tradeoff_constraints_and_options(self):
        r = run_modes(self.snap, {"messages": CODE, "mode": "coding"})       # any case
        m = r["mode"]
        self.assertEqual((m["name"], m["source"], m["is_default"], m["selected_by"]), ("Coding", "workspace", False, "request"))
        self.assertEqual(m["default_model"]["model"], "coder/pro")
        a = m["applied"]
        self.assertEqual(a["performance"], {"coding": 0.75, "agentic": 0.25})
        self.assertEqual(a["tradeoff"], {"performance": 0.7, "cost": 0.2, "speed": 0.1})
        self.assertEqual((a["min_context"], a["require_tools"], a["exclude_models"]), (128000, True, ["tiny/notools"]))
        self.assertEqual((a["min_switch_gain"], a["max_reasoning_effort"]), (5, "medium"))
        self.assertEqual(r["weights"], {"performance": 0.7, "savings": 0.2, "latency": 0.1})
        self.assertEqual((r["fit"]["mix_basis"], r["fit"]["weights_basis"]), ("blend", "mode"))
        self.assertEqual(r["fit"]["mode_mix"], {"coding": 0.75, "agentic": 0.25})
        self.assertEqual(r["constraints"]["switch_gain_threshold"], 5)
        self.assertLessEqual(r["cost"]["expected_request_usd"], 0.05)
        self.assertIsNone(r["profile"])

    def test_the_default_mode_applies_when_none_is_named(self):
        r = run_modes(self.snap, {"messages": CODE})
        self.assertEqual((r["mode"]["name"], r["mode"]["is_default"], r["mode"]["selected_by"]), ("Default", True, "default"))
        named = run_modes(self.snap, {"messages": CODE, "mode": "DEFAULT"})
        self.assertEqual((named["mode"]["name"], named["mode"]["selected_by"]), ("Default", "default"))
        self.assertTrue(run_modes(self.snap, {"messages": CODE}, default_mode="Coding")["mode"]["is_default"])
        for dm in (None, "Vanished"):                                          # no default, or one that no longer exists
            self.assertIsNone(run_modes(self.snap, {"messages": CODE}, default_mode=dm)["mode"])
        self.assertIsNone(run(self.snap, {"messages": CODE})["mode"])          # callers that pass no modes: unchanged

    def test_mode_none_and_the_mode_profile_precedence(self):
        none = run_modes(self.snap, {"messages": CODE, "mode": "none"})
        self.assertIsNone(none["mode"])
        self.assertEqual(none["fit"]["mix_basis"], "triage")
        self.assertIsNone(none["fit"]["mode_mix"])
        prof = run_modes(self.snap, {"messages": CODE, "profile": "Coding"}, profiles=PICKS)
        self.assertIsNone(prof["mode"])                                        # a profile, not the default mode
        self.assertEqual(prof["profile"]["name"], "Coding")
        self.assertEqual(prof["fit"]["mode_mix"], {"coding": 0.75, "agentic": 0.25})   # its mix is the prior too
        self.assertIsNone(run_modes(self.snap, {"messages": CODE, "profile": "default"})["mode"])
        both = run_modes(self.snap, {"messages": CODE, "mode": "Frugal", "profile": "Coding"}, profiles=PICKS)
        self.assertEqual((both["mode"]["name"], both["profile"]), ("Frugal", None))    # mode wins
        with self.assertRaises(chooser.ChooseError) as e:
            chooser.parse({"mode": "Jumbo"}, None, MODES, "Default")
        self.assertIn("Coding", str(e.exception))
        # no mode objects: a named mode resolves against the Picks aliases
        r = run(self.snap, {"messages": CODE, "mode": "cheap"}, PICKS)
        self.assertEqual((r["mode"]["name"], r["mode"]["applied"]["max_blended_cost"]), ("Cheap", 0.1))

    def test_merge_rules(self):
        # scalar caps: the stricter; booleans and options: the request's when set
        r = run_modes(self.snap, {"messages": CODE, "mode": "Coding",
                                  "constraints": {"max_cost_per_request": 0.01, "min_context": 64000, "require_tools": False},
                                  "options": {"min_switch_gain": 1}})
        a = r["mode"]["applied"]
        self.assertNotIn("max_cost_per_request", a)
        self.assertEqual(a["min_context"], 128000)
        self.assertNotIn("require_tools", a)
        self.assertNotIn("min_switch_gain", a)
        self.assertEqual(r["constraints"]["switch_gain_threshold"], 1)
        self.assertLessEqual(r["cost"]["expected_request_usd"], 0.01)
        looser = run_modes(self.snap, {"messages": CODE, "mode": "Coding", "constraints": {"max_cost_per_request": 9}})
        self.assertEqual(looser["mode"]["applied"]["max_cost_per_request"], 0.05)
        # exclude lists: union; allow lists: intersection; providers: intersection
        req, ctx = chooser.parse({"mode": "Frugal", "constraints": {"exclude_countries": ["FR"], "providers": ["nous", "frontier"],
                                                                    "models": ["mid/general", "coder/pro", "nous/hermes-5"]}},
                                 None, MODES, "Default")
        f = req["filters"]
        self.assertEqual(sorted(f["exclude_countries"]), ["CN", "FR"])
        self.assertEqual(sorted(f["models"]), ["mid/general", "nous/hermes-5"])
        self.assertEqual(ctx["providers"], ["nous"])
        r = run_modes(self.snap, {"messages": CHAT, "mode": "Frugal", "constraints": {"exclude_countries": ["FR"]}})
        self.assertEqual((r["model"], r["provider"]), ("nous/hermes-5", "nous"))   # CN out by the mode, FR by the request
        empty = run_modes(self.snap, {"messages": CHAT, "mode": "Frugal", "constraints": {"models": ["frontier/max"]}})
        self.assertEqual(empty["decision"], "none")
        self.assertIn("not_in_models_allowlist", empty["constraints"]["excluded"])
        disjoint = run_modes(self.snap, {"messages": CHAT, "mode": "Frugal", "constraints": {"providers": ["frontier"]}})
        self.assertEqual(disjoint["decision"], "none")
        self.assertIn("none in common", disjoint["reason"])
        # what the request sets itself wins: weights over the mode's tradeoff, an explicit mix over the mode's prior
        own = run_modes(self.snap, {"messages": CODE, "mode": "Coding", "weights": {"cost": 1}, "performance": {"reasoning": 1}})
        self.assertEqual(own["weights"], {"savings": 1.0})
        self.assertNotIn("tradeoff", own["mode"]["applied"])
        self.assertEqual((own["fit"]["mix_basis"], own["fit"]["blended_mix"]), ("request", {"reasoning": 1.0}))

    def test_tradeoff_sugar(self):
        r = run(self.snap, {"messages": CODE, "tradeoff": {"performance": 3, "cost": 1}})
        self.assertEqual(r["weights"], {"performance": 0.75, "savings": 0.25})
        self.assertEqual(r["fit"]["weights_basis"], "tradeoff")
        same = run(self.snap, {"messages": CODE, "weights": {"performance": 0.75, "savings": 0.25}})
        self.assertEqual((r["model"], r["score"]), (same["model"], same["score"]))
        mixed = run(self.snap, {"messages": CODE, "weights": {"cost": 5, "reliability": 1}, "tradeoff": {"performance": 1}})
        self.assertEqual(mixed["weights"], {"reliability": 0.5, "performance": 0.5})   # the tradeoff replaces perf/cost/speed
        over_mode = run_modes(self.snap, {"messages": CODE, "mode": "Coding", "tradeoff": {"cost": 1}})
        self.assertEqual(over_mode["weights"], {"savings": 1.0})

    def test_request_fit_moves_the_mode_mix_toward_the_request(self):
        same = run_modes(self.snap, {"messages": CODE, "mode": "Coding"})["fit"]
        other = run_modes(self.snap, {"messages": CHAT, "mode": "Coding"})["fit"]
        self.assertLess(same["divergence"], other["divergence"])
        # a mode the caller picked is their statement of the task: the request nudges it, never outvotes it
        self.assertGreater(other["request_weight"], 0)
        self.assertLessEqual(other["request_weight"], ranker.BLEND_EXPLICIT_MAX)
        self.assertLessEqual(same["request_weight"], ranker.BLEND_EXPLICIT_MAX)
        self.assertGreater(other["blended_mix"]["chat"], 0)
        self.assertGreater(other["blended_mix"]["coding"], 0.5)
        self.assertAlmostEqual(sum(other["blended_mix"].values()), 1.0, places=2)
        empty = run_modes(self.snap, {"mode": "Coding"})["fit"]                # nothing to classify: the mode alone
        self.assertEqual((empty["request_weight"], empty["blended_mix"]), (0.0, {"coding": 0.75, "agentic": 0.25}))

    def test_the_workspace_default_mode_is_an_implicit_prior(self):
        """A mode the request names is the caller's statement of the task (alpha <= 0.25); the workspace default is a
        prior nobody picked for this ask, so a clearly different ask leads (docs/CHOOSER_REVIEW.md #13)."""
        chat = [{"role": "user", "content": "write a short poem about the sea at night, in the style of a lullaby"}]
        by_default = run_modes(self.snap, {"messages": chat}, default_mode="Coding")
        named = run_modes(self.snap, {"messages": chat, "mode": "Coding"}, default_mode="Coding")
        self.assertEqual((by_default["mode"]["selected_by"], named["mode"]["selected_by"]), ("default", "request"))
        self.assertLessEqual(named["fit"]["request_weight"], ranker.BLEND_EXPLICIT_MAX)
        self.assertGreater(by_default["fit"]["request_weight"], ranker.BLEND_EXPLICIT_MAX)
        self.assertGreater(by_default["fit"]["blended_mix"]["chat"], named["fit"]["blended_mix"]["chat"])

    def test_blend_mix_explicit_vs_implicit(self):
        prior, req = {"coding": 1.0}, {"chat": 1.0}
        _, implicit, _ = ranker.blend_mix(prior, req, 1.0)
        _, explicit, _ = ranker.blend_mix(prior, req, 1.0, explicit=True)
        self.assertGreater(implicit, 0.5)                                     # a prior nobody picked: the request leads
        self.assertEqual(explicit, ranker.BLEND_EXPLICIT_MAX)

    def test_coverage_is_judged_on_the_mode_mix(self):
        """A model with data only for the mode's dimensions is not dropped for lacking ones the request blend added."""
        snap = copy.deepcopy(self.snap)
        for m in snap["models"]:
            if m["id"] == "frontier/max":
                m["scores"] = {"coding": m["scores"].get("coding") or {"s": 90}}
        # an alias profile's mix is an implicit prior, so a chat request pulls the blend far from coding
        r = run(snap, {"messages": CHAT, "profile": "coder", "options": {"alternatives": 10}},
                profiles={"coder": {"weights": {"coding": 1}}})
        self.assertLess(r["fit"]["blended_mix"]["coding"], 0.5)
        self.assertNotIn("frontier/max", [x.get("model") for x in r.get("excluded_models") or []])
        names = [r["model"]] + [a["model"] for a in r.get("alternatives") or []]
        self.assertIn("frontier/max", names)


class SufficiencyTests(unittest.TestCase):
    TRADE = {"performance": 0.8, "cost": 0.15, "speed": 0.05}   # quality-first, so 'off' buys the strongest model

    def setUp(self):
        self.snap = market()

    def pick(self, msgs, suff, **extra):
        return run(self.snap, {"messages": msgs, "tradeoff": self.TRADE, "options": {"sufficiency": suff}, **extra})

    def test_an_easy_request_takes_a_cheaper_model_that_clears_the_bar(self):
        auto, off = self.pick(CHAT, "auto"), self.pick(CHAT, "off")
        self.assertEqual(off["model"], "frontier/max")
        self.assertNotEqual(auto["model"], "frontier/max")
        s = auto["fit"]["sufficiency"]
        self.assertEqual((s["mode"], s["best_performance_model"], s["meets_target"]), ("auto", "frontier/max", True))
        self.assertGreaterEqual(s["chosen_performance"], s["target"])
        self.assertLess(s["target"], s["best_performance"])
        self.assertAlmostEqual(s["target"], round(s["best_performance"] * s["required_share"], 1), places=1)
        self.assertGreater(s["savings_vs_best_usd"], 0)
        self.assertLess(auto["cost"]["expected_request_usd"], off["cost"]["expected_request_usd"] / 5)
        o = off["fit"]["sufficiency"]
        self.assertEqual((o["mode"], o["target"], o["savings_vs_best_usd"]), ("off", None, 0.0))

    def test_strictness_one_is_off_and_harder_requests_need_more(self):
        for msgs in (CHAT, CODE):
            strict, off = self.pick(msgs, 1), self.pick(msgs, "off")
            self.assertEqual((strict["model"], strict["score"]), (off["model"], off["score"]))
            self.assertEqual(strict["fit"]["sufficiency"]["target"], strict["fit"]["sufficiency"]["best_performance"])
        lenient, strict = self.pick(CHAT, 0)["fit"]["sufficiency"], self.pick(CHAT, 0.5)["fit"]["sufficiency"]
        self.assertLess(lenient["required_share"], strict["required_share"])
        hard = [{"role": "user", "content": "Design a rigorous, production-grade concurrency architecture: prove the lock-free "
                                            "queue is linearizable, derive the trade-offs and edge cases step by step."}]
        self.assertGreater(self.pick(hard, "auto")["fit"]["sufficiency"]["required_share"],
                           self.pick(CHAT, "auto")["fit"]["sufficiency"]["required_share"])

    def test_a_mode_can_set_the_sufficiency(self):
        r = run_modes(self.snap, {"messages": CHAT, "mode": "Frugal"})
        self.assertEqual(r["mode"]["applied"]["sufficiency"], 0)
        self.assertEqual((r["fit"]["sufficiency"]["mode"], r["fit"]["sufficiency"]["strictness"]), ("fixed", 0.0))
        own = run_modes(self.snap, {"messages": CHAT, "mode": "Frugal", "options": {"sufficiency": "off"}})
        self.assertEqual(own["fit"]["sufficiency"]["mode"], "off")

    def test_the_cost_cap_includes_reasoning_tokens(self):
        body = {"messages": CODE, "constraints": {"models": ["coder/pro"], "providers": ["openrouter"]}}
        bare = run(self.snap, {**body, "options": {"reasoning_effort": "off"}})
        thinking = run(self.snap, {**body, "options": {"reasoning_effort": "high"}})
        lo, hi = bare["cost"]["expected_request_usd"], thinking["cost"]["expected_request_usd"]
        self.assertGreater(thinking["cost"]["reasoning_usd"], 0)
        self.assertAlmostEqual(hi - lo, thinking["cost"]["reasoning_usd"], places=5)
        self.assertEqual(thinking["reasoning"]["expected_usd"], thinking["cost"]["reasoning_usd"])
        cap = {**body["constraints"], "max_cost_per_request": (lo + hi) / 2}
        self.assertEqual(run(self.snap, {**body, "constraints": cap, "options": {"reasoning_effort": "high"}})["decision"], "none")
        self.assertEqual(run(self.snap, {**body, "constraints": cap, "options": {"reasoning_effort": "off"}})["model"], "coder/pro")
        for suff in ("auto", "off", 0):                                       # caps hold whatever the sufficiency
            r = self.pick(CODE, suff, constraints={"max_cost_per_request": 0.002})
            self.assertLessEqual(r["cost"]["expected_request_usd"], 0.002)

    def test_the_switching_cost_of_a_warm_cache_is_priced_in(self):
        """A clone of the incumbent at 80% of its token price but without prompt caching: stay while the incumbent's
        cache is warm (leaving it means paying full price for the whole prefix), switch once it has expired."""
        snap = copy.deepcopy(self.snap)
        inc = next(m for m in snap["models"] if m["id"] == "mid/general")
        clone = copy.deepcopy(inc)
        clone.update(id="mid/clone", base="mid/clone", name="mid/clone")
        for cands in clone["cost"]["channels"].values():
            for c in cands:
                c.update(**{"in": c["in"] * 0.8, "out": c["out"] * 0.8, "cr": None})
        snap["models"].append(clone)
        conv = [{"role": "system", "content": "You are Hermes. " + "context " * 20000}] + CODE[1:] + \
               [{"role": "assistant", "content": "def parse(): ..."}, {"role": "user", "content": "now add type hints"}]
        body = {"messages": conv, "incumbent": "mid/general", "weights": {"cost": 1}, "options": {"min_switch_gain": 0, "horizon_turns": 1},
                "constraints": {"models": ["mid/general", "mid/clone"]}}
        warm = run(snap, {**body, "metadata": {"seconds_since_last_request": 10}})
        self.assertEqual((warm["decision"], warm["model"]), ("stay", "mid/general"))
        self.assertTrue(warm["incumbent"]["cache"]["warm"])
        cold = run(snap, {**body, "metadata": {"seconds_since_last_request": 3600}})
        self.assertEqual((cold["decision"], cold["model"]), ("switch", "mid/clone"))
        self.assertEqual(cold["savings"]["switching_cost_usd"], 0.0)          # nothing warm to throw away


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

    def test_a_mode_switch_over_http_chooses_the_modes_default_model(self):
        hdrs = {"Authorization": "Bearer mf_beta_public", "X-Requested-With": ""}
        agent = Client(self.port)
        modes = {m["name"]: (m.get("default_model") or {}).get("model") for m in agent.call("GET", "/v1/choose/modes", headers=hdrs)[1]["data"]}
        self.assertEqual(modes, {"Cheap": "acme/alpha-1", "Free": "acme/beta-free:free"})
        body = {"prompt": "write a sorting function in python", "metadata": {"mode_changed": True, "seconds_since_last_request": 10}}
        st, out, _ = agent.call("POST", "/v1/choose", {**body, "mode": "Cheap", "incumbent": "acme/beta-free:free"}, headers=hdrs)
        self.assertEqual((st, out["decision"], out["model"]), (200, "switch", "acme/alpha-1"), out)
        self.assertEqual(out["mode_switch"], {"requested": True, "mode": "Cheap", "default_model": "acme/alpha-1", "applied": True, "note": None})
        # the free incumbent is excluded by the new free-SKU rule, and the conclusion says why before the switch
        concl = out["calculation"]["conclusion"]
        self.assertIn("Switched to acme/alpha-1: the mode changed to Cheap", concl)
        self.assertIn("free_not_requested", concl)
        st, out, _ = agent.call("POST", "/v1/choose", {**body, "mode": "Cheap", "incumbent": "acme/alpha-1"}, headers=hdrs)
        self.assertEqual((out["decision"], out["model"]), ("stay", "acme/alpha-1"))
        st, out, _ = agent.call("POST", "/v1/choose", {**body, "metadata": {"mode_changed": "yes"}}, headers=hdrs)
        self.assertEqual((st, out.get("field")), (400, "metadata.mode_changed"))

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
        # the triage is visible in the log: task type, confidence, and how much the conversation counted
        self.assertEqual((first["task_type"], first["confidence"]), (out["task"]["task_type"], out["task"]["confidence"]))
        self.assertEqual((first["dependence"], first["context_weight"]), ("no_context", 0.0))
        self.assertEqual(out["triage"]["scope"]["ask_preview"], body["messages"][0]["content"])
        self.assertIn("complexity_drivers", out["triage"])
        # the mode and the constraints it enforced are on every row (None when the call had none)
        self.assertEqual(first["mode_name"], (out.get("mode") or {}).get("name"))
        self.assertEqual(first["constraints"], out["constraints"]["applied"] or None)
        self.assertIsNone(bad["mode_name"])
        self.assertEqual(log["stats"]["last_24h"]["requests"], 3)
        self.assertEqual(log["stats"]["sessions"][0]["session_id"], "sess-1")
        entry = self.c.call("GET", f"/api/chooser/log/{first['id']}")[1]
        self.assertEqual(entry["request"]["messages"], body["messages"])     # the payload as received
        self.assertEqual(entry["response"]["model"], out["model"])           # and the full answer
        self.assertEqual(entry["constraints"], first["constraints"])         # parsed, not the stored JSON text
        self.assertEqual(entry["response"]["calculation"]["conclusion"], out["calculation"]["conclusion"])   # and what the math came to
        self.assertTrue(entry["response"]["calculation"]["ranking"])
        self.assertTrue(bad["error"].startswith("profile: ") and not bad["error"].startswith("profile: profile"))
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

    def test_log_exports_as_a_json_file_with_full_payloads(self):
        self.assertEqual(self.c.call("GET", "/api/chooser/log/export")[0], 401)
        self.c.call("POST", "/api/auth/signup", {"email": f"x{time.time_ns()}@example.com", "password": "correcthorse"})
        key = self.c.call("POST", "/api/keys", {"name": "hermes"})[1]["key"]
        hdrs = {"Authorization": f"Bearer {key}", "X-Requested-With": ""}
        msgs = [{"role": "user", "content": "write a python function to merge two sorted lists"}]
        for sid in ("sess-a", "sess-b"):
            Client(self.port).call("POST", "/v1/choose", {"messages": msgs, "metadata": {"session_id": sid}}, headers=hdrs)
        Client(self.port).call("POST", "/v1/choose", {"incumbent": 3}, headers=hdrs)          # a rejected request
        st, doc, resp = self.c.call("GET", "/api/chooser/log/export")
        self.assertEqual(st, 200)
        self.assertIn("attachment; filename=\"chooser-log-", resp.getheader("Content-Disposition"))
        self.assertEqual((doc["export"]["kind"], doc["export"]["matching_rows"], len(doc["entries"])), ("chooser_log", 3, 3))
        first = doc["entries"][0]                                                              # oldest first
        self.assertEqual(first["session_id"], "sess-a")
        self.assertEqual(first["request"]["messages"], msgs)
        self.assertIn("decision", first["response"])
        self.assertNotIn("workspace_id", first)
        self.assertIn("at_iso", first)
        st, doc, _ = self.c.call("GET", "/api/chooser/log/export?session=sess-b")
        self.assertEqual([e["session_id"] for e in doc["entries"]], ["sess-b"])
        self.assertEqual(doc["export"]["filters"]["session"], "sess-b")
        self.assertEqual(len(self.c.call("GET", "/api/chooser/log/export?decision=error")[1]["entries"]), 1)
        self.assertEqual(self.c.call("GET", "/api/chooser/log/export?limit=abc")[0], 400)
        other = Client(self.port)
        other.call("POST", "/api/auth/signup", {"email": f"y{time.time_ns()}@example.com", "password": "correcthorse"})
        self.assertEqual(other.call("GET", "/api/chooser/log/export")[1]["entries"], [])

    def test_large_payloads_are_trimmed_for_storage(self):
        from lom import chooserlog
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

    def test_export_streams_and_is_valid_json_without_a_content_length(self):
        # a big log must not be assembled in memory: the route streams entries and closes the body with the connection
        # (no Content-Length), so a proxy in front cannot time the download out while a 64 MB string is built.
        hdrs = {"Authorization": "Bearer anything", "X-Requested-With": ""}
        for i in range(3):
            Client(self.port).call("POST", "/v1/choose", {"prompt": f"write a sorting function {i}"}, headers=hdrs)
        st, doc, resp = Client(self.port).call("GET", "/api/chooser/log/export")
        self.assertEqual(st, 200)
        self.assertIsNone(resp.getheader("Content-Length"))
        self.assertGreaterEqual(len(doc["entries"]), 3)
        self.assertEqual(len(doc["entries"]), doc["export"]["entries_included"])
        self.assertIn("attachment; filename=\"chooser-log-", resp.getheader("Content-Disposition"))
        st, doc, _ = Client(self.port).call("GET", "/api/chooser/log/export?limit=2")
        self.assertEqual(len(doc["entries"]), 2)


if __name__ == "__main__":
    unittest.main()


class ContextResetTests(unittest.TestCase):
    """A compacted history (docs/CHOOSER_REVIEW.md, #2): only the fixed prefix can still be cached."""

    def setUp(self):
        self.snap = market()

    def body(self, **meta):
        return {"messages": [{"role": "user", "content": "Summarize where we are and propose the next step."}],
                "incumbent": "coder/pro", "weights": {"performance": 0.5, "cost": 0.5},
                "metadata": {"prefix_tokens": 20_000, "input_tokens": 20_100, "seconds_since_last_request": 20, **meta}}

    def test_a_stale_cache_size_is_not_priced_as_the_conversation(self):
        r = run(self.snap, self.body(cached_tokens=150_000))        # the size before the compaction
        conv = r["assumptions"]["conversation"]
        self.assertEqual(conv["prefix_tokens"], 20_000)
        self.assertTrue(conv["context_reset"])
        self.assertEqual(r["incumbent"]["cache"]["cached_tokens"], 0)
        self.assertIn("Context was compacted", r["reason"])

    def test_a_reported_reset_keeps_the_fixed_prefix_warm(self):
        r = run(self.snap, self.body(cached_tokens=3_000, context_reset=True))
        self.assertEqual(r["assumptions"]["conversation"]["prefix_tokens"], 20_000)
        self.assertEqual(r["incumbent"]["cache"]["cached_tokens"], 3_000)
        self.assertTrue(r["assumptions"]["conversation"]["context_reset"])

    def test_a_reset_lowers_the_mid_loop_switch_bar(self):
        req, ctx = chooser.parse({**self.body(cached_tokens=150_000), "metadata": {
            **self.body(cached_tokens=150_000)["metadata"], "api_call_index": 3}})
        self.assertEqual((ctx["context_reset"], ctx["switch_gain"]), ("inferred", 2.0))
        _, ctx = chooser.parse({**self.body(), "metadata": {**self.body()["metadata"], "api_call_index": 3}})
        self.assertEqual((ctx["context_reset"], ctx["switch_gain"]), (None, 8.0))

    def test_without_a_measured_prefix_a_larger_cache_still_means_a_trimmed_conversation(self):
        body = self.body()
        body["metadata"] = {"cached_tokens": 150_000, "seconds_since_last_request": 20}
        r = run(self.snap, body)
        self.assertGreaterEqual(r["assumptions"]["conversation"]["prefix_tokens"], 150_000)
        self.assertFalse(r["assumptions"]["conversation"]["context_reset"])

    def test_stale_caches_on_other_models_are_ignored(self):
        caches = [{"model": "mid/general", "cached_tokens": 120_000, "seconds_since_last_request": 30}]
        req, _ = chooser.parse(self.body(cached_tokens=3_000, context_reset=True, model_caches=caches))
        plan = ranker.conversation_plan(req, chooser.classify(req)[0], self.snap["config"].get("cache") or {}, self.snap)
        self.assertEqual(plan["other_caches"], {})          # the conversation it cached is gone

    def test_a_tokenizer_gap_is_not_a_reset(self):
        r = run(self.snap, self.body(cached_tokens=24_000))      # the provider counts 20 % more than the estimate
        self.assertFalse(r["assumptions"]["conversation"]["context_reset"])
        self.assertGreater(r["incumbent"]["cache"]["cached_tokens"], 0)
