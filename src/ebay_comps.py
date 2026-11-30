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


class EbayHttpTransport:
    """Async HTTP session with standard browser TLS profiles and optional proxy support."""

    PROFILES = ("chrome124", "safari17_0")

    def __init__(self, *, timeout_secs: float = 20.0, proxy_url: str | None = None) -> None:
        self.timeout_secs = timeout_secs
        self.proxy_url = proxy_url

    async def fetch_page(self, url: str) -> PageFetchResult:
        headers = {
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        }
        last_err: str | None = None
        for idx, profile in enumerate(self.PROFILES):
            try:
                async with AsyncSession(impersonate=profile, timeout=self.timeout_secs) as session:
                    resp = await session.get(
                        url,
                        headers=headers,
                        proxies={"http": self.proxy_url, "https": self.proxy_url} if self.proxy_url else None,
                        allow_redirects=True,
                    )
                    body = resp.text or ""
                    final_url = str(resp.url or url)
                    inter = is_interstitial_response(final_url, resp.status_code, body)
                    if inter and idx == 0:
                        continue
                    return PageFetchResult(
                        url=final_url,
                        status=resp.status_code,
                        body=body,
                        interstitial=inter,
                    )
            except Exception as exc:
                last_err = f"{type(exc).__name__}: {exc}"
        return PageFetchResult(url=url, status=0, body="", interstitial=False, error=last_err or "request_failed")


async def evaluate_ebay_query(
    query_or_url: str,
    transport: EbayHttpTransport,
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

    sold_res, active_res = await asyncio.gather(
        transport.fetch_page(sold_p1_url),
        transport.fetch_page(active_url),
    )

    if raw_html_sink is not None:
        for stage, res in (("sold_p1", sold_res), ("active_p1", active_res)):
            raw_html_sink.append({
                "stage": stage,
                "url": res.url,
                "status": res.status,
                "interstitial": res.interstitial,
                "error": res.error,
                "html": (res.body or "")[:400_000],
            })

    if sold_res.interstitial:
        summary = compute_query_valuation(
            [],
            query=label,
            marketplace=marketplace,
            fee_rate_pct=fee_rate_pct,
            target_roi_pct=target_roi_pct,
            blocked_by_challenge=True,
            error="blocked_by_challenge",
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

    collected = parse_sold_listings_html(
        sold_res.body,
        query=label,
        marketplace=marketplace,
        requested_condition=condition,
    )

    page_num = 2
    while len(collected) < max_sold_items and len(collected) >= 40 and page_num <= 3:
        next_url = build_search_url(
            query_or_url,
            marketplace=marketplace,
            condition=condition,
            sold=True,
            page=page_num,
            items_per_page=per_page,
            is_direct_url=is_direct_url,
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
