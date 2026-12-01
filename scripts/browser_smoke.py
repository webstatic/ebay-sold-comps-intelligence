"""Build-time browser smoke test for the Playwright image.

`apify push` reports green even when the code cannot import (AGENTS.md), so this asserts the real thing:
the image can start a browser through EbayBrowserTransport's channel ladder. Run from the actor root:
`python3 scripts/browser_smoke.py`.
"""
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.ebay_comps import EbayBrowserTransport, chrome_user_agent  # noqa: E402


async def main() -> int:
    transport = EbayBrowserTransport(proxy_url=None)
    from playwright.async_api import async_playwright

    async with async_playwright() as pw:
        transport._pw = pw
        browser = await transport._launch()
        print(f"browser launch ok: channel={transport.launch_channel!r} version={transport.browser_version}")
        print("user agent:", chrome_user_agent(transport.browser_version))
        await browser.close()
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
