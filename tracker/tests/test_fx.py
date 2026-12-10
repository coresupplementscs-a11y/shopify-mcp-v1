"""Dec 10 2026: Meta reports money in each ad account's currency (Core Supplements 2 is CAD) and the store is
USD. meta_ads converts once, at the wire; these tests check the conversion, the rate helper (cache, last-saved
fallback, built-in fallback) and the new account's place in the organs line. Nothing here reaches frankfurter,
Meta or Shopify: every ask goes to a mock transport."""
import asyncio
import json
import time

import httpx

import config
import db
import hub
import meta_ads
from test_hub import fresh, graph, insight  # noqa: F401  (fixtures and the row builder)

CAD_ACCOUNT = "456"
SPERMFUEL_9_DEC = "120255346374090769"


def _cad(graph, monkeypatch, rate=0.72):
    """A CAD ad account `456` beside the USD one `123`, with fx_rate mocked (the asks it gets are listed)."""
    graph.accounts[CAD_ACCOUNT] = {"name": "Core Supplements 2", "currency": "CAD", "timezone_name": "America/Toronto"}
    asked = []

    async def fx(from_cur, to_cur):
        asked.append((from_cur, to_cur))
        return 1.0 if from_cur == to_cur else rate
    monkeypatch.setattr(meta_ads, "fx_rate", fx)
    return asked


def test_a_cad_account_comes_out_in_store_dollars(graph, monkeypatch):
    asked = _cad(graph, monkeypatch)
    monkeypatch.setattr(config, "META_AD_ACCOUNT_IDS", [CAD_ACCOUNT])
    graph.pages[CAD_ACCOUNT] = [[insight("A1", "Ad one", 100, purchases=2, value=200,
                                         action_values=[{"action_type": "omni_purchase", "value": "200",
                                                         "7d_click": "150", "1d_view": "50"}])]]
    res = asyncio.run(meta_ads.ad_insights("2026-12-09", "2026-12-10"))
    row = res["rows"][0]
    assert row["spend"] == 72.0                                   # 100 CAD at 0.72
    assert row["meta_value"] == 144.0 and row["meta_click_value"] == 108.0 and row["meta_view_value"] == 36.0
    assert row["meta_purchases"] == 2.0                           # a count, never converted
    assert res["currency"] == "USD"                               # what the numbers are in, not the account's own
    assert res["accounts"][0]["currency"] == "CAD" and res["accounts"][0]["rate_to_store"] == 0.72
    assert ("CAD", "USD") in asked


def test_a_usd_account_is_not_converted_and_needs_no_rate(graph, monkeypatch):
    async def never(*a):
        raise AssertionError("a rate was asked for a USD account")
    monkeypatch.setattr(meta_ads, "_fx_saved", never)
    monkeypatch.setattr(config, "META_AD_ACCOUNT_IDS", ["123"])
    graph.pages["123"] = [[insight("A1", "Ad one", 100, purchases=2, value=200)]]
    res = asyncio.run(meta_ads.ad_insights("2026-12-09", "2026-12-10"))
    assert res["rows"][0]["spend"] == 100.0 and res["rows"][0]["meta_value"] == 200.0 and res["currency"] == "USD"
    assert "rate_to_store" not in res["accounts"][0]
    assert asyncio.run(meta_ads.fx_rate("USD", "usd")) == 1.0 and asyncio.run(meta_ads.fx_rate("", "USD")) == 1.0


def test_two_accounts_add_up_in_one_currency(graph, monkeypatch):
    _cad(graph, monkeypatch)
    monkeypatch.setattr(config, "META_AD_ACCOUNT_IDS", [CAD_ACCOUNT, "123"])
    graph.pages[CAD_ACCOUNT] = [[insight("A1", "cad ad", 100)]]
    graph.pages["123"] = [[insight("A2", "usd ad", 50)]]
    graph.daily[CAD_ACCOUNT] = [{"date_start": "2026-12-09", "spend": "100"}]
    graph.daily["123"] = [{"date_start": "2026-12-09", "spend": "50"}]
    res = asyncio.run(meta_ads.ad_insights("2026-12-09", "2026-12-10"))
    assert sum(r["spend"] for r in res["rows"]) == 122.0
    assert asyncio.run(meta_ads.daily_spend("2026-12-09", "2026-12-10")) == {"2026-12-09": 122.0}


def test_a_cached_read_is_not_converted_twice(graph, monkeypatch):
    asked = _cad(graph, monkeypatch)
    monkeypatch.setattr(config, "META_AD_ACCOUNT_IDS", [CAD_ACCOUNT])
    graph.pages[CAD_ACCOUNT] = [[insight("A1", "Ad one", 100)]]
    first = asyncio.run(meta_ads.ad_insights("2026-12-09", "2026-12-10"))
    again = asyncio.run(meta_ads.ad_insights("2026-12-09", "2026-12-10"))      # the memory cache answers
    assert first["rows"][0]["spend"] == again["rows"][0]["spend"] == 72.0 and len(asked) == 1
    key = "ads:2026-12-09:2026-12-10"
    meta_ads._cache.pop(key)                                       # Meta can't answer: the last full read stands in
    graph.denied[CAD_ACCOUNT] = (403, {"error": {"message": "nope"}})
    meta_ads._cache.pop(f"acct:{CAD_ACCOUNT}", None)
    stale = asyncio.run(meta_ads.ad_insights("2026-12-09", "2026-12-10"))
    assert stale["rows"][0]["spend"] == 72.0 and stale["currency"] == "USD"


def test_the_campaign_table_and_budgets_come_out_in_store_dollars(monkeypatch):
    meta_ads._cache.clear()
    monkeypatch.setattr(config, "META_AD_ACCOUNT_IDS", [CAD_ACCOUNT])

    async def info(acct):
        return {"currency": "CAD", "name": "Core Supplements 2"}

    async def fx(a, b):
        return 0.5 if (a, b) == ("CAD", "USD") else 1.0

    async def paged(path, params, token):
        if path.endswith("/campaigns"):
            return [{"id": SPERMFUEL_9_DEC, "name": "New Engagement campaign spermfuel", "status": "ACTIVE",
                     "effective_status": "ACTIVE", "daily_budget": "40000"}]
        assert "account_currency" in params["fields"]
        return [{"campaign_id": SPERMFUEL_9_DEC, "spend": "200", "impressions": "1000", "cpm": "10",
                 "inline_link_clicks": "100", "cost_per_inline_link_click": "2.00",
                 "actions": [{"action_type": "omni_purchase", "value": "4"}],
                 "action_values": [{"action_type": "omni_purchase", "value": "600"}]}]
    monkeypatch.setattr(meta_ads, "account_info", info)
    monkeypatch.setattr(meta_ads, "fx_rate", fx)
    monkeypatch.setattr(meta_ads, "_paged", paged)
    row = asyncio.run(meta_ads.campaign_table("2026-12-09", "2026-12-10"))["rows"][0]
    assert (row["spend"], row["cpc"], row["cpm"], row["conversion_value"], row["cost_per_result"]) == (
        100.0, 1.0, 5.0, 300.0, 25.0)
    assert row["roas"] == 3.0 and row["budget"] == 200.0 and row["currency"] == "USD"
    meta_ads._cache.clear()


def test_lifetime_spend_is_saved_in_store_dollars(monkeypatch):
    async def info(acct):
        return {"currency": "CAD"}

    async def fx(a, b):
        return 0.72

    async def paged(path, params, token):
        if path.endswith("/ads"):
            return []
        return [{"ad_id": "A1", "spend": "100", "impressions": "10", "clicks": "1", "inline_link_clicks": "1"}]
    monkeypatch.setattr(meta_ads, "account_info", info)
    monkeypatch.setattr(meta_ads, "fx_rate", fx)
    monkeypatch.setattr(meta_ads, "_paged", paged)
    meta_ads._lifetime_good.clear()
    rows, err = asyncio.run(meta_ads.lifetime_ads("456"))
    assert err == "" and rows[0]["spend"] == 72.0
    meta_ads._lifetime_good.clear()
    again, at = meta_ads.saved_lifetime("456")                     # back from the database: not converted again
    assert again[0]["spend"] == 72.0 and at > 0
    db.kv_set("meta:lifetime:456", json.dumps({"at": time.time(), "rows": again, "currency": "EUR"}))
    meta_ads._lifetime_good.clear()
    assert meta_ads.saved_lifetime("456") == ([], 0.0)             # saved in another currency: read again


# --- fx_rate ---------------------------------------------------------------------------------

def _frankfurter(monkeypatch, body=None, boom=None):
    seen = []

    def handler(request: httpx.Request):
        seen.append(request)
        if boom:
            raise boom
        return httpx.Response(200, json=body)
    meta_ads.set_http_client(httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    return seen


def test_fx_rate_asks_frankfurter_once_and_keeps_the_answer(monkeypatch):
    seen = _frankfurter(monkeypatch, body={"amount": 1.0, "base": "CAD", "rates": {"USD": 0.7315}})
    assert asyncio.run(meta_ads.fx_rate("CAD", "USD")) == 0.7315
    assert asyncio.run(meta_ads.fx_rate("cad", "usd")) == 0.7315 and len(seen) == 1          # memory
    assert dict(seen[0].url.params) == {"from": "CAD", "to": "USD"} and seen[0].url.host == "api.frankfurter.app"
    assert "authorization" not in seen[0].headers and not seen[0].content
    meta_ads._cache.clear()                                         # a restart: the database still has it
    assert asyncio.run(meta_ads.fx_rate("CAD", "USD")) == 0.7315 and len(seen) == 1
    assert json.loads(db.kv_get("fx:CAD:USD"))["rate"] == 0.7315


def test_fx_rate_falls_back_to_the_last_saved_rate_when_the_ask_fails(monkeypatch):
    db.kv_set("fx:CAD:USD", json.dumps({"at": time.time() - 40 * 3600, "rate": 0.7011}))       # older than 12 hours
    seen = _frankfurter(monkeypatch, boom=httpx.ConnectError("down"))
    assert asyncio.run(meta_ads.fx_rate("CAD", "USD")) == 0.7011 and len(seen) == 1
    assert asyncio.run(meta_ads.fx_rate("CAD", "USD")) == 0.7011 and len(seen) == 1           # not asked again for 10 minutes


def test_fx_rate_uses_the_built_in_table_only_when_nothing_was_ever_saved(monkeypatch):
    _frankfurter(monkeypatch, boom=httpx.ConnectError("down"))
    assert asyncio.run(meta_ads.fx_rate("CAD", "USD")) == 0.72
    assert db.kv_get("fx:CAD:USD") is None                         # the table is never saved as if it were a rate
    meta_ads._cache.clear()
    _frankfurter(monkeypatch, body={"rates": {}})                  # an answer without a rate counts as a failure
    assert asyncio.run(meta_ads.fx_rate("CAD", "USD")) == 0.72
    meta_ads._cache.clear()
    _frankfurter(monkeypatch, boom=httpx.ConnectError("down"))
    assert round(asyncio.run(meta_ads.fx_rate("USD", "CAD")), 4) == round(1 / 0.72, 4)       # the table works backwards


def test_fx_rate_never_waits_longer_than_a_few_seconds(monkeypatch):
    seen = _frankfurter(monkeypatch, body={"rates": {"USD": 0.7}})
    asyncio.run(meta_ads.fx_rate("CAD", "USD"))
    assert seen[0].extensions["timeout"]["read"] <= 5


# --- the organs line --------------------------------------------------------------------------

def test_the_new_ad_account_is_the_organs_line():
    line = hub._line_of_campaign
    assert line("anything", SPERMFUEL_9_DEC) == "organs"                       # the 9 Dec spermfuel campaign
    assert line("anything", "120255999999990769") == "organs"                  # a newer campaign on it
    assert line("Amino Acid", "120251976689460769") == "archive"               # July, same account: Archive
    assert line("New Sales campaign", "120249990000000769") == "archive"
    assert line("organs", "120251183489780610") == "organs"                    # the old QC1 rule still works
    assert line("sperm pt 3", "120250984445680610") == "archive"
    assert line("x", "120255999999990770") == "archive"                        # another account's id
    assert line("x", "") == "archive" and line(None, None) == "archive"
    one_id = {**hub.LINES["organs"], "campaign_from_id": "120251183489780610"}   # a plain string still works
    old = dict(hub.LINES)
    hub.LINES["organs"] = one_id
    try:
        assert line("x", "120251302984370610") == "organs" and line("x", SPERMFUEL_9_DEC) == "archive"
    finally:
        hub.LINES.clear()
        hub.LINES.update(old)


def test_untamed_hunter_sales_are_organs():
    assert hub._line_of_order({"line_items": [{"title": "Untamed Hunter", "product_id": 15570965037309}]}) == "organs"
    assert hub._line_of_order({"line_items": [{"title": "Untamed Hunter", "product_id": "15570965037309"}]}) == "organs"
    assert hub._line_of_order({"line_items": [{"title": "Untamed Hunter", "handle": "untamed-hunter"}]}) == "organs"
    assert hub._line_of_order({"line_items": [{"title": "Something else", "product_id": "1"}]}) == "archive"
