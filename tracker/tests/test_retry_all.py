"""The late retry of a send that never reached Meta covers every kind of server event, not only the
storefront pixel's: landing page and quiz copies, released held events, the checkout stand-in add to cart
and the express checkout. Same limits as before (network failures only)."""
import asyncio
import json
import time

import httpx
import pytest

import db
import meta_capi
import tracking
from test_tracker import MAIN, client, fresh_db, meta, pixel, run_pending  # noqa: F401  (fixtures)


@pytest.fixture(autouse=True)
def retry_now():
    tracking._retry_state["at"] = 0.0
    yield


def event(name, eid):
    return {"event_name": name, "event_id": eid, "event_time": int(time.time()), "action_source": "website",
            "user_data": {}}


def failed(name, eid, source, error="network: ConnectTimeout: ", order_id="", client_id="c1"):
    db.record_event(name, eid, source, "failed", event(name, eid), error=error, order_id=order_id,
                    pixel_id=MAIN, client_id=client_id)


def retry():
    tracking._retry_state["at"] = 0.0
    return asyncio.run(tracking.retry_timed_out(time.time() + 120))


def rows(eid):
    return {(r["status"], r["source"]) for r in db.recent_events(limit=50) if r["event_id"] == eid}


@pytest.mark.parametrize("name,eid,source,order_id", [
    ("ListicleView", "lv1", "landing", ""),
    ("QuizStart", "qs1", "landing", ""),
    ("AddToCart", "lp_atc", "landing", ""),
    ("AddToCart", "held1", "released", ""),
    ("AddToCart", "atc_checkout_t1", "checkout", ""),
    ("InitiateCheckout", "checkout_t1", "webhook", "5550001"),
])
def test_every_kind_of_event_that_timed_out_is_sent_again(meta, name, eid, source, order_id):
    failed(name, eid, source, order_id=order_id)
    assert retry() == 1
    assert [e["event_id"] for e in meta.events] == [eid]
    # It keeps what it was, so whatever looks for it (the stand-in, the order's events) finds it.
    assert ("sent", source) in rows(eid)
    if order_id:
        assert [r["event_id"] for r in db.events_for_order(order_id) if r["status"] == "sent"] == [eid]
    assert retry() == 0                                    # accepted: never again


def test_a_refusal_and_an_orders_purchase_are_left_alone(meta):
    failed("ListicleView", "no1", "landing", error="HTTP 400: refused")
    failed("Purchase", "order_1", "webhook", order_id="1")   # the order queue retries its own
    failed("PageView", "test_1", "test")
    assert retry() == 0 and meta.events == []


def test_a_landing_page_copy_that_timed_out_goes_out_later(client, meta, monkeypatch):
    def down(request):
        raise httpx.ConnectTimeout("t", request=request)
    real = meta_capi._client
    monkeypatch.setattr(meta_capi, "_client", httpx.AsyncClient(transport=httpx.MockTransport(down)))
    body = {"name": "ListicleView", "id": "lv9", "ts": int(time.time() * 1000), "fbp": "fb.1.10.99999",
            "url": "https://fertilityinmen.netlify.app/"}
    client.post("/lp", content=json.dumps(body), headers={"user-agent": "Mozilla/5.0"})
    run_pending(client)
    monkeypatch.setattr(meta_capi, "_client", real)
    assert retry() == 1
    assert [e["event_id"] for e in meta.events] == ["lv9"]
