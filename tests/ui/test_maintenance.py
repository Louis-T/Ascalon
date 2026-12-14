import re

import pytest
from playwright.sync_api import expect


@pytest.fixture
def busy_table(client, table):
    for i in range(3):
        rows = [{"id": j + i * 10, "year": i} for j in range(10)]
        client.post(f"{table}/rows", json={"rows": rows}).raise_for_status()
    client.post(f"{table}/rows/delete", json={"keys": [0, 1, 2, 3]}).raise_for_status()
    return table


def fact(page, name):
    return page.get_by_role("group", name=name, exact=True)


def test_optimize(busy_table, name, page):
    page.goto(f"/#/tables/{name}/maintenance")
    expect(fact(page, "Small files")).to_contain_text("3")
    expect(fact(page, "Deleted rows")).to_contain_text("4")
    with page.expect_request(f"**{busy_table}/optimize") as sent:
        page.get_by_role("button", name="Optimize").click()
    assert sent.value.post_data is None
    last = page.get_by_role("region", name="Last run")
    expect(last).to_contain_text("Done")
    expect(last).to_contain_text("freed")
    expect(fact(page, "Deleted rows")).to_contain_text("0")


def test_old_versions_are_counted_on_request(busy_table, name, page):
    """Counting reads one file per version, and a busy table has tens of thousands."""
    asked = []
    page.on("request", lambda r: asked.append(r.url) if r.url.endswith("/versions") else None)
    page.goto(f"/#/tables/{name}/maintenance")
    expect(fact(page, "Small files")).to_contain_text("3")
    page.wait_for_timeout(1500)
    assert asked == []
    fact(page, "Old versions").get_by_role("button", name="Count").click()
    expect(fact(page, "Old versions")).to_contain_text(re.compile(r"[1-9]"))
    assert len(asked) == 1


def test_free_space(busy_table, name, page):
    page.goto(f"/#/tables/{name}/maintenance")
    page.get_by_role("button", name="Free space now").click()
    dialog = page.get_by_role("dialog")
    expect(dialog).to_contain_text("longer than a minute")
    with page.expect_request(f"**{busy_table}/optimize") as sent:
        dialog.get_by_role("button", name="Free space now").click()
    assert sent.value.post_data_json == {"keep_seconds": 60}
    expect(dialog).to_have_count(0)
    expect(page.get_by_role("region", name="Last run")).to_contain_text("Done")


def test_drop_table(client, table, name, page, allowed):
    allowed.append(404)  # a refresh may cross the deletion
    page.goto(f"/#/tables/{name}/maintenance")
    page.get_by_role("button", name="Delete table").click()
    dialog = page.get_by_role("dialog")
    button = dialog.get_by_role("button", name="Delete table")
    expect(button).to_be_disabled()
    dialog.get_by_role("textbox").fill(name)
    button.click()
    expect(page).to_have_url(re.compile("#/$"))
    expect(page.get_by_text("S3 is available")).to_be_visible()
    expect(page.get_by_role("link", name=name)).to_have_count(0)
    assert client.get(table).status_code == 404


@pytest.mark.parametrize("tab", ["", "/structure", "/maintenance"])
def test_table_dropped_elsewhere(client, table, name, page, allowed, tab):
    page.goto(f"/#/tables/{name}{tab}")
    expect(page.get_by_role("heading", name=name)).to_be_visible()
    allowed.append(404)
    client.delete(table).raise_for_status()
    expect(page.get_by_text("This table no longer exists")).to_be_visible()
    page.get_by_role("link", name="Back to the tables").click()
    expect(page).to_have_url(re.compile("#/$"))


def test_error_of_a_background_refresh_keeps_the_page(table, name, page, allowed):
    allowed.append(503)
    page.goto(f"/#/tables/{name}/structure")
    expect(page.get_by_role("form", name="Add a column")).to_be_visible()
    page.get_by_role("form", name="Add a column").get_by_label("Name").fill("half_typed")
    error = {"error": {"code": "storage_unavailable", "message": "S3 is away"}}
    page.route(f"**{table}", lambda route: route.fulfill(status=503, json=error))
    expect(page.get_by_role("alert")).to_contain_text("S3 is away")
    page.unroute(f"**{table}")
    expect(page.get_by_role("alert")).to_have_count(0)
    form = page.get_by_role("form", name="Add a column")
    expect(form.get_by_label("Name")).to_have_value("half_typed")
