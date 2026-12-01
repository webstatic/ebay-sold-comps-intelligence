"""Proxy and transport input helpers kept free of external SDK imports for offline testing."""

from __future__ import annotations

import urllib.parse
from typing import Any

OFFICIAL_GROUPS_KEY = "apifyProxyGroups"
OFFICIAL_COUNTRY_KEY = "apifyProxyCountry"


def normalize_proxy_input(raw_proxy: Any) -> tuple[dict[str, Any] | None, bool]:
    """Normalize proxy configuration keys into standard Apify editor fields."""
    if not isinstance(raw_proxy, dict):
        return None, False
    norm = dict(raw_proxy)
    if OFFICIAL_GROUPS_KEY not in norm:
        for alias in ("groups", "proxyGroups"):
            val = norm.get(alias)
            if isinstance(val, list) and val:
                norm[OFFICIAL_GROUPS_KEY] = [str(g) for g in val if g]
                break
        else:
            tier = norm.get("proxyTier") or norm.get("tier")
            if isinstance(tier, str) and tier.upper() == "RESIDENTIAL":
                norm[OFFICIAL_GROUPS_KEY] = ["RESIDENTIAL"]

    if OFFICIAL_COUNTRY_KEY not in norm:
        for c_alias in ("countryCode", "country_code", "country"):
            c_val = norm.get(c_alias)
            if isinstance(c_val, str) and c_val.strip():
                norm[OFFICIAL_COUNTRY_KEY] = c_val.strip().upper()
                break
        else:
            c_list = norm.get("proxyCountries")
            if isinstance(c_list, list) and c_list and isinstance(c_list[0], str):
                norm[OFFICIAL_COUNTRY_KEY] = c_list[0].strip().upper()

    groups_upper = [str(g).upper() for g in (norm.get(OFFICIAL_GROUPS_KEY) or [])]
    return norm, "RESIDENTIAL" in groups_upper


def resolve_profile_cap(raw_value: Any, is_residential: bool) -> int | None:
    """Clamp maxFetchProfiles; defaults to 2 on residential routing and None otherwise."""
    cap: int | None = None
    if raw_value not in (None, ""):
        try:
            cap = max(1, min(8, int(raw_value)))
        except (TypeError, ValueError):
            cap = None
    if cap is None:
        cap = 2 if is_residential else None
    return cap


def resolve_fetch_engine(raw_value: Any) -> str:
    """Resolve fetchEngine input to 'http' (default) or 'browser'."""
    if isinstance(raw_value, str) and raw_value.strip().lower() == "browser":
        return "browser"
    return "http"


def format_browser_proxy(endpoint_url: str | None) -> dict[str, str] | None:
    """Format a proxy URL into Playwright's separate server and auth fields."""
    if not endpoint_url or not isinstance(endpoint_url, str):
        return None
    sp = urllib.parse.urlsplit(endpoint_url.strip())
    if not sp.hostname:
        return None
    port_suffix = f":{sp.port}" if sp.port else ""
    cfg: dict[str, str] = {"server": f"{sp.scheme or 'http'}://{sp.hostname}{port_suffix}"}
    if sp.username:
        cfg["username"] = urllib.parse.unquote(sp.username)
    if sp.password:
        cfg["password"] = urllib.parse.unquote(sp.password)
    return cfg
