import re
import time

from playwright.sync_api import expect

CHARTS = {
    "Searches": "per second",
    "Rows saved": "per second",
    "Errors": "per second",
    "Search time": "median",
    "Write time": "median",
    "Memory": "process",
    "Cache hits": "of lookups",
    "S3 requests": "per second",
    "S3 traffic": "per second",
    "S3 errors": "per second",
}


def test_charts_show_activity(client, table, page):
    client.post(f"{table}/rows", json={"rows": [{"id": 1}]}).raise_for_status()
    page.get_by_role("link", name="Stats").click()
    for title, unit in CHARTS.items():
        chart = page.get_by_role("group", name=title, exact=True)
        expect(chart).to_contain_text(unit)
        expect(chart.locator("canvas")).to_be_visible()
    latest = page.get_by_role("group", name="Searches", exact=True).get_by_test_id("value")
    deadline = time.monotonic() + 30
    while not re.search("[1-9]", latest.inner_text()):
        assert time.monotonic() < deadline, latest.inner_text()
        for _ in range(20):
            client.post(f"{table}/search", json={}).raise_for_status()
        page.wait_for_timeout(200)
    expect(page.get_by_role("group", name="Memory").get_by_test_id("value").first).to_contain_text(
        "MB"
    )


def test_values_under_the_pointer(page):
    points = [
        {"time": time.time() - 3000 + i * 5, "searches": i, "memory_bytes": 5e8} for i in range(600)
    ]
    stats = {"interval": 5, "points": points}
    page.route("**/stats", lambda route: route.fulfill(json=stats))
    page.goto("/#/stats")
    value = page.get_by_role("group", name="Searches", exact=True).get_by_test_id("value")
    expect(value).to_contain_text("599")
    page.get_by_role("group", name="Memory").locator(".u-over").hover()
    expect(value).not_to_contain_text("599")  # all charts show the same moment
    page.get_by_role("heading", name="Stats").hover()
    expect(value).to_contain_text("599")
    page.get_by_text("Show as a table").click()
    expect(page.get_by_role("table", name="Latest values")).to_contain_text("599")


def test_before_the_first_point(page):
    page.route("**/stats", lambda route: route.fulfill(json={"interval": 5, "points": []}))
    page.goto("/#/stats")
    expect(page.get_by_text("first values appear")).to_be_visible()


def test_recent_jobs(client, table, name, page):
    client.post(f"{table}/optimize").raise_for_status()
    page.goto("/#/stats")
    row = page.get_by_role("table", name="Recent jobs").get_by_role("row").filter(has_text=name)
    expect(row).to_contain_text("optimize")
    expect(row).to_contain_text("Done")


def test_recent_jobs_show_the_peak_memory_while_they_ran(client, table, name, page):
    now = time.time()
    points = [
        {"time": now - 300 + i * 5, "memory_bytes": 9e8 if i == 0 else 5e8} for i in range(200)
    ]
    page.route("**/stats", lambda route: route.fulfill(json={"interval": 5, "points": points}))
    client.post(f"{table}/optimize").raise_for_status()
    page.goto("/#/stats")
    row = page.get_by_role("table", name="Recent jobs").get_by_role("row").filter(has_text=name)
    expect(row).to_contain_text("Done")
    expect(row).to_contain_text("500 MB")  # not the 900 MB from before the job
