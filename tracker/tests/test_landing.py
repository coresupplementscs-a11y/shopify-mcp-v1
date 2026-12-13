"""Landing pages (listicles, quiz) post their own Meta events to /lp; the tracker
sends the server copy to Core Club with the browser's event id."""
import json
import time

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


def test_the_cookie_click_wins_and_link_tags_never_go(client, meta):
    post(client, fbc="fb.1.1791179139300.IwRealClick" + "y" * 50)
    post(client, url="https://fertilityinmen.netlify.app/?fbclid=fbY2xjawUwwcxyWJ0")
    run_pending(client)
    assert meta.events[0]["user_data"]["fbc"] == "fb.1.1791179139300.IwRealClick" + "y" * 50
    assert "fbc" not in meta.events[1]["user_data"]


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
