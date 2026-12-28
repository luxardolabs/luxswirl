"""The name http, json and browser checks go out under, so that a site can tell its
monitoring from its visitors: `LuxSwirl/<the agent's version>`."""

import os

from playwright.async_api import Browser

CHECK_USER_AGENT = f"LuxSwirl/{os.getenv('APP_VERSION') or 'dev'}"


async def browser_user_agent(browser: Browser) -> str:
    """`browser`'s own user agent with the checks' name at its end: a page that looks for
    Chrome still finds it."""
    session = await browser.new_browser_cdp_session()
    try:
        version = await session.send("Browser.getVersion")
    finally:
        await session.detach()
    return f"{version['userAgent']} {CHECK_USER_AGENT}"
