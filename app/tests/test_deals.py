"""Deals: promos at the source, announced offers, price cuts from the history, and the picks they change."""

import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from modelfit import build as B
from modelfit import deals, picks, recommend, tenants, view
from tests import helpers
from tests.test_build import NOW, RAW, cfg
from tests.test_server import ServerCase

DAY = 86400


def raw_with_deals():
    raw = copy.deepcopy(RAW)
    eps = raw["openrouter"]["endpoints"]
    # gamma-2: the lab's endpoint at 50% off ($0.2/$0.8, regularly $0.4/$1.6) and a host at $0.3/$1.0 that the promo
    # beats today but not at regular prices, so it must survive for the regular-price market
    eps["acme/gamma-2"] = [{**helpers_ep("Acme", 0.2, 0.8), "discount": 0.5}, helpers_ep("Host2", 0.3, 1.0)]
    return raw


def helpers_ep(provider, i, o):
    return {"provider": provider, "tag": None, "tier": None, "quant": None, "status": 0, "uptime": 99.0, "in": i, "out": o,
            "cache_read": None, "ctx": 200000}


def run(c=None, raw=None, history=None, now=NOW):
    with mock.patch.object(B, "load_raw", side_effect=lambda n: (raw or RAW).get(n)), mock.patch.object(B, "load_status", return_value={}):
        return B.build(c or cfg(), now=now, history=history if history is not None else {})


class SourcePromoTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.d = run(raw=raw_with_deals())
        cls.by = {m["id"]: m for m in cls.d["models"]}

    def test_nous_original_price_is_a_promo(self):
        a = self.by["acme/alpha-1"]
        c = a["cost"]["channels"]["nous"][0]
        self.assertEqual((c["reg_in"], c["reg_out"], c["deal"]["kind"]), (0.8, 3.2, "promo"))
        self.assertEqual(a["cost"]["lowest"]["deal"]["kind"], "promo")
        # without the promo alpha-1's cheapest offer is OkHost on OpenRouter ($0.5/$2.0 = $0.875 blended)
        self.assertEqual((a["cost"]["regular"]["provider"], a["cost"]["regular"]["blended"]), ("OkHost", 0.875))

    def test_openrouter_discount_and_regular_price_survives_pruning(self):
        g = self.by["acme/gamma-2"]
        orc = {c["provider"]: c for c in g["cost"]["channels"]["openrouter"]}
        self.assertEqual((orc["Acme"]["reg_in"], orc["Acme"]["reg_out"]), (0.4, 1.6))
        self.assertIn("Host2", orc)  # beaten by the promo today, but not at regular prices
        self.assertEqual(g["cost"]["regular"]["provider"], "Host2")

    def test_deal_list(self):
        ids = {(d["model"], d["provider"], d["kind"]) for d in self.d["deals"]}
        self.assertIn(("acme/alpha-1", "Nous Portal", "promo"), ids)
        self.assertIn(("acme/gamma-2", "Acme", "promo"), ids)
        # the lab's own endpoint is listed under "openrouter" and "primary": one deal, not two
        self.assertEqual(sum(1 for d in self.d["deals"] if d["model"] == "acme/gamma-2"), 1)
        a = next(d for d in self.d["deals"] if d["model"] == "acme/alpha-1")
        self.assertEqual((a["pct"], a["best_price"], a["model_saving_pct"]), (50.0, True, 20.0))  # 0.7 vs 0.875
        self.assertTrue(a["new"])

    def test_no_deals_no_regular(self):
        raw = copy.deepcopy(RAW)
        for m in raw["nous"]["models"]:
            m["orig_in"] = m["orig_out"] = None
        d = run(raw=raw)
        self.assertEqual(d["deals"], [])
        self.assertFalse(any("regular" in m["cost"] for m in d["models"]))


class OfferAndPriceCutTests(unittest.TestCase):
    def test_announced_offer_applies_while_its_dates_hold(self):
        c = cfg()
        c["deals"] = {"offers": [{"id": "acme-sale", "title": "Acme API sale", "via": "acme_direct", "models": ["acme/alpha-*"],
                                  "discount_pct": 50, "starts": "2026-11-01", "ends": "2026-12-31", "url": "https://example.com"},
                                 {"id": "old", "via": "acme_direct", "models": ["*"], "discount_pct": 90, "ends": "2026-01-01"}]}
        by = {m["id"]: m for m in run(c)["models"]}
        lp = next(x for x in by["acme/alpha-1"]["cost"]["channels"]["primary"] if x["via"] == "acme_direct")
        self.assertEqual((lp["in"], lp["out"], lp["reg_in"], lp["deal"]["kind"], lp["deal"]["offer"]), (0.5, 2.0, 1.0, "offer", "acme-sale"))
        self.assertEqual(lp["deal"]["ends"], "2026-12-31")
        later = {m["id"]: m for m in run(c, now=NOW + 60 * DAY)["models"]}  # after the end date
        self.assertFalse(any(x.get("deal") for x in later["acme/alpha-1"]["cost"]["channels"]["primary"]))

    def test_price_cut_from_history_then_it_ages_out(self):
        key = "acme/delta-3|openrouter|Other"
        hist = {"prices": {key: [[NOW - 30 * DAY, 2.0, 6.0]]}, "seen": {}}
        d = run(history=hist)
        c = next(x for x in {m["id"]: m for m in d["models"]}["acme/delta-3"]["cost"]["channels"]["openrouter"])
        self.assertEqual((c["deal"]["kind"], c["reg_in"], c["reg_out"], c["deal"]["since"]), ("price_cut", 2.0, 6.0, NOW))
        with tempfile.TemporaryDirectory() as tmp:
            deals.remember(hist, d, NOW, path=Path(tmp) / "h.json")
            self.assertEqual(hist["prices"][key][-1], [NOW, 1.0, 3.0])
            self.assertIn(deals.deal_id("price_cut", "openrouter", "Other", "acme/delta-3"), hist["seen"])
            self.assertTrue(json.loads((Path(tmp) / "h.json").read_text())["prices"])
        still = run(history=hist, now=NOW + 5 * DAY)
        c = {m["id"]: m for m in still["models"]}["acme/delta-3"]["cost"]["channels"]["openrouter"][0]
        self.assertEqual((c["deal"]["kind"], c["deal"]["since"]), ("price_cut", NOW))  # still inside the window
        gone = run(history=hist, now=NOW + 20 * DAY)
        self.assertNotIn("deal", {m["id"]: m for m in gone["models"]}["acme/delta-3"]["cost"]["channels"]["openrouter"][0])

    def test_small_or_short_lived_changes_are_not_price_cuts(self):
        key = "acme/delta-3|openrouter|Other"
        for segs in ([[NOW - 30 * DAY, 1.05, 3.1]],          # under 10% cheaper
                     [[NOW - 2 * DAY, 2.0, 6.0]]):            # the old price held for two days only
            d = run(history={"prices": {key: segs}, "seen": {}})
            self.assertNotIn("deal", {m["id"]: m for m in d["models"]}["acme/delta-3"]["cost"]["channels"]["openrouter"][0])


class ImpactTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        c = cfg()
        c["aliases"]["Cheap"]["max_cost"] = 0.8  # alpha-1 is $0.70 on the Nous promo, $0.875 without it
        cls.d = run(c)
        cls.defs = cls.d["config"]["aliases"]

    def test_a_deal_that_brings_a_model_under_the_cap_changes_the_pick(self):
        self.assertEqual(self.d["alias_picks"]["Cheap"]["top"], "acme/alpha-1")  # picks are priced at the deal
        imp = deals.impact(self.d, self.defs, self.d["alias_picks"])["Cheap"]
        self.assertTrue(imp["changed"])
        self.assertNotEqual(imp["top_regular"], "acme/alpha-1")
        self.assertEqual(imp["driven"]["acme/alpha-1"]["rank_regular"], None)
        self.assertEqual(imp["driven"]["acme/alpha-1"]["deal"]["via"], "nous")

    def test_regular_view_drops_every_deal(self):
        reg = {m["id"]: m for m in view.regular(self.d)["models"]}
        self.assertEqual(reg["acme/alpha-1"]["cost"]["lowest"]["blended"], 0.875)
        self.assertFalse(any(c.get("deal") for m in reg.values() for v in m["cost"]["channels"].values() for c in v))

    def test_report_and_recommendations_name_the_deal(self):
        r = deals.report(self.d, self.defs, self.d["alias_picks"])
        self.assertEqual(r["changing_picks"], 1)
        self.assertEqual(r["deals"][0]["affects"], [{"alias": "Cheap", "rank": 1, "rank_regular": None}])
        self.assertIn("Cheap", r["aliases"])
        recs = recommend.build(self.d, self.d["alias_picks"], (), deals.impact(self.d, self.defs, self.d["alias_picks"]))
        pick = recs["aliases"]["Cheap"]["picks"][0]
        self.assertEqual((pick["model"], pick["deal"]["changes_pick"], pick["deal"]["pct"]), ("acme/alpha-1", True, 20.0))
        self.assertIn("deals_changed_picks", recs["aliases"]["Cheap"])

    def test_a_workspace_without_the_deals_provider_sees_neither_the_deal_nor_its_effect(self):
        v = view.restrict(self.d, {"openrouter", "acme_direct"})
        self.assertFalse(any(d["via"] == "nous" for d in v["deals"]))
        imp = deals.impact(v, self.defs, picks.score_workspace(v, self.defs))
        self.assertFalse(imp["Cheap"]["changed"])


class DealsApiTests(ServerCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env.cfg["aliases"]["Cheap"]["max_cost"] = 0.8
        cls.env.snap = helpers.snapshot(cls.env.cfg)
        cls.env.latest.write_text(json.dumps(cls.env.snap))
        tenants._snap.update(mtime=None, data=None)

    def test_deals_endpoints_and_the_route_says_why(self):
        st, out, _ = self.c.call("GET", "/api/deals")
        self.assertEqual(st, 200, out)
        self.assertTrue(out["count"] >= 1)
        self.assertEqual(out["deals"][0]["model"], "acme/alpha-1")
        self.assertEqual(out["deals"][0]["affects"][0]["alias"], "Cheap")
        self.assertEqual(self.c.call("GET", "/v1/deals")[1]["count"], out["count"])
        st, route, _ = self.c.call("GET", "/v1/routes/Cheap")
        self.assertEqual((st, route["model"]), (200, "acme/alpha-1"), route)
        self.assertIn("on a deal", route["reason"])
        recs = self.c.call("GET", "/v1/recommendations")[1]
        self.assertTrue(recs["aliases"]["Cheap"]["picks"][0]["deal"]["changes_pick"])


if __name__ == "__main__":
    unittest.main()
