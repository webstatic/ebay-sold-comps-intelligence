r"""Core HTTP parser, 5-gate purity classifier, and valuation math for eBay sold listings."""

from __future__ import annotations

import asyncio
import datetime as dt
import html
import math
import re
import statistics
import urllib.parse
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from bs4 import BeautifulSoup, Tag
from curl_cffi.requests import AsyncSession

MARKETPLACES: dict[str, tuple[str, str]] = {
    "EBAY_US": ("www.ebay.com", "USD"),
    "EBAY_UK": ("www.ebay.co.uk", "GBP"),
    "EBAY_DE": ("www.ebay.de", "EUR"),
    "EBAY_CA": ("www.ebay.ca", "CAD"),
    "EBAY_AU": ("www.ebay.com.au", "AUD"),
    "EBAY_FR": ("www.ebay.fr", "EUR"),
    "EBAY_IT": ("www.ebay.it", "EUR"),
    "EBAY_ES": ("www.ebay.es", "EUR"),
    "EBAY_NL": ("www.ebay.nl", "EUR"),
    "EBAY_IE": ("www.ebay.ie", "EUR"),
}

CONDITION_CODES: dict[str, str | None] = {
    "ANY": None,
    "NEW": "1000",
    "OPEN_BOX": "1500",
    "USED": "3000",
    "FOR_PARTS": "7000",
}

ITEM_ID_RE = re.compile(r"/itm/(?:[^/?#]+/)?(\d{9,15})")
NUM_TOKEN_RE = re.compile(r"\d[\d.,]*")
RANGE_SEP_RE = re.compile(r"\b(?:to|bis|a|à)\b|\d\s*[-–—]\s*(?:[$£€]|C\$|A\$|EUR|GBP|USD)?\s*\d", re.IGNORECASE)
ACTIVE_COUNT_RE = re.compile(r"([\d.,]+)\+?\s+(?:results?|ergebnisse|résultats|risultati|resultados|resultaten)", re.IGNORECASE)

MONTH_MAP: dict[str, int] = {
    "jan": 1, "feb": 2, "mar": 3, "mär": 3, "mr": 3, "apr": 4, "avr": 4,
    "may": 5, "mai": 5, "mag": 5, "jun": 6, "juin": 6, "giu": 6,
    "jul": 7, "juil": 7, "lug": 7, "aug": 8, "aoû": 8, "aou": 8, "ago": 8,
    "sep": 9, "sept": 9, "set": 9, "oct": 10, "okt": 10, "ott": 10,
    "nov": 11, "dec": 12, "dez": 12, "déc": 12, "dic": 12,
}

DATE_MDY_RE = re.compile(r"([A-Za-zÄÖÜäöüéû]{3,5})\.?\s+(\d{1,2}),?\s+(20\d{2})")
DATE_DMY_RE = re.compile(r"(\d{1,2})\.?\s+([A-Za-zÄÖÜäöüéû]{3,5})\.?\s+(20\d{2})")

PARTS_PATTERNS = (
    "for parts", "parts only", "not working", "parts or not working",
    "broken", "defective", "defekt", "untested", "no power",
    "water damage", "cracked screen", "motherboard issue", "read description",
)
ACCESSORY_BOX_PATTERNS = (
    "empty box", "box only", "original box only", "retail box only",
    "no console", "no device", "no headphones", "no gpu", "no card",
    "case only", "carrying case only", "manual only", "box and manual",
    "charger only", "cable only", "power cord only", "adapter only",
    "stand only", "replacement box", "protective case", "screen protector",
)
LOT_BUNDLE_RE = re.compile(
    r"\b(?:lot\s+of\s+\d+|\d+\s*x\b|x\s*\d+\s+lot|wholesale\s+lot|bulk\s+lot|job\s+lot|bundle\s+of\s+\d+)\b",
    re.IGNORECASE,
)
FREE_SHIP_MARKERS = (
    "free", "kostenlos", "gratis", "gratuite", "gratuit", "spedizione gratuita", "envío gratis",
)
BEST_OFFER_MARKERS = (
    "best offer accepted", "or best offer", "preisvorschlag akzeptiert",
    "offre directe acceptée", "proposta d'acquisto accettata", "mejor oferta aceptada",
)


@dataclass
class PageFetchResult:
    url: str
    status: int
    body: str
    interstitial: bool
    error: str | None = None


def build_search_url(
    query_or_url: str,
    marketplace: str = "EBAY_US",
    condition: str = "ANY",
    *,
    sold: bool = True,
    page: int = 1,
    items_per_page: int = 120,
    is_direct_url: bool = False,
) -> str:
    host, _ = MARKETPLACES.get(marketplace, MARKETPLACES["EBAY_US"])
    cond_code = CONDITION_CODES.get(condition)

    if is_direct_url or query_or_url.startswith(("http://", "https://")):
        sp = urllib.parse.urlsplit(query_or_url)
        params = dict(urllib.parse.parse_qsl(sp.query, keep_blank_values=True))
        if sold:
            params["LH_Sold"] = "1"
            params["LH_Complete"] = "1"
        else:
            params.pop("LH_Sold", None)
            params.pop("LH_Complete", None)
        if cond_code and "LH_ItemCondition" not in params:
            params["LH_ItemCondition"] = cond_code
        params["_pgn"] = str(max(1, page))
        params["_ipg"] = str(items_per_page)
        netloc = sp.netloc or host
        path = sp.path or "/sch/i.html"
        return urllib.parse.urlunsplit((sp.scheme or "https", netloc, path, urllib.parse.urlencode(params), ""))

    params = {
        "_nkw": query_or_url.strip(),
        "_sacat": "0",
        "_ipg": str(items_per_page),
        "_pgn": str(max(1, page)),
    }
    if sold:
        params["LH_Sold"] = "1"
        params["LH_Complete"] = "1"
        params["_sop"] = "13"
    if cond_code:
        params["LH_ItemCondition"] = cond_code
    return f"https://{host}/sch/i.html?{urllib.parse.urlencode(params)}"


def is_interstitial_response(url: str, status: int, raw_html: str) -> bool:
    url_low = (url or "").lower()
    if "/splashui/challenge" in url_low or "/security/check" in url_low:
        return True
    head_low = (raw_html or "")[:12000].lower()
    has_cards = ("s-item" in (raw_html or "")) or ("s-card" in (raw_html or ""))
    if not has_cards and any(
        m in head_low for m in ("pardon our interruption", "splashui/challenge", "checking your browser")
    ):
        return True
    if status in (403, 429, 503) and not has_cards:
        return True
    return False


def parse_money_amount(text: str) -> tuple[float | None, bool]:
    """Return (parsed_amount, is_price_range) supporting US and EU decimal separators."""
    if not text:
        return None, False
    cleaned = html.unescape(text).replace("\xa0", " ").strip()
    is_range = bool(RANGE_SEP_RE.search(cleaned))
    tokens = NUM_TOKEN_RE.findall(cleaned)
    if not tokens:
        return None, is_range
    if len(tokens) >= 2 and is_range:
        first = _normalize_number_token(tokens[0])
        return first, True
    return _normalize_number_token(tokens[0]), is_range


def _normalize_number_token(tok: str) -> float | None:
    s = tok.strip(".,")
    if not s:
        return None
    if "," in s and "." in s:
        if s.rfind(",") > s.rfind("."):
            s = s.replace(".", "").replace(",", ".")
        else:
            s = s.replace(",", "")
    elif "," in s:
        parts = s.split(",")
        if len(parts[-1]) == 2:
            s = "".join(parts[:-1]) + "." + parts[-1]
        else:
            s = "".join(parts)
    elif s.count(".") > 1:
        parts = s.split(".")
        if len(parts[-1]) == 2:
            s = "".join(parts[:-1]) + "." + parts[-1]
        else:
            s = "".join(parts)
    try:
        val = float(s)
        return round(val, 2) if math.isfinite(val) else None
    except ValueError:
        return None


def parse_sold_date(raw_text: str) -> tuple[str | None, str | None]:
    if not raw_text:
        return None, None
    cleaned = " ".join(html.unescape(raw_text).split())
    m1 = DATE_MDY_RE.search(cleaned)
    if m1:
        mon = MONTH_MAP.get(m1.group(1)[:3].lower())
        if mon:
            try:
                iso = dt.date(int(m1.group(3)), mon, int(m1.group(2))).isoformat()
                return cleaned, iso
            except ValueError:
                pass
    m2 = DATE_DMY_RE.search(cleaned)
    if m2:
        mon = MONTH_MAP.get(m2.group(2)[:3].lower())
        if mon:
            try:
                iso = dt.date(int(m2.group(3)), mon, int(m2.group(1))).isoformat()
                return cleaned, iso
            except ValueError:
                pass
    return cleaned, None


def classify_comp_purity(
    title: str,
    condition_label: str | None,
    query: str,
    *,
    has_price_range: bool = False,
    best_offer_hidden: bool = False,
    requested_condition: str = "ANY",
) -> tuple[str, bool]:
    if has_price_range:
        return "variation_price_range", False
    if best_offer_hidden:
        return "best_offer_hidden_price", False

    t_low = (title or "").lower()
    c_low = (condition_label or "").lower()
    q_low = (query or "").lower()

    wants_parts = requested_condition == "FOR_PARTS" or any(p in q_low for p in ("parts", "broken", "defekt", "untested"))
    if not wants_parts:
        if "parts" in c_low or "not working" in c_low or any(p in t_low for p in PARTS_PATTERNS):
            return "parts_or_broken", False

    wants_box_or_acc = any(
        k in q_low for k in ("empty box", "box only", "case", "charger", "cable", "manual", "adapter", "stand", "protector")
    )
    if not wants_box_or_acc and any(p in t_low for p in ACCESSORY_BOX_PATTERNS):
        return "accessory_or_box_only", False

    wants_lot = any(k in q_low for k in ("lot", "bundle", "bulk", "wholesale"))
    if not wants_lot and LOT_BUNDLE_RE.search(t_low):
        return "lot_bundle", False

    return "clean_comp", True


def _clean_card_title(raw_title: str) -> str:
    t = " ".join(html.unescape(raw_title or "").split())
    for prefix in ("New Listing", "Neues Angebot", "Nouvelle annonce", "Nuova inserzione", "Nuevo anuncio"):
        if t.startswith(prefix):
            t = t[len(prefix):].strip()
    t = re.sub(r"\s+Opens in a new window or tab$", "", t, flags=re.IGNORECASE).strip()
    return t


def parse_sold_listings_html(
    raw_html: str,
    *,
    query: str,
    marketplace: str = "EBAY_US",
    requested_condition: str = "ANY",
) -> list[dict[str, Any]]:
    _, default_currency = MARKETPLACES.get(marketplace, MARKETPLACES["EBAY_US"])
    soup = BeautifulSoup(raw_html or "", "lxml")
    root = soup.select_one("ul.srp-results, div.srp-river-results") or soup
    cards: list[Tag] = root.select("li.s-item, div.s-card, li.s-card")

    items: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    for card in cards:
        link_el = card.select_one("a.s-item__link, a.s-card__link, a[href*='/itm/']")
        href = (link_el.get("href") or "").strip() if link_el else ""
        id_match = ITEM_ID_RE.search(href)
        item_id = id_match.group(1) if id_match else (card.get("data-listingid") or "").strip()
        if not item_id or item_id == "123456" or item_id in seen_ids:
            continue

        title_el = card.select_one(".s-item__title, .s-card__title, [role='heading']")
        title = _clean_card_title(title_el.get_text(" ", strip=True) if title_el else "")
        if not title or title.lower() in ("shop on ebay", "results matching fewer words"):
            continue

        price_el = card.select_one(".s-item__price, .s-card__price")
        price_raw = price_el.get_text(" ", strip=True) if price_el else ""
        has_range_sep = bool(price_el and price_el.select_one(".DEFAULT")) if price_el else False
        sold_price, parsed_range = parse_money_amount(price_raw)
        has_price_range = has_range_sep or parsed_range
        if sold_price is None:
            continue

        card_text_low = card.get_text(" ", strip=True).lower()
        has_strike = bool(
            card.select_one(".STRIKETHROUGH, .s-item__price--strike, s, del, [class*='strikethrough']")
        )
        best_offer_hidden = has_strike or any(m in card_text_low for m in BEST_OFFER_MARKERS)

        ship_el = card.select_one(
            ".s-item__shipping, .s-item__logisticsCost, .s-card__shipping, [class*='shipping'], [class*='logistics']"
        )
        ship_raw = ship_el.get_text(" ", strip=True) if ship_el else ""
        if not ship_raw:
            shipping_price = 0.0
        elif any(fm in ship_raw.lower() for fm in FREE_SHIP_MARKERS):
            shipping_price = 0.0
        else:
            parsed_ship, _ = parse_money_amount(ship_raw)
            shipping_price = parsed_ship if parsed_ship is not None else 0.0

        total_landed = round(sold_price + shipping_price, 2)

        cond_el = card.select_one(".SECONDARY_INFO, .s-item__subtitle, .s-card__subtitle")
        condition_label = " ".join(cond_el.get_text(" ", strip=True).split()) if cond_el else None
        if condition_label:
            condition_label = condition_label.split("·")[0].strip() or condition_label

        fmt_text = card_text_low
        if "bids" in fmt_text or "1 bid" in fmt_text or "gebote" in fmt_text or "enchères" in fmt_text:
            listing_format = "AUCTION"
        elif best_offer_hidden:
            listing_format = "BEST_OFFER"
        else:
            listing_format = "BUY_IT_NOW"

        date_el = card.select_one(".s-item__caption, .s-item__title--tag, .s-card__caption, .POSITIVE")
        date_candidate = date_el.get_text(" ", strip=True) if date_el else ""
        sold_date_raw, sold_date_iso = parse_sold_date(date_candidate or card.get_text(" ", strip=True)[:160])

        img_el = card.select_one("img.s-item__image-img, .s-card__image img, img")
        image_url = None
        if img_el:
            image_url = (img_el.get("src") or img_el.get("data-src") or "").strip() or None

        clean_url = href.split("?")[0] if href else f"https://{MARKETPLACES.get(marketplace, MARKETPLACES['EBAY_US'])[0]}/itm/{item_id}"
        comp_purity, is_clean = classify_comp_purity(
            title,
            condition_label,
            query,
            has_price_range=has_price_range,
            best_offer_hidden=best_offer_hidden,
            requested_condition=requested_condition,
        )

        seen_ids.add(item_id)
        items.append({
            "query": query,
            "marketplace": marketplace,
            "currency": default_currency,
            "item_id": item_id,
            "title": title,
            "item_url": clean_url,
            "image_url": image_url,
            "condition_label": condition_label,
            "listing_format": listing_format,
            "sold_date_raw": sold_date_raw,
            "sold_date_iso": sold_date_iso,
            "sold_price": sold_price,
            "shipping_price": shipping_price,
            "total_landed_price": total_landed,
            "final_price_known": not best_offer_hidden,
            "comp_purity": comp_purity,
            "is_clean_comp": is_clean,
            "is_iqr_outlier": False,
            "query_clean_median_price": None,
            "query_sell_through_90d_pct": None,
            "query_liquidity_grade": None,
            "query_recommended_max_buy": None,
            "blocked_by_challenge": False,
            "error": None,
        })

    return items


def parse_active_supply_count(raw_html: str) -> int | None:
    soup = BeautifulSoup(raw_html or "", "lxml")
    heading = soup.select_one(".srp-controls__count-heading")
    if heading:
        span_num = heading.select_one("span.BOLD")
        if span_num:
            raw_n = re.sub(r"[^\d]", "", span_num.get_text(strip=True))
            if raw_n:
                return int(raw_n)
        m = ACTIVE_COUNT_RE.search(heading.get_text(" ", strip=True))
        if m:
            raw_n = re.sub(r"[^\d]", "", m.group(1))
            if raw_n:
                return int(raw_n)
    return None


def _round_money(value: Any) -> float | None:
    """Currency rounding with explicit ROUND_HALF_UP.

    `round(216.475, 2)` is 216.47 in Python (banker's rounding on a binary float), so a half-cent
    money field would disagree with what a human computes from the same numbers.
    """
    if value is None:
        return None
    dec = value if isinstance(value, Decimal) else Decimal(str(value))
    return float(dec.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _percentile(sorted_vals: list[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return _round_money(sorted_vals[0])
    pos = (len(sorted_vals) - 1) * pct
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return _round_money(sorted_vals[lo])
    weight = pos - lo
    return _round_money(sorted_vals[lo] * (1.0 - weight) + sorted_vals[hi] * weight)


def compute_query_valuation(
    items: list[dict[str, Any]],
    *,
    query: str,
    marketplace: str = "EBAY_US",
    active_supply_count: int | None = None,
    fee_rate_pct: float = 13.25,
    target_roi_pct: float = 25.0,
    blocked_by_challenge: bool = False,
    error: str | None = None,
) -> dict[str, Any]:
    _, currency = MARKETPLACES.get(marketplace, MARKETPLACES["EBAY_US"])
    clean_rows = [
        r for r in items if r.get("is_clean_comp") and isinstance(r.get("total_landed_price"), (int, float))
    ]
    clean_prices = sorted(float(r["total_landed_price"]) for r in clean_rows)

    outlier_ids: set[str] = set()
    if len(clean_prices) >= 4:
        q1 = _percentile(clean_prices, 0.25)
        q3 = _percentile(clean_prices, 0.75)
        iqr = max(0.0, q3 - q1)
        low_fence = q1 - 1.5 * iqr
        high_fence = q3 + 1.5 * iqr
        for r in clean_rows:
            p = float(r["total_landed_price"])
            if p < low_fence or p > high_fence:
                r["is_iqr_outlier"] = True
                if r.get("item_id"):
                    outlier_ids.add(str(r["item_id"]))

    inlier_prices = sorted(
        float(r["total_landed_price"]) for r in clean_rows if not r.get("is_iqr_outlier")
    )
    if not inlier_prices:
        inlier_prices = clean_prices

    if inlier_prices:
        p10 = _percentile(inlier_prices, 0.10)
        p25 = _percentile(inlier_prices, 0.25)
        median_val = _round_money(statistics.median(inlier_prices))
        p75 = _percentile(inlier_prices, 0.75)
        p90 = _percentile(inlier_prices, 0.90)
        # Money math in Decimal: float arithmetic loses the half-cent (250 * 0.8675 - 0.40 == 216.47500000000002),
        # and Python's round() would then round it down instead of up.
        fee_dec = Decimal(str(fee_rate_pct)) / 100
        net_payout = _round_money(
            max(Decimal("0.00"), Decimal(str(median_val)) * (1 - fee_dec) - Decimal("0.40"))
        )
        roi_dec = Decimal(str(target_roi_pct)) / 100
        max_buy = _round_money(Decimal(str(net_payout)) / (1 + roi_dec))
    else:
        p10 = p25 = median_val = p75 = p90 = net_payout = max_buy = None

    iso_dates = sorted(r["sold_date_iso"] for r in items if r.get("sold_date_iso"))
    if len(iso_dates) >= 2:
        d_min = dt.date.fromisoformat(iso_dates[0])
        d_max = dt.date.fromisoformat(iso_dates[-1])
        window_days = max(1, min(90, (d_max - d_min).days + 1))
    else:
        window_days = 90

    total_valid_sold = len(clean_rows) if clean_rows else len(items)
    sales_per_day = round(total_valid_sold / window_days, 2) if total_valid_sold > 0 else 0.0
    est_sold_90d = sales_per_day * 90.0 if window_days < 90 and len(items) >= 40 else float(total_valid_sold)

    if active_supply_count is not None and (est_sold_90d + active_supply_count) > 0:
        sell_through_pct = round((est_sold_90d / (est_sold_90d + active_supply_count)) * 100.0, 1)
        if sell_through_pct >= 65.0:
            liquidity_grade = "A_HIGH"
        elif sell_through_pct >= 40.0:
            liquidity_grade = "B_SOLID"
        elif sell_through_pct >= 20.0:
            liquidity_grade = "C_MODERATE"
        else:
            liquidity_grade = "D_SLOW"
    else:
        sell_through_pct = None
        liquidity_grade = "UNKNOWN"

    purity_counts: dict[str, int] = {}
    for r in items:
        tag = str(r.get("comp_purity") or "unknown")
        purity_counts[tag] = purity_counts.get(tag, 0) + 1
        r["query_clean_median_price"] = median_val
        r["query_sell_through_90d_pct"] = sell_through_pct
        r["query_liquidity_grade"] = liquidity_grade
        r["query_recommended_max_buy"] = max_buy

    return {
        "query": query,
        "marketplace": marketplace,
        "currency": currency,
        "total_sold_scraped": len(items),
        "clean_comp_count": len(clean_rows),
        "iqr_outlier_count": len(outlier_ids),
        "purity_breakdown": purity_counts,
        "landed_price_p10": p10,
        "landed_price_p25": p25,
        "landed_price_median": median_val,
        "landed_price_p75": p75,
        "landed_price_p90": p90,
        "active_supply_count": active_supply_count,
        "observed_window_days": window_days,
        "sales_per_day": sales_per_day,
        "sell_through_90d_pct": sell_through_pct,
        "liquidity_grade": liquidity_grade,
        "fee_rate_pct": fee_rate_pct,
        "target_roi_pct": target_roi_pct,
        "est_net_payout_after_fees": net_payout,
        "recommended_max_buy_price": max_buy,
        "blocked_by_challenge": blocked_by_challenge,
        "error": error,
    }


import email.utils
import xml.etree.ElementTree as ET

try:
    from curl_cffi.const import CurlHttpVersion
except Exception:
    CurlHttpVersion = None  # type: ignore[assignment]

_BASE_IS_INTERSTITIAL = is_interstitial_response


def is_signin_redirect(url: str, raw_html: str = "") -> bool:
    u_low = (url or "").lower()
    if "signin.ebay." in u_low or "/ws/ebayisapi.dll?signin" in u_low:
        return True
    head_low = (raw_html or "")[:8000].lower()
    if "<title>sign in or register | ebay</title>" in head_low:
        return True
    return False


def is_interstitial_response(url: str, status: int, raw_html: str) -> bool:
    if is_signin_redirect(url, raw_html):
        return True
    return _BASE_IS_INTERSTITIAL(url, status, raw_html)


def _is_ebay_host(hostname: str) -> bool:
    h = (hostname or "").lower().strip(".")
    return h == "ebay.com" or h.endswith(".ebay.com") or ".ebay." in h or h.startswith("ebay.")


def build_mobile_search_url(desktop_url: str) -> str:
    sp = urllib.parse.urlsplit(desktop_url)
    host = (sp.netloc or "www.ebay.com").lower()
    if host.startswith("www."):
        m_host = "m." + host[4:]
    elif not host.startswith("m."):
        m_host = "m." + host
    else:
        m_host = host
    return urllib.parse.urlunsplit((sp.scheme or "https", m_host, sp.path or "/sch/i.html", sp.query, ""))


def build_rss_search_url(desktop_url: str) -> str:
    sp = urllib.parse.urlsplit(desktop_url)
    params = dict(urllib.parse.parse_qsl(sp.query, keep_blank_values=True))
    params["_rss"] = "1"
    return urllib.parse.urlunsplit((sp.scheme or "https", sp.netloc, sp.path or "/sch/i.html", urllib.parse.urlencode(params), ""))


def parse_sold_rss_xml(
    raw_xml: str,
    *,
    query: str,
    marketplace: str = "EBAY_US",
    requested_condition: str = "ANY",
) -> list[dict[str, Any]]:
    """Parse eBay Search RSS XML items when _rss=1 returns valid <rss><channel><item> entries."""
    head = (raw_xml or "").lstrip()[:1000].lower()
    if "<rss" not in head and "<channel" not in head:
        return []
    try:
        root = ET.fromstring((raw_xml or "").strip())
    except ET.ParseError:
        return []

    _, default_currency = MARKETPLACES.get(marketplace, MARKETPLACES["EBAY_US"])
    items: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    for node in root.findall(".//item"):
        link = (node.findtext("link") or "").strip()
        id_match = ITEM_ID_RE.search(link)
        if not id_match:
            guid_txt = (node.findtext("guid") or "").strip()
            id_match = ITEM_ID_RE.search(guid_txt)
        item_id = id_match.group(1) if id_match else ""
        if not item_id or item_id == "123456" or item_id in seen_ids:
            continue

        title = _clean_card_title(node.findtext("title") or "")
        if not title or title.lower() == "shop on ebay":
            continue

        desc_html = node.findtext("description") or ""
        desc_soup = BeautifulSoup(desc_html, "lxml") if desc_html else None
        desc_text = desc_soup.get_text(" ", strip=True) if desc_soup else ""

        sold_price: float | None = None
        has_range = False
        for child in node:
            tag_low = child.tag.lower()
            if tag_low.endswith("currentprice") or tag_low.endswith("buyitnowprice") or tag_low.endswith("price"):
                sold_price, has_range = parse_money_amount(child.text or "")
                if sold_price is not None:
                    break
        if sold_price is None and desc_text:
            sold_price, has_range = parse_money_amount(desc_text)
        if sold_price is None:
            continue

        shipping_price = 0.0
        if desc_text:
            if any(fm in desc_text.lower() for fm in FREE_SHIP_MARKERS):
                shipping_price = 0.0
            else:
                ship_m = re.search(r"\+\s*([$£€]|EUR|GBP|USD|C\$|A\$)?\s*([\d.,]+)\s*(?:shipping|versand|livraison)", desc_text, re.IGNORECASE)
                if ship_m:
                    sp_val, _ = parse_money_amount(ship_m.group(0))
                    if sp_val is not None:
                        shipping_price = sp_val

        pub_raw = (node.findtext("pubDate") or "").strip()
        sold_date_raw: str | None = pub_raw or None
        sold_date_iso: str | None = None
        if pub_raw:
            try:
                sold_date_iso = email.utils.parsedate_to_datetime(pub_raw).date().isoformat()
            except Exception:
                _, sold_date_iso = parse_sold_date(pub_raw)

        img_url = None
        if desc_soup:
            img_el = desc_soup.select_one("img")
            if img_el and img_el.get("src"):
                img_url = img_el.get("src", "").strip() or None

        total_landed = _round_money(sold_price + shipping_price) if "_round_money" in globals() else round(sold_price + shipping_price, 2)
        comp_purity, is_clean = classify_comp_purity(
            title,
            None,
            query,
            has_price_range=has_range,
            best_offer_hidden=False,
            requested_condition=requested_condition,
        )
        seen_ids.add(item_id)
        items.append({
            "query": query,
            "marketplace": marketplace,
            "currency": default_currency,
            "item_id": item_id,
            "title": title,
            "item_url": link.split("?")[0] if link else f"https://{MARKETPLACES.get(marketplace, MARKETPLACES['EBAY_US'])[0]}/itm/{item_id}",
            "image_url": img_url,
            "condition_label": None,
            "listing_format": "BUY_IT_NOW",
            "sold_date_raw": sold_date_raw,
            "sold_date_iso": sold_date_iso,
            "sold_price": sold_price,
            "shipping_price": shipping_price,
            "total_landed_price": total_landed,
            "final_price_known": True,
            "comp_purity": comp_purity,
            "is_clean_comp": is_clean,
            "is_iqr_outlier": False,
            "query_clean_median_price": None,
            "query_sell_through_90d_pct": None,
            "query_liquidity_grade": None,
            "query_recommended_max_buy": None,
            "blocked_by_challenge": False,
            "error": None,
        })
    return items


class EbayHttpTransport:
    """Persisted per-host HTTP session with homepage cookie warm-up and multi-profile rotation."""

    # Chrome-family first: measured 2026-12-01 (TESTLOG Session 20), residential with max_profiles=2
    # only ever tried the two Firefox specs and still got the Akamai 403. The order decides which
    # profiles a bandwidth-capped residential run actually reaches, so Chrome must lead.
    PROFILE_SPECS: tuple[tuple[str, bool], ...] = (
        ("chrome131", False),
        ("chrome", False),
        ("safari", False),
        ("safari_ios", False),
        ("edge101", False),
        ("firefox", False),
        ("firefox135", False),
        ("firefox", True),
    )

    def __init__(
        self,
        *,
        timeout_secs: float = 20.0,
        proxy_url: str | None = None,
        session_cookie: str | None = None,
        warm_origin: bool = True,
        max_profiles: int | None = None,
    ) -> None:
        self.timeout_secs = timeout_secs
        self.proxy_url = proxy_url
        self._session_cookie = (session_cookie or "").strip() or None
        self.warm_origin = warm_origin
        self.max_profiles = max_profiles
        self._sessions: dict[tuple[str, str, bool], Any] = {}
        self._warmed: set[tuple[str, str, bool]] = set()
        self._winning_spec: dict[str, tuple[str, bool]] = {}

    async def close(self) -> None:
        for sess in list(self._sessions.values()):
            try:
                await sess.close()
            except Exception:
                pass
        self._sessions.clear()
        self._warmed.clear()

    def _get_or_create_session(self, host: str, profile: str, http1_only: bool) -> Any:
        key = (host, profile, http1_only)
        sess = self._sessions.get(key)
        if sess is None:
            kwargs: dict[str, Any] = {
                "impersonate": profile,
                "timeout": min(self.timeout_secs, 15.0),
            }
            if self.proxy_url:
                kwargs["proxies"] = {"http": self.proxy_url, "https": self.proxy_url}
            if http1_only and CurlHttpVersion is not None:
                kwargs["http_version"] = CurlHttpVersion.V1_1
            sess = AsyncSession(**kwargs)
            self._sessions[key] = sess
        return sess

    async def _warm_host_if_needed(self, sess: Any, scheme: str, host: str, key: tuple[str, str, bool]) -> None:
        if key in self._warmed:
            return
        self._warmed.add(key)
        if not self.warm_origin or not _is_ebay_host(host):
            return
        origin_url = f"{scheme or 'https'}://{host}/"
        req_headers: dict[str, str] = {}
        if self._session_cookie:
            req_headers["Cookie"] = self._session_cookie
        try:
            await sess.get(origin_url, headers=req_headers or None, allow_redirects=True, timeout=min(8.0, self.timeout_secs * 0.4))
        except Exception:
            pass

    async def fetch_page(self, url: str, *, preferred_specs: tuple[tuple[str, bool], ...] | None = None) -> PageFetchResult:
        sp = urllib.parse.urlsplit(url)
        scheme = sp.scheme or "https"
        host = (sp.netloc or "www.ebay.com").lower()
        is_ebay = _is_ebay_host(host)

        specs = list(preferred_specs or self.PROFILE_SPECS)
        if host in self._winning_spec and self._winning_spec[host] in specs:
            winner = self._winning_spec[host]
            specs.remove(winner)
            specs.insert(0, winner)
        if not is_ebay:
            specs = specs[:1]
        elif self.max_profiles is not None and self.max_profiles > 0:
            specs = specs[: self.max_profiles]

        signin_fallback: PageFetchResult | None = None
        last_res: PageFetchResult | None = None
        last_err: str | None = None

        for profile, http1_only in specs:
            if http1_only and CurlHttpVersion is None:
                continue
            key = (host, profile, http1_only)
            try:
                sess = self._get_or_create_session(host, profile, http1_only)
            except Exception as exc:
                last_err = f"{profile}:{type(exc).__name__}"
                continue

            try:
                await self._warm_host_if_needed(sess, scheme, host, key)
                req_headers: dict[str, str] = {}
                if is_ebay:
                    req_headers["Referer"] = f"{scheme}://{host}/"
                    if self._session_cookie:
                        req_headers["Cookie"] = self._session_cookie

                resp = await sess.get(
                    url,
                    headers=req_headers or None,
                    allow_redirects=True,
                    timeout=min(self.timeout_secs, 15.0),
                )
                body = resp.text or ""
                final_url = str(resp.url or url)
                signin_hit = is_signin_redirect(final_url, body)
                inter = is_interstitial_response(final_url, resp.status_code, body)
                tag = f"{profile}{'_h1' if http1_only else ''}"
                err_tag = "signin_wall_redirect" if signin_hit else (f"blocked_{tag}" if inter else None)
                cand = PageFetchResult(
                    url=final_url,
                    status=resp.status_code,
                    body=body,
                    interstitial=inter,
                    error=err_tag,
                )
                if signin_hit and signin_fallback is None:
                    signin_fallback = cand
                last_res = cand
                if not inter and 200 <= resp.status_code < 400 and body:
                    self._winning_spec[host] = (profile, http1_only)
                    return cand
            except Exception as exc:
                last_err = f"{profile}:{type(exc).__name__}: {exc}"
                continue

        if signin_fallback is not None:
            return signin_fallback
        if last_res is not None:
            return last_res
        return PageFetchResult(url=url, status=0, body="", interstitial=False, error=last_err or "request_failed")


def chrome_user_agent(browser_version: str) -> str:
    """Return a Windows UA string matching the major version of the browser that actually launched.

    Akamai reads `navigator.userAgentData` (client hints) next to the UA string, so hard-coding
    `Chrome/131` while Chromium reports `153.x` is a self-contradiction the sensor can score.
    """
    match = re.search(r"\d+", str(browser_version or ""))
    major = match.group(0) if match else "131"
    return (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
        f"Chrome/{major}.0.0.0 Safari/537.36"
    )


class EbayBrowserTransport:
    """Single-attempt headless transport with static-media blocking for bandwidth control.

    Measured 2026-12-02 (TESTLOG Session 21): Playwright's default `headless=True` launches the
    **chromium headless shell**, and eBay's /sch/ sensor rejects it with the same 403 page as raw HTTP.
    Launching branded Chrome instead (`channel="chrome"`) changed the failure mode from 403 to a real
    signin soft-gate, so branded Chrome is tried first and the shell is only a fallback.
    """

    is_browser: bool = True
    BLOCKED_RESOURCE_TYPES = frozenset({"image", "media", "font"})
    RESULT_READY_SELECTOR = "ul.srp-results, div.srp-river-results, li.s-item, div.s-card, #signin-form"
    # "chrome" = branded Google Chrome (needs `playwright install chrome` in the image), None = bundled chromium.
    CHANNEL_CANDIDATES = ("chrome", None)

    def __init__(
        self,
        *,
        timeout_secs: float = 25.0,
        proxy_url: str | None = None,
        session_cookie: str | None = None,
        warm_origin: bool = True,
    ) -> None:
        from .proxy_input import format_browser_proxy

        self.timeout_secs = timeout_secs
        self.proxy_url = proxy_url
        self._pw_proxy = format_browser_proxy(proxy_url)
        self._session_cookie = (session_cookie or "").strip() or None
        self.warm_origin = warm_origin
        self.launch_channel: str | None = None
        self.browser_version: str = ""
        self._diag: dict[str, Any] = {"responses": [], "failures": [], "aborted": 0}
        self._pw: Any = None
        self._browser: Any = None
        self._context: Any = None
        self._page: Any = None
        self._warmed_hosts: set[str] = set()

    async def _launch(self) -> Any:
        """Launch branded Chrome when present, else the bundled chromium; record what actually started."""
        last_exc: Exception | None = None
        for channel in self.CHANNEL_CANDIDATES:
            launch_kwargs: dict[str, Any] = {
                "headless": True,
                "args": [
                    "--no-sandbox",
                    "--disable-dev-shm-usage",
                    "--disable-blink-features=AutomationControlled",
                ],
            }
            if channel:
                launch_kwargs["channel"] = channel
            if self._pw_proxy:
                launch_kwargs["proxy"] = self._pw_proxy
            try:
                browser = await self._pw.chromium.launch(**launch_kwargs)
            except Exception as exc:  # channel missing from the image -> try the next candidate
                last_exc = exc
                continue
            self.launch_channel = channel
            self.browser_version = browser.version
            return browser
        raise RuntimeError(f"no usable chromium channel (tried {list(self.CHANNEL_CANDIDATES)}): {last_exc}")

    async def _ensure_page(self, target_host: str) -> Any:
        if self._page is not None:
            return self._page
        from playwright.async_api import async_playwright

        self._pw = await async_playwright().start()
        self._browser = await self._launch()
        self._context = await self._browser.new_context(
            viewport={"width": 1366, "height": 768},
            locale="en-US",
            timezone_id="America/New_York",
            user_agent=chrome_user_agent(self.browser_version),
        )
        await self._context.add_init_script(
            "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
        )
        if self._session_cookie and _is_ebay_host(target_host):
            cookie_domain = "." + target_host.removeprefix("www.").removeprefix("m.")
            parsed_cookies = []
            for part in self._session_cookie.split(";"):
                if "=" in part:
                    k, _, v = part.strip().partition("=")
                    if k and v:
                        parsed_cookies.append({"name": k.strip(), "value": v.strip(), "domain": cookie_domain, "path": "/"})
            if parsed_cookies:
                try:
                    await self._context.add_cookies(parsed_cookies)
                except Exception:
                    pass

        self._page = await self._context.new_page()
        self._attach_diagnostics(self._page)

        async def _route_filter(route: Any) -> None:
            if route.request.resource_type in self.BLOCKED_RESOURCE_TYPES:
                self._diag["aborted"] += 1
                await route.abort()
            else:
                await route.continue_()

        await self._page.route("**/*", _route_filter)
        return self._page

    async def close(self) -> None:
        for obj, method in (
            (self._page, "close"),
            (self._context, "close"),
            (self._browser, "close"),
            (self._pw, "stop"),
        ):
            if obj is not None:
                try:
                    await getattr(obj, method)()
                except Exception:
                    pass
        self._page = self._context = self._browser = self._pw = None
        self._warmed_hosts.clear()

    async def _drop_page(self) -> None:
        """Close only the page. An aborted navigation poisons it, and the next goto would report
        'interrupted by another navigation' instead of the real upstream answer."""
        if self._page is not None:
            try:
                await self._page.close()
            except Exception:
                pass
        self._page = None
        self._diag = {"responses": [], "failures": [], "aborted": 0}

    def _attach_diagnostics(self, page: Any) -> None:
        """Record every response and failed request the browser sees.

        Without this, a navigation that dies is only reported as `chrome-error://chromewebdata/`, which
        cannot be told apart from a proxy reset, an eBay reset or a blocked subresource.
        """
        self._diag: dict[str, Any] = {"responses": [], "failures": [], "aborted": 0}

        def _on_response(resp: Any) -> None:
            try:
                self._diag["responses"].append([resp.status, (resp.url or "")[:110]])
            except Exception:
                pass

        def _on_request_failed(request: Any) -> None:
            try:
                failure = request.failure
                self._diag["failures"].append(
                    f"{request.resource_type}:{failure or '?'}:{(request.url or '')[:90]}"
                )
            except Exception:
                pass

        page.on("response", _on_response)
        page.on("requestfailed", _on_request_failed)

    def _diag_tail(self, limit: int = 8) -> str:
        responses = self._diag.get("responses", [])[-limit:]
        failures = self._diag.get("failures", [])[-limit:]
        return (f"responses={responses} failures={failures} aborted_static={self._diag.get('aborted')}")

    async def fetch_page(self, url: str, *, preferred_specs: Any = None) -> PageFetchResult:
        """One navigation per page. A network-level navigation failure (not an HTTP answer) gets exactly
        one re-attempt on a fresh page, because Playwright reports aborted navigations as
        `chrome-error://chromewebdata/` and then poisons the page for all later requests.
        """
        first = await self._fetch_once(url)
        if first.status == 0 and (first.error or "").startswith("browser:"):
            await self._drop_page()
            second = await self._fetch_once(url)
            second.error = (second.error or "") if second.status == 0 else second.error
            return second if second.status != 0 or not second.interstitial else first
        return first

    async def _fetch_once(self, url: str) -> PageFetchResult:
        sp = urllib.parse.urlsplit(url)
        scheme = sp.scheme or "https"
        host = (sp.netloc or "www.ebay.com").lower()
        nav_timeout_ms = int(min(max(self.timeout_secs, 8.0), 35.0) * 1000)

        try:
            page = await self._ensure_page(host)
            if self.warm_origin and _is_ebay_host(host) and host not in self._warmed_hosts:
                self._warmed_hosts.add(host)
                try:
                    await page.goto(f"{scheme}://{host}/", wait_until="domcontentloaded", timeout=min(15000, nav_timeout_ms))
                    await page.wait_for_timeout(900)
                except Exception:
                    pass

            resp = await page.goto(url, wait_until="domcontentloaded", timeout=nav_timeout_ms)
            status = resp.status if resp is not None else 200

            if _is_ebay_host(host):
                try:
                    await page.wait_for_selector(self.RESULT_READY_SELECTOR, timeout=6000)
                except Exception:
                    await page.wait_for_timeout(1200)

            body = await page.content()
            final_url = page.url or url

            # If Akamai served the 403 sensor stub on first navigation, give the sensor beacon 1 reload.
            if _is_ebay_host(host) and status == 403 and "error page" in body[:4000].lower():
                await page.wait_for_timeout(1500)
                resp2 = await page.reload(wait_until="domcontentloaded", timeout=min(15000, nav_timeout_ms))
                if resp2 is not None:
                    status = resp2.status
                try:
                    await page.wait_for_selector(self.RESULT_READY_SELECTOR, timeout=5000)
                except Exception:
                    pass
                body = await page.content()
                final_url = page.url or url

            if not _is_ebay_host(host) and "<pre>" in body[:256].lower():
                pre_soup = BeautifulSoup(body, "lxml")
                pre_el = pre_soup.select_one("pre")
                if pre_el:
                    body = pre_el.get_text()

            signin_hit = is_signin_redirect(final_url, body)
            inter = is_interstitial_response(final_url, status, body)
            channel_tag = "chrome" if self.launch_channel == "chrome" else "chromium"
            err_tag = "signin_wall_redirect" if signin_hit else (
                f"blocked_browser_{channel_tag}" if inter else None
            )
            return PageFetchResult(
                url=final_url,
                status=status,
                body=body,
                interstitial=inter,
                error=err_tag,
            )
        except Exception as exc:
            return PageFetchResult(
                url=url,
                status=0,
                body="",
                interstitial=False,
                error=f"browser:{type(exc).__name__}: {exc} | {self._diag_tail()}",
            )


async def evaluate_ebay_query(
    query_or_url: str,
    transport: EbayHttpTransport | EbayBrowserTransport,
    *,
    is_direct_url: bool = False,
    marketplace: str = "EBAY_US",
    condition: str = "ANY",
    max_sold_items: int = 60,
    fee_rate_pct: float = 13.25,
    target_roi_pct: float = 25.0,
    raw_html_sink: list[dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    label = query_or_url.strip()
    if is_direct_url:
        sp = urllib.parse.urlsplit(label)
        q_params = dict(urllib.parse.parse_qsl(sp.query))
        if q_params.get("_nkw"):
            label = q_params["_nkw"]

    per_page = 60 if max_sold_items <= 60 else (120 if max_sold_items <= 120 else 240)
    sold_p1_url = build_search_url(
        query_or_url,
        marketplace=marketplace,
        condition=condition,
        sold=True,
        page=1,
        items_per_page=per_page,
        is_direct_url=is_direct_url,
    )
    active_url = build_search_url(
        query_or_url,
        marketplace=marketplace,
        condition=condition,
        sold=False,
        page=1,
        items_per_page=60,
        is_direct_url=is_direct_url,
    )

    def _record_raw(stage: str, requested_url: str, res: PageFetchResult) -> None:
        if raw_html_sink is not None:
            raw_html_sink.append({
                "stage": stage,
                "requested_url": requested_url,
                "url": res.url,
                "status": res.status,
                "interstitial": res.interstitial,
                "error": res.error,
                "html": (res.body or "")[:400_000],
            })

    sold_res = await transport.fetch_page(sold_p1_url)
    _record_raw("sold_p1", sold_p1_url, sold_res)

    used_rss = False
    active_sold_base_url = sold_p1_url

    is_browser_mode = bool(getattr(transport, "is_browser", False))
    if not is_browser_mode and (sold_res.interstitial or sold_res.error or sold_res.status >= 400) and _is_ebay_host(urllib.parse.urlsplit(sold_p1_url).hostname or ""):
        mobile_url = build_mobile_search_url(sold_p1_url)
        if mobile_url != sold_p1_url:
            mob_res = await transport.fetch_page(
                mobile_url,
                preferred_specs=(("safari_ios", False), ("firefox", False), ("chrome", False)),
            )
            _record_raw("sold_p1_mobile", mobile_url, mob_res)
            if not mob_res.interstitial and 200 <= mob_res.status < 400 and mob_res.body:
                sold_res = mob_res
                active_sold_base_url = mobile_url

        if sold_res.interstitial or sold_res.error or sold_res.status >= 400:
            rss_url = build_rss_search_url(sold_p1_url)
            rss_res = await transport.fetch_page(rss_url)
            _record_raw("sold_p1_rss", rss_url, rss_res)
            if not rss_res.interstitial and 200 <= rss_res.status < 400 and rss_res.body:
                rss_rows = parse_sold_rss_xml(
                    rss_res.body,
                    query=label,
                    marketplace=marketplace,
                    requested_condition=condition,
                )
                if rss_rows:
                    sold_res = rss_res
                    used_rss = True

    active_res = await transport.fetch_page(active_url)
    _record_raw("active_p1", active_url, active_res)

    if sold_res.interstitial:
        block_reason = "signin_wall_redirect" if sold_res.error == "signin_wall_redirect" else "blocked_by_challenge"
        summary = compute_query_valuation(
            [],
            query=label,
            marketplace=marketplace,
            fee_rate_pct=fee_rate_pct,
            target_roi_pct=target_roi_pct,
            blocked_by_challenge=True,
            error=block_reason,
        )
        return [], summary

    if sold_res.error or sold_res.status >= 400 or not sold_res.body:
        err_msg = sold_res.error or f"http_{sold_res.status}"
        summary = compute_query_valuation(
            [],
            query=label,
            marketplace=marketplace,
            fee_rate_pct=fee_rate_pct,
            target_roi_pct=target_roi_pct,
            blocked_by_challenge=False,
            error=err_msg,
        )
        return [], summary

    if used_rss:
        collected = parse_sold_rss_xml(
            sold_res.body,
            query=label,
            marketplace=marketplace,
            requested_condition=condition,
        )
    else:
        collected = parse_sold_listings_html(
            sold_res.body,
            query=label,
            marketplace=marketplace,
            requested_condition=condition,
        )

    page_num = 2
    while not used_rss and len(collected) < max_sold_items and len(collected) >= 40 and page_num <= 3:
        next_url = build_search_url(
            active_sold_base_url if is_direct_url or active_sold_base_url != sold_p1_url else query_or_url,
            marketplace=marketplace,
            condition=condition,
            sold=True,
            page=page_num,
            items_per_page=per_page,
            is_direct_url=(is_direct_url or active_sold_base_url != sold_p1_url),
        )
        next_res = await transport.fetch_page(next_url)
        if next_res.interstitial or next_res.error or not next_res.body:
            break
        more = parse_sold_listings_html(
            next_res.body,
            query=label,
            marketplace=marketplace,
            requested_condition=condition,
        )
        existing_ids = {r["item_id"] for r in collected}
        new_rows = [r for r in more if r["item_id"] not in existing_ids]
        if not new_rows:
            break
        collected.extend(new_rows)
        page_num += 1

    collected = collected[:max_sold_items]
    active_count = None
    if not active_res.interstitial and not active_res.error and active_res.body:
        active_count = parse_active_supply_count(active_res.body)

    summary = compute_query_valuation(
        collected,
        query=label,
        marketplace=marketplace,
        active_supply_count=active_count,
        fee_rate_pct=fee_rate_pct,
        target_roi_pct=target_roi_pct,
    )
    return collected, summary
