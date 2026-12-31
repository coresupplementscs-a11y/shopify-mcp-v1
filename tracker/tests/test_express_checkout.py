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
