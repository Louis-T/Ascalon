from collections.abc import Iterator
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import Browser, Page, expect, sync_playwright
from stack import Stack

expect.set_options(timeout=10_000)


@pytest.fixture(scope="session")
def browser() -> Iterator[Browser]:
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        yield browser
        browser.close()


@pytest.fixture
def allowed() -> list[int]:
    """HTTP errors the test provokes on purpose. Any other one fails it."""
    return []


@pytest.fixture
def page(browser: Browser, running: Stack, allowed: list[int]) -> Iterator[Page]:
    """The home page. The test fails if the browser complains or goes elsewhere."""
    problems = []
    context = browser.new_context(base_url=running.url, viewport={"width": 1400, "height": 900})
    context.set_default_timeout(10_000)
    page = context.new_page()

    def on_console(message):
        expected = any(f"status of {status}" in message.text for status in allowed)
        if message.type in ("error", "warning") and not expected:
            problems.append(f"{message.type}: {message.text}")

    def on_request(request):
        if urlsplit(request.url).netloc != urlsplit(running.url).netloc:
            problems.append(f"request to {request.url}")

    page.on("console", on_console)
    page.on("pageerror", lambda error: problems.append(f"exception: {error}"))
    page.on("request", on_request)
    page.goto("/")
    yield page
    context.close()
    assert problems == []


@pytest.fixture
def name(table: str) -> str:
    """The name of the table of the `table` fixture."""
    return table.removeprefix("/tables/")
