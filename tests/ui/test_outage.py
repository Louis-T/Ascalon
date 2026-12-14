from playwright.sync_api import expect


def test_outage(stack, table, name, page):
    expect(page.get_by_role("link", name=name)).to_be_visible()
    stack.stop("garage")
    expect(page.get_by_text("S3 is unavailable")).to_be_visible(timeout=10_000)
    expect(page.get_by_text("Last known state")).to_be_visible()
    expect(page.get_by_role("link", name=name)).to_be_visible()
    stack.start("garage")
    stack.wait_garage()
    expect(page.get_by_text("S3 is available")).to_be_visible(timeout=20_000)
    expect(page.get_by_text("Last known state")).to_have_count(0)
