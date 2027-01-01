"""#c5570 (Dec 31 2026): paid with an express button on the product page, so no checkout_started came from
the shopper's browser and no checkout token tied the order to its ad visit. Same IP, same browser string,
one browser in the hour before: that visit is the order's."""
import db
import tracking
from test_tracker import fresh_db, iso, order as web_order   # noqa: F401  (fixtures)

IP, UA = "203.0.113.50", "Mozilla/5.0 (Linux; Android 13; SM-G990E) Chrome/131 Mobile"


def express(**over):
    return web_order(checkout_token="no-such-checkout", browser_ip=IP, client_details={"user_agent": UA},
                     email="buyer@example.com", landing_site=None, created_at=iso(10), **over)


def test_express_order_finds_its_one_browser(fresh_db):
    db.upsert_session("the-phone", ip=IP, user_agent=UA, fbp="fb.1.1.1")
    sess, how = tracking.match_session(express())
    assert how == "same_browser" and sess["client_id"] == "the-phone"


def test_two_browsers_alike_or_another_browser_never_match(fresh_db):
    db.upsert_session("other-ua", ip=IP, user_agent="Mozilla/5.0 iPhone", fbp="fb.1.1.2")
    assert tracking.match_session(express()) == ({}, "none")          # same IP, another browser
    db.upsert_session("phone-a", ip=IP, user_agent=UA, fbp="fb.1.1.3")
    db.upsert_session("phone-b", ip=IP, user_agent=UA, fbp="fb.1.1.4")
    assert tracking.match_session(express()) == ({}, "none")          # two fit: could be anyone's


import asyncio
import time as _time
from urllib.parse import urlencode

import attribution

PHONE_AD = {"utm_source": "facebook", "utm_medium": "paid", "utm_campaign": "Bladder WW", "utm_term": "B1 WORLDWIDE",
            "utm_content": "Core UroControl 7 - man in office blue shirt", "campaign_id": "120254630390410702",
            "adset_id": "120254630391110702", "ad_id": "120254630394480702", "fbclid": "IwAR0phoneclick123"}


def _phone_clicked(minutes_ago, ip=IP):
    url = "https://getcoresupps.com/products/urocontrol-sale?" + urlencode(PHONE_AD)
    at = _time.time() - minutes_ago * 60
    db.upsert_session("the-phone", ip=ip, user_agent="Mozilla/5.0 iPhone FBAN", fbp="fb.1.1.9",
                      fbc=f"fb.1.{int(at * 1000)}.IwAR0phoneclick123", landing_url=url,
                      arrival={"params": attribution.with_landing(attribution.ad_params_from_url(url)),
                               "fbclid": "IwAR0phoneclick123", "at": at})


def _mac_order():
    db.upsert_session("the-mac", ip=IP, user_agent=UA, fbp="fb.1.1.8", checkout_token="mac-checkout")
    return web_order(checkout_token="mac-checkout", browser_ip=IP, client_details={"user_agent": UA},
                     landing_site=None, created_at=iso(10))


def test_ad_clicked_on_the_phone_gets_the_sale_made_on_the_computer_at_home(fresh_db):
    _phone_clicked(16)
    o = _mac_order()
    sess, _ = tracking.match_session(o)
    got = asyncio.run(tracking.decide(o, sess, None))
    a = got["attribution"]
    assert a["meta"] and a["ad_id"] == "120254630394480702" and a.get("same_home")
    assert got["fbc"].endswith("IwAR0phoneclick123")


def test_an_old_phone_click_or_another_address_does_not(fresh_db):
    _phone_clicked(8 * 60)
    o = _mac_order()
    assert not asyncio.run(tracking.decide(o, tracking.match_session(o)[0], None))["attribution"].get("meta")
    _phone_clicked(16, ip="198.51.100.7")
    assert not asyncio.run(tracking.decide(o, tracking.match_session(o)[0], None))["attribution"].get("meta")
