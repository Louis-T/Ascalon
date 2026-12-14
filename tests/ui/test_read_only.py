import re

from playwright.sync_api import expect

CHANGES = re.compile(
    "New table|Add|Drop|Change|Rebuild|Remove|Optimize|Free space|Delete|Set key|Create"
)


def test_read_only(client, table, name, page):
    rows = [{"id": i, "image": [i, 0, 0, 0]} for i in range(3)]
    client.post(f"{table}/rows", json={"rows": rows}).raise_for_status()
    page.route("**/ui/config", lambda route: route.fulfill(json={"read_only": True}))
    page.reload()
    expect(page.get_by_text("Read-only")).to_be_visible()

    def nothing_to_change():
        for role in ("button", "link"):
            expect(page.get_by_role(role, name=CHANGES)).to_have_count(0)

    expect(page.get_by_role("link", name=name)).to_be_visible()
    nothing_to_change()
    page.goto(f"/#/tables/{name}/structure")
    expect(page.get_by_role("row", name=re.compile("^image "))).to_be_visible()
    nothing_to_change()
    page.goto(f"/#/tables/{name}/maintenance")
    expect(page.get_by_role("group", name="Small files")).to_be_visible()
    nothing_to_change()
    page.goto("/#/new")
    expect(page.get_by_text("This page is read-only")).to_be_visible()
    nothing_to_change()
    page.goto(f"/#/tables/{name}")
    page.get_by_role("button", name="0", exact=True).click()
    page.get_by_role("button", name="Find similar").click()
    expect(page.get_by_text("Nearest to row")).to_be_visible()
