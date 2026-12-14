import uuid

import lancedb
import pyarrow as pa
import pytest
from playwright.sync_api import expect
from stack import S3_ACCESS_KEY, S3_ENDPOINT, S3_SECRET_KEY


def save(client, table, *rows):
    client.post(f"{table}/rows", json={"rows": list(rows)}).raise_for_status()


def rows(page):
    return page.get_by_role("table", name="Rows").locator("tbody tr")


def apply_filter(page, text):
    page.get_by_label("Filter").fill(text)
    page.get_by_role("button", name="Apply").click()


def open_row(page, key):
    page.get_by_role("button", name=key, exact=True).click()
    return page.get_by_role("dialog")


@pytest.fixture
def make_table(client):
    """Create a table with a key of the given type, and open nothing."""
    made = []

    def make(key_type):
        path = f"/tables/t_{uuid.uuid4().hex[:12]}"
        body = {
            "name": path.removeprefix("/tables/"),
            "key": "id",
            "columns": {"id": key_type, "note": "string"},
            "vectors": {"image": {"dim": 2, "metric": "l2"}},
        }
        client.post("/tables", json=body).raise_for_status()
        made.append(path)
        return path

    yield make
    for path in made:
        client.delete(path)


def test_pages_and_filter(client, table, name, page, allowed):
    save(client, table, *({"id": i, "year": 1841 + i} for i in range(120)))
    page.goto(f"/#/tables/{name}")
    previous, following = (page.get_by_role("button", name=n) for n in ("Previous", "Next"))
    expect(page.get_by_text("120 rows").first).to_be_visible()
    expect(rows(page)).to_have_count(50)
    expect(previous).to_be_disabled()
    following.click()
    expect(page.get_by_text("51 to 100")).to_be_visible()
    expect(rows(page)).to_have_count(50)
    following.click()
    expect(rows(page)).to_have_count(20)
    expect(following).to_be_disabled()

    apply_filter(page, "year > 1900")
    expect(page.get_by_text("60 matching rows")).to_be_visible()
    expect(page.get_by_text("1 to 50")).to_be_visible()
    expect(rows(page)).to_have_count(50)

    allowed.append(422)
    apply_filter(page, "nope = 1")
    expect(page.get_by_role("alert").first).to_contain_text("nope")
    expect(rows(page)).to_have_count(0)
    page.get_by_role("button", name="Clear").click()
    expect(rows(page)).to_have_count(50)


def test_empty_table(name, page):
    page.goto(f"/#/tables/{name}")
    expect(page.get_by_text("This table is empty")).to_be_visible()
    apply_filter(page, "year > 1900")
    expect(page.get_by_text("No row matches this filter")).to_be_visible()


def test_late_answer_is_ignored(client, table, name, page):
    save(client, table, {"id": 1, "year": 1}, {"id": 2, "year": 2})
    page.goto(f"/#/tables/{name}")
    expect(rows(page)).to_have_count(2)
    held = []

    def hold(route):
        if "year = 1" in (route.request.post_data or ""):
            held.append(route)
        else:
            route.continue_()

    page.route(f"**{table}/search", hold)
    apply_filter(page, "year = 1")
    apply_filter(page, "year = 2")
    expect(rows(page)).to_have_count(1)
    expect(rows(page)).to_contain_text("2")
    with page.expect_response(lambda r: "year = 1" in (r.request.post_data or "")):
        held[0].continue_()
    page.wait_for_timeout(300)
    expect(rows(page).first.get_by_role("button", name="2", exact=True)).to_be_visible()


def test_row_details(client, table, name, page):
    long = "word " * 200 + "end"
    save(client, table, {"id": 7, "artist": long, "image": [1, 2, 3, 4]})
    page.goto(f"/#/tables/{name}")
    expect(rows(page)).to_contain_text("word")
    expect(rows(page)).not_to_contain_text("end")
    dialog = open_row(page, "7")
    expect(dialog).to_contain_text("word end")
    expect(dialog.get_by_role("group", name="year", exact=True)).to_contain_text("null")
    image = dialog.get_by_role("group", name="image", exact=True)
    expect(image).to_contain_text("4 values")
    image.get_by_text("Show values").click()
    expect(image.get_by_label("Values of image")).to_have_value("[1,2,3,4]")
    text = dialog.get_by_role("group", name="text", exact=True)
    expect(text).to_contain_text("Empty")
    expect(text.get_by_role("button", name="Find similar")).to_have_count(0)


def keys(page):
    expect(page.get_by_role("columnheader", name="Distance")).to_be_visible()
    return rows(page).locator("td:nth-child(2)")


def test_find_similar(client, table, name, page):
    save(
        client,
        table,
        *({"id": i, "year": i % 2, "image": [i * i, 0, 0, 0]} for i in range(6)),
        {"id": 9, "year": 0},
    )
    page.goto(f"/#/tables/{name}")
    open_row(page, "0").get_by_role("button", name="Find similar").click()
    expect(page.get_by_role("dialog")).to_have_count(0)
    expect(keys(page)).to_have_text(["1", "2", "3", "4", "5"])
    expect(rows(page).nth(1).locator("td").first).to_have_text("16")
    apply_filter(page, "year = 0")
    expect(keys(page)).to_have_text(["2", "4"])
    page.get_by_role("button", name="Back to all rows").click()
    expect(rows(page)).to_have_count(4)  # the filter stays


def test_search_by_key_or_pasted_vector(client, table, name, page, allowed):
    save(client, table, *({"id": i, "image": [i, 0, 0, 0]} for i in range(5)))
    page.goto(f"/#/tables/{name}")
    page.get_by_label("Nearest to").select_option("vector")
    page.get_by_label("Vector to search").select_option("image")
    value = page.get_by_label("Vector values")
    value.fill("[4, 0, 0, 0]")
    page.get_by_label("Exact").check()
    expect(page.get_by_text("reads the whole table")).to_be_visible()
    with page.expect_request(f"**{table}/search") as sent:
        page.get_by_role("button", name="Search").click()
    assert sent.value.post_data_json["exact"] is True
    expect(keys(page)).to_have_text(["4", "3", "2", "1", "0"])
    value.fill("not json")
    page.get_by_role("button", name="Search").click()
    expect(page.get_by_role("alert")).to_contain_text("list of numbers")
    allowed.append(422)
    value.fill("[1, 2]")
    page.get_by_role("button", name="Search").click()
    expect(page.get_by_role("alert")).to_contain_text("query")
    page.get_by_label("Nearest to").select_option("key")
    page.get_by_label("Row key").fill("0")
    page.get_by_role("button", name="Search").click()
    expect(keys(page)).to_have_text(["1", "2", "3", "4"])
    page.get_by_label("Row key").fill("abc")
    page.get_by_role("button", name="Search").click()
    expect(page.get_by_role("alert")).to_contain_text("whole number")


def test_large_key(client, make_table, page):
    """2^53 and 2^53 + 1 are the same number in plain JavaScript."""
    table = make_table("int64")
    save(
        client,
        table,
        {"id": 9007199254740992, "note": "even", "image": [0, 0]},
        {"id": 9007199254740993, "note": "odd", "image": [5, 5]},
        {"id": 1, "note": "near even", "image": [0, 1]},
        {"id": 2, "note": "near odd", "image": [5, 6]},
    )
    page.goto(f"/#{table}")
    dialog = open_row(page, "9007199254740993")
    expect(dialog).to_contain_text("odd")
    dialog.get_by_role("button", name="Find similar").click()
    expect(keys(page)).to_have_text(["2", "1", "9007199254740992"])


def test_quoted_key(client, make_table, page):
    table = make_table("string")
    rows = (
        {"id": i, "note": f"about {i}", "image": [n, 0]} for n, i in enumerate(("O'Brien", "x"))
    )
    save(client, table, *rows)
    page.goto(f"/#{table}")
    dialog = open_row(page, "O'Brien")
    expect(dialog).to_contain_text("about O'Brien")
    dialog.get_by_role("button", name="Find similar").click()
    expect(keys(page)).to_have_text(["x"])


def test_html_is_text(client, make_table, page):
    table = make_table("int64")
    attack = "<img src=x onerror=alert(1)>"
    save(client, table, {"id": 1, "note": attack})
    page.goto(f"/#{table}")
    expect(rows(page)).to_contain_text(attack)
    expect(open_row(page, "1")).to_contain_text(attack)
    expect(page.locator("main img")).to_have_count(0)


def test_table_without_key(client, page):
    """A table made outside Ascalon, with capitals and spaces in its names."""
    name = f"t_{uuid.uuid4().hex[:12]}"
    options = {
        "aws_access_key_id": S3_ACCESS_KEY,
        "aws_secret_access_key": S3_SECRET_KEY,
        "aws_region": "garage",
        "aws_endpoint": S3_ENDPOINT,
        "allow_http": "true",
    }
    vector = pa.array([[0.0, 0.0], [3.0, 4.0]], pa.list_(pa.float32(), 2))
    data = pa.table({"Full Name": ["Ada", "Bob"], "v": vector})
    lancedb.connect("s3://ascalon/tables", storage_options=options).create_table(name, data)
    page.goto(f"/#/tables/{name}")
    expect(rows(page)).to_have_count(2)
    rows(page).first.click()
    dialog = page.get_by_role("dialog")
    expect(dialog).to_contain_text("Ada")
    expect(dialog.get_by_role("button", name="Find similar")).to_have_count(0)
    dialog.get_by_role("button", name="Close").click()
    page.get_by_label("Vector values").fill("[3, 4]")
    page.get_by_role("button", name="Search").click()
    expect(rows(page).first).to_contain_text("Bob")
    client.delete(f"/tables/{name}").raise_for_status()


def test_old_count_is_not_shown_for_a_new_filter(client, table, name, page):
    save(client, table, *({"id": i, "year": i} for i in range(12)))
    page.goto(f"/#/tables/{name}")
    expect(page.get_by_text("12 rows · 1 to 12")).to_be_visible()
    held = []
    page.route(f"**{table}/count", held.append)
    apply_filter(page, "year = 5")
    expect(rows(page)).to_have_count(1)
    expect(page.get_by_text("Counting")).to_be_visible()
    expect(page.get_by_text("matching rows")).to_have_count(0)
    held[0].continue_()
    expect(page.get_by_text("1 matching row · 1 to 1")).to_be_visible()


@pytest.mark.parametrize("button", ["Apply", "Refresh"])
def test_same_request_can_be_repeated(client, table, name, page, button):
    save(client, table, {"id": 1})
    page.goto(f"/#/tables/{name}")
    expect(rows(page)).to_have_count(1)
    save(client, table, {"id": 2})
    page.get_by_role("button", name=button).click()
    expect(rows(page)).to_have_count(2)


def test_same_search_can_be_repeated(client, table, name, page):
    save(client, table, {"id": 1, "image": [1, 0, 0, 0]}, {"id": 2, "image": [2, 0, 0, 0]})
    page.goto(f"/#/tables/{name}")
    page.get_by_label("Row key").fill("1")
    page.get_by_role("button", name="Search").click()
    expect(keys(page)).to_have_text(["2"])
    save(client, table, {"id": 3, "image": [3, 0, 0, 0]})
    page.get_by_role("button", name="Search").click()
    expect(keys(page)).to_have_text(["2", "3"])


def test_browse_recovers_after_an_error(client, table, name, page, allowed):
    allowed.append(503)
    save(client, table, {"id": 1, "year": 5})
    error = {"error": {"code": "storage_unavailable", "message": "S3 is away"}}
    page.route(f"**{table}/search", lambda route: route.fulfill(status=503, json=error))
    page.goto(f"/#/tables/{name}")
    expect(page.get_by_role("alert")).to_contain_text("S3 is away")
    page.unroute(f"**{table}/search")
    page.get_by_role("button", name="Refresh").click()
    expect(rows(page)).to_have_count(1)
    expect(page.get_by_role("alert")).to_have_count(0)
