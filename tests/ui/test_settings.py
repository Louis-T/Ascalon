from playwright.sync_api import expect


def test_settings(page):
    page.get_by_role("link", name="Settings").click()
    expect(page.get_by_role("heading", name="Settings", level=1)).to_be_visible()
    storage = page.get_by_role("table", name="Storage")
    expect(storage.get_by_role("row", name="Bucket and path")).to_contain_text(
        "s3://ascalon/tables"
    )
    expect(storage.get_by_role("row", name="Endpoint")).to_contain_text("garage.ascalon.test:3900")
    versions = page.get_by_role("table", name="Versions")
    expect(versions.get_by_role("row", name="LanceDB")).to_contain_text("0.42.1")
    expect(versions.get_by_role("row", name="Commit")).to_contain_text("unknown")
    settings = page.get_by_role("table", name="Server settings")
    expect(settings.get_by_role("row", name="ASCALON_WRITE_TIMEOUT")).to_contain_text("10")
    expect(settings.get_by_role("row", name="MALLOC_ARENA_MAX")).to_contain_text("2")


def test_default_endpoint_is_aws(page):
    storage = {"uri": "s3://b/p", "endpoint": None, "region": "eu-west-3"}
    info = {"storage": storage, "versions": {"lancedb": "1"}, "settings": {}}
    page.route("**/info", lambda route: route.fulfill(json=info))
    page.goto("/#/settings")
    expect(page.get_by_role("row", name="Endpoint")).to_contain_text("AWS")


def test_space_used(page, client, table, name):
    client.post(f"{table}/rows", json={"rows": [{"id": 1}]}).raise_for_status()
    client.get("/storage?refresh=true").raise_for_status()
    page.get_by_role("link", name="Settings").click()
    space = page.get_by_role("table", name="Space used")
    expect(space.get_by_role("row", name=name)).to_contain_text("B")
    expect(page.get_by_text("Measured")).to_be_visible()
    with page.expect_response("**/storage?refresh=true") as response:
        page.get_by_role("button", name="Refresh").click()
    assert response.value.ok


def test_space_used_when_s3_does_not_answer(page, allowed):
    allowed.append(503)
    error = {"error": {"code": "storage_unavailable", "message": "S3 storage did not answer"}}
    page.route("**/storage", lambda route: route.fulfill(status=503, json=error))
    page.goto("/#/settings")
    expect(page.get_by_role("alert")).to_contain_text("S3 storage did not answer")
    expect(page.get_by_role("table", name="Server settings")).to_be_visible()
