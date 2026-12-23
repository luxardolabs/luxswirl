"""Draws a page of text in the agent image's own browser, as a synthetic check does."""

import asyncio

from playwright.async_api import async_playwright


async def main() -> None:
    async with async_playwright() as p:
        browser = await p.chromium.launch()
        page = await browser.new_page()
        await page.set_content("<p id=text>drawn</p>")
        assert await page.inner_text("#text") == "drawn"
        await browser.close()


asyncio.run(main())
