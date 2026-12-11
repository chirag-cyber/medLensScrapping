"""
browser_manager.py — One shared Chromium for all Playwright scrapers.

Instead of each scraper launching (and tearing down) its own browser per
medicine, every Playwright-backed scraper pulls pages from a single
process-wide Chromium started here. This is the biggest speed + resource win:
a `--sync-all` over thousands of medicines relaunches a handful of browsers
instead of thousands.

The browser is launched lazily, guarded by a lock so concurrent first-callers
don't race, and auto-relaunched if it becomes detached/closed.
"""

import asyncio
import logging
import os
from typing import Optional

from playwright.async_api import async_playwright, Browser, Playwright

from scrapers.config import SCRAPER_CONFIG

logger = logging.getLogger(__name__)

_playwright: Optional[Playwright] = None
_browser: Optional[Browser] = None
_lock: Optional[asyncio.Lock] = None
_lock_loop: Optional[asyncio.AbstractEventLoop] = None


def _get_lock() -> asyncio.Lock:
    """Lazily create the asyncio.Lock bound to the currently running event loop.
    Re-binds automatically if a new asyncio.run() loop is started after an
    earlier loop closed, avoiding 'bound to a different event loop' errors."""
    global _lock, _lock_loop, _playwright, _browser
    loop = asyncio.get_running_loop()
    if _lock is None or _lock_loop is not loop:
        if _lock_loop is not None and _lock_loop is not loop:
            # Stale handles from an earlier loop cannot be awaited on the new loop.
            _browser = None
            _playwright = None
        _lock = asyncio.Lock()
        _lock_loop = loop
    return _lock

_LAUNCH_ARGS = [
    "--disable-blink-features=AutomationControlled",
    "--no-sandbox",
    "--disable-dev-shm-usage",
    "--disable-gpu",
]


async def get_browser() -> Browser:
    """Return the process-wide shared browser, (re)launching if absent/detached."""
    global _playwright, _browser

    if _is_alive(_browser):
        return _browser

    async with _get_lock():
        # Re-check under the lock: another task may have launched while we waited.
        if _is_alive(_browser):
            return _browser

        await _discard_browser_locked()

        if _playwright is None:
            _playwright = await async_playwright().start()

        run_id = os.getenv("MEDLENS_BROWSER_RUN")
        if run_id:
            # A remote run must never fall back to starting Chromium on Azure.
            _browser = await _playwright.chromium.connect(
                f"ws://127.0.0.1:8753/{run_id}",
                headers={"Authorization": f"Bearer {os.environ['MEDLENS_BROWSER_LOCAL_KEY']}"},
                timeout=15000,
            )
            print("Connected to GitHub Chromium.", flush=True)
            return _browser

        try:
            _browser = await _playwright.chromium.launch(
                headless=SCRAPER_CONFIG["headless"], args=_LAUNCH_ARGS
            )
        except Exception as e:
            # The Playwright instance itself may be stale — restart it fully.
            logger.warning(f"Chromium launch failed ({e}); restarting Playwright.")
            try:
                await _playwright.stop()
            except Exception:
                pass
            _playwright = await async_playwright().start()
            _browser = await _playwright.chromium.launch(
                headless=SCRAPER_CONFIG["headless"], args=_LAUNCH_ARGS
            )

        logger.info("Shared Chromium launched.")
        return _browser


async def shutdown():
    """Close the shared browser and stop Playwright. Call once, inside a live loop."""
    global _playwright, _browser, _lock, _lock_loop
    lock = _get_lock()
    try:
        async with lock:
            await _discard_browser_locked()
            if _playwright is not None:
                try:
                    await _playwright.stop()
                except Exception as e:
                    logger.debug(f"playwright stop ignored: {e}")
            _playwright = None
    finally:
        _lock = None
        _lock_loop = None


def _is_alive(browser: Optional[Browser]) -> bool:
    if browser is None:
        return False
    try:
        return browser.is_connected()
    except Exception:
        return False


async def _discard_browser_locked():
    """Close the current browser if any. Assumes the caller holds `_lock`."""
    global _browser
    if _browser is not None:
        try:
            if _browser.is_connected():
                await _browser.close()
        except Exception as e:
            logger.debug(f"browser close ignored: {e}")
    _browser = None
