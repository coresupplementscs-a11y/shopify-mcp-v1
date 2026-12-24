import atexit
import gc
import os
import shutil
import sqlite3
import sys
import tempfile

import httpx
import pytest


def _temp_base():
    """Where the suite keeps its temp files: D: on the PC that has one (C: is small), else the usual
    place (Railway, CI). TRACKER_TEST_TMP names another."""
    base = os.environ.get("TRACKER_TEST_TMP") or (
        r"D:\claude-work\tracker-tests-tmp" if os.name == "nt" and os.path.isdir("D:\\") else "")
    if base:
        try:
            os.makedirs(base, exist_ok=True)
        except OSError:
            return None
    return base or None


def _remove(folder: str) -> None:
    """Delete a test's temp folder. Windows keeps an open database's file, so close it first."""
    db = sys.modules.get("db")
    if db is not None and db._conn is not None:
        db._conn.close()
        db._conn = None
    shutil.rmtree(folder, ignore_errors=True)
    if os.path.exists(folder):
        gc.collect()                    # a connection a test dropped without closing
        shutil.rmtree(folder, ignore_errors=True)


_base = _temp_base()
if _base:
    tempfile.tempdir = os.environ["TEMP"] = os.environ["TMP"] = os.environ["TMPDIR"] = _base
_session_data = tempfile.mkdtemp(prefix="tracker-test-")    # the database of a test that sets up none
atexit.register(_remove, _session_data)

# Settings must exist before the tracker modules import config.
os.environ.update({
    "META_PIXEL_ID": "1298114545063437",
    "META_ACCESS_TOKEN": "test-token",
    "SHOPIFY_STORE": "teststore",
    "SHOPIFY_ACCESS_TOKEN": "shpat_test",
    "SHOPIFY_WEBHOOK_SECRET": "whsec_test",
    "ADMIN_TOKEN": "admin-test",
    "STORE_URL": "https://getcoresupps.com",
    "DATA_DIR": _session_data,
    "META_TEST_EVENT_CODE": "",
    "ALERT_WEBHOOK_URL": "",
})
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _offline(request: httpx.Request):
    raise httpx.ConnectError(f"tests never reach {request.url.host}", request=request)


@pytest.fixture
def own_temp_folder(tmp_path_factory):
    """(Dec 23 2026) Everything a test puts in the temp folder (its database above all) goes into one
    folder of its own, removed when it ends, passed or failed: 16,802 left behind had filled C:."""
    tmp_path_factory.getbasetemp()      # settled first, or pytest's own folders would land inside one test's
    usual = tempfile.gettempdir()
    folder = tempfile.mkdtemp(prefix="tracker-test-")
    tempfile.tempdir = folder
    opened, connect = [], sqlite3.connect

    def noted(*args, **kwargs):         # a failed test's traceback keeps its connections open: close them all
        opened.append(connect(*args, **kwargs))
        return opened[-1]
    sqlite3.connect = noted
    try:
        yield folder
    finally:
        sqlite3.connect = connect
        tempfile.tempdir = usual
        for conn in opened:
            try:
                conn.close()
            except sqlite3.ProgrammingError:
                pass                    # another thread's, closed by the code that opened it
        db = sys.modules.get("db")
        if db is not None and db._conn in opened:
            db._conn = None
        _remove(folder)


@pytest.fixture(autouse=True)
def no_network(own_temp_folder, monkeypatch):     # the folder first, so it goes after monkeypatch is undone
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
