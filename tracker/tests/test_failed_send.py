"""Only a send Meta accepted starts the 30 minute repeat block: an add to cart or checkout that failed
(or was never sent) doesn't swallow the shopper's next one."""
import time

import pytest

import config
import db
import tracking
from test_tracker import client, fresh_db, meta, pixel, run_pending  # noqa: F401  (fixtures)

DOWN = (400, {"error": {"message": "refused", "code": 100}})


def tap(client, name, **over):
    over.setdefault("url", "https://getcoresupps.com/products/spermfuel")   # no ad link: nothing is held
    assert pixel(client, name=name, fbc="", checkout={"token": "chk_abc", "email": "j@x.co"}, **over).status_code == 204
    run_pending(client)


def arrived(meta, name):
    return [e for e in meta.events if e["event_name"] == name]


@pytest.mark.parametrize("name,meta_name", [("product_added_to_cart", "AddToCart"),
                                            ("checkout_started", "InitiateCheckout")])
def test_a_failed_send_does_not_block_the_next_one(client, meta, name, meta_name):
    meta.responses = [DOWN] * (2 if meta_name == "InitiateCheckout" else 1)   # IC: its stand-in add to cart too
    tap(client, name)
    assert arrived(meta, meta_name) == []
    tap(client, name)
    assert len(arrived(meta, meta_name)) == 1
    tap(client, name)                                        # that one did arrive: the block is on
    assert len(arrived(meta, meta_name)) == 1


def test_a_send_that_crashed_does_not_block_either(client, meta, monkeypatch):
    import meta_capi

    async def boom(*a, **k):
        raise RuntimeError("never left")
    real = meta_capi.send_event
    monkeypatch.setattr(meta_capi, "send_event", boom)
    tap(client, "product_added_to_cart")
    monkeypatch.setattr(meta_capi, "send_event", real)
    tap(client, "product_added_to_cart")
    assert len(arrived(meta, "AddToCart")) == 1


def test_a_held_event_whose_release_failed_does_not_block(client, meta):
    url = "https://getcoresupps.com/products/spermfuel?fbclid=fbclid&utm_source=fb&ad_id=120000000000001"
    assert pixel(client, name="page_viewed", url=url, fbc="").status_code == 204
    pixel(client, name="product_added_to_cart", url=url, fbc="")
    run_pending(client)
    assert arrived(meta, "AddToCart") == []                  # held for the shopper's email
    meta.responses = [DOWN]
    db.upsert_session("shopify-client-1", email="j@x.co")
    import asyncio
    assert asyncio.run(tracking.release_held("shopify-client-1")) == 1
    assert arrived(meta, "AddToCart") == []
    tap(client, "product_added_to_cart")
    assert len(arrived(meta, "AddToCart")) == 1


def test_a_held_event_still_blocks_while_it_waits(client, meta):
    url = "https://getcoresupps.com/products/spermfuel?fbclid=fbclid&utm_source=fb&ad_id=120000000000001"
    pixel(client, name="page_viewed", url=url, fbc="")
    pixel(client, name="product_added_to_cart", url=url, fbc="")
    pixel(client, name="product_added_to_cart", url=url, fbc="")
    run_pending(client)
    statuses = sorted(e["status"] for e in db.recent_events(event_name="AddToCart"))
    assert statuses == ["held", "repeat"]


def test_a_retry_that_arrives_does_start_the_block(client, meta):
    meta.responses = [(500, {"error": {"message": "down"}})] * 2
    tap(client, "product_added_to_cart")
    db.run("UPDATE events SET error='network: ConnectTimeout: ' WHERE status='failed'")
    import asyncio
    tracking._retry_state["at"] = 0.0
    assert asyncio.run(tracking.retry_timed_out(time.time() + 120)) == 1
    tap(client, "product_added_to_cart")
    assert len(arrived(meta, "AddToCart")) == 1
