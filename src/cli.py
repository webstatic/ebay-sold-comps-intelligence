r"""Local CLI runner for ebay-sold-comps-intelligence."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys

from .ebay_comps import (
    CONDITION_CODES,
    MARKETPLACES,
    EbayBrowserTransport,
    EbayHttpTransport,
    evaluate_ebay_query,
)


async def _run_cli(args: argparse.Namespace) -> int:
    if args.engine == "browser":
        transport: EbayHttpTransport | EbayBrowserTransport = EbayBrowserTransport(
            timeout_secs=args.timeout, proxy_url=args.proxy, session_cookie=args.cookie
        )
    else:
        transport = EbayHttpTransport(
            timeout_secs=args.timeout, proxy_url=args.proxy, session_cookie=args.cookie
        )
    summaries = []
    all_rows = []
    try:
        for q in args.queries:
            rows, summary = await evaluate_ebay_query(
                q,
                transport,
                is_direct_url=q.startswith(("http://", "https://")),
                marketplace=args.marketplace,
                condition=args.condition,
                max_sold_items=args.max_items,
                fee_rate_pct=args.fee_rate,
                target_roi_pct=args.target_roi,
            )
            if args.only_clean:
                rows = [r for r in rows if r.get("is_clean_comp")]
            summaries.append(summary)
            all_rows.extend(rows)
    finally:
        await transport.close()

    out = {"summaries": summaries, "sample_items": all_rows[: args.sample_limit], "total_items": len(all_rows)}
    print(json.dumps(out, indent=2, ensure_ascii=False))
    return 0


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="Evaluate eBay sold comps and buyback ceilings.")
    parser.add_argument("queries", nargs="+", help="Product search queries or eBay URLs")
    parser.add_argument("--engine", default="http", choices=["http", "browser"])
    parser.add_argument("--marketplace", default="EBAY_US", choices=sorted(MARKETPLACES.keys()))
    parser.add_argument("--condition", default="ANY", choices=sorted(CONDITION_CODES.keys()))
    parser.add_argument("--max-items", type=int, default=60)
    parser.add_argument("--only-clean", action="store_true")
    parser.add_argument("--fee-rate", type=float, default=13.25)
    parser.add_argument("--target-roi", type=float, default=25.0)
    parser.add_argument("--timeout", type=float, default=25.0)
    parser.add_argument("--proxy", default=None)
    parser.add_argument("--cookie", default=None)
    parser.add_argument("--sample-limit", type=int, default=5)
    args = parser.parse_args()
    raise SystemExit(asyncio.run(_run_cli(args)))


if __name__ == "__main__":
    main()
