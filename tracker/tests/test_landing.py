"""Landing pages (listicles, quiz) post their own Meta events to /lp; the tracker
sends the server copy to Core Club with the browser's event id."""
import json
import time

import pytest

import landing
from test_tracker import client, fresh_db, meta, run_pending  # noqa: F401  (fixtures)

PAGE = "https://fertilityinmen.netlify.app/?utm_source=facebook&ad_id=A1&fbclid=IwAR" + "x" * 60


def post(client, **payload):
    base = {"name": "ReportRead", "id": f"rr_{time.time_ns()}", "ts": int(time.time() * 1000), "url": PAGE,
            "fbp": "fb.1.10.99", "content_name": "SpermFuel+ listicle", "percent": 50}
    base.update(payload)
    return client.post("/lp", content=json.dumps(base),
                       headers={"user-agent": "Mozilla/5.0 (iPhone) FBAN/FBIOS", "x-forwarded-for": "203.0.113.9"})


def test_a_read_reaches_core_club_once_with_the_browsers_event_id(client, meta):
    assert post(client, id="rr_abc").status_code == 204
    run_pending(client)
    assert [p for p, _, _ in meta.calls] == ["1298114545063437"]          # Core Club only, where the browser pair is
    ev = meta.events[0]
    assert ev["event_name"] == "ReportRead" and ev["event_id"] == "rr_abc"
    assert ev["action_source"] == "website" and ev["event_source_url"] == PAGE
    assert ev["custom_data"] == {"content_name": "SpermFuel+ listicle", "percent": 50}
    ud = ev["user_data"]
    assert ud["fbp"] == "fb.1.10.99" and ud["fbc"].endswith(".IwAR" + "x" * 60)  # made from the link's fbclid
    assert ud["client_user_agent"].startswith("Mozilla") and "client_ip_address" in ud


def test_the_landing_page_and_the_store_share_one_identity(client, meta):
    # Nov 14 2026: the page's own _fbp is its external_id; its store links carry it as core_fbp, and the
    # store's events and the Purchase then carry the same external_id.
    import hashlib
    import attribution
    import db
    import tracking
    lfbp = "fb.2.1794347994410.52918809525628305"
    assert post(client, name="PageView", id="PageView_abc", fbp=lfbp).status_code == 204       # server PageView
    run_pending(client)
    sent = [e for e in meta.events if e["event_name"] == "PageView"]
    want = hashlib.sha256(lfbp.encode()).hexdigest()
    assert len(sent) == 1 and sent[0]["event_id"] == "PageView_abc" and sent[0]["user_data"]["external_id"] == [want]
    url = "https://getcoresupps.com/products/spermfuel?ad_id=1&fbclid=AbCdEfGhIjKlMnOp123&core_fbp=" + lfbp
    assert attribution.landing_fbp_of(url) == lfbp
    assert attribution.landing_fbp_of(url.replace(lfbp, "not-an-fbp")) == ""                    # never trusted blindly
    assert attribution.landing_fbp_of("https://getcoresupps.com/") == ""
    sess = db.upsert_session("cl-stitch", fbp="fb.1.1794348029964.900051130", landing_fbp=attribution.landing_fbp_of(url))
    assert want in tracking.session_user_data(sess)["external_id"]
    again = db.upsert_session("cl-stitch", landing_fbp="")                                       # a later page keeps it
    assert again["landing_fbp"] == lfbp


def test_a_link_without_a_click_keeps_the_cookies_and_link_tags_never_go(client, meta):
    post(client, url="https://fertilityinmen.netlify.app/", fbc="fb.1.1791179139300.IwRealClick" + "y" * 50)
    post(client, url="https://fertilityinmen.netlify.app/?fbclid=fbY2xjawUwwcxyWJ0")
    run_pending(client)
    assert meta.events[0]["user_data"]["fbc"] == "fb.1.1791179139300.IwRealClick" + "y" * 50
    assert "fbc" not in meta.events[1]["user_data"]


# --- the page link's click against the cookie's (Dec 23 2026: the landing side agrees with the store side) ---

OLD_COOKIE = "fb.1.1791179139300.IwOldClick" + "p" * 50
NEW_CLICK = "IwNewClick" + "n" * 50


def built(link: str, cookie: str, now: float = 1791300000.0) -> str:
    url = "https://fertilityinmen.netlify.app/" + (f"?utm_source=facebook&fbclid={link}" if link else "")
    event = landing.build_event({"name": "PageView", "id": "p1", "url": url, "fbc": cookie}, "203.0.113.9", "UA", now)
    return event["user_data"].get("fbc", "")


def test_a_newer_click_in_the_link_replaces_the_cookies_older_one():
    assert built(NEW_CLICK, OLD_COOKIE) == f"fb.1.1791300000000.{NEW_CLICK}"
    assert built(NEW_CLICK, "") == f"fb.1.1791300000000.{NEW_CLICK}"


def test_the_same_click_in_both_keeps_the_cookie_and_its_time():
    cookie = f"fb.1.1791179139300.{NEW_CLICK}"
    assert built(NEW_CLICK, cookie) == cookie


@pytest.mark.parametrize("other", [NEW_CLICK.lower(), NEW_CLICK[:-3], NEW_CLICK + "z", "x.y." + NEW_CLICK])
def test_the_click_is_compared_whole_and_with_its_capitals(other):
    assert built(NEW_CLICK, f"fb.1.1791179139300.{other}") == f"fb.1.1791300000000.{NEW_CLICK}"


@pytest.mark.parametrize("link", ["", "fbclid", "{{fbclid}}", "fbY2xjawUwwcxyWJ0", "short"])
def test_a_link_with_no_real_click_keeps_the_cookie(link):
    assert built(link, OLD_COOKIE) == OLD_COOKIE
    assert built(link, "") == ""


def test_an_organic_links_click_never_replaces_an_ads_click():
    def organic(cookie: str) -> str:
        url = f"https://fertilityinmen.netlify.app/?utm_source=ig&utm_medium=social&utm_content=link_in_bio&fbclid={NEW_CLICK}"
        event = landing.build_event({"name": "PageView", "id": "p1", "url": url, "fbc": cookie}, "203.0.113.9", "UA",
                                    1791300000.0)
        return event["user_data"].get("fbc", "")
    assert organic(OLD_COOKIE) == OLD_COOKIE                            # the ad's click stays
    assert organic("") == f"fb.1.1791300000000.{NEW_CLICK}"             # no ad click to keep: the link's own


def test_quiz_complete_carries_nothing_but_its_name(client, meta):
    post(client, name="QuizComplete", status="RUNNING ON EMPTY", content_name="LOW DRIVE", percent=80,
         url="https://spermfuel-quiz.netlify.app/?qs=abc")
    run_pending(client)
    ev = meta.events[0]
    assert ev["event_name"] == "QuizComplete" and "custom_data" not in ev
    assert "RUNNING" not in json.dumps(ev) and "LOW DRIVE" not in json.dumps(ev)


def test_test_copies_unknown_events_and_bad_payloads_never_reach_meta(client, meta):
    for url in ("https://localhost/x", "http://127.0.0.1:8080/", "https://fertilityinmen.netlify.app/?jump=3",
                "https://fertilityinmen.netlify.app/?noredirect=1"):
        assert post(client, url=url).status_code in (204, 400)
    assert post(client, name="Purchase").status_code == 400            # the store's own events stay the store's
    assert post(client, name="ViewContent").status_code == 400
    assert post(client, id="").status_code == 400
    assert client.post("/lp", content="not json").status_code == 400
    assert client.post("/lp", content="x" * 20000).status_code == 413
    assert client.options("/lp").status_code == 204
    run_pending(client)
    assert meta.events == []


def test_an_old_or_future_time_is_clamped_to_now():
    now = 1_800_000_000.0
    ev = landing.build_event({"name": "ListicleView", "id": "lv1", "url": PAGE, "ts": 1}, "1.2.3.4", "ua", now)
    assert ev["event_time"] == int(now)
    ev = landing.build_event({"name": "QuizView", "id": "qv1", "url": PAGE, "ts": (now + 3600) * 1000}, "", "", now)
    assert ev["event_time"] == int(now)


def test_beacons_from_the_pages_pass_cors_and_local_previews_are_not_takers(client):
    page = "https://fertility-supplements-ranked.netlify.app"
    for path in ("/lp", "/quiz"):
        r = client.options(path, headers={"origin": page, "access-control-request-method": "POST"})
        assert r.status_code == 204
        assert r.headers["access-control-allow-origin"] == page          # never "*": sendBeacon sends credentials
        assert r.headers["access-control-allow-credentials"] == "true"
    step = json.dumps({"session": "qLocalTest01", "kind": "start", "tz": "Europe/London"})
    assert client.post("/quiz", content=step, headers={"origin": "http://localhost:4782"}).status_code == 204
    assert client.post("/quiz", content=step, headers={"origin": page}).status_code == 204
    import db
    assert [r["session"] for r in db.query("SELECT session FROM quiz_events")] == ["qLocalTest01"]


def test_crawlers_are_left_out_of_the_quiz_numbers(client):
    import database
    phone = "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) [FBAN/FBIOS;FBAV/450.0]"
    desk = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/126.0 Safari/537.36"
    def step(session, ua, ip="203.0.113.9", **extra):
        body = {"session": session, "kind": "start", "tz": "Europe/London", **extra}
        return client.post("/quiz", content=json.dumps(body), headers={"user-agent": ua, "x-forwarded-for": ip})
    assert step("qPersonPhone1", phone).status_code == 204
    step("qPersonPhone1", phone, kind="answer", step=1, question="How long have you been trying?", answer="1 year")
    step("qMetaReview01", desk, ip="173.252.87.10")                       # Meta's ad review, from Meta's network
    step("qMetaPreview1", "facebookexternalhit/1.1 (+http://www.facebook.com/externalhit_uatext.php)")
    step("qHeadless0001", desk.replace("Chrome/", "HeadlessChrome/"))
    step("qWebdriver001", desk, wd=True)
    step("qPersonBounce", phone)                                          # a person who left at once still counts
    q = database.quiz_block(7, time.time() + 1, {})
    assert q["takers"] == 2 and q["bots"] == 4
    assert q["questions"][0]["reached"] == 1 and q["worst_quit"] == 1         # only the person who left counts as quitting
    assert database.is_bot(phone, "2a03:2880:f0ff::1") and not database.is_bot(phone, "86.12.40.1")


def test_crawlers_reading_a_listicle_send_meta_nothing(client, meta):
    for ua, ip in (("facebookexternalhit/1.1", "203.0.113.9"),
                   ("Mozilla/5.0 (Windows NT 10.0) Chrome/126.0", "157.240.22.35"),        # Meta's ad review, from Meta's network
                   ("Mozilla/5.0 (X11; Linux x86_64) HeadlessChrome/126.0", "203.0.113.9")):
        r = client.post("/lp", content=json.dumps({"name": "ListicleView", "id": f"lv_{time.time_ns()}", "url": PAGE}),
                        headers={"user-agent": ua, "x-forwarded-for": ip})
        assert r.status_code == 204
    post(client, wd=True)
    run_pending(client)
    assert meta.events == []
    post(client)                                                   # a person on a phone still goes
    run_pending(client)
    assert len(meta.events) == 1


# --- Dec 12 2026: the Untamed page sends AddToCart on the buy tap -----------------------------------

UNTAMED = "https://untamed.getcoresupps.com/?utm_source=facebook&ad_id=A9&fbclid=IwAR" + "z" * 60
CART = {"value": 58.95, "currency": "USD", "content_type": "product", "content_ids": ["15570965037309"],
        "contents": [{"id": "15570965037309", "quantity": 3, "item_price": 19.65}], "num_items": 3}


def test_the_buy_tap_add_to_cart_reaches_core_club_with_its_value_and_items(client, meta):
    assert post(client, name="AddToCart", id="AddToCart_tap1", url=UNTAMED, fbp="fb.1.10.55", **CART).status_code == 204
    run_pending(client)
    assert [p for p, _, _ in meta.calls] == ["1298114545063437"]
    ev = meta.events[0]
    assert ev["event_name"] == "AddToCart" and ev["event_id"] == "AddToCart_tap1" and ev["event_source_url"] == UNTAMED
    assert ev["custom_data"]["value"] == 58.95 and ev["custom_data"]["currency"] == "USD"
    assert ev["custom_data"]["content_type"] == "product" and ev["custom_data"]["content_ids"] == ["15570965037309"]
    assert ev["custom_data"]["contents"] == [{"id": "15570965037309", "quantity": 3, "item_price": 19.65}]
    assert ev["custom_data"]["num_items"] == 3
    assert ev["user_data"]["fbp"] == "fb.1.10.55"
    import db
    row = [dict(r) for r in db._c().execute("SELECT source, status, client_id FROM events WHERE event_name='AddToCart'")]
    assert row == [{"source": "landing", "status": "sent", "client_id": "fb.1.10.55"}]


def test_a_cart_event_keeps_only_checked_money_and_items():
    junk = {"value": "58.95", "currency": "dollars", "content_type": "health", "content_ids": ["ok1", "bad id!", {"x": 1}, True],
            "contents": [{"id": "ok1", "quantity": 2.5}, {"id": "ok1", "quantity": 0}, "x", {"id": "ok2", "quantity": 2}],
            "num_items": 10 ** 6, "content_name": "Untamed Hunter", "quiz_answer": "low drive", "email": "a@b.co"}
    ev = landing.build_event({"name": "AddToCart", "id": "a1", "url": UNTAMED, "fbp": "fb.1.1.1", **junk}, "1.2.3.4", "ua")
    assert ev["custom_data"] == {"content_name": "Untamed Hunter", "content_ids": ["ok1"],
                                 "contents": [{"id": "ok2", "quantity": 2}]}
    assert "low drive" not in json.dumps(ev) and "a@b.co" not in json.dumps(ev)
    # a value with no valid currency is dropped, and other events never carry cart fields
    ev = landing.build_event({"name": "AddToCart", "id": "a2", "url": UNTAMED, "value": 5, "currency": "US"}, "", "")
    assert "custom_data" not in ev
    ev = landing.build_event({"name": "ReportRead", "id": "a3", "url": UNTAMED, **CART}, "", "")
    assert "custom_data" not in ev


def _checkout(token, fbp, event_time=None):
    return {"event_name": "InitiateCheckout", "event_id": f"InitiateCheckout_{token}",
            "event_time": event_time or int(time.time()), "action_source": "website",
            "event_source_url": "https://getcoresupps.com/checkouts/cn/" + token,
            "user_data": {"fbp": fbp, "client_ip_address": "203.0.113.7"},
            "custom_data": {"value": 58.95, "currency": "USD", "content_type": "product", "num_items": 3,
                            "content_ids": ["15570965037309"],
                            "contents": [{"id": "15570965037309", "quantity": 3, "item_price": 19.65}]}}


def test_a_page_add_to_cart_means_the_checkout_stands_in_for_nothing(client, meta):
    import asyncio
    import db
    import tracking
    fbp = "fb.1.1794000000000.1234567890"
    assert post(client, name="AddToCart", id="AddToCart_tap2", url=UNTAMED, fbp=fbp, **CART).status_code == 204
    run_pending(client)
    db._c().execute("UPDATE events SET created_at=? WHERE event_id='AddToCart_tap2'", (time.time() - 300,))   # five minutes ago
    db.upsert_session("sf-2", fbp=fbp, checkout_token="tokP2")
    tracking._claims.clear()
    asyncio.run(tracking.send_pixel_event(_checkout("tokP2", fbp), "sf-2"))
    assert [e["event_id"] for e in meta.events if e["event_name"] == "AddToCart"] == ["AddToCart_tap2"]
    assert [e["event_id"] for e in meta.events if e["event_name"] == "InitiateCheckout"] == ["InitiateCheckout_tokP2"]
    assert db._c().execute("SELECT COUNT(*) FROM events WHERE source='checkout'").fetchone()[0] == 0


def test_the_page_add_to_cart_is_found_by_the_link_tag_when_the_cookies_differ(client, meta):
    import asyncio
    import db
    import tracking
    page_fbp = "fb.1.1794000000000.1111111111"
    assert post(client, name="AddToCart", id="AddToCart_tap3", url=UNTAMED, fbp=page_fbp, **CART).status_code == 204
    run_pending(client)
    db.upsert_session("sf-3", fbp="fb.1.1794000099999.9999999999", landing_fbp=page_fbp, checkout_token="tokP3")
    tracking._claims.clear()
    asyncio.run(tracking.send_pixel_event(_checkout("tokP3", "fb.1.1794000099999.9999999999"), "sf-3"))
    assert [e["event_id"] for e in meta.events if e["event_name"] == "AddToCart"] == ["AddToCart_tap3"]


def test_no_page_add_to_cart_means_the_checkout_still_stands_in(client, meta):
    import asyncio
    import db
    import tracking
    fbp = "fb.1.1794000000000.2222222222"
    # A page add to cart older than the window, another browser's, a failed one, and a page view: none count.
    post(client, name="AddToCart", id="AddToCart_old", url=UNTAMED, fbp=fbp, **CART)
    post(client, name="AddToCart", id="AddToCart_other", url=UNTAMED, fbp="fb.1.1794000000000.5555555555", **CART)
    post(client, name="AddToCart", id="AddToCart_failed", url=UNTAMED, fbp=fbp, **CART)
    post(client, name="PageView", id="PageView_x", url=UNTAMED, fbp=fbp)
    run_pending(client)
    db._c().execute("UPDATE events SET created_at=? WHERE event_id='AddToCart_old'", (time.time() - 3 * 3600,))
    db._c().execute("UPDATE events SET status='failed' WHERE event_id='AddToCart_failed'")
    db.upsert_session("sf-4", fbp=fbp, checkout_token="tokP4")
    tracking._claims.clear()
    asyncio.run(tracking.send_pixel_event(_checkout("tokP4", fbp), "sf-4"))
    ids = [e["event_id"] for e in meta.events if e["event_name"] == "AddToCart"]
    assert "atc_checkout_tokP4" in ids
    assert db._c().execute("SELECT COUNT(*) FROM events WHERE source='checkout' AND status='sent'").fetchone()[0] == 1


# --- Dec 15 2026: every event for a click carries the first time a landing page saw it -------------

CLICK = "IwAR" + "q" * 60                                     # a real-looking fbclid
STORE = "https://getcoresupps.com/products/spermfuel?utm_source=facebook&ad_id=A1&fbclid=" + CLICK
LAND = f"https://fertilityinmen.netlify.app/?utm_source=facebook&ad_id=A1&fbclid={CLICK}"


def fbc_at(seconds_ago, click=CLICK):
    return f"fb.1.{int((time.time() - seconds_ago) * 1000)}.{click}"


def first_clicks():
    import db
    return {r["key"]: r["value"] for r in db.query("SELECT key, value FROM meta_kv WHERE key LIKE 'click_first:%'")}


def ms(fbc):
    return int(fbc.split(".")[2])


def test_the_landing_click_time_follows_the_click_to_the_store_and_the_purchase(client, meta):
    import asyncio
    import json as js
    import attribution
    import db
    import tracking
    from test_tracker import iso, order, pixel, signed_webhook
    landed = fbc_at(300)                                                # the visitor landed five minutes ago
    assert post(client, name="PageView", id="PageView_first", url=LAND, fbc=landed).status_code == 204
    run_pending(client)
    assert first_clicks() == {"click_first:" + attribution.click_key(CLICK): str(ms(landed))}
    # ...then clicked through: the store stamps the same fbclid with its own, later, arrival time.
    store_fbc = fbc_at(0)
    for name, extra in (("page_viewed", {}), ("product_added_to_cart", {"custom": {"value": 59.95, "currency": "USD",
                        "items": [{"product_id": "111", "quantity": 2}]}}),
                        ("checkout_started", {"checkout": {"token": "chk_abc", "email": "jane.doe@example.com"},
                         "custom": {"value": 59.95, "currency": "USD", "items": [{"product_id": "111", "quantity": 2}]}})):
        assert pixel(client, name=name, url=STORE, fbc=store_fbc, **extra).status_code == 204
    run_pending(client)
    sent = [e for e in meta.events if e["event_name"] != "PageView" or e["event_id"] != "PageView_first"]
    assert {e["event_name"] for e in sent} >= {"PageView", "AddToCart", "InitiateCheckout"}
    for e in sent:                                                       # every store event: the landing's time, the same fbclid
        assert e["user_data"]["fbc"] == landed, e["event_name"]
    # The stored session keeps what the store saw, untouched.
    sess = db.get_session("shopify-client-1")
    assert sess["fbc"].endswith("." + CLICK) and ms(sess["fbc"]) >= ms(store_fbc) - 5000 and ms(sess["fbc"]) > ms(landed)
    # The Purchase: the landing's time on the wire, the decided click in the order's record.
    assert signed_webhook(client, order(created_at=iso(5), processed_at=iso(5))).status_code == 200
    assert asyncio.run(tracking.process_pending()) == {"sent": 1}
    purchase = meta.events[-1]
    assert purchase["event_name"] == "Purchase" and purchase["user_data"]["fbc"] == landed
    rec = js.loads(db.get_order("5550001")["attribution"])
    assert rec["fbc"].endswith("." + CLICK) and ms(rec["fbc"]) > ms(landed) and rec["fbc"] == sess["fbc"]
    assert db.sent_purchase_fbc("5550001") == landed                     # the event as Meta got it
    # A Subscribe is built from the Purchase's own user_data, so it carries the same time.
    assert tracking.subscribe_event(purchase, "5550001")["user_data"]["fbc"] == landed


def test_another_click_and_an_earlier_fbc_are_never_changed(client, meta):
    import meta_capi
    post(client, name="PageView", id="PageView_a", url=LAND, fbc=fbc_at(300))
    run_pending(client)
    other = fbc_at(10, click="IwAR" + "z" * 60)                          # a different fbclid: no entry
    assert meta_capi.build_user_data(fbc=other)["fbc"] == other
    older = fbc_at(3600)                                                 # an hour ago, before the landing: stays
    assert meta_capi.build_user_data(fbc=older)["fbc"] == older
    # A later landing event of the same click never moves the remembered time later.
    before = first_clicks()
    post(client, name="ListicleView", id="ListicleView_b", url=LAND, fbc=fbc_at(10))
    run_pending(client)
    assert first_clicks() == before
    # ...and an earlier one moves it earlier.
    earlier = fbc_at(900)
    post(client, name="ListicleView", id="ListicleView_c", url=LAND, fbc=earlier)
    run_pending(client)
    assert list(first_clicks().values()) == [str(ms(earlier))]
    assert meta_capi.build_user_data(fbc=fbc_at(0))["fbc"] == earlier
    assert meta_capi.build_user_data(fbc=fbc_at(0).replace(".1.", ".2.", 1))["fbc"] == earlier.replace(".1.", ".2.", 1)


def test_stand_ins_link_tags_organic_clicks_and_bad_times_are_not_remembered(client, meta):
    import attribution
    import db
    for fbclid in ("fbclid", "fbY2xjawUwwcxyWJ0", "{{fbclid}}"):
        post(client, name="PageView", id="PV_" + fbclid[:6],
             url=f"https://fertilityinmen.netlify.app/?fbclid={fbclid}", fbc=fbc_at(120, click=fbclid))
    organic = "IwAR" + "o" * 60                                          # a bio link's click, as the pixel reported it
    db.kv_set("organic_click:" + attribution.click_key(organic), "1")
    post(client, name="PageView", id="PV_org", url=f"https://fertilityinmen.netlify.app/?fbclid={organic}", fbc=fbc_at(120, click=organic))
    future = f"fb.1.{int((time.time() + 600) * 1000)}.IwAR" + "f" * 60
    ancient = f"fb.1.{int((time.time() - 91 * 86400) * 1000)}.IwAR" + "a" * 60
    same = "https://fertilityinmen.netlify.app/?fbclid="                 # the link names the cookie's own click
    post(client, name="PageView", id="PV_fut", url=same + future.split(".", 3)[3], fbc=future)
    post(client, name="PageView", id="PV_old", url=same + ancient.split(".", 3)[3], fbc=ancient)
    post(client, name="PageView", id="PV_test", url=LAND + "&jump=3", fbc=fbc_at(120))      # a test copy
    post(client, name="PageView", id="PV_bot", url=LAND, fbc=fbc_at(120), wd=True)           # a crawler
    run_pending(client)
    assert first_clicks() == {}
    assert len(meta.events) == 6                                         # the six real posts went; the test copy and the crawler did not


def test_a_database_error_never_stops_an_event(client, meta, monkeypatch):
    import db
    import meta_capi
    landed = fbc_at(300)
    post(client, name="PageView", id="PV_ok", url=LAND, fbc=landed)
    run_pending(client)

    def boom(*a, **k):
        raise RuntimeError("database is locked")
    real_get, real_set = db.kv_get, db.kv_set
    monkeypatch.setattr(db, "kv_get", boom)
    now_fbc = fbc_at(0)
    assert meta_capi.build_user_data(fbc=now_fbc)["fbc"] == now_fbc      # the lookup failed: sent as it was
    assert post(client, name="PageView", id="PV_err", url=LAND, fbc=now_fbc).status_code == 204
    run_pending(client)
    assert meta.events[-1]["event_id"] == "PV_err" and meta.events[-1]["user_data"]["fbc"] == now_fbc
    monkeypatch.setattr(db, "kv_get", real_get)
    monkeypatch.setattr(db, "kv_set", boom)                              # and a failed write
    assert post(client, name="PageView", id="PV_err2", url=PAGE, fbc=fbc_at(5, click="IwAR" + "w" * 60)).status_code == 204
    run_pending(client)
    assert meta.events[-1]["event_id"] == "PV_err2"


def test_evoria_keeps_the_time_it_had(client, meta, monkeypatch):
    import evoria
    import meta_capi
    monkeypatch.setattr(evoria, "_ready", False)                        # this test's fresh database needs its tables
    post(client, name="PageView", id="PV_ev", url=LAND, fbc=fbc_at(300))
    run_pending(client)
    url = "https://evoria.online/products/spermfuel?utm_source=facebook&ad_id=1&fbclid=" + CLICK
    ev = evoria.ingest_pixel({"name": "page_viewed", "id": "e1", "url": url, "cid": "evo-1", "fbp": "fb.1.1.2"},
                             "203.0.113.9", "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) Mobile/15E148")
    assert ev["user_data"]["fbc"].endswith("." + CLICK) and ms(ev["user_data"]["fbc"]) > ms(fbc_at(100))
    assert meta_capi.build_user_data(fbc=ev["user_data"]["fbc"], first_seen=False)["fbc"] == ev["user_data"]["fbc"]


# --- Dec 30 2026: the UroControl pages Meta put in a health category send Meta nothing ---------------

def test_urocontrol_pages_are_stored_but_never_sent_to_meta(client, meta):
    import db
    for url in ("https://uro.getcoresupps.com/uc-mt-list1?utm_source=facebook&ad_id=A1&fbclid=IwAR" + "u" * 60,
                "https://uroquiz.getcoresupps.com/quiz1",
                "https://loadvadv2hy.pages.dev/adv2-hy/",
                "https://loadvadv4gags.pages.dev/",
                "https://loadvusmtadv6hy.pages.dev/us-mt-adv6-hy/",
                "https://loadvurocontrolsmnlp.pages.dev/urocontrol-s-m-nlp/",
                "https://urocontrol-gag.pages.dev/"):
        assert post(client, url=url, id=f"uc_{time.time_ns()}").status_code == 204
    run_pending(client)
    assert meta.events == []                                         # nothing from those sites reaches Meta
    kept = db.recent_events(limit=20)
    assert len([e for e in kept if e["status"] == "kept" and e["source"] == "landing"]) == 7
    for url in ("https://scalp.getcoresupps.com/", "https://europe-deals.pages.dev/", "https://getcoresupps.com/pages/x"):
        post(client, url=url, id=f"ok_{time.time_ns()}")          # every other page still goes
    run_pending(client)
    assert len(meta.events) == 3
