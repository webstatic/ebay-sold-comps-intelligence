r"""Offline unit and schema tests for ebay-sold-comps-intelligence."""

from __future__ import annotations

import json
import pathlib
import unittest

from src import ACTOR_VERSION
from src.ebay_comps import (
    build_search_url,
    classify_comp_purity,
    compute_query_valuation,
    is_interstitial_response,
    parse_active_supply_count,
    parse_money_amount,
    parse_sold_listings_html,
)

ACTOR_ROOT = pathlib.Path(__file__).resolve().parent.parent

SAMPLE_SOLD_HTML = """
<html><body>
<div class="srp-controls__count-heading"><span class="BOLD">120</span> results for Nintendo Switch OLED</div>
<ul class="srp-results">
  <li class="s-item">
    <a class="s-item__link" href="https://www.ebay.com/itm/123456"><div class="s-item__title">Shop on eBay</div></a>
    <span class="s-item__price">$20.00</span>
  </li>
  <li class="s-item">
    <a class="s-item__link" href="https://www.ebay.com/itm/111111111111?hash=abc">
      <div class="s-item__title">New ListingNintendo Switch OLED Model White Console Complete</div>
    </a>
    <span class="SECONDARY_INFO">Pre-Owned</span>
    <span class="s-item__price">$235.00</span>
    <span class="s-item__shipping">+$10.00 shipping</span>
    <span class="s-item__caption">Sold Nov 28, 2026</span>
  </li>
  <li class="s-item">
    <a class="s-item__link" href="https://www.ebay.com/itm/222222222222">
      <div class="s-item__title">Nintendo Switch OLED Console Neon Red Blue</div>
    </a>
    <span class="SECONDARY_INFO">Pre-Owned</span>
    <span class="s-item__price">$250.00</span>
    <span class="s-item__shipping">Free shipping</span>
    <span class="s-item__caption">Sold Nov 25, 2026</span>
  </li>
  <li class="s-item">
    <a class="s-item__link" href="https://www.ebay.com/itm/333333333333">
      <div class="s-item__title">Nintendo Switch OLED EMPTY BOX ONLY No Console</div>
    </a>
    <span class="SECONDARY_INFO">Pre-Owned</span>
    <span class="s-item__price">$18.00</span>
    <span class="s-item__shipping">+$5.00 shipping</span>
    <span class="s-item__caption">Sold Nov 24, 2026</span>
  </li>
  <li class="s-item">
    <a class="s-item__link" href="https://www.ebay.com/itm/444444444444">
      <div class="s-item__title">Nintendo Switch OLED Tablet Only FOR PARTS Not Working</div>
    </a>
    <span class="SECONDARY_INFO">Parts Only</span>
    <span class="s-item__price">$85.00</span>
    <span class="s-item__shipping">Free shipping</span>
    <span class="s-item__caption">Sold Nov 22, 2026</span>
  </li>
  <li class="s-item">
    <a class="s-item__link" href="https://www.ebay.com/itm/555555555555">
      <div class="s-item__title">Nintendo Switch OLED White Console Bundle</div>
    </a>
    <span class="SECONDARY_INFO">Pre-Owned</span>
    <span class="s-item__price"><span class="STRIKETHROUGH">$279.99</span></span>
    <span class="s-item__PurchaseOptionsWithIcon">Best offer accepted</span>
    <span class="s-item__shipping">Free shipping</span>
    <span class="s-item__caption">Sold Nov 21, 2026</span>
  </li>
</ul>
</body></html>
"""

SAMPLE_SCARD_DE_HTML = """
<html><body>
<div class="srp-river-results">
  <div class="s-card" data-listingid="666666666666">
    <a class="s-card__link" href="https://www.ebay.de/itm/666666666666">
      <div class="s-card__title">Sony WH-1000XM5 Kopfhörer Schwarz</div>
    </a>
    <div class="s-card__subtitle">Gebraucht</div>
    <div class="s-card__price">219,50 EUR</div>
    <div class="s-card__shipping">+EUR 5,50 Versand</div>
    <div class="s-card__caption">Verkauft 27. Nov. 2026</div>
  </div>
  <div class="s-card" data-listingid="777777777777">
    <a class="s-card__link" href="https://www.ebay.de/itm/777777777777">
      <div class="s-card__title">Sony WH-1000XM5 Auswahl</div>
    </a>
    <div class="s-card__price">19,99 EUR bis 249,00 EUR</div>
    <div class="s-card__shipping">Kostenloser Versand</div>
    <div class="s-card__caption">Verkauft 26. Nov. 2026</div>
  </div>
</div>
</body></html>
"""


def _check_row_against_dataset_schema(row: dict, fields_schema: dict) -> None:
    for req in fields_schema["required"]:
        assert req in row, f"Missing required field {req}"
    props = fields_schema["properties"]
    for key, val in row.items():
        assert key in props, f"Undeclared dataset field {key}"
        allowed = props[key]["type"]
        allowed_list = allowed if isinstance(allowed, list) else [allowed]
        if val is None:
            assert "null" in allowed_list, f"Field {key} returned None but null not in {allowed_list}"
        elif isinstance(val, bool):
            assert "boolean" in allowed_list, f"Field {key} returned bool"
        elif isinstance(val, (int, float)):
            assert "number" in allowed_list or "integer" in allowed_list, f"Field {key} returned number"
        elif isinstance(val, str):
            assert "string" in allowed_list, f"Field {key} returned str"


class TestEbayCompsUnit(unittest.TestCase):
    def test_manifest_and_version_guardrails(self) -> None:
        actor_json = json.loads((ACTOR_ROOT / ".actor" / "actor.json").read_text(encoding="utf-8"))
        self.assertEqual(actor_json["version"], ACTOR_VERSION)
        self.assertLessEqual(len(actor_json["title"]), 63)
        self.assertEqual(actor_json["defaultMemoryMbytes"], 1024)
        self.assertEqual(actor_json["maxMemoryMbytes"], 4096)
        self.assertTrue((ACTOR_ROOT / "README.md").is_file())

    def test_money_parsing_us_eu_and_ranges(self) -> None:
        self.assertEqual(parse_money_amount("$235.00"), (235.0, False))
        self.assertEqual(parse_money_amount("1.299,50 EUR"), (1299.5, False))
        self.assertEqual(parse_money_amount("$9.99 to $299.00"), (9.99, True))

    def test_query_aware_purity_gates(self) -> None:
        self.assertEqual(
            classify_comp_purity("Switch OLED EMPTY BOX ONLY", "Pre-Owned", "Nintendo Switch OLED"),
            ("accessory_or_box_only", False),
        )
        self.assertEqual(
            classify_comp_purity("Switch OLED EMPTY BOX ONLY", "Pre-Owned", "Nintendo Switch OLED Empty Box"),
            ("clean_comp", True),
        )
        self.assertEqual(
            classify_comp_purity("Lot of 5 Sony WH-1000XM5", "Used", "Sony WH-1000XM5"),
            ("lot_bundle", False),
        )
        self.assertEqual(
            classify_comp_purity("Sony WH-1000XM5 Untested For Parts", "Parts", "Sony WH-1000XM5"),
            ("parts_or_broken", False),
        )

    def test_sold_dom_parsing_and_dummy_strip(self) -> None:
        rows = parse_sold_listings_html(SAMPLE_SOLD_HTML, query="Nintendo Switch OLED")
        self.assertEqual(len(rows), 5)
        ids = [r["item_id"] for r in rows]
        self.assertNotIn("123456", ids)
        self.assertEqual(rows[0]["title"], "Nintendo Switch OLED Model White Console Complete")
        self.assertEqual(rows[0]["total_landed_price"], 245.0)
        self.assertEqual(rows[0]["sold_date_iso"], "2026-11-28")
        self.assertEqual(rows[2]["comp_purity"], "accessory_or_box_only")
        self.assertEqual(rows[3]["comp_purity"], "parts_or_broken")
        self.assertEqual(rows[4]["comp_purity"], "best_offer_hidden_price")
        self.assertFalse(rows[4]["final_price_known"])

    def test_modern_scard_and_german_locale(self) -> None:
        rows = parse_sold_listings_html(SAMPLE_SCARD_DE_HTML, query="Sony WH-1000XM5", marketplace="EBAY_DE")
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["currency"], "EUR")
        self.assertEqual(rows[0]["total_landed_price"], 225.0)
        self.assertEqual(rows[0]["sold_date_iso"], "2026-11-27")
        self.assertEqual(rows[1]["comp_purity"], "variation_price_range")

    def test_iqr_outliers_valuation_and_dataset_schema(self) -> None:
        ds_schema = json.loads((ACTOR_ROOT / ".actor" / "dataset_schema.json").read_text(encoding="utf-8"))
        synthetic = []
        for idx, price in enumerate([240.0, 245.0, 250.0, 252.0, 255.0, 990.0], start=1):
            synthetic.append({
                "query": "Nintendo Switch OLED",
                "marketplace": "EBAY_US",
                "currency": "USD",
                "item_id": f"90000000000{idx}",
                "title": f"Switch OLED Unit {idx}",
                "item_url": f"https://www.ebay.com/itm/90000000000{idx}",
                "image_url": None,
                "condition_label": "Pre-Owned",
                "listing_format": "BUY_IT_NOW",
                "sold_date_raw": "Sold Nov 28, 2026",
                "sold_date_iso": "2026-11-28",
                "sold_price": price,
                "shipping_price": 0.0,
                "total_landed_price": price,
                "final_price_known": True,
                "comp_purity": "clean_comp",
                "is_clean_comp": True,
                "is_iqr_outlier": False,
                "query_clean_median_price": None,
                "query_sell_through_90d_pct": None,
                "query_liquidity_grade": None,
                "query_recommended_max_buy": None,
                "blocked_by_challenge": False,
                "error": None,
            })
        summary = compute_query_valuation(
            synthetic,
            query="Nintendo Switch OLED",
            active_supply_count=4,
            fee_rate_pct=13.25,
            target_roi_pct=25.0,
        )
        self.assertEqual(summary["iqr_outlier_count"], 1)
        self.assertTrue(synthetic[-1]["is_iqr_outlier"])
        self.assertEqual(summary["landed_price_median"], 250.0)
        self.assertEqual(summary["est_net_payout_after_fees"], 216.48)
        self.assertEqual(summary["recommended_max_buy_price"], 173.18)
        self.assertEqual(summary["liquidity_grade"], "B_SOLID")
        for r in synthetic:
            _check_row_against_dataset_schema(r, ds_schema["fields"])

    def test_modern_sold_fixture_dom_contract(self) -> None:
        """Pins the parser contract on the modern `s-card` sold-results DOM, landed totals included."""
        fixture = (ACTOR_ROOT / "tests" / "fixtures" / "ebay_sold_search_sample_us.html").read_text(encoding="utf-8")
        rows = parse_sold_listings_html(fixture, query="Nintendo Switch OLED Console", requested_condition="ANY")
        self.assertEqual(sorted(r["item_id"] for r in rows), [
            "111111111111", "222222222222", "333333333333", "444444444444", "555555555555", "666666666666",
        ])
        by = {r["item_id"]: r for r in rows}
        self.assertEqual(by["111111111111"]["total_landed_price"], 242.49)
        self.assertEqual(by["111111111111"]["sold_price"], 229.99)
        self.assertEqual(by["111111111111"]["shipping_price"], 12.5)
        self.assertEqual(by["111111111111"]["sold_date_iso"], "2026-11-28")
        self.assertEqual(by["111111111111"]["condition_label"], "Pre-Owned")
        self.assertEqual(by["222222222222"]["total_landed_price"], 215.0)
        self.assertEqual(by["333333333333"]["comp_purity"], "parts_or_broken")
        self.assertEqual(by["444444444444"]["comp_purity"], "accessory_or_box_only")
        self.assertEqual(by["555555555555"]["comp_purity"], "lot_bundle")
        self.assertEqual(by["666666666666"]["comp_purity"], "best_offer_hidden_price")
        self.assertEqual(parse_active_supply_count(fixture), 1234)

    def test_live_error_page_response_never_invents_rows(self) -> None:
        """Real response captured from a cloud run (2026-12-01): eBay's edge 403 'Error Page'.
        Detection must fire, and no row may be invented from it."""
        raw = (ACTOR_ROOT / "tests" / "fixtures" / "ebay_sch_403_errorpage_live_2026-12-01.html").read_text(encoding="utf-8")
        self.assertTrue(is_interstitial_response("https://www.ebay.com/sch/i.html?_nkw=nintendo", 403, raw))
        self.assertEqual(parse_sold_listings_html(raw, query="Nintendo Switch OLED Console"), [])
        self.assertIsNone(parse_active_supply_count(raw))

    def test_money_rounding_is_half_up_not_bankers(self) -> None:
        """Money must round half-up. `round(216.475, 2)` is 216.47 (banker's rounding on a float),
        which silently changed est_net_payout_after_fees away from what a human computes."""
        from src.ebay_comps import _round_money

        self.assertEqual(_round_money(216.475), 216.48)
        self.assertEqual(_round_money(0.125), 0.13)
        self.assertEqual(_round_money(2.674), 2.67)
        self.assertIsNone(_round_money(None))
        # Full derivation, in Decimal: 250.00 * (1 - 0.1325) - 0.40 = 216.475 -> 216.48
        rows = [{
            "item_id": "900000000001", "title": "Switch OLED", "item_url": "https://www.ebay.com/itm/900000000001",
            "condition_label": "Pre-Owned", "listing_format": "BUY_IT_NOW", "sold_date_iso": "2026-11-28",
            "sold_price": 250.0, "shipping_price": 0.0, "total_landed_price": 250.0,
            "final_price_known": True, "comp_purity": "clean_comp", "is_clean_comp": True, "is_iqr_outlier": False,
        }]
        summary = compute_query_valuation(rows, query="Nintendo Switch OLED", fee_rate_pct=13.25, target_roi_pct=25.0)
        self.assertEqual(summary["est_net_payout_after_fees"], 216.48)
        self.assertEqual(summary["recommended_max_buy_price"], 173.18)

    def test_url_builder_and_interstitial_detection(self) -> None:
        sold_u = build_search_url("RTX 3090", marketplace="EBAY_UK", condition="USED", sold=True)
        self.assertIn("ebay.co.uk", sold_u)
        self.assertIn("LH_Sold=1", sold_u)
        self.assertIn("LH_ItemCondition=3000", sold_u)
        active_u = build_search_url(sold_u, sold=False, is_direct_url=True)
        self.assertNotIn("LH_Sold", active_u)
        self.assertEqual(parse_active_supply_count(SAMPLE_SOLD_HTML), 120)
        self.assertTrue(is_interstitial_response("https://www.ebay.com/splashui/challenge", 200, "<html></html>"))


if __name__ == "__main__":
    unittest.main()
