"""A landing page saw the ad click; the store visit arrived without it (the link held Facebook's tag).
The store link carries the page's browser id (core_fbp), so the click is taken from the page's record:
it rides on that visit's events and on its Purchase, with the time the page first saw it."""
import json
import time

import db
import tracking
from test_link_tag import AD_A, REAL, TAG, attribution_of, buy, link, visit
from test_tracker import client, fresh_db, meta, pixel, run_pending  # noqa: F401  (fixtures)

LFBP = "fb.2.1794347994410.52918809525628305"
OTHER = "fb.2.1794347994410.11111111111111111"


def landing(client, fbclid=REAL, fbp=LFBP, at=None, **over):
    at = at or time.time() - 60
    body = {"name": "PageView", "id": f"PageView_{time.time_ns()}", "ts": int(at * 1000), "fbp": fbp,
            "url": f"https://fertilityinmen.netlify.app/?fbclid={fbclid}",
            "fbc": f"fb.1.{int(at * 1000)}.{fbclid}"}
    body.update(over)
    assert client.post("/lp", content=json.dumps(body),
                       headers={"user-agent": "Mozilla/5.0 (iPhone) FBAN/FBIOS"}).status_code == 204
    run_pending(client)
    return body["fbc"]


def store_link(fbclid=TAG, fbp=LFBP):
    return link(fbclid, ad_id=AD_A, core_fbp=fbp)


def test_the_landing_pages_click_rides_on_the_store_visit_and_its_purchase(client, meta):
    fbc = landing(client)
    meta.events.clear()
    visit(client, store_link())
    seen = [e for e in meta.events if e["event_name"] == "PageView"]
    assert seen[0]["user_data"]["fbc"] == fbc             # with the time the landing page saw the click
    sent, row = buy(client, meta)
    assert sent == fbc
    assert attribution_of(row)["ad_id"] == AD_A


def test_a_real_click_on_the_store_link_is_never_replaced(client, meta):
    landing(client, fbclid=REAL)
    newer = "IwZXh0bgNhZW0BMABwZG9mBWZkaWQW" + "c" * 80
    visit(client, store_link(fbclid=newer))
    assert db.get_session("shopify-client-1")["fbc"].endswith("." + newer)


def test_no_record_for_that_browser_means_no_click(client, meta):
    landing(client, fbp=OTHER)
    visit(client, store_link())
    assert not db.get_session("shopify-client-1")["fbc"]
    sent, _ = buy(client, meta)
    assert sent == ""


def test_a_tag_or_a_bot_on_the_landing_page_is_not_a_record(client, meta):
    landing(client, fbclid=TAG)
    body = {"name": "PageView", "id": "b1", "ts": int(time.time() * 1000), "fbp": LFBP, "wd": True,
            "url": "https://fertilityinmen.netlify.app/?fbclid=" + REAL}
    client.post("/lp", content=json.dumps(body), headers={"user-agent": "Mozilla/5.0"})
    run_pending(client)
    visit(client, store_link())
    assert not db.get_session("shopify-client-1")["fbc"]


def test_the_newest_of_the_pages_clicks_is_the_one_kept(client, meta):
    older = "IwZXh0bgNhZW0BMABwZG9mBWZkaWQW" + "d" * 80
    fbc = landing(client, at=time.time() - 30)
    landing(client, fbclid=older, at=time.time() - 3 * 86400)
    visit(client, store_link())
    assert db.get_session("shopify-client-1")["fbc"] == fbc
