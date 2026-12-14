import re

import pytest
from playwright.sync_api import expect

POLICY = "default-src 'self'; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'"


def test_page_headers(client):
    for path, kind in (("/", "text/html"), ("/ui/app.js", "text/javascript")):
        response = client.get(path)
        assert response.status_code == 200
        assert response.headers["content-type"].startswith(kind)
        assert response.headers["content-security-policy"] == POLICY
        assert response.headers["cache-control"] == "no-cache"
    assert client.get("/ui/%2e%2e/config.py").status_code == 404
    assert client.get("/ui/config").json() == {"read_only": False}


def test_home_lists_tables(client, table, name, page):
    rows = [{"id": i} for i in range(1234)]
    client.post(f"{table}/rows", json={"rows": rows}).raise_for_status()
    row = page.get_by_role("row").filter(has_text=name)
    expect(row).to_contain_text("1,234")  # appears without reloading
    expect(row).to_contain_text("1 ready")
    expect(page.get_by_text("S3 is available")).to_be_visible()
    expect(page.get_by_role("group", name="Rows", exact=True)).to_contain_text(re.compile(r"\d"))
    page.get_by_role("link", name=name).click()
    expect(page).to_have_url(re.compile(f"#/tables/{name}$"))


@pytest.fixture
def overview(page):
    """Answer for the server, for states that are hard to reach."""

    def answer(**body):
        page.route("**/overview", lambda route: route.fulfill(json={"storage": "ok"} | body))
        page.reload()

    return answer


def test_home_without_tables(page, overview):
    overview(tables=[])
    expect(page.get_by_text("No tables yet")).to_be_visible()
    expect(page.get_by_role("link", name="New table")).to_be_visible()


def test_home_shows_a_table_that_cannot_be_read(page, overview):
    keys = ("key", "rows", "bytes", "indexes", "needs_cleaning")
    broken = {"name": "broken", "pending_rows": 0, "error": "it is damaged"}
    overview(tables=[broken | dict.fromkeys(keys)])
    expect(page.get_by_role("row").filter(has_text="broken")).to_contain_text("it is damaged")


def test_home_flags_cleaning(client, table, name, page):
    row = page.get_by_role("row").filter(has_text=name)
    expect(row).to_be_visible()
    expect(row).not_to_contain_text("Needs cleaning")
    for i in range(20):
        client.post(f"{table}/rows", json={"rows": [{"id": i}]}).raise_for_status()
    expect(row).to_contain_text("Needs cleaning")


def test_unknown_page(page):
    page.goto("/#/nope")
    expect(page.get_by_text("This page does not exist")).to_be_visible()


def test_server_stops_answering(page):
    expect(page.get_by_text("S3 is available")).to_be_visible()
    page.route("**/overview", lambda route: route.fulfill(status=200, body="<html>proxy</html>"))
    expect(page.get_by_text("Ascalon is not answering")).to_be_visible()
    page.unroute("**/overview")
    expect(page.get_by_text("S3 is available")).to_be_visible()


def test_api_documentation_opens_in_a_new_tab(page):
    link = page.get_by_role("link", name="API (opens in a new tab)")
    expect(link).to_have_attribute("href", "docs")
    expect(link).to_have_attribute("target", "_blank")
    expect(link.locator("svg")).to_be_visible()


def test_logo(client, page):
    for path in ("ui/spear.png", "ui/icon.png"):
        assert client.get(f"/{path}").headers["content-type"] == "image/png"
    logo = page.get_by_role("link", name="Ascalon", exact=True).locator(".logo")
    expect(logo).to_be_visible()
    for scheme in ("light", "dark"):  # it follows the text, so it shows on both
        page.emulate_media(color_scheme=scheme)
        back, text = logo.evaluate(
            "e => [getComputedStyle(e).backgroundColor, getComputedStyle(e.parentElement).color]"
        )
        assert back == text
