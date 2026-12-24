import os
import sys
import tempfile

import httpx
import pytest

# Settings must exist before the tracker modules import config.
os.environ.update({
    "META_PIXEL_ID": "1298114545063437",
    "META_ACCESS_TOKEN": "test-token",
    "SHOPIFY_STORE": "teststore",
    "SHOPIFY_ACCESS_TOKEN": "shpat_test",
    "SHOPIFY_WEBHOOK_SECRET": "whsec_test",
    "ADMIN_TOKEN": "admin-test",
    "STORE_URL": "https://getcoresupps.com",
    "DATA_DIR": tempfile.mkdtemp(prefix="tracker-test-"),
    "META_TEST_EVENT_CODE": "",
    "ALERT_WEBHOOK_URL": "",
})
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _offline(request: httpx.Request):
    raise httpx.ConnectError(f"tests never reach {request.url.host}", request=request)


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """A test that forgets to mock Meta, Shopify or the P&L app fails like a
    network outage instead of reaching the live store, ad account or P&L."""
    import backend_checks
    import meta_ads
    import meta_capi
    import pnl
    import shopify
    for module in (meta_capi, meta_ads, shopify, pnl, backend_checks):
        monkeypatch.setattr(module, "_client", httpx.AsyncClient(transport=httpx.MockTransport(_offline)))
    meta_ads._slow.clear()              # an ad account Meta told to slow down in one test is fine in the next
    meta_ads._last_good.clear()
    meta_ads._loaded = True            # nothing read back from an earlier test's database rows


@pytest.fixture(autouse=True)
def no_earlier_deliveries():
    """(Dec 23 2026) Tests post the same event ids again and again; each starts with none seen."""
    import app
    app._delivered.clear()


@pytest.fixture(autouse=True)
def no_earlier_vitals():
    """(Dec 23 2026) Heartbeats, answer counts and the back-end checks' caches are kept in memory."""
    import backend_checks
    import vitals
    vitals.clear()
    backend_checks._meta_cache.clear()
    backend_checks._matched.clear()
    backend_checks._quick.update(db=None, at=0.0, answer=None, stale=[])
    backend_checks._exposure.update(until=0.0, result=None, key=None)


@pytest.fixture(autouse=True)
def no_earlier_picks():
    """(Dec 23 2026) Test requests carry no X-Real-IP; one test's must not turn another's watchdog red."""
    import ipstats
    ipstats.clear()
