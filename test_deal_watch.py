import json
import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import deal_watch


class DealWatchTest(unittest.TestCase):
    def test_number_formats_peruvian_and_latin(self):
        self.assertEqual(deal_watch.number("S/ 1,449.00"), 1449.0)
        self.assertEqual(deal_watch.number("S/. 1.449,00"), 1449.0)
        self.assertEqual(deal_watch.number("PEN 615.50"), 615.5)
        self.assertEqual(deal_watch.number("949,00"), 949.0)
        self.assertIsNone(deal_watch.number(True))
        self.assertIsNone(deal_watch.number(False))
        self.assertIsNone(deal_watch.number("0.50"))
        self.assertIsNone(deal_watch.number("100001"))
        self.assertIsNone(deal_watch.number("NaN"))
        self.assertIsNone(deal_watch.number(None))

    def test_whitespace_h1_falls_back_to_og_title(self):
        html_doc = (
            '<html><head><meta property="og:title" content="Televisor TCL 55P7K QLED 55"></head>'
            '<body><h1>   \n\t  </h1><script type="application/ld+json">'
            + json.dumps({
                "@type": "Product",
                "name": "Televisor TCL 55P7K QLED 55",
                "offers": {"price": "1749.00", "availability": "https://schema.org/InStock"},
            })
            + "</script></body></html>"
        )
        res = deal_watch.parse_product(html_doc, {"must_contain": ["tcl", "55p7k"]})
        self.assertEqual(res["price"], 1749.0)
        self.assertTrue(res["in_stock"])
        self.assertEqual(res["source"], "jsonld-validated")

    def test_explicit_out_of_stock_is_fail_closed(self):
        html_doc = (
            '<h1>Samsung Galaxy A27 128GB</h1>'
            '<div class="promo">Otros productos En stock ahora</div>'
            '<script type="application/ld+json">'
            + json.dumps({
                "@type": "Product",
                "name": "Samsung Galaxy A27 128GB",
                "offers": {"price": "949.00", "availability": "https://schema.org/OutOfStock"},
            })
            + "</script>"
        )
        res = deal_watch.parse_product(html_doc, {"must_contain": ["galaxy a27", "128gb"]})
        self.assertFalse(res["in_stock"])

    def test_zero_units_not_treated_as_in_stock(self):
        html_doc = (
            '<h1>SSD Kingston NV3 1TB</h1>'
            '<meta property="product:price:amount" content="610.50">'
            "<p>0 unidades disponibles en tienda</p>"
        )
        res = deal_watch.parse_product(html_doc, {"must_contain": ["kingston nv3", "1tb"]})
        self.assertEqual(res["price"], 610.5)
        self.assertFalse(res["in_stock"])

    def test_positive_units_treated_as_in_stock(self):
        html_doc = (
            '<h1>SSD Kingston NV3 1TB</h1>'
            '<meta property="product:price:amount" content="610.50">'
            "<p>12 unidades disponibles</p>"
        )
        res = deal_watch.parse_product(html_doc, {"must_contain": ["kingston nv3", "1tb"]})
        self.assertTrue(res["in_stock"])

    def test_ambiguous_jsonld_resolved_by_visible_special_price_or_fails_closed(self):
        offers = [
            {"price": "999.00", "availability": "https://schema.org/InStock"},
            {"price": "799.00", "availability": "https://schema.org/InStock"},
        ]
        ld = json.dumps({"@type": "Product", "name": "Motorola G67 256GB 4GB", "offers": offers})
        page_resolved = f'<h1>Motorola G67 256GB 4GB</h1><p>Precio especial S/ 799.00</p><script type="application/ld+json">{ld}</script>'
        res = deal_watch.parse_product(page_resolved, {"must_contain": ["motorola", "g67", "256gb", "4gb"]})
        self.assertEqual(res["price"], 799.0)

        page_ambiguous = f'<h1>Motorola G67 256GB 4GB</h1><script type="application/ld+json">{ld}</script>'
        with self.assertRaises(ValueError):
            deal_watch.parse_product(page_ambiguous, {"must_contain": ["motorola", "g67", "256gb", "4gb"]})

    def test_unapproved_host_and_http_rejected(self):
        for bad_url in (
            "http://hiraoka.com.pe/producto",
            "https://evil.example.com/producto",
            "https://hiraoka.com.pe.evil.com/producto",
        ):
            with self.assertRaises(ValueError):
                deal_watch.get_page(bad_url)

    def test_historical_min_filters_corrupt_entries(self):
        self.assertEqual(deal_watch.historical_min([None, 0, -5, True, "bad", 900], 1169), 900.0)
        self.assertIsNone(deal_watch.historical_min([None, 0, 100, 100, 100, 100, 100, 100]))
        self.assertEqual(deal_watch.historical_min([900, 850, 910, 890, 880, 870, 860]), 850.0)

    def test_season_boundaries_lima_timezone(self):
        # 2026-11-02 04:59 UTC == 2026-11-01 23:59 Lima -> out of season
        self.assertFalse(deal_watch.is_in_season(datetime(2026, 11, 2, 4, 59, tzinfo=timezone.utc)))
        # 2026-11-02 05:00 UTC == 2026-11-02 00:00 Lima -> in season
        self.assertTrue(deal_watch.is_in_season(datetime(2026, 11, 2, 5, 0, tzinfo=timezone.utc)))
        # 2026-12-01 04:59 UTC == 2026-11-30 23:59 Lima -> in season
        self.assertTrue(deal_watch.is_in_season(datetime(2026, 12, 1, 4, 59, tzinfo=timezone.utc)))
        # 2026-12-17 Lima -> out of season
        self.assertFalse(deal_watch.is_in_season(datetime(2026, 12, 17, 12, 0, tzinfo=ZoneInfo("America/Lima"))))

    def test_alert_deduplicates_legacy_and_formatted_titles_and_guards_baseline(self):
        product = {"id": "Samsung-A27", "label": "Samsung A27"}
        self.assertEqual(deal_watch.alert(product, 800.0, 0, "https://hiraoka.com.pe/a", "jsonld-validated"), "alert-failed:invalid-baseline")
        with mock.patch.object(deal_watch, "api", return_value=[{"title": "[OFERTA BF 2026] Samsung-A27 S/800.0"}]) as m_api:
            self.assertEqual(deal_watch.alert(product, 800.0, 1169.0, "https://hiraoka.com.pe/a", "jsonld-validated"), "already-posted")
            self.assertEqual(m_api.call_count, 1)

    def test_atomic_write_json_persists_valid_utf8(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "history.json"
            deal_watch._atomic_write_json(p, {"demo": {"observations": [{"date": "2026-11-28", "price": 610.5}]}})
            loaded = json.loads(p.read_text(encoding="utf-8"))
            self.assertEqual(loaded["demo"]["observations"][0]["price"], 610.5)

    def test_repository_products_and_history_schema_integrity(self):
        products = json.loads(deal_watch.CONFIG.read_text(encoding="utf-8"))
        history = json.loads(deal_watch.STATE.read_text(encoding="utf-8"))
        self.assertGreaterEqual(len(products), 1)
        for pr in products:
            parts = urlsplit(pr["url"])
            self.assertEqual(parts.scheme, "https")
            self.assertIn(parts.netloc, deal_watch.APPROVED_HOSTS)
            self.assertTrue(pr["must_contain"])
            self.assertIn(pr["id"], history)
            for obs in history[pr["id"]]["observations"]:
                self.assertIn("date", obs)
                self.assertGreater(obs["price"], 0)

    def test_out_of_season_run_makes_no_network_calls_and_returns_zero(self):
        with mock.patch.object(deal_watch, "get_page") as m_get:
            code = deal_watch.run(now=datetime(2026, 12, 17, 10, 0, tzinfo=ZoneInfo("America/Lima")))
            self.assertEqual(code, 0)
            m_get.assert_not_called()


if __name__ == "__main__":
    unittest.main(verbosity=2)
