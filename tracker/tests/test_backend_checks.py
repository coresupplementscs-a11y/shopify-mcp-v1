"""(Dec 23 2026) The back-end watchdog (backend_checks.py): for every check, a world where it is green and
the same world with its input broken on purpose, where it must turn amber or red."""
import asyncio
import datetime as dt
import itertools
import json
import os
import pathlib
import sqlite3
import time

import httpx
import pytest
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Route
from starlette.testclient import TestClient

import backend_checks as bc
import config
import db
import meta_ads
import tracking
import vitals
import watchdog
import worker
from test_tracker import fresh_db  # noqa: F401  (a fresh database for every test)

MAIN = config.META_PIXEL_ID
BACKUP = {"pixel_id": "1717074239276698", "token": "backup-token", "test_event_code": ""}
IPHONE = "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 Mobile/15E148"
STORE = "https://getcoresupps.com"
_ids = itertools.count(1)


@pytest.fixture(autouse=True)
def settings(monkeypatch):
    monkeypatch.setattr(config, "STORE_URL", STORE)
    monkeypatch.setattr(config, "PUBLIC_URL", "")
    monkeypatch.setattr(config, "ON_RAILWAY", False)
    monkeypatch.setattr(config, "EXTRA_PIXELS", [])
    monkeypatch.setattr(watchdog, "ADDRESS_FIX_AT", 0)
    monkeypatch.setattr(bc, "LANDING_CLICK_FIX_AT", 0)


def iso(ago: float = 600) -> str:
    return dt.datetime.fromtimestamp(time.time() - ago, dt.timezone.utc).isoformat()


def shop_order(oid: int, ago: float = 600, **over) -> dict:
    o = {"id": oid, "name": f"#c{oid}", "email": f"buyer{oid}@example.com", "phone": "(647) 555-0199",
         "created_at": iso(ago), "processed_at": iso(ago), "source_name": "web", "financial_status": "paid",
         "total_price": "59.95", "subtotal_price": "49.95", "currency": "USD", "checkout_token": f"chk{oid}",
         "browser_ip": f"203.0.113.{oid % 250}", "client_details": {"user_agent": IPHONE},
         "customer": {"id": 7000 + oid, "email": f"buyer{oid}@example.com", "first_name": "Jané"},
         "billing_address": {"first_name": "Jané", "last_name": "O'Doe", "city": "Oak Ville", "province_code": "ON",
                             "zip": "L6M 5P6", "country_code": "CA"},
         "line_items": [{"product_id": 111, "quantity": 1, "price": "59.95"}]}
    o.update(over)
    return o


def sale(oid: int, change=None, ago: float = 600, pixels=(MAIN,), order=None, event_id=None, kind="purchase") -> dict:
    """A sale as the tracker really sends it. `change(event)` breaks what was sent."""
    o = order or shop_order(oid, ago)
    db.upsert_order(o)
    db.mark_order(str(o["id"]), "sent", kind=kind)
    event = tracking.build_order_event(o, "purchase", {})
    if change:
        change(event)
    for pid in pixels:
        db.record_event("Purchase", event_id or event["event_id"], "webhook", "sent", event,
                        order_id=str(o["id"]), pixel_id=pid)
    return o


def session(o: dict, ip=None, ua=None) -> None:
    db.upsert_session(f"browser-{o['id']}", checkout_token=o["checkout_token"],
                      ip=ip or o["browser_ip"], user_agent=ua or o["client_details"]["user_agent"])


def browse(name="PageView", source="pixel", cid="v1", url=STORE + "/", ua=IPHONE, fbp="fb.1.1790000000000.123",
           fbc=None, eid=None, at=None, stored=None, status="sent", error="") -> str:
    """One browsing event as stored. `stored` moves the row's time (when the server got it)."""
    n = next(_ids)
    if eid is None:
        eid = f"{name}_sh-{n}" if source == "pixel" else f"atc_checkout_{n}" if source == "checkout" else f"lp-{n}"
    user = {k: v for k, v in (("fbp", fbp), ("fbc", fbc), ("client_user_agent", ua)) if v}
    event = {"event_name": name, "event_id": eid, "event_time": int(at if at is not None else time.time()),
             "event_source_url": url, "user_data": user}
    db.record_event(name, eid, source, status, event, client_id=cid, error=error)
    if stored is not None:
        with db._lock:
            db._c().execute("UPDATE events SET created_at=? WHERE event_id=?", (stored, eid))
    return eid


def fbc(click: str, ago: float = 60) -> str:
    return f"fb.1.{int((time.time() - ago) * 1000)}.{click}"


def check(cid: str, gate: bool = True, now: float = None) -> dict:
    got = {c["id"]: c for c in bc.data_checks(now or time.time(), gate)}[cid]
    assert got["group"] == "backend" and got["name"] == bc.NAMES[cid] and chr(0x2014) not in got["detail"]
    return got


def judged(c: dict) -> tuple:
    return c["status"], bool(c.get("blind"))


# --- A. sales ------------------------------------------------------------------------------

def test_value_is_green_when_it_is_the_order_total():
    sale(1)
    c = check("be_value")
    assert judged(c) == ("ok", False) and "the order total" in c["detail"]


@pytest.mark.parametrize("key, wrong", [("value", 59.97), ("value", 49.95), ("currency", "CAD")])
def test_value_turns_red_when_the_amount_or_currency_differs(key, wrong):
    sale(1)
    sale(2, lambda e: e["custom_data"].update({key: wrong}))
    c = check("be_value")
    assert c["status"] == "fail" and "1 of 2 sales" in c["detail"] and "#c2" in c["detail"]


def test_value_follows_the_setting_that_says_which_amount_is_sent(monkeypatch):
    monkeypatch.setattr(config, "PURCHASE_VALUE_FIELD", "subtotal_price")
    sale(1)
    assert check("be_value")["status"] == "ok" and "subtotal" in check("be_value")["detail"]


def ip_world(agree: int, total: int = 10, ago: float = 600) -> None:
    for i in range(1, total + 1):
        o = sale(i, ago=ago)
        session(o, ip=o["browser_ip"] if i <= agree else "100.64.0.9")


@pytest.mark.parametrize("agree, status", [(10, "ok"), (5, "ok"), (4, "warn"), (2, "warn"), (1, "fail"), (0, "fail")])
def test_address_compares_our_own_reading_with_shopifys(agree, status):
    ip_world(agree)
    c = check("be_ip")
    assert c["status"] == status and f"{agree} of 10 sales" in c["detail"]


def test_address_counts_the_same_ipv6_network_as_agreeing():
    for i in range(1, 6):
        o = sale(i, order=shop_order(i, browser_ip="2001:db8:5:7::1"))
        session(o, ip="2001:db8:5:7:abcd:ef01:2345:6789")
    assert check("be_ip")["status"] == "ok"
    assert not bc.same_address("2001:db8:5:7::1", "2001:db8:5:8::1")


def test_address_turns_red_when_the_sale_itself_carries_another_address():
    ip_world(10)
    sale(11, lambda e: e["user_data"].update(client_ip_address="100.64.0.9"))
    c = check("be_ip")
    assert c["status"] == "fail" and "#c11" in c["detail"] and "different address than Shopify" in c["detail"]


def test_address_needs_five_sales_and_only_counts_browsers_found_by_checkout():
    ip_world(0, total=4)
    o = sale(5)
    db.upsert_session("by-email", ip="100.64.0.9", email=o["email"])          # not tied by checkout
    c = check("be_ip")
    assert judged(c) == ("ok", True) and "(4, needs 5)" in c["detail"]


def test_address_judges_only_sales_after_the_fix_unless_the_gate_is_off(monkeypatch):
    ip_world(0, ago=7200)
    monkeypatch.setattr(watchdog, "ADDRESS_FIX_AT", time.time() - 3600)
    assert judged(check("be_ip")) == ("ok", True)
    assert check("be_ip", gate=False)["status"] == "fail"


@pytest.mark.parametrize("agree, status", [(10, "ok"), (3, "warn"), (0, "fail")])
def test_browser_compares_our_own_reading_with_shopifys(agree, status):
    for i in range(1, 11):
        session(sale(i), ua=None if i <= agree else "Mozilla/5.0 (another)")
    assert check("be_ua")["status"] == status


def test_browser_turns_red_when_the_sale_carries_another_browser():
    for i in range(1, 6):
        session(sale(i))
    sale(6, lambda e: e["user_data"].update(client_user_agent="python-requests/2"))
    c = check("be_ua")
    assert c["status"] == "fail" and "#c6" in c["detail"]


def test_customer_details_are_green_when_scrambled_metas_way():
    sale(1)
    iraqi = {"first_name": "علي", "last_name": "حسن", "city": "بغداد", "zip": "10001", "country_code": "IQ",
             "province_code": "BG", "phone": "0770 123 4567"}
    sale(2, order=shop_order(2, email=None, customer={"id": 2}, phone="0770 123 4567", billing_address=iraqi))
    c = check("be_hash")
    assert judged(c) == ("ok", False) and "2 sales (1 with an email, 2 with a phone)" in c["detail"]


@pytest.mark.parametrize("raw, country, right", [
    ("(647) 555-0199", "CA", "16475550199"), ("16475550199", "US", "16475550199"),
    ("0770 123 4567", "IQ", "9647701234567"), ("+964 0770 123 4567", "IQ", "9647701234567"),
    ("00 44 7700 900123", "GB", "447700900123"), ("+44 (0)7700 900123", "GB", "447700900123"),
    ("8 (912) 345-67-89", "RU", "79123456789"),
])
def test_the_checks_own_phone_rule(raw, country, right):
    assert right in bc.meta_phones(raw, country)


def test_a_phone_without_a_country_is_not_guessed():
    assert bc.meta_phones("0770 123 4567", "") == set()


@pytest.mark.parametrize("key, label", [("em", "email"), ("ph", "phone")])
def test_a_wrong_email_or_phone_turns_it_red(key, label):
    sale(1)
    sale(2, lambda e: e["user_data"].update({key: [bc._sha("someone-else")]}))
    c = check("be_hash")
    assert c["status"] == "fail" and f"{label}: #c2" in c["detail"]


@pytest.mark.parametrize("key, label", [("fn", "first name"), ("ln", "last name"), ("ct", "city"), ("st", "state"),
                                        ("zp", "zip"), ("country", "country")])
def test_another_wrong_or_missing_detail_turns_it_amber(key, label):
    sale(1, lambda e: e["user_data"].update({key: [bc._sha("wrong")]}))
    c = check("be_hash")
    assert c["status"] == "warn" and f"{label}: #c1" in c["detail"]
    sale(2, lambda e: e["user_data"].pop(key))
    assert f"{label} not sent: #c2" in check("be_hash")["detail"]


def test_sale_time_is_green_when_it_is_the_order_time():
    sale(1)
    assert judged(check("be_time")) == ("ok", False)


def shift(seconds):
    return lambda e: e.update(event_time=e["event_time"] + seconds)


def test_sale_time_one_off_is_amber_two_are_red():
    sale(1, shift(-1200))
    assert check("be_time")["status"] == "warn"
    sale(2, shift(-1200))
    c = check("be_time")
    assert c["status"] == "fail" and "10 min" in c["detail"]


@pytest.mark.parametrize("seconds, words", [(3600, "in the future"), (-8 * 86400, "older than the 7 days")])
def test_sale_time_in_the_future_or_too_old_is_red(seconds, words):
    sale(1, shift(seconds))
    c = check("be_time")
    assert c["status"] == "fail" and words in c["detail"]


def test_each_sale_once_per_pixel_is_green(monkeypatch):
    monkeypatch.setattr(config, "EXTRA_PIXELS", [BACKUP])
    db.kv_set(f"pixel_start:{BACKUP['pixel_id']}", "0")
    sale(1, pixels=(MAIN, BACKUP["pixel_id"]))
    c = check("be_once")
    assert judged(c) == ("ok", False) and "2 datasets exactly once" in c["detail"]


def test_a_sale_sent_under_two_ids_is_red():
    o = sale(1)
    sale(1, order=o, event_id="order_1_again")
    c = check("be_once")
    assert c["status"] == "fail" and "two IDs: #c1" in c["detail"]


def test_a_sale_a_pixel_never_got_is_red(monkeypatch):
    monkeypatch.setattr(config, "EXTRA_PIXELS", [BACKUP])
    db.kv_set(f"pixel_start:{BACKUP['pixel_id']}", "0")
    sale(1)
    c = check("be_once")
    assert c["status"] == "fail" and "never accepted" in c["detail"]


def test_a_sale_with_no_order_behind_it_is_red():
    sale(1)
    db.record_event("Purchase", "order_999", "webhook", "sent", {"user_data": {}}, order_id="999")
    c = check("be_once")
    assert c["status"] == "fail" and "no order behind it" in c["detail"]


def test_checking_never_stamps_a_backup_pixels_start(monkeypatch):
    monkeypatch.setattr(config, "EXTRA_PIXELS", [BACKUP])
    sale(1)
    check("be_once")
    assert db.kv_get(f"pixel_start:{BACKUP['pixel_id']}") is None


def shared_browser(e):
    e["user_data"].update(fbp="fb.1.1790000000000.777")


def test_sales_from_different_browsers_are_green():
    sale(1)
    session(sale(2))
    c = check("be_right_person")
    assert judged(c) == ("ok", False) and "their checkout 1" in c["detail"] and "no browsing found 1" in c["detail"]


def test_one_customer_buying_twice_on_one_browser_is_green():
    sale(1, shared_browser)
    sale(2, shared_browser, order=shop_order(2, customer={"id": 7001}))
    assert check("be_right_person")["status"] == "ok"


def test_one_browser_on_two_customers_is_amber_on_five_it_is_red():
    for i in (1, 2):
        sale(i, shared_browser, order=shop_order(i, phone=f"(647) 555-01{i:02d}"))
    c = check("be_right_person")
    assert c["status"] == "warn" and "#c1, #c2" in c["detail"]
    for i in (3, 4, 5):
        sale(i, shared_browser, order=shop_order(i, phone=f"(647) 555-01{i:02d}"))
    assert check("be_right_person")["status"] == "fail"


# --- B. browsing events ---------------------------------------------------------------------

def many(n: int, **kw) -> None:
    for i in range(n):
        browse(cid=f"v{next(_ids)}", **{"fbp": f"fb.1.1790000000000.{1000 + i}", **kw})


def test_event_names_and_ids_are_green():
    for name in ("PageView", "ViewContent", "AddToCart"):
        many(5, name=name)
    browse("AddToCart", source="checkout", cid="c")
    browse("ListicleView", source="landing", cid="l")
    assert judged(check("be_event_id")) == ("ok", False)


def test_the_server_names_an_event_as_the_store_pixel_calls_it():
    """The contract be_event_id holds the stored events to."""
    js = (pathlib.Path(__file__).parents[1] / "pixel" / "custom-pixel.js").read_text(encoding="utf-8")
    assert "id: event.id," in js
    event = tracking.ingest_pixel_event({"name": "page_viewed", "id": "sh-abc", "cid": "c1", "url": STORE}, "", IPHONE)
    assert event["event_id"] == bc.expected_id_start("pixel", "PageView") + "sh-abc"


def test_a_misnamed_event_is_red():
    many(10)
    for i in range(3):
        browse(eid=f"sh-raw-{i}", cid=f"x{i}")
    c = check("be_event_id")
    assert c["status"] == "fail" and "named differently" in c["detail"]


def test_one_id_on_two_visitors_is_amber():
    browse("ListicleView", source="landing", cid="a", eid="same")
    with db._lock:
        db._c().execute("UPDATE events SET event_name='PageView', payload=replace(payload,'ListicleView','PageView')")
    browse("ListicleView", source="landing", cid="b", eid="same")
    c = check("be_event_id")
    assert c["status"] == "warn" and "1 ID used by two" in c["detail"]


def doubled(name: str, pairs: int, singles: int, source: str = "landing") -> None:
    for i in range(pairs):
        for _ in range(2):
            browse(name, source=source, cid=f"d-{name}-{i}")
    many(singles, name=name, source=source)


def test_a_custom_event_fired_twice_is_amber():
    doubled("AdvertorialClickout", pairs=10, singles=10)
    c = check("be_event_id")
    assert c["status"] == "warn" and "AdvertorialClickout 10 of 30 (33%)" in c["detail"]


def test_a_shopping_step_fired_twice_often_is_red():
    doubled("AddToCart", pairs=12, singles=0, source="pixel")
    assert check("be_event_id")["status"] == "fail"


def test_a_few_doubles_are_fine():
    doubled("PageView", pairs=1, singles=40)
    assert check("be_event_id")["status"] == "ok"


def test_browser_ids_are_green():
    many(30)
    assert judged(check("be_fbp")) == ("ok", False)


@pytest.mark.parametrize("bad, words", [("fb.1.abc.1", "not shaped"), ("fb.1.9990000000000.5", "in the future")])
def test_misshapen_or_future_browser_ids_are_amber(bad, words):
    many(100)
    many(3, fbp=bad)
    c = check("be_fbp")
    assert c["status"] == "warn" and words in c["detail"]


@pytest.mark.parametrize("visitors, status", [(3, "ok"), (4, "warn"), (20, "fail")])
def test_a_browser_id_shared_by_many_visitors(visitors, status):
    many(30)
    for i in range(visitors):
        browse(cid=f"s{i}", fbp="fb.1.1790000000000.9")
    assert check("be_fbp")["status"] == status


def test_store_visitors_given_two_browser_ids_at_once_are_amber():
    for i in range(20):
        browse("PageView", cid=f"t{i}", fbp=f"fb.1.1790000000000.{i}")
        browse("ViewContent", cid=f"t{i}", fbp=f"fb.1.1790000000000.{500 + i if i < 4 else i}")
    c = check("be_fbp")
    assert c["status"] == "warn" and "4 of 20 store visitors" in c["detail"]


CLICK = "IwAR2abcDEFghiJKLmnop_QRS"


def landing(click_in_url: str, click_sent: str, n: int = 1, source: str = "landing") -> None:
    for _ in range(n):
        v = f"fb.1.1790000000000.{next(_ids)}"
        browse(source=source, cid=v, fbp=v, url=f"{STORE}/?fbclid={click_in_url}", fbc=fbc(click_sent))


def test_click_ids_letter_for_letter_are_green():
    landing(CLICK, CLICK, 10)
    c = check("be_fbc")
    assert judged(c) == ("ok", False) and "10 of 10" in c["detail"]


@pytest.mark.parametrize("altered", [CLICK.lower(), CLICK[:-4], CLICK + "xx"])
def test_an_altered_click_id_is_amber_then_red(altered):
    landing(CLICK, CLICK, 10)
    old = f"fb.1.1790000000000.{next(_ids)}"
    for n in (1, 3):
        while sum(1 for r in db.recent_events(200) if (r["payload"]["user_data"].get("fbc") or "").endswith(altered)) < n:
            browse(cid=old, fbp=old, url=f"{STORE}/?fbclid={CLICK}", fbc=fbc(altered), source="pixel")
        c = check("be_fbc")
        assert c["status"] == ("warn" if n == 1 else "fail") and "altered" in c["detail"]


def test_a_landing_page_sending_an_older_click_than_its_address_is_amber_then_red():
    landing(CLICK, CLICK, 100)
    landing(CLICK, "IwOldClick000000000000000", 6)
    c = check("be_fbc")
    assert c["status"] == "warn" and "6 of 106 landing page events sent an older ad click" in c["detail"]
    landing(CLICK, "IwOldClick000000000000000", 40)
    assert check("be_fbc")["status"] == "fail"


def test_a_store_page_may_keep_a_newer_click_than_an_old_tabs_address():
    for i in range(10):
        v = f"c{i}"
        browse(cid=v, url=f"{STORE}/?fbclid={CLICK}", fbc=fbc(CLICK))
        browse(cid=v, url=f"{STORE}/?fbclid=IwAnotherClick0000000000", fbc=fbc(CLICK))
    assert check("be_fbc")["status"] == "ok"


def test_a_click_is_found_in_an_older_page_of_the_same_visitor():
    browse(cid="old", url=f"{STORE}/?fbclid={CLICK}", stored=time.time() - 10 * 86400)
    browse(cid="old", url=f"{STORE}/cart", fbc=fbc(CLICK))
    c = check("be_fbc")
    assert judged(c) == ("ok", False) and "1 of 1" in c["detail"]


@pytest.mark.parametrize("bad, status", [("not-a-click", "warn"), ("fb.1.1700000000000.abc", "warn")])
def test_a_misshapen_or_very_old_click_is_amber(bad, status):
    landing(CLICK, CLICK, 20)
    for i in range(3):
        browse(cid=f"b{i}", fbc=bad)
    assert check("be_fbc")["status"] == status


def test_click_ids_with_nothing_to_compare_say_so():
    assert judged(check("be_fbc")) == ("ok", True)
    browse(cid="nourl", fbc=fbc(CLICK))
    c = check("be_fbc")
    assert judged(c) == ("ok", True) and "no page address" in c["detail"]


def visitors(n: int, ua: str) -> None:
    for _ in range(n):
        browse(cid=f"u{next(_ids)}", ua=ua)


def phones(n: int) -> None:
    for i in range(n):
        browse(cid=f"p{next(_ids)}", ua=f"{IPHONE} Version/{i}")


def test_real_browsers_are_green_in_app_ones_included():
    phones(30)
    visitors(1, "Instagram 459.1.0.33.64 (iPhone14,5; iOS 27_2_1)")
    visitors(1, "[FBAN/FB4A;FBAV/590.1.0.55.111;]")
    visitors(1, "Mozilla/5.0 (Linux; Android 14; CUBOT X30) Chrome/130")
    c = check("be_ua_events")
    assert judged(c) == ("ok", False) and "33 of 33" in c["detail"]


@pytest.mark.parametrize("bad", ["python-requests/2.31", "curl/8", "node-fetch/1", "Go-http-client/2.0",
                                 "Mozilla/5.0 HeadlessChrome/130", ""])
def test_server_and_bot_strings_are_amber(bad):
    phones(30)
    visitors(6, bad)
    c = check("be_ua_events")
    assert c["status"] == "warn" and "6 of 36" in c["detail"]


def test_mostly_bots_or_one_browser_on_nearly_everyone_is_red():
    phones(30)
    visitors(30, "python-requests/2.31")
    assert check("be_ua_events")["status"] == "fail"
    visitors(400, IPHONE)
    c = check("be_ua_events")
    assert c["status"] == "fail" and "same browser name" in c["detail"]


def test_our_own_pages_are_green():
    for url in (STORE + "/", "https://untamed.getcoresupps.com/x", "https://www.menshealthmonitor.com/10",
                "https://teststore.myshopify.com/", "https://x.netlify.app/"):
        browse(cid=url, url=url)
    assert judged(check("be_urls")) == ("ok", False)


@pytest.mark.parametrize("url", ["https://tracker-production-c839.up.railway.app/e", "https://api.getcoresupps.com/e",
                                 "http://localhost:8000/", "", "https://copycat.example/"])
def test_a_page_address_that_is_not_ours_is_amber_then_red(url):
    many(100)
    for i in range(3):
        browse(cid=f"bad{i}", url=url)
    assert check("be_urls")["status"] == "warn"
    for i in range(10):
        browse(cid=f"worse{i}", url=url)
    assert check("be_urls")["status"] == "fail"


def test_the_event_clock_is_green():
    many(20)
    assert judged(check("be_clock")) == ("ok", False)


@pytest.mark.parametrize("offset, status", [(3600, "fail"), (-8 * 86400, "fail"), (-3600, "warn")])
def test_the_event_clock_catches_a_wrong_or_late_time(offset, status):
    for i in range(10):
        browse(cid=f"k{i}", at=time.time() + offset)
    assert check("be_clock")["status"] == status


# --- D. queue and speed ----------------------------------------------------------------------

def waiting(oid: int, age: float) -> None:
    db.upsert_order(shop_order(oid))
    db.mark_order(str(oid), "failed")
    with db._lock:
        db._c().execute("UPDATE orders SET received_at=? WHERE order_id=?", (time.time() - age, str(oid)))


def test_nothing_stuck_is_green():
    sale(1)
    waiting(2, 600)
    assert judged(check("be_queue")) == ("ok", False)


@pytest.mark.parametrize("age, status", [(2400, "warn"), (3 * 3600, "fail")])
def test_a_sale_waiting_too_long(age, status):
    waiting(2, age)
    c = check("be_queue")
    assert c["status"] == status and "#c2" in c["detail"]


def test_events_meta_refused_are_grouped_by_reason_and_scrubbed():
    many(100)
    browse(cid="r1", status="failed", error="HTTP 400: Invalid parameter for jane@example.com 6475550199")
    c = check("be_queue")
    assert c["status"] == "warn" and "Invalid parameter for [email] [number] (1)" in c["detail"]
    for i in range(6):
        browse(cid=f"r{i + 2}", status="failed", error="HTTP 400: Invalid parameter")
    assert check("be_queue")["status"] == "fail"


def test_a_dropped_connection_is_not_a_refusal():
    many(50)
    browse(cid="n", status="failed", error="network: ConnectTimeout: ")
    assert check("be_queue")["status"] == "ok"


def lagged(seconds: float, n: int = 6, first: int = 1) -> None:
    for i in range(first, first + n):
        sale(i, ago=seconds)


def test_sales_reaching_meta_quickly_are_green():
    lagged(20)
    c = check("be_lag")
    assert judged(c) == ("ok", False) and "Typical 20 s" in c["detail"] and "6 sales" in c["detail"]


def test_too_few_sales_to_time_is_blind():
    lagged(20, n=4)
    assert judged(check("be_lag")) == ("ok", True)


def test_one_very_slow_sale_or_slow_typical_sales():
    lagged(20)
    sale(20, ago=2 * 3600)
    c = check("be_lag")
    assert c["status"] == "warn" and "#c20" in c["detail"]
    lagged(3600, n=20, first=30)
    assert check("be_lag")["status"] == "fail"


# --- C. Meta's own verdict -------------------------------------------------------------------

def graph(monkeypatch, answer):
    seen = []

    def handler(request: httpx.Request):
        seen.append(request)
        got = answer(request)
        return got if isinstance(got, httpx.Response) else httpx.Response(200, json=got)
    monkeypatch.setattr(meta_ads, "_client", httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    return seen


def yesterdays(n: int = 100, name: str = "PageView") -> float:
    """n events stored yesterday (UTC); returns a time inside that day."""
    start, _, _ = bc.yesterday(time.time())
    for i in range(n):
        browse(name, cid=f"y{next(_ids)}", stored=start + 3600)
    return start + 3600


def stats(at: float, **counts):
    hour = dt.datetime.fromtimestamp(at, dt.timezone(dt.timedelta(hours=-8))).strftime("%Y-%m-%dT%H:%M:%S%z")
    return {"data": [{"aggregation": "event", "start_time": hour,
                      "data": [{"value": k, "count": v} for k, v in counts.items()]}], "paging": {}}


def meta_check(fn=bc.be_meta_counts) -> dict:
    return asyncio.run(fn(time.time()))


@pytest.mark.parametrize("theirs, status", [(100, "ok"), (92, "ok"), (85, "warn"), (60, "fail"), (0, "fail"), (140, "ok")])
def test_meta_counts_are_compared_with_ours(monkeypatch, theirs, status):
    at = yesterdays()
    seen = graph(monkeypatch, lambda r: stats(at, PageView=theirs, Other=5))
    c = meta_check()
    assert c["status"] == status and not c.get("blind")
    assert ("another sender" in c["detail"]) == (theirs == 140)      # more than we sent is said, never a fault
    r = seen[0]
    assert r.method == "GET" and r.url.path.endswith(f"/{MAIN}/stats")
    assert r.url.params["aggregation"] == "event" and r.url.params["event_source"] == "SERVER_ONLY"
    assert int(r.url.params["end_time"]) - int(r.url.params["start_time"]) == 86400
    assert r.headers["authorization"] == "Bearer test-token" and "access_token" not in r.url.params


@pytest.mark.parametrize("answer", [httpx.Response(400, json={"error": {"message": "(#100) no", "code": 100}}),
                                    {"data": []}])
def test_meta_counts_go_blind_when_meta_cannot_be_read(monkeypatch, answer):
    yesterdays()
    graph(monkeypatch, lambda r: answer)
    assert judged(meta_check()) == ("ok", True)


def refusal(message="(#100) Missing Permission", code=100):
    return httpx.Response(400, json={"error": {"message": message, "code": code}})


def by_token(monkeypatch, events, ads):
    """Meta answering each of the two tokens differently; returns the bearer of every call."""
    monkeypatch.setattr(config, "META_ADS_TOKEN", "ads-secret")
    seen = graph(monkeypatch, lambda r: ads if r.headers["authorization"] == "Bearer ads-secret" else events)
    return lambda: [r.headers["authorization"].split()[1] for r in seen]


@pytest.mark.parametrize("message, code", [("(#100) Missing Permission", 100), ("(#200) Permissions error", 200),
                                           ("(#10) Not allowed", 10)])
def test_meta_counts_fall_back_to_the_ads_token_when_the_first_is_refused(monkeypatch, message, code):
    at = yesterdays()
    asked = by_token(monkeypatch, refusal(message, code), stats(at, PageView=60))
    c = meta_check()
    assert c["status"] == "fail" and not c.get("blind") and "Meta counted 60" in c["detail"]     # judged
    assert asked() == ["test-token", "ads-secret"]


def test_meta_counts_say_both_tokens_were_tried_and_show_neither(monkeypatch):
    yesterdays()
    asked = by_token(monkeypatch, refusal("(#100) Missing Permission for test-token"),
                     refusal("(#200) ads-secret EAAGabc123def456 lacks permission", 200))
    c = meta_check()
    assert judged(c) == ("ok", True) and asked() == ["test-token", "ads-secret"]
    assert "tried both tokens" in c["detail"] and "META_ADS_TOKEN: (#200)" in c["detail"]
    assert not any(t in c["detail"] for t in ("test-token", "ads-secret", "EAAG"))


def test_meta_counts_say_there_is_only_one_token(monkeypatch):
    yesterdays()
    monkeypatch.setattr(config, "META_ADS_TOKEN", "")
    seen = graph(monkeypatch, lambda r: refusal())
    c = meta_check()
    assert judged(c) == ("ok", True) and len(seen) == 1
    assert "Missing Permission" in c["detail"] and "no separate META_ADS_TOKEN" in c["detail"]


def test_meta_counts_keep_the_ads_token_out_of_it_for_other_errors(monkeypatch):
    yesterdays()
    asked = by_token(monkeypatch, refusal("(#4) Application request limit reached", 4), {"data": []})
    c = meta_check()
    assert judged(c) == ("ok", True) and "request limit" in c["detail"]
    assert asked() == ["test-token"]


def test_meta_counts_are_asked_once_in_hours(monkeypatch):
    at = yesterdays()
    seen = graph(monkeypatch, lambda r: stats(at, PageView=100))
    meta_check()
    meta_check()
    assert len(seen) == 1


QUALITY = {"web": [{"event_name": "Purchase", "data_freshness": {"upload_frequency": "real_time"},
                    "dedupe_key_feedback": [{"dedupe_key": "event_id",
                                             "server_events_with_dedupe_key": {"percentage": 100}}],
                    "event_match_quality": {"diagnostics": []}}]}


def test_metas_quality_report_without_issues_is_green(monkeypatch):
    seen = graph(monkeypatch, lambda r: QUALITY)
    c = meta_check(bc.be_meta_view)
    assert judged(c) == ("ok", False)
    assert "Purchase: 100% can be de-duplicated, arrives live" in c["detail"]
    assert seen[0].url.path.endswith("/dataset_quality") and seen[0].url.params["dataset_id"] == MAIN


def test_a_problem_meta_lists_is_amber_in_metas_words(monkeypatch):
    bad = json.loads(json.dumps(QUALITY))
    bad["web"][0]["event_match_quality"]["diagnostics"] = [{"name": "Server sending mismatched IP addresses",
                                                            "percentage": 61.5}]
    graph(monkeypatch, lambda r: bad)
    c = meta_check(bc.be_meta_view)
    assert c["status"] == "warn"
    assert "Meta says (62% of Purchase): Server sending mismatched IP addresses" in c["detail"]


def test_metas_quality_report_unreadable_is_blind(monkeypatch):
    graph(monkeypatch, lambda r: httpx.Response(403, json={"error": {"message": "(#200) no permission"}}))
    c = meta_check(bc.be_meta_view)
    assert judged(c) == ("ok", True) and "no permission" in c["detail"]


# --- D. the machine ----------------------------------------------------------------------------

def cgroup(monkeypatch, tmp_path, used_mb: int, limit_mb: int = 1000, cache_mb: int = 0) -> None:
    (tmp_path / "memory.current").write_text(str((used_mb + cache_mb) * 1048576))
    (tmp_path / "memory.max").write_text(str(limit_mb * 1048576))
    (tmp_path / "memory.stat").write_text(f"anon 1\ninactive_file {cache_mb * 1048576}\n")
    monkeypatch.setattr(bc, "CGROUP", tmp_path)


@pytest.mark.parametrize("used, status", [(400, "ok"), (750, "ok"), (760, "warn")])
def test_memory_against_the_containers_limit(monkeypatch, tmp_path, used, status):
    cgroup(monkeypatch, tmp_path, used, cache_mb=200)                 # droppable file cache isn't "used"
    c = bc.be_process(time.time())
    assert judged(c) == (status, False) and f"{used} of 1,000 MB" in c["detail"]


def test_no_memory_figures_is_blind(monkeypatch, tmp_path):
    monkeypatch.setattr(bc, "CGROUP", tmp_path / "nowhere")
    assert judged(bc.be_process(time.time())) == ("ok", True)


def test_restarts_without_a_new_version():
    now = time.time()
    for i, commit in enumerate(["aaa1111", "bbb2222", "ccc3333"]):     # three deploys: all planned
        vitals.mark_boot(commit, now - 3000 + i)
    assert bc.be_process(now)["status"] == "ok"
    vitals.mark_boot("ccc3333", now - 200)
    assert bc.be_process(now)["status"] == "warn"
    vitals.mark_boot("ccc3333", now - 100)
    vitals.mark_boot("ccc3333", now - 10)
    c = bc.be_process(now)
    assert c["status"] == "fail" and "3 restarts" in c["detail"]


def test_each_start_of_the_server_is_noted(monkeypatch):
    monkeypatch.setenv("RAILWAY_GIT_COMMIT_SHA", "abcdef1234567")
    monkeypatch.setattr(worker, "start", lambda: [])
    import app
    app.mcp._session_manager = None
    with TestClient(app.create_app()):
        pass
    assert [m["commit"] for m in vitals.boot_marks()] == ["abcdef1"]


def registered(**ages):
    """Jobs with their usual intervals, each last run `age` seconds ago, on a server up for a day."""
    vitals.started_at = time.time() - 86400
    for name, interval in worker._intervals().items():
        vitals.register(name, interval)
        vitals._beats[name] = {"at": time.time() - ages.get(name.replace(" ", "_"), 1), "done": 0}


@pytest.fixture
def uptime():
    was = vitals.started_at
    yield
    vitals.started_at = was


def test_jobs_on_time_are_green(uptime):
    registered(send=170, backend=3 * 1800 - 60)
    assert judged(bc.be_jobs(time.time())) == ("ok", False)


@pytest.mark.parametrize("ages, status, words", [
    ({"reconcile": 3 * 600 + 60}, "warn", "double-checking orders"),
    ({"creative_db": 4 * 10800}, "warn", "flagging ads"),
    ({"send": 900}, "fail", "sending sales"),
    ({"poll": 900}, "fail", "reading new orders"),
])
def test_a_job_three_intervals_late(uptime, ages, status, words):
    registered(**ages)
    c = bc.be_jobs(time.time())
    assert c["status"] == status and words in c["detail"]


def test_no_jobs_in_this_copy_is_blind():
    assert judged(bc.be_jobs(time.time())) == ("ok", True)


def test_a_job_gets_its_intervals_after_a_restart(uptime):
    vitals.started_at = time.time() - 100
    vitals.register("retention", 3600)
    db.kv_set("beat:retention", json.dumps({"at": time.time() - 86400}))
    assert bc.be_jobs(time.time())["status"] == "ok"


def one_pass(monkeypatch, fn, name="job"):
    async def stop(_):
        raise asyncio.CancelledError
    monkeypatch.setattr(asyncio, "sleep", stop)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(worker._loop(name, 1, fn))


def test_a_good_pass_writes_a_heartbeat_a_failed_one_does_not(monkeypatch):
    async def good():
        return {"sent": 2, "skipped": 1}

    async def bad():
        raise RuntimeError("boom")
    one_pass(monkeypatch, good, "good")
    one_pass(monkeypatch, bad, "bad")
    assert vitals.last_beat("good") > 0 and vitals.last_beat("bad") == 0
    assert json.loads(db.kv_get("beat:good"))["done"] == 3


def test_a_heartbeat_that_fails_never_breaks_the_job(monkeypatch):
    def broken(*a):
        raise RuntimeError("disk")
    monkeypatch.setattr(db, "kv_set", broken)
    vitals.beat("x")
    monkeypatch.setattr(vitals, "beat", broken)

    async def fn():
        return 1
    one_pass(monkeypatch, fn)                                        # reaches the sleep: the loop goes on


def disk(monkeypatch, free_mb: float):
    import collections
    usage = collections.namedtuple("usage", "total used free")
    monkeypatch.setattr(bc.shutil, "disk_usage", lambda p: usage(5000 * 1048576, 0, int(free_mb * 1048576)))


def test_a_sound_database_is_green(monkeypatch):
    disk(monkeypatch, 4000)
    sale(1)
    c = bc.be_db(time.time())
    assert judged(c) == ("ok", False) and "passed its own health check" in c["detail"]
    assert "after a day" in c["detail"] and "being cleared" in c["detail"]


def test_a_damaged_database_is_red(monkeypatch):
    with db._lock:
        db._c().execute("CREATE TABLE junk (a INTEGER, b TEXT)")
        db._c().execute("CREATE INDEX junk_b ON junk(b)")
        db._c().executemany("INSERT INTO junk VALUES (?,?)", [(i, f"{i:06d}" * 20) for i in range(3000)])
        db._c().execute("PRAGMA wal_checkpoint(TRUNCATE)")
        root = db._c().execute("SELECT rootpage FROM sqlite_master WHERE name='junk_b'").fetchone()[0]
        size = db._c().execute("PRAGMA page_size").fetchone()[0]
    db._conn.close()
    db._conn = None
    with open(db.DB_PATH, "r+b") as f:                  # the index no longer matches its table
        f.seek((root - 1) * size + 100)
        f.write(b"\x00" * (size - 100))
    assert bc.quick_check() not in ("ok", "")
    disk(monkeypatch, 4000)
    bc._quick.update(db=db.DB_PATH, at=time.time(), answer=bc.quick_check(), stale=[])
    assert bc.be_db(time.time())["status"] == "fail"


def test_a_health_check_that_takes_too_long_is_blind(monkeypatch):
    for i in range(300):
        browse(cid=f"z{i}")
    monkeypatch.setattr(bc, "QUICK_CHECK_LIMIT", -1)
    disk(monkeypatch, 4000)
    c = bc.be_db(time.time())
    assert judged(c) == ("ok", True) and "takes too long" in c["detail"]


def test_old_rows_that_were_never_cleared_are_amber(monkeypatch):
    disk(monkeypatch, 4000)
    db.upsert_session("ancient")
    with db._lock:
        db._c().execute("UPDATE sessions SET last_seen=?", (time.time() - 45 * 86400,))
    c = bc.be_db(time.time())
    assert c["status"] == "warn" and "visitor sessions go back 45 days (kept for 30)" in c["detail"]


@pytest.mark.parametrize("free_days, status", [(400, "ok"), (40, "warn"), (10, "fail")])
def test_days_left_on_the_volume_at_the_rate_it_grows(monkeypatch, free_days, status):
    size = os.path.getsize(db.DB_PATH)
    daily = max(1, size // 4)
    db.kv_set(bc.SIZE_KEY, json.dumps([[time.time() - 2 * 86400, size - 2 * daily]]))
    disk(monkeypatch, (daily * free_days + daily / 2) / 1048576)
    c = bc.be_db(time.time())
    assert c["status"] == status and "room for" in c["detail"]


class Unread(httpx.AsyncByteStream):
    async def __aiter__(self):
        raise AssertionError("a response body was read")
        yield b""


def site(monkeypatch, open_paths=(), health=200, fail=False):
    monkeypatch.setattr(config, "PUBLIC_URL", "https://tracker.example")
    seen = []

    def handler(request: httpx.Request):
        seen.append(request)
        if fail:
            raise httpx.ConnectError("down", request=request)
        url = str(request.url)
        if request.url.path == "/health":
            return httpx.Response(health, stream=Unread())
        if url in open_paths:
            return httpx.Response(200, stream=Unread())
        return httpx.Response(404 if request.url.host == "api.getcoresupps.com" else 401, stream=Unread())
    monkeypatch.setattr(bc, "_client", httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    bc._exposure.update(until=0.0, result=None, key=None)
    return seen


def exposure() -> dict:
    return asyncio.run(bc.be_exposure(time.time()))


def test_private_pages_refused_is_green_and_cached(monkeypatch):
    seen = site(monkeypatch)
    c = exposure()
    assert judged(c) == ("ok", False) and "refused" in c["detail"]
    assert all(r.method == "GET" and "authorization" not in r.headers and not r.url.query for r in seen)
    n = len(seen)
    assert exposure() == c and len(seen) == n                        # asked once an hour


@pytest.mark.parametrize("url", ["https://api.getcoresupps.com/admin/net", "https://api.getcoresupps.com/hub",
                                 "https://tracker.example/hub/api/watchdog", "https://tracker.example/admin/backup"])
def test_a_private_page_that_answers_is_red(monkeypatch, url):
    site(monkeypatch, open_paths=(url,))
    c = exposure()
    assert c["status"] == "fail" and httpx.URL(url).path in c["detail"]


@pytest.mark.parametrize("kw", [{"fail": True}, {"health": 403}])
def test_addresses_that_cannot_be_reached_are_blind(monkeypatch, kw):
    site(monkeypatch, **kw)
    assert judged(exposure()) == ("ok", True)


def test_a_local_copy_asks_nobody(monkeypatch):
    seen = site(monkeypatch)
    monkeypatch.setattr(config, "PUBLIC_URL", "")
    monkeypatch.delenv("RAILWAY_PUBLIC_DOMAIN", raising=False)
    assert judged(exposure()) == ("ok", True) and seen == []


def answers(ok: int = 0, errors: int = 0, path: str = "/e") -> None:
    for status, n in ((204, ok), (500, errors)):
        for _ in range(n):
            vitals.note_answer(path, status)


@pytest.mark.parametrize("ok, errors, status, is_blind", [
    (1000, 0, "ok", False), (1000, 2, "ok", False), (1000, 6, "warn", False), (100, 10, "fail", False),
    (10, 0, "ok", True),
])
def test_server_errors_on_the_event_paths(ok, errors, status, is_blind):
    answers(ok, errors)
    assert judged(bc.be_errors(time.time())) == (status, is_blind)


def test_errors_on_other_pages_are_told_apart_and_kept_over_a_restart():
    answers(1000)
    answers(errors=9, path="/hub/api/orders")
    c = bc.be_errors(time.time())
    assert c["status"] == "ok" and "9 on other pages" in c["detail"]
    vitals._hours.clear()
    vitals._restored["db"] = None                                   # a restart
    assert "1,000 answers" in bc.be_errors(time.time())["detail"]


def app_with_errors():
    async def fine(request):
        return PlainTextResponse("fine", headers={"x-mine": "1"})

    async def boom(request):
        raise RuntimeError("boom")
    from starlette.middleware import Middleware
    return Starlette(routes=[Route("/e", fine), Route("/lp", boom)], middleware=[Middleware(vitals.CountAnswers)])


def test_counting_changes_no_answer_and_counts_crashes():
    client = TestClient(app_with_errors(), raise_server_exceptions=False)
    r = client.get("/e")
    assert (r.status_code, r.text, r.headers["x-mine"]) == (200, "fine", "1")
    assert client.get("/lp").status_code == 500
    with pytest.raises(RuntimeError):
        TestClient(app_with_errors()).get("/lp")                     # the same exception comes out
    assert vitals.answers(time.time() - 3600)["events"] == [1, 0, 2, 2]


def test_a_broken_counter_never_breaks_a_request(monkeypatch):
    def broken(*a):
        raise RuntimeError("counter")
    monkeypatch.setattr(vitals, "path_group", broken)
    client = TestClient(app_with_errors(), raise_server_exceptions=False)
    assert client.get("/e").text == "fine" and client.get("/lp").status_code == 500


def blind_one(cid="x", name="A check"):
    return {"id": cid, "name": name, "status": "ok", "detail": "", "blind": True}


def test_blind_checks_are_listed_and_amber_after_three_days():
    now = time.time()
    assert bc.be_blind(now, [{"id": "a", "name": "A", "status": "ok"}])["detail"] == "Every check could judge."
    c = bc.be_blind(now, [blind_one()])
    assert c["status"] == "ok" and "A check" in c["detail"]
    assert bc.be_blind(now + 71 * 3600, [blind_one()])["status"] == "ok"
    c = bc.be_blind(now + 73 * 3600, [blind_one()])
    assert c["status"] == "warn" and "3 days" in c["detail"]


def test_being_able_to_judge_once_starts_the_three_days_again():
    now = time.time()
    bc.be_blind(now, [blind_one()])
    bc.be_blind(now + 3600, [])
    assert bc.be_blind(now + 100 * 3600, [blind_one()])["status"] == "ok"


# --- the run ----------------------------------------------------------------------------------

def run(**kw) -> dict:
    return {c["id"]: c for c in asyncio.run(bc.run(**kw))}


def test_one_run_gives_every_check_once_in_order_and_names_the_tracking_blind_ones_too():
    got = asyncio.run(bc.run(tracking_checks=(blind_one("visitor_ips", "Visitors' own addresses"),)))
    assert [c["id"] for c in got] == list(bc.NAMES)
    assert "Visitors' own addresses" in got[-1]["detail"]
    assert all(c["group"] == "backend" for c in got)


@pytest.mark.parametrize("cid", ["be_value", "be_process", "be_db", "be_meta_view", "be_blind"])
def test_a_crashing_check_is_red_and_stops_no_other(monkeypatch, cid):
    def boom(*a):
        raise KeyError("jane@example.com")
    monkeypatch.setattr(bc, cid, boom)
    got = run()
    assert got[cid]["status"] == "fail" and got[cid]["detail"] == "This check crashed (KeyError)."
    assert set(got) == set(bc.NAMES) and sum(c["status"] == "fail" for c in got.values()) == 1


def test_an_unreadable_database_fails_the_checks_that_read_it(monkeypatch):
    def boom():
        raise sqlite3.OperationalError("locked")
    monkeypatch.setattr(bc, "_connect", boom)
    got = run()
    assert all(got[c]["status"] == "fail" for c in bc.DATA_CHECKS) and set(got) == set(bc.NAMES)


def test_a_crashing_tracking_check_is_recorded_and_the_rest_run(monkeypatch):
    def boom(now):
        raise ZeroDivisionError
    monkeypatch.setattr(watchdog, "_stripped_check", boom)
    monkeypatch.setattr(watchdog, "_landing_pages_check", boom)
    by = {c["id"]: c for c in asyncio.run(watchdog.run_checks())}
    for cid in ("stripped", "landing_pages"):
        assert by[cid]["status"] == "fail" and by[cid]["detail"] == "This check crashed (ZeroDivisionError)."
        assert "group" not in by[cid]
    assert by["first_visit"]["status"] == "ok" and "be_blind" in by


def test_the_checks_change_nothing_that_is_sent(meta_calls):
    sale(1, lambda e: e["custom_data"].update(value=1.0))
    session(sale(2), ip="100.64.0.9")
    many(20)

    def snapshot():
        return [[tuple(r) for r in db._c().execute(f"SELECT * FROM {t} ORDER BY 1")]
                for t in ("events", "orders", "sessions", "proposals")]
    before = snapshot()
    run(gate=False)
    assert snapshot() == before and meta_calls == []


@pytest.fixture
def meta_calls(monkeypatch):
    import meta_capi
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(200, json={"events_received": 1})
    monkeypatch.setattr(meta_capi, "_client", httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    return calls


def test_no_customer_detail_ever_reaches_a_verdict():
    for i in range(1, 7):
        o = sale(i, lambda e: (e["user_data"].update(em=["x"], ph=["y"], fn=["z"], client_ip_address="100.64.0.9"),
                               e["custom_data"].update(value=1.0)), pixels=(MAIN,))
        session(o, ip="100.64.0.9", ua="Mozilla/5.0 other")
        browse(cid=f"q{i}", status="failed", error=f"HTTP 400: bad {o['email']} at {o['browser_ip']} +1 647 555 0199")
    text = " ".join(c["detail"] for c in run(gate=False).values())
    for private in ("@example.com", "555", "203.0.113", "100.64", "Jané", "O'Doe", "Oak Ville", "L6M"):
        assert private not in text, private


# --- the hub -----------------------------------------------------------------------------------

def test_the_hub_keeps_the_two_verdicts_apart_and_old_runs_have_no_back_end_data():
    import hub
    ok = {"id": "a", "name": "A", "status": "ok", "detail": "fine"}
    db.add_watchdog_run("warn", [{**ok, "status": "warn", "detail": "old"}])                 # before this existed
    db.add_watchdog_run("fail", [ok, {**ok, "id": "be_ip", "status": "fail", "detail": "wrong", "group": "backend"},
                                 {**ok, "id": "be_ua", "group": "backend", "blind": True}])
    st = asyncio.run(hub._status())
    assert (st["level"], st["headline"], st["reasons"]) == ("ok", "All good", [])
    assert [t["status"] for t in st["timeline"]] == ["warn", "ok"]
    back = st["backend"]
    assert (back["level"], back["headline"], back["reasons"]) == ("fail", "Something is broken", ["wrong"])
    assert [t["status"] for t in back["timeline"]] == ["none", "fail"]
    assert [c["id"] for c in st["checks"]] == ["a"] and [c["id"] for c in back["checks"]] == ["be_ip", "be_ua"]
    assert back["checks"][1]["blind"] is True


def test_an_alert_says_it_is_about_the_back_end():
    assert watchdog.label({"name": "Nothing stuck", "group": "backend"}) == "Back end: Nothing stuck"
    assert watchdog.label({"name": "Storefront pixel"}) == "Storefront pixel"


def test_the_pc_alarm_toasts_a_red_back_end_check(monkeypatch):
    import importlib.util
    path = pathlib.Path(__file__).parents[1] / "pc-watchdogs" / "tracker_alarm.py"
    spec = importlib.util.spec_from_file_location("tracker_alarm_copy", path)
    alarm = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(alarm)
    checks = [{"name": "Nothing stuck", "status": "fail", "detail": "3 h", "group": "backend"},
              {"name": "Storefront pixel", "status": "fail", "detail": "quiet"},
              {"name": "Event clock", "status": "warn", "detail": "late", "group": "backend"}]
    monkeypatch.setattr(alarm, "healthy", lambda: True)              # nothing is asked of the live tracker
    monkeypatch.setattr(alarm, "internal_watchdog_late", lambda: [])
    monkeypatch.setattr(alarm, "get", lambda *a, **k: (200, json.dumps(
        {"runs": [{"at": time.time(), "checks": checks}]}).encode()))
    assert alarm.problems() == ["Back end: Nothing stuck: 3 h", "Storefront pixel: quiet"]


def test_a_standing_back_end_red_does_not_silence_a_tracking_failure(monkeypatch):
    alerts = []

    async def fake_alert(message, key):
        alerts.append((key, message))
    monkeypatch.setattr(worker, "alert", fake_alert)
    ok = {"id": "a", "name": "Pixel", "status": "ok", "detail": "d"}
    back = {"id": "be_ip", "name": "Address", "status": "fail", "detail": "d", "group": "backend"}
    for checks in ([ok, back], [ok, back], [{**ok, "status": "fail"}, back], [{**ok, "status": "fail"}, back]):
        asyncio.run(watchdog._alert_newly_red(checks, "ok"))
    assert [k for k, _ in alerts] == ["watchdog_backend", "watchdog"]
    assert alerts[0][1] == "Watchdog: Back end: Address: d" and alerts[1][1] == "Watchdog: Pixel: d"


def test_events_built_by_the_landing_code_send_no_older_click(monkeypatch):
    """A returning visitor: the cookie still holds the last click, the page link names the new one."""
    import landing as pages
    old = fbc("IwOldClick000000000000000", ago=70000)

    def stored(make_fbc) -> None:
        for i in range(30):
            v = f"fb.1.1790000000000.{next(_ids)}"
            url = f"{STORE}/?fbclid={CLICK}{i}"
            p = {"name": "PageView", "id": f"lp-{v}", "url": url, "fbc": old, "fbp": v}
            sent = make_fbc(p, url)
            browse(source="landing", cid=v, fbp=v, url=url, fbc=sent)

    stored(lambda p, url: p["fbc"])                                  # the rule before: the cookie first
    c = check("be_fbc")
    assert c["status"] == "fail" and "30 of 30 landing page events sent an older ad click" in c["detail"]
    monkeypatch.setattr(bc, "LANDING_CLICK_FIX_AT", time.time() + 60)     # sent before the fix: not judged
    assert "older" not in check("be_fbc")["detail"]
    monkeypatch.setattr(bc, "LANDING_CLICK_FIX_AT", 0)
    with db._lock:
        db._c().execute("DELETE FROM events")
    stored(lambda p, url: pages.build_event(p, "203.0.113.9", IPHONE)["user_data"]["fbc"])
    c = check("be_fbc")
    assert judged(c) == ("ok", False) and "30 of 30 click IDs" in c["detail"] and "older" not in c["detail"]


# --- Dec 30 2026: websites Meta blocks -----------------------------------------------------------

BLOCK = {"key": "tiered_enforcement_full_blocking_web_actions", "result": "failed",
         "title": "Your websites will be blocked from sharing data with Meta",
         "description": "Some website data will be blocked in 28 days. Blocked websites: uro.getcoresupps.com"}


@pytest.mark.parametrize("checks, status, words", [
    ([], "ok", "can't judge"),
    ([{"key": "pixel_new_domains_detected", "result": "failed", "title": "Confirm domains"}], "ok", "pixel_new_domains"),
    ([BLOCK], "warn", "known since Dec 30"),
    ([{**BLOCK, "description": "Blocked websites: uro.getcoresupps.com, scalp.getcoresupps.com"}], "warn", "new site"),
    ([{**BLOCK, "description": "Blocked websites: getcoresupps.com"}], "fail", "STORE"),
])
def test_websites_meta_blocks(monkeypatch, checks, status, words):
    seen = graph(monkeypatch, lambda r: {"data": checks})
    c = meta_check(bc.be_meta_blocking)
    assert c["status"] == status and words in c["detail"] and bool(c.get("blind")) == (status == "ok")
    assert seen[0].url.path.endswith(f"/{MAIN}/da_checks")


def test_websites_meta_blocks_unreadable_is_blind(monkeypatch):
    graph(monkeypatch, lambda r: httpx.Response(403, json={"error": {"message": "(#200) no permission"}}))
    assert judged(meta_check(bc.be_meta_blocking)) == ("ok", True)
