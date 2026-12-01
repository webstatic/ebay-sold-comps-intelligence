# Playwright base image (pre-cached on Apify's builders). Tag suffix = the playwright wheel version baked
# into the image together with its Chromium revision; requirements.txt pins the same version, because an
# unpinned wheel upgrade would hunt for a chromium-<rev> directory that does not exist in this image.
FROM apify/actor-python-playwright:3.12-1.64.1

COPY requirements.txt ./
RUN python3 -m pip install --no-cache-dir -r requirements.txt

# eBay's /sch/ sensor rejects Playwright's default headless-shell build (measured: identical 403 to raw
# HTTP). `channel="chrome"` needs branded Google Chrome, so try to install it; the Actor's
# EbayBrowserTransport.CHANNEL_CANDIDATES falls back to bundled chromium if it is unavailable.
RUN python3 -m playwright install --with-deps chrome || python3 -m playwright install chrome \
    || echo "branded Chrome unavailable in image; browser engine will use bundled chromium"

COPY . ./

# Build-time smoke test (AGENTS.md: `apify push` is green even when the code cannot import): prove a real
# browser starts through the same channel ladder the Actor uses.
RUN python3 scripts/browser_smoke.py

CMD ["python3", "-m", "src"]
