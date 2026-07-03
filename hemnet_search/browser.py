"""A headless-browser fetch backend (Playwright/Chromium).

Hemnet's public pages sit behind an anti-bot JS challenge that a plain HTTP client
cannot pass. A real browser executes that challenge like any visitor would, then we
read the resulting public HTML. This stays polite (robots.txt, rate limiting, cache)
and only reads pages that are public to any browser — it does not bypass logins.

Requires: `pip install playwright` and `playwright install chromium`.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Optional

from .config import FetchConfig
from .http import FetchBlocked, _BaseFetcher

# Markers that indicate an unsolved anti-bot interstitial rather than real content.
_CHALLENGE_MARKERS = (
    "Just a moment",
    "cf-challenge",
    "challenge-platform",
    "Checking your browser",
    "Attention Required",
)


class BrowserClient(_BaseFetcher):
    def __init__(self, fetch: FetchConfig, cache_dir: Path, *, render: bool = False, render_wait_ms: int = 2500):
        super().__init__(fetch, cache_dir)
        self._pw = None
        self._browser = None
        self._context = None
        # render=True waits for the page's JavaScript to populate values (needed for
        # broker SPA pages that load taxeringsvärde client-side).
        self.render = render
        self.render_wait_ms = render_wait_ms
        self._page_count = 0
        self._consec_block = 0
        self._recycle_every = 60   # relaunch the browser periodically
        self._block_limit = 4      # ...and after this many blocks in a row

    # -- browser lifecycle --------------------------------------------------
    def _recycle(self) -> None:
        """Tear down the browser so the next _ensure() launches a fresh one.
        Guards against a wedged browser stalling a long run."""
        self.close()
        self._consec_block = 0

    def _ensure(self):
        if self._context is not None:
            return
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:  # pragma: no cover
            raise FetchBlocked(
                "Playwright is not installed. Run:\n"
                "  pip install playwright && playwright install chromium"
            ) from exc
        self._pw = sync_playwright().start()
        try:
            self._browser = self._pw.chromium.launch(headless=True)
        except Exception as exc:  # browser binary missing
            raise FetchBlocked(
                f"Could not launch Chromium ({exc}). Run: playwright install chromium"
            ) from exc
        self._context = self._browser.new_context(
            user_agent=self.fetch.user_agent,
            locale="sv-SE",
            viewport={"width": 1280, "height": 900},
        )
        # Hard caps so no Playwright op can block forever if the browser wedges.
        self._context.set_default_navigation_timeout(60000)
        self._context.set_default_timeout(45000)

    # -- robots -------------------------------------------------------------
    def _robots_text(self, robots_url: str) -> Optional[str]:
        self._ensure()
        page = self._context.new_page()
        try:
            resp = page.goto(robots_url, wait_until="domcontentloaded", timeout=30000)
            if resp and resp.status == 200:
                # robots.txt is plain text; read the body element text.
                body = page.inner_text("body")
                return body or None
            return None
        except Exception:
            return None
        finally:
            page.close()

    # -- fetch --------------------------------------------------------------
    def _looks_like_challenge(self, html: str) -> bool:
        head = html[:4000]
        return any(m in head for m in _CHALLENGE_MARKERS)

    def _fetch_raw(self, url: str) -> tuple[int, str]:
        self._page_count += 1
        if self._page_count % self._recycle_every == 0:
            self._recycle()  # periodic fresh browser
        self._ensure()
        page = self._context.new_page()
        try:
            wait = "networkidle" if self.render else "domcontentloaded"
            resp = page.goto(url, wait_until=wait, timeout=45000)
            status = resp.status if resp else 0

            # Give an anti-bot challenge time to resolve, polling for real content.
            deadline = time.monotonic() + self.fetch.browser_wait_seconds
            html = page.content()
            while self._looks_like_challenge(html) and time.monotonic() < deadline:
                page.wait_for_timeout(1000)
                html = page.content()
                # Once the challenge clears, the navigation usually succeeds (200).
                status = 200 if not self._looks_like_challenge(html) else status

            if self.render:
                # Let client-side JS finish populating values, then snapshot the DOM.
                page.wait_for_timeout(self.render_wait_ms)
                html = page.content()

            if self._looks_like_challenge(html):
                result, blocked = (403, html), True
            else:
                # Treat a resolved page as success even if the status was a challenge code.
                result, blocked = ((200 if status in (0, 403, 503) else status), html), False
        finally:
            page.close()

        if blocked:
            self._consec_block += 1
            if self._consec_block >= self._block_limit:
                self._recycle()  # a streak of blocks — start a fresh browser
        else:
            self._consec_block = 0
        return result

    def close(self) -> None:
        try:
            if self._context:
                self._context.close()
            if self._browser:
                self._browser.close()
            if self._pw:
                self._pw.stop()
        except Exception:
            pass
        self._context = self._browser = self._pw = None
