r"""Apify Pay-Per-Event entrypoint for ebay-sold-comps-intelligence."""

from __future__ import annotations

import asyncio
import time
import uuid
from typing import Any

from apify import Actor

from . import ACTOR_VERSION
from .ebay_comps import (
    CONDITION_CODES,
    MARKETPLACES,
    EbayBrowserTransport,
    EbayHttpTransport,
    evaluate_ebay_query,
)
from .proxy_input import normalize_proxy_input, resolve_fetch_engine, resolve_profile_cap

PPE_EVENT_NAME = "sold-comp-item"


def _extract_targets(actor_input: dict[str, Any]) -> list[tuple[str, bool]]:
    targets: list[tuple[str, bool]] = []
    seen: set[str] = set()

    for q in actor_input.get("queries") or []:
        if isinstance(q, str) and q.strip():
            norm = q.strip()
            key = f"q:{norm.lower()}"
            if key not in seen:
                seen.add(key)
                targets.append((norm, norm.startswith(("http://", "https://"))))

    for entry in actor_input.get("searchUrls") or []:
        url_val = entry.get("url") if isinstance(entry, dict) else (entry if isinstance(entry, str) else "")
        if isinstance(url_val, str) and url_val.strip():
            norm_u = url_val.strip()
            key = f"u:{norm_u}"
            if key not in seen:
                seen.add(key)
                targets.append((norm_u, True))

    return targets


async def main() -> None:
    async with Actor:
        t0 = time.perf_counter()
        actor_input: dict[str, Any] = await Actor.get_input() or {}

        marketplace = str(actor_input.get("marketplace") or "EBAY_US").upper()
        if marketplace not in MARKETPLACES:
            marketplace = "EBAY_US"

        condition = str(actor_input.get("condition") or "ANY").upper()
        if condition not in CONDITION_CODES:
            condition = "ANY"

        max_sold_items = max(10, min(240, int(actor_input.get("maxSoldItemsPerQuery") or 60)))
        only_clean_comps = bool(actor_input.get("onlyCleanComps", False))
        fee_rate_pct = max(0.0, min(50.0, float(actor_input.get("feeRatePct", 13.25))))
        target_roi_pct = max(0.0, min(200.0, float(actor_input.get("targetRoiPct", 25.0))))
        fetch_engine = resolve_fetch_engine(actor_input.get("fetchEngine"))
        default_conc = 2 if fetch_engine == "browser" else 4
        max_concurrency = max(1, min(20, int(actor_input.get("maxConcurrency") or default_conc)))
        timeout_secs = float(max(5, min(45, int(actor_input.get("timeoutSecs") or 25))))
        debug_raw_html = bool(actor_input.get("debugSaveRawHtml", False))
        session_cookie = str(actor_input.get("sessionCookie") or "").strip() or None
        max_profiles_input = actor_input.get("maxFetchProfiles")

        targets = _extract_targets(actor_input)
        if not targets:
            Actor.log.warning("No queries or searchUrls supplied; exiting cleanly with 0 billed events.")
            await Actor.set_value("VALUATION_SUMMARIES", [])
            await Actor.set_value("SUMMARY", {
                "actor_version": ACTOR_VERSION,
                "fetch_engine": fetch_engine,
                "queries_total": 0,
                "items_pushed": 0,
                "charged_events": 0,
                "blocked_queries": 0,
                "elapsed_secs": round(time.perf_counter() - t0, 3),
            })
            return

        proxy_cfg = None
        norm_proxy, is_residential = normalize_proxy_input(actor_input.get("proxyConfiguration"))
        if norm_proxy and (norm_proxy.get("useApifyProxy") or norm_proxy.get("proxyUrls")):
            try:
                proxy_cfg = await Actor.create_proxy_configuration(actor_proxy_input=norm_proxy)
            except Exception as exc:
                Actor.log.warning(f"Proxy configuration unavailable ({exc}); falling back to direct connection.")

        profile_cap = resolve_profile_cap(max_profiles_input, is_residential)

        Actor.log.info(
            f"ebay-sold-comps-intelligence v{ACTOR_VERSION} | engine={fetch_engine} targets={len(targets)} "
            f"marketplace={marketplace} condition={condition} maxSold={max_sold_items} "
            f"onlyClean={only_clean_comps} residential={is_residential} profileCap={profile_cap} "
            f"hasCookie={bool(session_cookie)}"
        )

        sem = asyncio.Semaphore(max_concurrency)
        browser_launches: list[str] = []

        async def _worker(target_str: str, is_url: bool) -> tuple[list[dict[str, Any]], dict[str, Any], list[dict[str, Any]]]:
            async with sem:
                sticky_sid = f"mycelia_{uuid.uuid4().hex[:12]}"
                p_url = await proxy_cfg.new_url(session_id=sticky_sid) if proxy_cfg is not None else None
                transport: EbayHttpTransport | EbayBrowserTransport
                if fetch_engine == "browser":
                    transport = EbayBrowserTransport(
                        timeout_secs=timeout_secs,
                        proxy_url=p_url,
                        session_cookie=session_cookie,
                    )
                else:
                    transport = EbayHttpTransport(
                        timeout_secs=timeout_secs,
                        proxy_url=p_url,
                        session_cookie=session_cookie,
                        max_profiles=profile_cap,
                    )
                sink: list[dict[str, Any]] = []
                try:
                    rows, val_summary = await evaluate_ebay_query(
                        target_str,
                        transport,
                        is_direct_url=is_url,
                        marketplace=marketplace,
                        condition=condition,
                        max_sold_items=max_sold_items,
                        fee_rate_pct=fee_rate_pct,
                        target_roi_pct=target_roi_pct,
                        raw_html_sink=sink if debug_raw_html else None,
                    )
                    return rows, val_summary, sink
                finally:
                    if getattr(transport, "is_browser", False):
                        browser_launches.append(f"{transport.launch_channel}@{transport.browser_version}")
                    await transport.close()

        results = await asyncio.gather(*(_worker(t_str, is_u) for t_str, is_u in targets))
        if browser_launches:
            Actor.log.info(f"browser engine actually launched: {', '.join(sorted(set(browser_launches)))}")

        valuation_summaries: list[dict[str, Any]] = []
        items_pushed = 0
        charged_events = 0
        blocked_queries = 0
        charge_limit_hit = False

        for query_idx, (rows, val_summary, sink) in enumerate(results):
            for snap_idx, snap in enumerate(sink):
                await Actor.set_value(f"RAW_HTML_{query_idx:02d}_{snap_idx}_{snap['stage']}", {
                    "fetch_engine": fetch_engine,
                    "requested_url": snap.get("requested_url"),
                    "url": snap["url"],
                    "status": snap["status"],
                    "interstitial": snap["interstitial"],
                    "error": snap["error"],
                    "html": snap["html"],
                })
            valuation_summaries.append(val_summary)
            if val_summary.get("blocked_by_challenge"):
                blocked_queries += 1
            if charge_limit_hit:
                continue

            filtered_rows = [r for r in rows if r.get("is_clean_comp")] if only_clean_comps else rows
            for row in filtered_rows:
                await Actor.push_data(row)
                items_pushed += 1
                try:
                    charge_res = await Actor.charge(event_name=PPE_EVENT_NAME, count=1)
                    charged_events += 1
                    if getattr(charge_res, "event_charge_limit_reached", False):
                        Actor.log.info("User maximum Pay-Per-Event spend limit reached; stopping cleanly.")
                        charge_limit_hit = True
                        break
                except Exception as exc:
                    Actor.log.warning(f"Actor.charge skipped/unavailable in local mode: {exc}")

        run_summary = {
            "actor_version": ACTOR_VERSION,
            "fetch_engine": fetch_engine,
            "marketplace": marketplace,
            "condition": condition,
            "only_clean_comps": only_clean_comps,
            "residential_proxy_requested": is_residential,
            "queries_total": len(targets),
            "queries_succeeded": sum(
                1 for s in valuation_summaries if not s.get("blocked_by_challenge") and not s.get("error")
            ),
            "blocked_queries": blocked_queries,
            "items_pushed": items_pushed,
            "charged_events": charged_events,
            "elapsed_secs": round(time.perf_counter() - t0, 3),
        }
        if browser_launches:
            run_summary["browser_launches"] = sorted(set(browser_launches))

        await Actor.set_value("VALUATION_SUMMARIES", valuation_summaries)
        await Actor.set_value("SUMMARY", run_summary)
        Actor.log.info(
            f"Completed {len(targets)} queries in {run_summary['elapsed_secs']}s | "
            f"engine={fetch_engine} items_pushed={items_pushed} charged_events={charged_events} "
            f"blocked_queries={blocked_queries}"
        )
