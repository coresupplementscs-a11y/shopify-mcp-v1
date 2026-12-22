"""Two kinds of order are not sales and are never sent to Meta: a free reshipment made in the admin, and
a team test order. A free first subscription month from the online checkout is a real conversion."""
import asyncio

import pytest

import config
import db
import tracking
from test_tracker import fresh_db, meta, order  # noqa: F401  (fixtures)

CLAUDE_CONNECTOR = "341262598145"        # the admin app the support reshipments are created with (Dec 19 2026)


def reship(**over):
    fields = dict(source_name=CLAUDE_CONNECTOR, total_price="0.00", subtotal_price="0.00", billing_address=None,
                  tags="do-not-ship, reship, reship-c5192")
    fields.update(over)
    return order(**fields)


def test_order(**over):
    fields = dict(source_name="4310925", tags="easysell_cod_form")
    fields.update(over)
    return order(**fields)


test_order.__test__ = False              # a helper, not a test


def process(o):
    tracking.ingest_order(o)
    asyncio.run(tracking.process_pending())
    return db.get_order(str(o["id"]))


@pytest.mark.parametrize("o,kind,why", [
    (reship(), "reship", "free reshipment"),
    (reship(source_name="shopify_draft_order"), "reship", "free reshipment"),
    (test_order(tags="easysell_cod_form, TEST"), "test", "test order"),
    (test_order(tags="easysell_cod_form, TEST-DO-NOT-SHIP"), "test", "test order"),
    (test_order(customer={"id": 1, "first_name": "TEST", "last_name": "DO NOT SHIP"}), "test", "test order"),
    (test_order(customer={"id": 1, "first_name": "Ali", "last_name": "test"}), "test", "test order"),
    (test_order(customer={"id": 1, "first_name": "Test", "last_name": "Test"}), "test", "test order"),
    (test_order(customer={"id": 1, "first_name": "Test  Test", "last_name": ""}), "test", "test order"),
])
def test_junk_is_skipped_on_purpose_with_its_reason(meta, o, kind, why):
    row = process(o)
    assert (row["status"], row["kind"]) == ("skipped", kind)
    assert why in tracking.SKIP_REASONS[kind]
    assert meta.events == []                                   # no Purchase, no InitiateCheckout
    assert not tracking.is_skipped("purchase")


@pytest.mark.parametrize("o", [
    order(total_price="0.00", subtotal_price="0.00"),          # a free first month from the online checkout
    order(source_name=CLAUDE_CONNECTOR),                       # made in the admin, but paid
    test_order(total_price="0.00"),                            # a free COD offer: not the admin
    order(customer={"id": 1, "first_name": "Testa", "last_name": "Contest"}, billing_address={"city": "x"}),
    order(tags="latest, testimonial"),
])
def test_real_sales_still_go(meta, o):
    row = process(o)
    assert row["status"] == "sent"
    assert [e for e in meta.events if e["event_name"] == "Purchase"]


def test_the_admin_sources_are_a_setting():
    assert config.ADMIN_SOURCE_NAMES == {"shopify_draft_order", CLAUDE_CONNECTOR}
