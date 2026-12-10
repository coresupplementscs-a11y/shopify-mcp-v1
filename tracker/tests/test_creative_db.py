"""The Creative DB (Nov 30 2026): the rules that flag an ad, the scan (impression floor, backfill without
pings, never a second ping), the numbers on read, the API and the validation of the fixed lists.
Meta is mocked (meta_ads.lifetime_ads, ad_creatives): nothing here reaches Meta or Shopify."""
import asyncio
import json
import time

import pytest

import config
import creative_db
import db
import hub
import meta_ads
import worker
from test_hub import API, POST, client, fresh, make_order, meta, shop  # noqa: F401  (fixtures)

ACCOUNT = "1346451463714428"


def ad(ad_id, name=None, spend=10.0, impressions=5000, link_clicks=50, video_3s=0, thruplays=0, created=None,
       **over):
    created = created or hub._today().isoformat()                  # live since today: inside the tracker's own sales record
    return {"account_id": ACCOUNT, "campaign_id": "C1", "campaign_name": "Organs", "adset_id": "S1",
            "adset_name": "Broad", "ad_id": ad_id, "ad_name": name or f"Ad {ad_id}", "spend": spend,
            "impressions": impressions, "clicks": link_clicks, "link_clicks": link_clicks, "video_3s": video_3s,
            "thruplays": thruplays, "created": created, **over}


@pytest.fixture
def cdb(monkeypatch):
    """The Creative DB with a fake Meta read and a recorder for pings."""
    creative_db.reset()
    state = {"rows": [], "error": "", "pings": [], "creatives": {}, "reads": 0, "read_at": time.time() - 3600}

    async def lifetime(account_id, ttl=0):
        state["reads"] += 1
        await asyncio.sleep(0)
        assert str(account_id) == ACCOUNT, "the Creative DB reads the main account only"
        return list(state["rows"]), state["error"]

    async def creatives(ids):
        return {i: state["creatives"][i] for i in ids if i in state["creatives"]}, ""

    async def alert(message, key):
        state["pings"].append((message, key))
    monkeypatch.setattr(config, "MAIN_AD_ACCOUNT_ID", ACCOUNT)
    monkeypatch.setattr(meta_ads, "lifetime_ads", lifetime)
    monkeypatch.setattr(meta_ads, "saved_lifetime", lambda account_id: ([], state["read_at"]))
    monkeypatch.setattr(meta_ads, "ad_creatives", creatives)
    monkeypatch.setattr(worker, "alert", alert)
    yield state
    creative_db.reset()


def sell(oid, ad_id, price="59.95", assists=None, **over):
    """A stored, sent order credited to one ad (and, optionally, assisted by others)."""
    o = make_order(oid, total_price=price, **over)
    db.upsert_order(o)
    db.mark_order(str(oid), "sent", kind="purchase", fbtrace_id="t")
    db.set_order_attribution(str(oid), {"meta": True, "source": "browser", "click": True, "ad_id": ad_id,
                                        "adset_id": "S1", "campaign_id": "C1", "ad_name": f"Ad {ad_id}",
                                        "adset_name": "Broad", "campaign_name": "Organs", "seen_at": time.time(),
                                        **({"assists": assists} if assists else {})})
    return o


def run(coro):
    return asyncio.run(coro)


# --- the rules ---------------------------------------------------------------------------------

def test_the_rules_spend_over_100_three_sales_and_ctr_over_9_with_an_impression_floor():
    f = lambda **m: [x["key"] for x in creative_db.fired(m)]        # noqa: E731
    assert f(spend=100.0) == [] and f(spend=100.01) == ["spend"]         # over $100, whatever the ROAS
    assert f(sales_seen=2) == [] and f(sales_seen=3) == ["sales"]          # 3 or more
    assert f(sales_seen=None) == []                                        # sales unknown: no sales rule
    assert f(ctr=9.0, impressions=5000) == [] and f(ctr=9.01, impressions=5000) == ["ctr"]
    assert f(ctr=100.0, impressions=1) == [] and f(ctr=12.0, impressions=999) == []    # a 1-click ad never flags
    assert f(ctr=12.0, impressions=1000) == ["ctr"]
    assert f(spend=250, sales_seen=5, ctr=10, impressions=4000) == ["spend", "sales", "ctr"]


# --- the numbers -------------------------------------------------------------------------------

def test_numbers_are_computed_on_read_from_meta_and_the_trackers_own_sales(client, cdb):
    cdb["rows"] = [ad("AD1", "Podcast stitch", spend=200.0, impressions=10000, link_clicks=250, video_3s=3000,
                      thruplays=600),
                   ad("AD2", "Static", spend=50.0, impressions=2000, link_clicks=20)]
    sell(1, "AD1", "100.00")
    sell(2, "AD1", "50.00")
    n = run(creative_db.refresh())["ads"]
    a = n["AD1"]
    assert (a["spend"], a["sales"], a["revenue"]) == (200.0, 2, 150.0)
    assert a["roas"] == 0.75 and a["cpa"] == 100.0
    assert a["ctr"] == 2.5                                     # link clicks / impressions
    assert a["hook_rate"] == 30.0 and a["hold_rate"] == 20.0     # 3-second views / impressions; ThruPlays / 3-second views
    assert a["live_since"] == hub._today().isoformat()
    s = n["AD2"]
    assert s["sales"] == 0 and s["roas"] == 0.0 and s["cpa"] is None
    assert s["hook_rate"] is None and s["hold_rate"] is None       # a static: both blank


def test_an_assist_is_never_a_sale(client, cdb):
    cdb["rows"] = [ad("AD1", spend=20), ad("AD2", spend=20)]
    sell(1, "AD2", assists=[{"ad_id": "AD1", "ad_name": "Ad AD1", "adset_name": "Broad", "campaign_name": "Organs"}])
    n = run(creative_db.refresh())["ads"]
    assert n["AD2"]["sales"] == 1 and n["AD1"]["sales"] == 0 and n["AD1"]["revenue"] == 0.0


def test_a_rebill_and_a_test_order_are_no_sales(client, cdb):
    cdb["rows"] = [ad("AD1", spend=20)]
    sell(1, "AD1")
    sell(2, "AD1", test=True)
    sell(3, "AD1", source_name="subscription_contract_checkout_one")
    assert run(creative_db.refresh())["ads"]["AD1"]["sales"] == 1


def test_numbers_are_the_last_saved_ones_and_survive_a_restart(client, cdb):
    cdb["rows"] = [ad("AD1", spend=20)]
    assert creative_db.snapshot()["ads"] == {} and creative_db.snapshot()["at"] == 0       # nothing read yet
    run(creative_db.refresh())
    creative_db.reset()                                          # a restart: memory gone, the database stays
    assert "AD1" in creative_db.snapshot()["ads"] and creative_db.snapshot()["at"] > 0
    cdb["error"], cdb["rows"] = "Meta is slow", []
    out = run(creative_db.refresh())
    assert out["failed"] and "Meta" in out["error"] and "AD1" in out["ads"]      # the last good read stands, said as such


def test_an_ad_older_than_the_trackers_sales_record_shows_dashes_not_zeros(client, cdb):
    sell(1, "AD1", "100.00")                                       # the record starts today
    cdb["rows"] = [ad("AD1", spend=200, created="2026-03-11"), ad("AD2", spend=50)]
    n = run(creative_db.refresh())
    old, new = n["ads"]["AD1"], n["ads"]["AD2"]
    assert (old["sales"], old["revenue"], old["roas"], old["cpa"]) == (None, None, None, None)
    assert old["sales_seen"] == 1 and old["spend"] == 200.0 and old["ctr"] is not None       # spend and CTR are lifetime
    assert (new["sales"], new["roas"], new["cpa"]) == (0, 0.0, None)
    assert n["sales_since"] == hub._today().isoformat()


# --- the scan ----------------------------------------------------------------------------------

def test_the_first_scan_flags_every_ad_that_ever_crossed_a_rule_and_pings_for_none(client, cdb):
    cdb["rows"] = [ad("AD1", spend=150), ad("AD2", spend=20, link_clicks=400, impressions=2000),
                   ad("AD3", spend=30), ad("AD4", spend=30, impressions=100, link_clicks=50)]
    sell(1, "AD3"), sell(2, "AD3"), sell(3, "AD3")
    r = run(creative_db.scan())
    assert r["ok"] and r["new"] == 3 and r["backfilled"] == 3 and r["pinged"] == 0
    assert cdb["pings"] == []                                      # the backfill never pings
    rows = {x["ad_id"]: x for x in db.creative_rows()}
    assert set(rows) == {"AD1", "AD2", "AD3"}                      # AD4: 50% CTR on 100 impressions is under the floor
    assert all(x["backfilled"] and x["status"] == "to break down" for x in rows.values())
    assert [w["key"] for w in rows["AD1"]["why"]] == ["spend"] and rows["AD1"]["why"][0]["date"]
    assert [w["key"] for w in rows["AD2"]["why"]] == ["ctr"] and [w["key"] for w in rows["AD3"]["why"]] == ["sales"]
    assert db.kv_get(creative_db.BACKFILL_KEY) is not None
    # The backfilled batch is not news: the alarm's feed leaves it out.
    assert hub_new(client, 0)["ads"] == []


def hub_new(client, since):
    return client.get(f"/hub/api/creative-db/new?since={since}", headers=API).json()


def test_a_new_ad_after_the_backfill_is_pinged_once_and_never_again(client, cdb):
    cdb["rows"] = [ad("AD1", "Old winner", spend=150)]
    run(creative_db.scan())
    assert cdb["pings"] == []
    before = time.time() - 1
    cdb["rows"].append(ad("AD2", "Fresh stitch", spend=120.5))
    r = run(creative_db.scan())
    assert r["new"] == 1 and r["pinged"] == 1 and r["backfilled"] == 0
    assert cdb["pings"] == [("Creative DB: Fresh stitch needs a breakdown ($120.50 spent)", "creative_db:AD2")]
    run(creative_db.scan())
    assert len(cdb["pings"]) == 1                                  # an already flagged ad is never re-pinged
    new = hub_new(client, before)
    assert [a["ad_id"] for a in new["ads"]] == ["AD2"] and new["needs"] == 2
    assert new["ads"][0]["ad_name"] == "Fresh stitch" and "spent" in new["ads"][0]["why"]


def test_a_later_rule_is_added_to_why_without_a_ping(client, cdb):
    cdb["rows"] = [ad("AD1", spend=150)]
    run(creative_db.scan())
    cdb["rows"] = [ad("AD1", spend=400, impressions=5000, link_clicks=600)]       # CTR 12%
    sell(1, "AD1"), sell(2, "AD1"), sell(3, "AD1")
    r = run(creative_db.scan())
    assert r["new"] == 0 and r["pinged"] == 0 and r["reasons_added"] == 2
    assert cdb["pings"] == []
    why = db.creative_row("AD1")["why"]
    assert [w["key"] for w in why] == ["spend", "sales", "ctr"]
    run(creative_db.scan())
    assert [w["key"] for w in db.creative_row("AD1")["why"]] == ["spend", "sales", "ctr"]    # not added twice


def test_a_scan_keeps_a_breakdown_and_never_changes_the_status(client, cdb):
    cdb["rows"] = [ad("AD1", spend=150)]
    run(creative_db.scan())
    db.creative_update("AD1", {"hook": "It was him", "status": "retired"})
    cdb["rows"] = [ad("AD1", "Renamed in Meta", spend=300)]
    run(creative_db.scan())
    row = db.creative_row("AD1")
    assert (row["hook"], row["status"], row["ad_name"]) == ("It was him", "retired", "Renamed in Meta")


def test_a_failed_first_read_leaves_the_backfill_open(client, cdb):
    cdb["rows"], cdb["error"] = [], "Meta couldn't be read just now"
    r = run(creative_db.scan())
    assert r["ok"] is False and "Meta" in r["error"]
    assert db.kv_get(creative_db.BACKFILL_KEY) is None and db.creative_rows() == []
    cdb["rows"], cdb["error"] = [ad("AD1", spend=150)], ""
    r = run(creative_db.scan())
    assert r["backfilled"] == 1 and cdb["pings"] == []             # still the backfill: no ping storm later


def test_a_partial_first_read_keeps_the_backfill_open_so_nothing_pings(client, cdb, monkeypatch):
    cdb["rows"] = [ad("AD1", spend=150)]

    async def broken_sales(rows):
        return {}, "Store sales couldn't be read (ValueError)."
    monkeypatch.setattr(creative_db, "_sales", broken_sales)
    r = run(creative_db.scan())
    assert r["backfilled"] == 1 and r["error"] and db.kv_get(creative_db.BACKFILL_KEY) is None
    cdb["rows"].append(ad("AD2", spend=500))
    r = run(creative_db.scan())
    assert cdb["pings"] == [] and db.creative_row("AD2")["backfilled"] is True     # sales unknown: still the backfill


def test_an_old_ad_still_flags_on_the_sales_the_tracker_saw(client, cdb):
    cdb["rows"] = [ad("AD1", spend=20, created="2026-03-11")]
    sell(1, "AD1"), sell(2, "AD1"), sell(3, "AD1")
    run(creative_db.scan())
    assert [w["key"] for w in db.creative_row("AD1")["why"]] == ["sales"]


def test_a_scan_does_nothing_while_meta_has_the_account_slowed_down(client, cdb):
    meta_ads._slow[ACCOUNT] = time.time() + 600
    cdb["rows"] = [ad("AD1", spend=150)]
    r = run(creative_db.scan())
    assert r["ok"] is False and r["skipped"] == "slowed" and r["slowed_until"] > time.time() and "slow" in r["error"]
    assert cdb["reads"] == 0 and db.creative_rows() == [] and db.kv_get(creative_db.BACKFILL_KEY) is None
    meta_ads._slow.clear()
    assert run(creative_db.scan())["ok"] and cdb["reads"] == 1


def test_pictures_are_looked_up_for_rows_without_one_and_otherwise_once_a_day(client, cdb, monkeypatch):
    cdb["rows"] = [ad("AD1", spend=150), ad("AD2", spend=160)]
    asked = []

    async def creatives(ids):
        asked.append(list(ids))
        return {i: {"thumbnail_url": f"https://cdn.example/{i}.jpg", "preview_url": f"https://fb.example/{i}"}
                for i in ids if i != "AD2"}, ""
    monkeypatch.setattr(meta_ads, "ad_creatives", creatives)
    run(creative_db.scan())
    assert asked == [["AD1", "AD2"]] and db.creative_row("AD1")["thumbnail"].endswith("AD1.jpg")
    run(creative_db.scan())
    assert asked[1] == ["AD2"]                                     # only the row still without a picture
    run(creative_db.scan())
    assert asked[2] == ["AD2"]
    db.kv_set(creative_db.CREATIVES_KEY, str(time.time() - 90000))   # a day later every row is looked at again
    run(creative_db.scan())
    assert asked[3] == ["AD1", "AD2"]


def test_the_scan_saves_each_ads_picture_and_link(client, cdb):
    cdb["rows"] = [ad("AD1", spend=150)]
    cdb["creatives"] = {"AD1": {"thumbnail_url": "https://cdn.example/t1.jpg", "preview_url": "https://fb.example/p1"}}
    run(creative_db.scan())
    row = db.creative_row("AD1")
    assert row["thumbnail"] == "https://cdn.example/t1.jpg" and row["link"] == "https://fb.example/p1"


def test_two_scans_at_once_run_one(client, cdb):
    cdb["rows"] = [ad("AD1", spend=150)]

    async def both():
        return await asyncio.gather(creative_db.scan(), creative_db.scan())
    a, b = run(both())
    assert sorted(bool(x.get("skipped")) for x in (a, b)) == [False, True]
    assert len(db.creative_rows()) == 1


# --- the API -----------------------------------------------------------------------------------

def test_the_api_needs_the_admin_login(client, cdb):
    assert client.get("/hub/api/creative-db").status_code == 401
    assert client.get("/hub/api/creative-db/new").status_code == 401
    assert client.post("/hub/api/creative-db/scan", headers=API).status_code == 403          # POSTs need X-Hub-Request
    assert client.post("/hub/api/creative-db/AD1", json={}).status_code == 401
    assert client.post("/hub/api/creative-db/AD1/iterations", json={}).status_code == 401
    assert client.post("/hub/api/creative-db/iterations/1", json={}).status_code == 401


def test_scan_then_list_with_numbers_breakdown_and_iterations(client, cdb):
    cdb["rows"] = [ad("AD1", "Podcast stitch", spend=200.0, impressions=10000, link_clicks=250, video_3s=3000,
                      thruplays=600),
                   ad("AD9", "Hook swap", spend=40.0, impressions=4000, link_clicks=40),
                   ad("AD5", "Quiet", spend=5.0)]
    sell(1, "AD1", "100.00")
    r = client.post("/hub/api/creative-db/scan", headers=POST).json()
    assert r["ok"] and r["new"] == 1 and r["flagged_total"] == 1
    r = client.post("/hub/api/creative-db/AD1", headers=POST, json={
        "hook": "It was him the whole time", "angle": "the reveal", "opening": "podcast clip", "avatar": "low count",
        "format": "stitch/react", "notes": "the podcast does the trust", "status": "broken down"}).json()
    assert r["ok"] and r["row"]["angle"] == "the reveal" and r["row"]["status"] == "broken down"
    it = client.post("/hub/api/creative-db/AD1/iterations", headers=POST,
                     json={"type": "new hook", "name": "Hook B: his wife knew"}).json()
    assert it["ok"] and it["iteration"]["type"] == "new hook" and it["iteration"]["child_ad_id"] is None
    done = client.post(f"/hub/api/creative-db/iterations/{it['iteration']['id']}", headers=POST,
                       json={"child_ad_id": "AD9", "notes": "live Nov 30"}).json()
    assert done["ok"] and done["iteration"]["child_ad_id"] == "AD9"
    body = client.get("/hub/api/creative-db", headers=API).json()
    assert body["needs"] == 0 and len(body["rows"]) == 1
    row = body["rows"][0]
    assert row["ad_name"] == "Podcast stitch" and row["hook"] == "It was him the whole time"
    assert row["numbers"]["spend"] == 200.0 and row["numbers"]["sales"] == 1 and row["numbers"]["hook_rate"] == 30.0
    assert [w["label"] for w in row["why"]] == ["$100+ spend"]
    child = row["iterations"][0]
    assert child["name"] == "Hook B: his wife knew" and child["child_name"] == "Hook swap"
    assert child["child"]["spend"] == 40.0 and child["child"]["ctr"] == 1.0
    assert body["sales_since"] == hub._today().isoformat()        # the day the tracker's own sales start
    assert body["lists"]["angle"] == creative_db.ANGLES and body["lists"]["iteration_type"] == creative_db.ITERATION_TYPES
    # The tab's count, cheap: no numbers are read.
    reads = cdb["reads"]
    assert client.get("/hub/api/creative-db?count=1", headers=API).json() == {"needs": 0}
    assert cdb["reads"] == reads


def test_the_badge_counts_ads_to_break_down(client, cdb):
    cdb["rows"] = [ad("AD1", spend=150), ad("AD2", spend=160)]
    client.post("/hub/api/creative-db/scan", headers=POST)
    assert client.get("/hub/api/creative-db?count=1", headers=API).json() == {"needs": 2}
    client.post("/hub/api/creative-db/AD1", headers=POST, json={"status": "iterating"})
    assert client.get("/hub/api/creative-db?count=1", headers=API).json() == {"needs": 1}


def test_the_fixed_lists_are_checked_and_empty_is_allowed(client, cdb):
    cdb["rows"] = [ad("AD1", spend=150)]
    client.post("/hub/api/creative-db/scan", headers=POST)
    post = lambda **body: client.post("/hub/api/creative-db/AD1", headers=POST, json=body)       # noqa: E731
    for field, bad in (("angle", "vibes"), ("avatar", "dads"), ("format", "reel"), ("opening", "cold open"),
                       ("status", "done")):
        r = post(**{field: bad})
        assert r.status_code == 400 and r.json()["ok"] is False and field in r.json()["error"]
    assert post(status="").status_code == 400                       # a status can't be empty
    assert post(nope="x").status_code == 400
    assert post(hook="x" * 2001).status_code == 400
    assert post(angle="the reveal", hook="First line").json()["ok"]
    r = post(angle="", opening="", hook="").json()                  # empty is fine for the rest
    assert r["ok"] and r["row"]["angle"] == "" and r["row"]["hook"] == ""
    assert client.post("/hub/api/creative-db/AD1", headers=POST, content=b"not json").status_code == 400
    assert client.post("/hub/api/creative-db/NOPE", headers=POST, json={"notes": "x"}).status_code == 404
    for good in creative_db.ANGLES:
        assert post(angle=good).json()["ok"]
    for good in creative_db.STATUSES:
        assert post(status=good).json()["ok"]


def test_iterations_are_checked_against_the_six_types(client, cdb):
    cdb["rows"] = [ad("AD1", spend=150)]
    client.post("/hub/api/creative-db/scan", headers=POST)
    add = lambda **body: client.post("/hub/api/creative-db/AD1/iterations", headers=POST, json=body)    # noqa: E731
    assert add(name="no type").status_code == 400
    assert add(type="new idea", name="x").status_code == 400
    assert add(type="new hook", name="x", child_ad_id="not an id!").status_code == 400
    assert client.post("/hub/api/creative-db/NOPE/iterations", headers=POST,
                       json={"type": "new hook"}).status_code == 404
    for t in ("new hook", "new body", "different podcast clip", "format swap", "combine two winners", "native"):
        assert add(type=t, name=t).json()["ok"]
    assert len(db.creative_iterations("AD1")) == 6
    assert client.post("/hub/api/creative-db/iterations/999", headers=POST, json={"notes": "x"}).status_code == 404
    assert client.post("/hub/api/creative-db/iterations/x", headers=POST, json={"notes": "x"}).status_code == 400
    r = client.post("/hub/api/creative-db/iterations/1", headers=POST, json={"type": "bogus"})
    assert r.status_code == 400


def test_new_endpoint_lists_only_ads_flagged_after_since(client, cdb):
    cdb["rows"] = [ad("AD1", spend=150)]
    run(creative_db.scan())                                       # the backfill
    t0 = time.time()
    cdb["rows"].append(ad("AD2", "Second", spend=200))
    run(creative_db.scan())
    assert [a["ad_id"] for a in hub_new(client, t0 - 5)["ads"]] == ["AD2"]
    assert hub_new(client, time.time() + 5)["ads"] == []
    assert [a["ad_id"] for a in hub_new(client, "junk")["ads"]] == ["AD2"]     # a bad since reads as 0: the backfill is still left out


def test_creative_db_reads_the_main_account_and_never_writes_to_meta():
    import inspect
    src = inspect.getsource(creative_db)
    assert "MAIN_AD_ACCOUNT_ID" in src
    # Read-only: the module reaches Meta through two read functions and nothing else.
    import re
    assert set(re.findall(r"meta_ads\.(\w+)", src)) == {
        "lifetime_ads", "ad_creatives", "saved_lifetime", "slowed_until", "LIFETIME_TTL", "_clock"}
    assert "httpx" not in src


# --- meta_ads: the lifetime read -----------------------------------------------------------------

def test_lifetime_ads_reads_video_views_thruplays_and_the_creation_day(meta, monkeypatch):
    import httpx
    asked = []

    def graph(request: httpx.Request):
        if request.url.path.endswith(f"/act_{ACCOUNT}"):             # the account's currency (cached an hour)
            return httpx.Response(200, json={"name": "Core", "currency": "USD"})
        asked.append((request.method, request.url.path, dict(request.url.params)))
        if request.url.path.endswith("/insights"):
            return httpx.Response(200, json={"data": [{
                "campaign_id": "C1", "campaign_name": "Organs", "adset_id": "S1", "adset_name": "Broad", "ad_id": "AD1",
                "ad_name": "Stitch", "spend": "12.5", "impressions": "1000", "clicks": "40", "inline_link_clicks": "30",
                "actions": [{"action_type": "link_click", "value": "30"}, {"action_type": "video_view", "value": "300"}],
                "video_thruplay_watched_actions": [{"action_type": "video_view", "value": "90"}]},
                {"ad_id": "AD2", "ad_name": "Static", "spend": "1", "impressions": "10"}]})
        if request.url.path.endswith("/ads"):
            return httpx.Response(200, json={"data": [{"id": "AD1", "created_time": "2026-11-03T10:00:00+0000"}]})
        return httpx.Response(404, json={})
    monkeypatch.setattr(meta_ads, "_client", httpx.AsyncClient(transport=httpx.MockTransport(graph)))
    monkeypatch.setattr(config, "META_ADS_TOKEN", "ads-secret")
    meta_ads._cache.clear()
    meta_ads._lifetime_good.clear()
    rows, err = run(meta_ads.lifetime_ads("act_" + ACCOUNT))
    assert err == ""
    one, two = rows
    assert (one["video_3s"], one["thruplays"], one["link_clicks"], one["created"]) == (300.0, 90.0, 30, "2026-11-03")
    assert (two["video_3s"], two["thruplays"], two["created"]) == (0.0, 0.0, "")
    assert all(m == "GET" for m, _p, _q in asked)                  # read-only
    assert "video_thruplay_watched_actions" in asked[0][2]["fields"] and "inline_link_clicks" in asked[0][2]["fields"]
    assert all(f"act_{ACCOUNT}" in p for _m, p, _q in asked)


def test_the_tab_and_the_api_never_start_a_meta_read(client, cdb):
    cdb["rows"] = [ad("AD1", spend=150)]
    client.post("/hub/api/creative-db/scan", headers=POST)
    reads = cdb["reads"]
    creative_db.reset()                                             # even after a restart: the saved numbers, no read
    meta_ads._slow[ACCOUNT] = time.time() + 900
    body = client.get("/hub/api/creative-db", headers=API).json()
    assert cdb["reads"] == reads
    assert body["rows"][0]["numbers"]["spend"] == 150.0 and body["numbers_at"] > 0
    assert body["slowed_until"] > time.time()
    assert body["next_read_at"] == pytest.approx(cdb["read_at"] + 6 * 3600)         # six hours after the last read
    meta_ads._slow[ACCOUNT] = time.time() + 8 * 3600                                # slowed for longer: after that
    body = client.get("/hub/api/creative-db", headers=API).json()
    assert body["next_read_at"] == body["slowed_until"] and cdb["reads"] == reads
    meta_ads._slow.clear()
    body = client.get("/hub/api/creative-db", headers=API).json()
    assert body["slowed_until"] is None and cdb["reads"] == reads


def test_the_table_is_sorted_by_status_then_store_sales_then_spend(client, cdb):
    cdb["rows"] = [ad("A", "a", spend=900), ad("B", "b", spend=800), ad("C", "c", spend=700), ad("D", "d", spend=600),
                   ad("E", "e", spend=500)]
    sell(1, "C"), sell(2, "C"), sell(3, "D")
    run(creative_db.scan())
    db.creative_update("A", {"status": "retired"})
    db.creative_update("B", {"status": "broken down"})
    rows = run(creative_db.table())["rows"]
    # to break down first (most sales, then spend): C(2), D(1), E(0); then broken down B; then retired A
    assert [r["ad_id"] for r in rows] == ["C", "D", "E", "B", "A"]


def test_lifetime_ads_is_read_every_six_hours_at_most_and_kept_across_restarts(meta, monkeypatch):
    import httpx
    calls = []

    def graph(request: httpx.Request):
        if request.url.path.endswith(f"/act_{ACCOUNT}"):             # the account's currency (cached an hour)
            return httpx.Response(200, json={"name": "Core", "currency": "USD"})
        calls.append(request.url.path)
        if request.url.path.endswith("/insights"):
            return httpx.Response(200, json={"data": [{"ad_id": "AD1", "ad_name": "A", "spend": "5", "impressions": "10"}]})
        return httpx.Response(200, json={"data": []})
    monkeypatch.setattr(meta_ads, "_client", httpx.AsyncClient(transport=httpx.MockTransport(graph)))
    monkeypatch.setattr(config, "META_ADS_TOKEN", "ads-secret")
    meta_ads._cache.clear()
    meta_ads._lifetime_good.clear()
    run(meta_ads.lifetime_ads(ACCOUNT))
    assert len(calls) == 2                                          # one insights read, one list of creation days
    run(meta_ads.lifetime_ads(ACCOUNT))
    meta_ads._lifetime_good.clear()                                  # a restart or a deploy: memory gone
    rows, err = run(meta_ads.lifetime_ads(ACCOUNT))
    assert len(calls) == 2 and err == "" and rows[0]["ad_id"] == "AD1"        # read back from the database, no Meta call
    saved = json.loads(db.kv_get(f"meta:lifetime:{ACCOUNT}"))
    saved["at"] = time.time() - 7 * 3600
    db.kv_set(f"meta:lifetime:{ACCOUNT}", json.dumps(saved))
    meta_ads._lifetime_good.clear()
    run(meta_ads.lifetime_ads(ACCOUNT))
    assert len(calls) == 4                                          # older than 6 hours: read again
    # Meta failing: the last full read stands in, with the error said.
    saved["at"] = time.time() - 7 * 3600
    db.kv_set(f"meta:lifetime:{ACCOUNT}", json.dumps(saved))
    meta_ads._lifetime_good.clear()
    meta_ads._slow[ACCOUNT] = time.time() + 600
    rows, err = run(meta_ads.lifetime_ads(ACCOUNT))
    assert rows and rows[0]["ad_id"] == "AD1" and "slow" in err and len(calls) == 4
