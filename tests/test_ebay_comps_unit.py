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
        self.assertEqual(ACTOR_VERSION, "0.5")
        self.assertEqual(actor_json["version"], ACTOR_VERSION)
        self.assertLessEqual(len(actor_json["title"]), 63)
        self.assertEqual(actor_json["defaultMemoryMbytes"], 1024)
        self.assertEqual(actor_json["maxMemoryMbytes"], 4096)
        self.assertTrue((ACTOR_ROOT / "README.md").is_file())

    def test_push_before_charge_and_only_billed_rows(self) -> None:
        """Billing invariants (mirror of Actor #1's C2/S6 guard): a row is pushed before it is charged,
        only emitted rows are charged at all, and the reconciliation counters exist."""
        main_src = (ACTOR_ROOT / "src" / "main.py").read_text(encoding="utf-8")
        push_at = main_src.index("await Actor.push_data(row)")
        charge_at = main_src.index("await Actor.charge(")
        self.assertLess(push_at, charge_at, "push_data must run before charge")
        self.assertIn('PPE_EVENT_NAME = "sold-comp-item"', main_src)
        self.assertIn("event_name=PPE_EVENT_NAME, count=1", main_src)
        # Rows are filtered before the push, so onlyCleanComps also drops the billing event.
        self.assertLess(main_src.index("filtered_rows = "), push_at)
        # Blocked queries never reach the charge call.
        self.assertLess(main_src.index('if val_summary.get("blocked_by_challenge"):'), charge_at)
        self.assertIn('"items_pushed": items_pushed', main_src)
        self.assertIn('"charged_events": charged_events', main_src)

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

    def test_v02_signin_wall_detection_and_url_variants(self) -> None:
        from src.ebay_comps import build_mobile_search_url, build_rss_search_url, is_signin_redirect

        self.assertTrue(is_signin_redirect("https://signin.ebay.com/ws/eBayISAPI.dll?SignIn&ru=...", ""))
        self.assertTrue(is_interstitial_response("https://signin.ebay.com/ws/eBayISAPI.dll?SignIn", 200, "<html></html>"))
        u = "https://www.ebay.com/sch/i.html?_nkw=switch&LH_Sold=1&LH_Complete=1"
        self.assertEqual(build_mobile_search_url(u), "https://m.ebay.com/sch/i.html?_nkw=switch&LH_Sold=1&LH_Complete=1")
        self.assertIn("_rss=1", build_rss_search_url(u))

    def test_v02_rss_xml_fallback_and_non_rss_rejection(self) -> None:
        from src.ebay_comps import parse_sold_rss_xml

        raw_403 = (ACTOR_ROOT / "tests" / "fixtures" / "ebay_sch_403_errorpage_live_2026-12-01.html").read_text(encoding="utf-8")
        self.assertEqual(parse_sold_rss_xml(raw_403, query="Switch OLED"), [])
        sample_rss = (
            "<?xml version='1.0' encoding='UTF-8'?>"
            "<rss version='2.0'><channel><item>"
            "<title>Nintendo Switch OLED White Console</title>"
            "<link>https://www.ebay.com/itm/888888888888?hash=xyz</link>"
            "<pubDate>Sat, 28 Nov 2026 14:20:00 GMT</pubDate>"
            "<description><![CDATA[<span>$239.00</span> + $11.00 shipping]]></description>"
            "</item></channel></rss>"
        )
        rows = parse_sold_rss_xml(sample_rss, query="Nintendo Switch OLED")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["item_id"], "888888888888")
        self.assertEqual(rows[0]["total_landed_price"], 250.0)
        self.assertEqual(rows[0]["sold_date_iso"], "2026-11-28")

    def test_v02_transport_profile_rotation_and_warmup(self) -> None:
        import asyncio
        from unittest.mock import patch
        from src.ebay_comps import EbayHttpTransport

        calls: list[tuple[str, str]] = []

        class FakeResp:
            def __init__(self, url: str, status_code: int, text: str) -> None:
                self.url = url
                self.status_code = status_code
                self.text = text

        class FakeSession:
            def __init__(self, **kwargs) -> None:
                self.profile = kwargs.get("impersonate", "")

            async def get(self, url: str, **kwargs) -> FakeResp:
                calls.append((self.profile, url))
                if url.endswith(".com/"):
                    return FakeResp(url, 200, "<html>home</html>")
                if self.profile in ("chrome131", "chrome"):
                    return FakeResp(url, 403, "<title>Error Page | eBay</title>")
                return FakeResp(url, 200, SAMPLE_SOLD_HTML)

            async def close(self) -> None:
                pass

        async def _run() -> None:
            t = EbayHttpTransport(timeout_secs=10.0)
            with patch("src.ebay_comps.AsyncSession", FakeSession):
                res = await t.fetch_page("https://www.ebay.com/sch/i.html?_nkw=switch&LH_Sold=1")
                self.assertEqual(res.status, 200)
                self.assertFalse(res.interstitial)
                profiles_tried = [p for p, u in calls if "/sch/" in u]
                # Order is deliberate (Chrome-family first) - see PROFILE_SPECS, TESTLOG Session 20.
                self.assertEqual(profiles_tried[:3], ["chrome131", "chrome", "safari"])
            await t.close()

        asyncio.run(_run())

    def test_v03_proxy_alias_normalization_and_signin_not_masking_later_profile(self) -> None:
        import asyncio
        from unittest.mock import patch
        from src.ebay_comps import EbayHttpTransport
        from src.proxy_input import normalize_proxy_input

        norm, is_res = normalize_proxy_input({
            "useApifyProxy": True,
            "groups": ["RESIDENTIAL"],
            "proxyCountries": ["us"],
        })
        self.assertTrue(is_res)
        self.assertEqual(norm["apifyProxyGroups"], ["RESIDENTIAL"])
        self.assertEqual(norm["apifyProxyCountry"], "US")

        class FakeResp:
            def __init__(self, url: str, status_code: int, text: str) -> None:
                self.url = url
                self.status_code = status_code
                self.text = text

        class FakeSession:
            def __init__(self, **kwargs) -> None:
                self.profile = kwargs.get("impersonate", "")

            async def get(self, url: str, **kwargs) -> FakeResp:
                if url.endswith(".com/"):
                    return FakeResp(url, 200, "<html>home</html>")
                if self.profile == "chrome131":
                    return FakeResp("https://signin.ebay.com/ws/eBayISAPI.dll?SignIn", 200, "<html></html>")
                return FakeResp(url, 200, SAMPLE_SOLD_HTML)

            async def close(self) -> None:
                pass

        async def _run() -> None:
            t = EbayHttpTransport(timeout_secs=10.0, max_profiles=2)
            with patch("src.ebay_comps.AsyncSession", FakeSession):
                res = await t.fetch_page("https://www.ebay.com/sch/i.html?_nkw=switch&LH_Sold=1")
                self.assertFalse(res.interstitial)
                self.assertEqual(res.status, 200)
            await t.close()

        asyncio.run(_run())


    def test_v04_profile_cap_and_chrome_first_order_for_residential_egress(self) -> None:
        """The residential bandwidth cap must reach the Chrome family, not only Firefox.

        Measured 2026-12-01 (TESTLOG Session 20): a capped residential run only ever tried the two
        Firefox specs, so Chrome was never given a chance against Akamai.
        """
        from src.ebay_comps import EbayHttpTransport
        from src.proxy_input import resolve_profile_cap

        self.assertEqual(EbayHttpTransport.PROFILE_SPECS[0][0], "chrome131")
        self.assertEqual([spec[0] for spec in EbayHttpTransport.PROFILE_SPECS[:2]], ["chrome131", "chrome"])
        self.assertEqual(resolve_profile_cap(None, True), 2)
        self.assertEqual(resolve_profile_cap(None, False), None)
        self.assertEqual(resolve_profile_cap(6, True), 6)
        self.assertEqual(resolve_profile_cap(99, False), 8)
        self.assertEqual(resolve_profile_cap("nope", True), 2)

    def test_v05_browser_channel_ladder_and_ua_matches_launched_browser(self) -> None:
        """Branded Chrome is tried first: it is the only channel measured to get past eBay's /sch/ sensor.

        Measured 2026-12-02 (TESTLOG Session 21, local branded Chrome 158): Playwright's default
        `headless=True` (chromium headless shell) and `channel="chromium"` (new headless) both return the
        403 error page for `LH_Sold=1`; branded Chrome reaches a real signin soft-gate instead.
        """
        import asyncio

        from src.ebay_comps import EbayBrowserTransport, chrome_user_agent

        self.assertEqual(EbayBrowserTransport.CHANNEL_CANDIDATES[0], "chrome")
        self.assertEqual(chrome_user_agent("158.0.8127.36").count("Chrome/158.0.0.0"), 1)
        self.assertEqual(chrome_user_agent("153.0.8010.12").split("Chrome/")[1].split(" ")[0], "153.0.0.0")
        self.assertIn("Chrome/131.0.0.0", chrome_user_agent(""))

        class _MissingChromePw:
            """Fake driver: branded Chrome absent (like the plain chromium-only image), bundled OK."""

            def __init__(self) -> None:
                self.seen: list[str] = []

            class _Chromium:
                def __init__(self, owner: "_MissingChromePw") -> None:
                    self.owner = owner

                async def launch(self, **kwargs):
                    channel = kwargs.get("channel", "")
                    self.owner.seen.append(channel or "bundled")
                    if channel == "chrome":
                        raise RuntimeError("Chromium distribution 'chrome' is not found")

                    class _B:
                        version = "153.0.8010.12"

                        async def close(self) -> None:
                            pass

                    return _B()

            @property
            def chromium(self):
                return self._Chromium(self)

        async def _run() -> None:
            transport = EbayBrowserTransport()
            fake = _MissingChromePw()
            transport._pw = fake  # type: ignore[assignment]
            browser = await transport._launch()
            await browser.close()
            self.assertEqual(fake.seen, ["chrome", "bundled"])
            self.assertIsNone(transport.launch_channel)
            self.assertEqual(transport.browser_version, "153.0.8010.12")

        asyncio.run(_run())

    def test_v05_browser_navigation_error_retries_once_only(self) -> None:
        """A network-level navigation failure gets exactly one re-attempt; an HTTP answer gets none.

        Bandwidth rule for residential: the browser must not fan out. `chrome-error://chromewebdata/`
        navigations (measured 2026-12-01 on US residential, run SIssFulOnXXn5yiyL) otherwise poison the
        page, so the retry has to be on a fresh page and it has to be the only one.
        """
        import asyncio

        from src.ebay_comps import EbayBrowserTransport, PageFetchResult

        async def _run() -> None:
            seen: list[str] = []
            transport = EbayBrowserTransport()

            async def fake_once(url: str) -> PageFetchResult:
                seen.append(url)
                if len(seen) == 1:
                    return PageFetchResult(url=url, status=0, body="", interstitial=False,
                                           error="browser:Error: Navigation interrupted | responses=[]")
                return PageFetchResult(url=url, status=200, body="<li class='s-item'>x</li>",
                                       interstitial=False, error=None)

            transport._fetch_once = fake_once  # type: ignore[method-assign]
            res = await transport.fetch_page("https://www.ebay.com/sch/i.html?LH_Sold=1")
            self.assertEqual(res.status, 200)
            self.assertEqual(len(seen), 2)

            seen.clear()

            async def blocked_once(url: str) -> PageFetchResult:
                seen.append(url)
                return PageFetchResult(url=url, status=403, body="<title>Error Page | eBay</title>",
                                       interstitial=True, error="blocked_browser_chrome")

            transport._fetch_once = blocked_once  # type: ignore[method-assign]
            res2 = await transport.fetch_page("https://www.ebay.com/sch/i.html?LH_Sold=1")
            self.assertEqual(res2.status, 403)
            self.assertEqual(len(seen), 1, "an HTTP answer must not be re-attempted")

        asyncio.run(_run())

    def test_v05_playwright_proxy_credential_split_and_schema_defaults(self) -> None:
        import sys
        from src.proxy_input import format_browser_proxy, resolve_fetch_engine

        self.assertNotIn("apify", sys.modules)
        self.assertEqual(resolve_fetch_engine(None), "http")
        self.assertEqual(resolve_fetch_engine("http"), "http")
        self.assertEqual(resolve_fetch_engine("BROWSER"), "browser")
        pw_proxy = format_browser_proxy(
            "http://groups-RESIDENTIAL,country-US,session-mycelia_123:sec%40ret@proxy.apify.com:8000"
        )
        self.assertEqual(pw_proxy, {
            "server": "http://proxy.apify.com:8000",
            "username": "groups-RESIDENTIAL,country-US,session-mycelia_123",
            "password": "sec@ret",
        })
        self.assertIsNone(format_browser_proxy(None))
        self.assertIsNone(format_browser_proxy("not a url"))
        in_schema = json.loads((ACTOR_ROOT / ".actor" / "input_schema.json").read_text(encoding="utf-8"))
        self.assertEqual(in_schema["properties"]["fetchEngine"]["default"], "http")
        self.assertEqual(in_schema["properties"]["proxyConfiguration"]["default"], {"useApifyProxy": True})
        # A duplicated JSON key would pass json.load() silently; the Store editor would see one of them.
        raw_schema = (ACTOR_ROOT / ".actor" / "input_schema.json").read_text(encoding="utf-8")
        self.assertEqual(raw_schema.count('"fetchEngine":'), 1)
        self.assertEqual(raw_schema.count('"proxyConfiguration":'), 1)

    def test_v05_constructing_browser_transport_stays_offline(self) -> None:
        """`src/ebay_comps` must import and construct without `playwright` or `apify` being installed.

        The Apify build image installs the SDK and Chromium, this machine has neither, so a top-level
        `import playwright` would make the offline suite red exactly like v0.3's `src.main` import did.
        """
        import sys
        from src.ebay_comps import EbayBrowserTransport

        self.assertNotIn("playwright", sys.modules)
        self.assertNotIn("apify", sys.modules)
        transport = EbayBrowserTransport(
            timeout_secs=30.0,
            proxy_url="http://u123:pw@proxy.apify.com:8000",
            session_cookie="n=1; c=2",
        )
        self.assertTrue(transport.is_browser)
        self.assertEqual(transport._pw_proxy["server"], "http://proxy.apify.com:8000")
        self.assertEqual(transport._pw_proxy["username"], "u123")
        self.assertEqual(transport._pw_proxy["password"], "pw")
        self.assertIsNone(EbayBrowserTransport()._pw_proxy)
        self.assertNotIn("playwright", sys.modules)

    def test_v05_browser_transport_single_attempt_no_variant_fanout(self) -> None:
        import asyncio
        from src.ebay_comps import PageFetchResult, evaluate_ebay_query

        class FakeBrowserTransport:
            is_browser = True

            def __init__(self) -> None:
                self.urls: list[str] = []

            async def fetch_page(self, url: str, **kwargs) -> PageFetchResult:
                self.urls.append(url)
                return PageFetchResult(
                    url=url,
                    status=403,
                    body="<title>Error Page | eBay</title>",
                    interstitial=True,
                    error="blocked_browser_chromium",
                )

        async def _run() -> None:
            bt = FakeBrowserTransport()
            sink: list[dict] = []
            rows, summary = await evaluate_ebay_query(
                "Nintendo Switch OLED Console",
                bt,  # type: ignore[arg-type]
                raw_html_sink=sink,
            )
            self.assertEqual(rows, [])
            self.assertTrue(summary["blocked_by_challenge"])
            # Bandwidth guard: browser mode must NOT fan out to m.ebay.com or _rss=1 on 403.
            self.assertEqual([s["stage"] for s in sink], ["sold_p1", "active_p1"])
            self.assertTrue(all(s.get("requested_url") for s in sink))

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
