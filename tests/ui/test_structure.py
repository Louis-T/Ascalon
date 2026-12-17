import re

from playwright.sync_api import expect


def item(page, name):
    """The line of a column or vector in the Structure tab."""
    return page.get_by_role("row", name=re.compile(f"^{name} "))


def save(client, table, count=300):
    rows = [{"id": i, "year": i % 50, "image": [i, 1, 2, 3]} for i in range(count)]
    client.post(f"{table}/rows", json={"rows": rows}).raise_for_status()


def drop(page, name):
    item(page, name).get_by_role("button", name="Drop").click()
    dialog = page.get_by_role("dialog")
    button = dialog.get_by_role("button", name="Drop")
    expect(button).to_be_disabled()
    dialog.get_by_role("textbox").fill(name[:-1])
    expect(button).to_be_disabled()
    dialog.get_by_role("textbox").fill(name)
    button.click()
    expect(dialog).to_have_count(0)
    expect(item(page, name)).to_have_count(0)


def test_add_and_drop_column(client, table, name, page):
    page.goto(f"/#/tables/{name}/structure")
    expect(item(page, "id").get_by_role("button", name="Drop")).to_have_count(0)
    form = page.get_by_role("form", name="Add a column")
    form.get_by_label("Name").fill("price")
    form.get_by_label("Type").select_option("float64")
    form.get_by_role("button", name="Add").click()
    expect(item(page, "price")).to_contain_text("float64")
    expect(form.get_by_label("Name")).to_have_value("")
    assert client.get(table).json()["columns"]["price"] == "float64"
    drop(page, "price")
    assert "price" not in client.get(table).json()["columns"]


def test_add_and_drop_vector(client, table, name, page, allowed):
    page.goto(f"/#/tables/{name}/structure")
    form = page.get_by_role("form", name="Add a vector")
    form.get_by_label("Name").fill("sound")
    form.get_by_label("Dimension").fill("32")
    form.get_by_label("Metric").select_option("dot")
    form.get_by_role("button", name="Add").click()
    expect(item(page, "sound")).to_contain_text("32")
    assert client.get(table).json()["vectors"]["sound"] == {"dim": 32, "metric": "dot"}
    allowed.append(409)
    form.get_by_label("Name").fill("sound")
    form.get_by_label("Dimension").fill("32")
    form.get_by_role("button", name="Add").click()
    expect(form.get_by_role("alert")).to_contain_text("sound")
    drop(page, "sound")
    assert "sound" not in client.get(table).json()["vectors"]


def choose_index(page, column, button, type, **params):
    item(page, column).get_by_role("button", name=button).click()
    dialog = page.get_by_role("dialog")
    dialog.get_by_label("Type").select_option(type)
    for label, value in params.items():
        dialog.get_by_label(label, exact=True).fill(str(value))
    dialog.get_by_role("button", name="Build index").click()
    expect(dialog).to_have_count(0)


def test_index_until_ready(client, table, name, page):
    save(client, table)
    page.goto(f"/#/tables/{name}/structure")
    choose_index(page, "year", "Add index", "btree")
    expect(item(page, "year")).to_contain_text("btree")
    expect(item(page, "year")).to_contain_text("Ready")
    choose_index(page, "year", "Change", "bitmap")
    expect(item(page, "year")).to_contain_text("bitmap")
    expect(item(page, "year")).to_contain_text("Ready")
    before = len(client.get("/jobs").json()["jobs"])
    with page.expect_response("**/indexes/year"):
        item(page, "year").get_by_role("button", name="Rebuild").click()
    expect(item(page, "year")).to_contain_text("Ready")
    job = client.get("/jobs").json()["jobs"][-1]
    assert (len(client.get("/jobs").json()["jobs"]), job["column"]) == (before + 1, "year")
    item(page, "year").get_by_role("button", name="Remove").click()
    page.get_by_role("dialog").get_by_role("button", name="Remove").click()
    expect(item(page, "year").get_by_role("button", name="Add index")).to_be_visible()
    assert "year" not in client.get(table).json()["indexes"]


def test_index_parameters(client, table, name, page):
    save(client, table)
    page.goto(f"/#/tables/{name}/structure")
    choose_index(page, "image", "Add index", "ivf_hnsw_sq", num_partitions=1, m=8)
    expect(item(page, "image")).to_contain_text("Ready")
    # 300 rows of (4 + 8 * m + 16) bytes.
    expect(item(page, "image")).to_contain_text("about 25.2 KB in memory")
    index = client.get(table).json()["indexes"]["image"]
    assert (index["type"], index["params"]) == ("ivf_hnsw_sq", {"num_partitions": 1, "m": 8})
    # Changing it starts from what it is now, and a rebuild keeps its parameters.
    item(page, "image").get_by_role("button", name="Change").click()
    dialog = page.get_by_role("dialog")
    expect(dialog.get_by_label("Type")).to_have_value("ivf_hnsw_sq")
    expect(dialog.get_by_label("m", exact=True)).to_have_value("8")
    memory = dialog.get_by_test_id("memory")
    expect(memory).to_contain_text("About 25.2 KB in memory once built, for 300 rows")
    dialog.get_by_label("m", exact=True).fill("20")
    expect(memory).to_contain_text("About 54.0 KB")
    dialog.get_by_label("Type").select_option("ivf_flat")  # 300 rows of 4 * 6 bytes
    expect(memory).to_contain_text("About 7.2 KB")
    dialog.get_by_role("button", name="Cancel").click()
    with page.expect_request("**/indexes/image") as sent:
        item(page, "image").get_by_role("button", name="Rebuild").click()
    assert sent.value.post_data_json == {
        "type": "ivf_hnsw_sq",
        "params": {"num_partitions": 1, "m": 8},
    }


def test_only_suitable_indexes_are_offered(client, table, name, page):
    client.put(f"{table}/columns/tags", json={"type": "list<string>"}).raise_for_status()
    page.goto(f"/#/tables/{name}/structure")
    expected = {
        "year": ["btree", "bitmap"],
        "tags": ["label_list"],
        "image": ["ivf_pq", "ivf_hnsw_sq", "ivf_flat", "ivf_rq"],
    }
    for column, types in expected.items():
        item(page, column).get_by_role("button", name="Add index").click()
        dialog = page.get_by_role("dialog")
        expect(dialog.get_by_label("Type").locator("option")).to_have_text(types)
        expect(dialog.get_by_test_id("memory")).to_have_count(1 if column == "image" else 0)
        dialog.get_by_role("button", name="Cancel").click()
    key = item(page, "id")
    expect(key).to_contain_text("btree")
    expect(key.get_by_role("button", name="Rebuild")).to_be_visible()
    for button in ("Change", "Remove"):
        expect(key.get_by_role("button", name=button)).to_have_count(0)


def test_failed_index_shows_the_reason(client, table, name, page):
    save(client, table)
    page.goto(f"/#/tables/{name}/structure")
    choose_index(page, "image", "Add index", "ivf_pq", num_sub_vectors=3)
    expect(item(page, "image")).to_contain_text("Failed")
    reason = client.get(table).json()["indexes"]["image"]["error"]
    expect(item(page, "image")).to_contain_text(reason)


def test_set_key(table, name, page, client):
    described = client.get(table).json()
    sent = []

    def answer(route):
        if route.request.method == "PATCH":
            sent.append(route.request.post_data_json)
            described["key"] = "id"
        route.fulfill(json=described)

    described["key"] = None
    page.route(f"**{table}", answer)
    page.goto(f"/#/tables/{name}/structure")
    form = page.get_by_role("form", name="Set the key")
    expect(form.get_by_label("Column").locator("option")).to_have_text(
        ["Choose a column", "id", "artist"]
    )
    expect(form.get_by_label("Column")).to_have_value("")
    form.get_by_label("Column").select_option("id")
    form.get_by_role("button", name="Set key").click()
    dialog = page.get_by_role("dialog")
    expect(dialog).to_contain_text("cannot be changed later")
    assert sent == []
    dialog.get_by_role("button", name="Use id as the key").click()
    expect(form).to_have_count(0)
    assert sent == [{"key": "id"}]
