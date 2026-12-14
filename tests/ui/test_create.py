import re
import uuid

import pytest
from playwright.sync_api import expect


@pytest.fixture
def new_name(client):
    name = f"t_{uuid.uuid4().hex[:12]}"
    yield name
    client.delete(f"/tables/{name}")


def fill_column(page, position, name, type):
    page.get_by_role("button", name="Add column").click()
    row = page.get_by_role("group", name=f"Column {position}", exact=True)
    row.get_by_label("Name").fill(name)
    row.get_by_label("Type").select_option(type)


def fill_vector(page, position, name, dim, metric):
    page.get_by_role("button", name="Add vector").click()
    row = page.get_by_role("group", name=f"Vector {position}", exact=True)
    row.get_by_label("Name").fill(name)
    row.get_by_label("Dimension").fill(str(dim))
    row.get_by_label("Metric").select_option(metric)


def test_create_table_with_two_vectors(client, new_name, page):
    page.get_by_role("link", name="New table").click()
    page.get_by_label("Table name").fill(new_name)
    first = page.get_by_role("group", name="Column 1", exact=True)
    first.get_by_label("Name").fill("ref")
    first.get_by_label("Type").select_option("string")
    fill_column(page, 2, "tags", "list<string>")
    fill_column(page, 3, "oops", "bool")
    page.get_by_role("button", name="Remove column 3").click()
    fill_vector(page, 1, "image", 512, "cosine")
    fill_vector(page, 2, "text", 8, "dot")
    page.get_by_role("combobox", name="Key", exact=True).select_option("ref")
    page.get_by_role("button", name="Create table").click()
    expect(page).to_have_url(re.compile(f"#/tables/{new_name}$"))
    expect(page.get_by_role("heading", name=new_name)).to_be_visible()
    found = client.get(f"/tables/{new_name}").json()
    assert found["key"] == "ref"
    assert found["columns"] == {"ref": "string", "tags": "list<string>"}
    assert found["vectors"] == {
        "image": {"dim": 512, "metric": "cosine"},
        "text": {"dim": 8, "metric": "dot"},
    }


def test_create_table_without_vectors(client, new_name, page):
    page.goto("/#/new")
    page.get_by_label("Table name").fill(new_name)
    page.get_by_role("button", name="Create table").click()
    expect(page.get_by_role("heading", name=new_name)).to_be_visible()
    assert client.get(f"/tables/{new_name}").json()["columns"] == {"id": "int64"}


def test_create_error_keeps_the_form(page, name, allowed):
    allowed.append(409)
    page.goto("/#/new")
    page.get_by_label("Table name").fill(name)
    fill_column(page, 2, "year", "int32")
    fill_vector(page, 1, "image", 16, "l2")
    page.get_by_role("button", name="Create table").click()
    expect(page.get_by_role("alert")).to_contain_text("already exists")
    expect(page.get_by_label("Table name")).to_have_value(name)
    column = page.get_by_role("group", name="Column 2", exact=True)
    expect(column.get_by_label("Name")).to_have_value("year")
    expect(column.get_by_label("Type")).to_have_value("int32")
    vector = page.get_by_role("group", name="Vector 1", exact=True)
    expect(vector.get_by_label("Dimension")).to_have_value("16")


def test_create_refuses_the_same_name_twice(client, new_name, page):
    page.goto("/#/new")
    page.get_by_label("Table name").fill(new_name)
    fill_vector(page, 1, "id", 16, "l2")
    page.get_by_role("button", name="Create table").click()
    expect(page.get_by_role("alert")).to_contain_text("'id' is used twice")
    assert client.get(f"/tables/{new_name}").status_code == 404
