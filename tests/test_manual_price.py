"""PYTHONPATH=server python -m unittest discover -s tests"""
import unittest
from unittest.mock import patch

from invoice_parser import _make_item
from report import PriceCheckError, build_report
import site_checker as site


def product(prices, code="94688"):
    return {"code": code, "title": "Люк Viento", "slug": "liuk-" + code,
            "prices": prices, "measure": {"symbol_rus": "шт"}}


def manual(price, qty, prices, total=None):
    item = _make_item("Люк пластиковый", None, qty, "шт", price, total)
    item["search"] = {"site_ok": False}
    item["manual_candidate"] = site._make_candidate(product(prices))
    return item


class ManualPriceTests(unittest.TestCase):
    def test_exact_code_refreshes_price(self):
        stale = product([{"price": 390}])
        fresh = product([{"price": 400}])
        other = product([{"price": 360.96}], "12345")
        with (patch.dict(site._cache, clear=True), patch.object(site, "verify_region", return_value=True),
              patch.object(site, "_sleep_throttle"), patch.object(site, "_search_api") as api):
            api.side_effect = [{"data": [stale]}, {"data": [other, fresh]}, None, None]
            site.search_product("94688")
            item = {"name": "Люк", "price": 360.96, "qty": 2}
            item["manual_candidate"] = site.find_product_by_code("94688", item)
            row = build_report([item])["items"][0]
            self.assertEqual((row["price_site"], row["diff"], row["line_diff"]), (400, -39.04, -78.08))
            with self.assertRaises(ConnectionError):
                site.find_product_by_code("94688", item)

    def test_tiers_and_totals(self):
        prices = [{"price": 94, "quantity_from": 100}, {"price": 108}]
        report = build_report([manual(100, 99, prices), manual(100, None, prices, 10000),
                               manual(94, 100, prices)])
        rows = report["items"]
        self.assertEqual([r["price_site"] for r in rows], [108, 94, 94])
        self.assertEqual([r["diff"] for r in rows], [-8, 6, 0])
        self.assertEqual([r["line_diff"] for r in rows], [-792, 600, 0])
        self.assertIn("цены совпадают", rows[2]["status"])
        self.assertIn("количество восстановлено", rows[1]["status"])
        self.assertEqual(report["summary"]["overpay_total"], 600)
        self.assertEqual(report["summary"]["under_total"], 792)
        self.assertEqual(report["notes"], [])

    def test_no_false_success(self):
        prices = [{"price": 400}, {"quantity_from": 10, "price": 380}]
        for item in (manual(None, 1, prices), manual(400, None, prices),
                     manual(400, 2, prices[1:]),
                     manual(400, 10, [prices[0], {"quantity_from": 10, "price": 0}]),
                     dict(manual(400, 1, prices), unit="упак")):
            with self.subTest(item=item), self.assertRaises(PriceCheckError):
                build_report([item])
        self.assertIsNone(site._make_candidate(product([{"price": 0}])))
        report = build_report([{"name": "Люк Viento", "price": None,
                                "search": {"candidates": [site._make_candidate(product(prices))]}}])
        self.assertEqual(report["summary"]["ok"], 0)
        self.assertEqual(report["summary"]["unverified"], 1)
        self.assertIsNone(report["items"][0]["diff"])

    def test_kopecks(self):
        row = build_report([manual(10.01, 3.5, [{"price": 10}])])["items"][0]
        self.assertEqual((row["diff"], row["line_diff"]), (0.01, 0.04))
