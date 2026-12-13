from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from openpyxl import Workbook

import catalog_1c
from invoice_parser import parse_invoice
from report import build_report
import site_checker


class CatalogTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.catalog = self.root / "catalog.sqlite3"
        source = self.root / "export.xlsx"
        wb = Workbook()
        wb.active.append(["Ценовая группа"])
        wb.active.append(["Номенклатура.Код", None, None, None, None,
                          "Номенклатура.КодВираж (Общие), Номенклатура.Наименование для печати"])
        for internal, label in [
            ("70024", "218\xa0378, Ящик почтовый, серый, , , шт"),
            ("ЦБ-42", "123456, Кабель, , , (50 м)"),
            ("00055", ", Без кода, , , шт"),
            ("10000", "АБВ, Некорректный код, , , шт"),
        ]:
            wb.active.append([internal, None, None, None, None, label])
        wb.save(source)
        self.assertEqual(catalog_1c.import_catalog(source, self.catalog), (4, 4, 2, 1, 1))

    def test_invoice_uses_mapped_live_code_not_internal_code(self):
        invoice = self.root / "invoice.xlsx"
        wb = Workbook()
        wb.active.append([2026])
        wb.active.append(["Код", "Наименование", "Кол-во", "Ед.", "Цена", "Сумма"])
        wb.active.append([70024, "Ящик серый Альфа Люкс", 2, "упак", 100, 200])
        wb.save(invoice)
        items = parse_invoice(invoice)
        self.assertEqual(items[0]["code_1c"], "70024")
        with patch.dict("os.environ", {"MIRAGE_CATALOG_1C": str(self.catalog)}):
            matches = catalog_1c.load_lookups(items)
            self.assertEqual(matches[0].product.name, "Ящик почтовый, серый")
            with patch.object(site_checker, "search_product", return_value={
                "site_ok": True, "candidates": [
                    {"code": "70024", "url": "https://www.virage24.ru/product/wrong", "price": 1, "unit": "шт"},
                    {"code": "218378", "url": "https://www.virage24.ru/product/right", "price": 90, "unit": "пач."},
                ],
            }) as search:
                checked = site_checker.check_items(items)
                search.assert_called_once_with("218378", refresh=False)
        row = build_report(checked)["items"][0]
        self.assertEqual((row["price_site"], row["line_diff"]), (90, 20))
        self.assertIn("70024 → «Вираж» 218378", row["status"])

    def test_quantity_units_remain_distinct(self):
        linen = {"name": "Плёнка", "qty": 2, "price": 100}
        site = {"title": linen["name"], "code": "218378",
                "url": "https://www.virage24.ru/product/right", "price": 90}
        for invoice_unit, site_unit, expected in [
            ("шт", "пач.", 10), ("упак", "шт", 10), ("погонный метр", "м", 10),
            ("квадратные метры", "м²", 10), ("литр", "л.", 10),
            ("пог. м", "м²", None), ("л", "шт", None), ("(50 м)", "м", None),
        ]:
            with self.subTest(invoice_unit=invoice_unit, site_unit=site_unit):
                item = dict(linen, unit=invoice_unit,
                            search={"candidates": [dict(site, unit=site_unit)]})
                self.assertEqual(build_report([item])["items"][0]["diff"], expected)

    def test_cable_price_per_metre_is_not_compared_with_coil(self):
        cable = site_checker._cable_description("Провод ШВВП 2×0,75")
        metre = {"title": "Провод ШВВП 2×0,75", "unit": "погонный метр"}
        coil = {"title": "Провод ШВВП 2×0,75 /50/", "unit": "пач."}
        self.assertEqual(site_checker._match_cable(cable, "пог. м", [metre, coil]), ([metre], False))
        coil_spec = site_checker._cable_description(coil["title"])
        self.assertEqual(site_checker._match_cable(coil_spec, "упак", [metre, coil]), ([coil], False))

    def test_packaging_mismatch_and_unavailable_code_do_not_choose_a_substitute(self):
        items = [{"code_1c": "ЦБ-42", "unit": "м", "name": "Кабель", "qty": 50, "price": 10},
                 {"code_1c": "70024", "unit": "шт", "name": "Ящик", "qty": 1, "price": 10}]
        with patch.dict("os.environ", {"MIRAGE_CATALOG_1C": str(self.catalog)}):
            with patch.object(site_checker, "search_product", return_value={
                "site_ok": True, "candidates": [
                    {"code": "111111", "url": "https://www.virage24.ru/product/other", "price": 1, "unit": "шт"},
                ],
            }) as search:
                checked = site_checker.check_items(items)
                search.assert_called_once_with("218378", refresh=False)
        report = build_report(checked)
        self.assertEqual(report["summary"]["unverified"], 2)
        self.assertIsNone(report["items"][0]["price_site"])
        self.assertIsNone(report["items"][1]["url"])
