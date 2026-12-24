"""The Iraq product pages sell through the EasySell COD form, which creates the order itself, so Shopify's own
product_added_to_cart / checkout_started never fire there. The theme publishes core_cod_form_opened (first focus
in the form) and core_cod_form_submitted (the order button tapped); the custom pixel posts them like any
storefront event. For Meta they are an AddToCart and an InitiateCheckout, under every rule those already have."""
import asyncio
import time

import pytest

import db
import tracking
from test_tracker import (fresh_db, meta, client, pixel, run_pending, signed_webhook, order, iso, _rows)  # noqa: F401

PAGE = "https://getcoresupps.com/products/face-tightener-iq?utm_source=facebook&utm_campaign=Face+Tightener+Iraq&fbclid=CLICK"
COD = {"value": 20.27, "currency": "USD",
       "items": [{"product_id": "15570965037309", "variant_id": "72449924497661", "price": 20.27, "quantity": 1}]}


def cod(client, name, cid="iq-1", **extra):
    return pixel(client, name=name, url=PAGE, cid=cid, custom=extra.pop("custom", COD), **extra)


def names(meta):
    return [e["event_name"] for e in meta.events]


def test_opening_the_form_is_an_add_to_cart_with_the_product_and_value(client, meta):
    assert cod(client, "core_cod_form_opened").status_code == 204
    run_pending(client)
    atc = [e for e in meta.events if e["event_name"] == "AddToCart"]
    assert len(atc) == 1
    cd = atc[0]["custom_data"]
    assert cd["value"] == 20.27 and cd["currency"] == "USD"
    assert cd["content_ids"] == ["15570965037309"] and cd["content_type"] == "product"
    assert cd["contents"] == [{"id": "15570965037309", "quantity": 1, "item_price": 20.27}]
    assert atc[0]["event_id"].startswith("AddToCart_") and atc[0]["event_source_url"] == PAGE
    assert atc[0]["user_data"]["fbc"] == "fb.1.20.CLICK"
    assert _rows("iq-1") == [("AddToCart", "sent", "pixel")]


def test_submitting_the_form_is_an_initiate_checkout(client, meta):
    cod(client, "core_cod_form_opened")
    cod(client, "core_cod_form_submitted")
    run_pending(client)
    assert names(meta) == ["AddToCart", "InitiateCheckout"]          # the add to cart seen: no stand-in one
    ic = meta.events[1]
    assert ic["custom_data"]["content_ids"] == ["15570965037309"] and ic["custom_data"]["value"] == 20.27
    assert not any(e["event_id"].startswith("atc_checkout_") for e in meta.events)


def test_a_bundle_variant_sends_its_quantity_and_the_gid_form_of_the_id_is_read(client, meta):
    custom = {"value": 60.0, "currency": "USD", "items": [
        {"product_id": "gid://shopify/Product/15570965037309", "variant_id": "72449924530429", "price": 20.0, "quantity": 3}]}
    cod(client, "core_cod_form_opened", custom=custom)
    run_pending(client)
    cd = meta.events[0]["custom_data"]
    assert cd["value"] == 60.0 and cd["content_ids"] == ["15570965037309"]
    assert cd["contents"] == [{"id": "15570965037309", "quantity": 3, "item_price": 20.0}]


def test_reopening_the_form_is_a_repeat_not_a_second_add_to_cart(client, meta):
    cod(client, "core_cod_form_opened")
    cod(client, "core_cod_form_opened")
    run_pending(client)
    assert names(meta) == ["AddToCart"]
    assert _rows("iq-1") == [("AddToCart", "repeat", "pixel"), ("AddToCart", "sent", "pixel")]


def test_a_real_shopify_add_to_cart_after_the_cod_one_is_a_repeat_too(client, meta):
    cod(client, "core_cod_form_opened")
    pixel(client, name="product_added_to_cart", url=PAGE, cid="iq-1", custom=COD)
    run_pending(client)
    assert names(meta) == ["AddToCart"]


def test_a_checkout_with_no_open_event_gets_the_stand_in_add_to_cart_before_it(client, meta):
    cod(client, "core_cod_form_submitted", cid="iq-2")                # e.g. the open event was blocked
    run_pending(client)
    assert names(meta) == ["AddToCart", "InitiateCheckout"]
    assert meta.events[0]["event_id"].startswith("atc_checkout_")


@pytest.mark.parametrize("together", [True, False])
def test_a_tap_whose_checkout_lands_before_its_add_to_cart_is_one_add_to_cart(client, meta, together):
    # Dec 23 2026: two shoppers' form reported both in the same instant; Meta got the stand-in and the real one.
    cod(client, "core_cod_form_submitted", cid="iq-6")
    if not together:
        run_pending(client)
    cod(client, "core_cod_form_opened", cid="iq-6")
    run_pending(client)
    assert sorted(names(meta)) == ["AddToCart", "InitiateCheckout"]


def test_a_stand_in_that_never_arrived_leaves_the_browsers_own_add_to_cart_free_to_go(client, meta, monkeypatch):
    real = tracking.meta_capi.send_event

    async def refuse_the_stand_in(event, **kw):
        if str(event.get("event_id")).startswith("atc_checkout_"):
            raise tracking.meta_capi.MetaError("refused")
        return await real(event, **kw)
    monkeypatch.setattr(tracking.meta_capi, "send_event", refuse_the_stand_in)
    cod(client, "core_cod_form_submitted", cid="iq-7")
    run_pending(client)
    cod(client, "core_cod_form_opened", cid="iq-7")
    run_pending(client)
    assert sorted(names(meta)) == ["AddToCart", "InitiateCheckout"]


def test_a_cod_checkout_means_no_extra_express_checkout_before_the_purchase(client, meta):
    cod(client, "core_cod_form_opened", cid="iq-3")
    cod(client, "core_cod_form_submitted", cid="iq-3")
    run_pending(client)
    assert db.pixel_checkout_seen(["iq-3"], "", time.time() - 3600)


def test_an_ad_visit_without_a_click_id_holds_the_cod_events_for_the_shopper_like_any_other(client, meta):
    url = ("https://getcoresupps.com/products/face-tightener-iq?fbclid=fbclid&utm_source=fb&utm_medium=paid_social"
           "&utm_campaign=Face+Tightener+Iraq&campaign_id=1&adset_id=2&ad_id=3")
    cookie = f"fb.1.{int(time.time() * 1000)}.fbclid"
    pixel(client, name="page_viewed", url=url, cid="iq-4", fbc=cookie)
    pixel(client, name="core_cod_form_opened", url=url, cid="iq-4", fbc=cookie, custom=COD)
    run_pending(client)
    assert ("AddToCart", "held", "pixel") in _rows("iq-4")
    assert "AddToCart" not in names(meta)


def test_the_cod_events_carry_no_contact_details_into_the_session(client, meta):
    cod(client, "core_cod_form_submitted", cid="iq-5", checkout={"token": "t", "email": "x@example.com", "phone": "+9647700000000"})
    run_pending(client)
    assert not (db.get_session("iq-5") or {}).get("email")


def test_the_event_names_still_map_and_unknown_ones_are_still_refused(client):
    assert tracking.PIXEL_TO_META["core_cod_form_opened"] == "AddToCart"
    assert tracking.PIXEL_TO_META["core_cod_form_submitted"] == "InitiateCheckout"
    assert cod(client, "core_cod_form_whatever").status_code == 400
