import tracking


def _pv(url):
    return {"event_name": "PageView", "event_id": "PageView_sh-abc", "event_time": 1, "action_source": "website",
            "event_source_url": url, "user_data": {"fbp": "fb.1.1.1"}}


def test_black_seed_page_gets_a_view_content_with_its_own_id():
    vc = tracking.page_view_content(_pv("https://getcoresupps.com/pages/bso-prostate-pdp?utm_source=facebook&ad_id=1"))
    assert vc["event_name"] == "ViewContent"
    assert vc["event_id"] == "ViewContent_sh-abc"
    assert vc["custom_data"]["content_ids"] == ["15652933796093"]
    assert vc["custom_data"]["value"] == 34.99 and vc["custom_data"]["currency"] == "USD"
    assert vc["user_data"] == {"fbp": "fb.1.1.1"} and vc["event_source_url"].endswith("ad_id=1")


def test_other_pages_and_events_get_none():
    assert tracking.page_view_content(_pv("https://getcoresupps.com/pages/about")) is None
    assert tracking.page_view_content(_pv("https://getcoresupps.com/products/black-seed-oil-softgels")) is None
    assert tracking.page_view_content({**_pv("https://getcoresupps.com/pages/bso-prostate-pdp"), "event_name": "AddToCart"}) is None
    assert tracking.page_view_content(None) is None


import attribution

CAT = [
    {"ad_id": "120254630398690702", "adset_id": "120254630391420702", "campaign_id": "120254630390460702",
     "ad_name": "Core Black Seed 2 - do not buy on Amazon", "adset_name": "Black Seed B1 TOP 5", "campaign_name": "Black Seed TOP 5"},
    # the same names in the old (banned) account's campaign
    {"ad_id": "120254566283050246", "adset_id": "120254566189230999", "campaign_id": "120254566189230246",
     "ad_name": "Core Black Seed 2 - do not buy on Amazon", "adset_name": "Black Seed B1 TOP 5", "campaign_name": "Black Seed TOP 5"},
]


def _cut(ad_id):
    return {"ad_id": ad_id, "adset_id": "12025463039", "campaign_id": "120254630390460702", "campaign_name": "Black Seed TOP 5",
            "pair": ("Core Black Seed 2 - do not buy on Amazon", "Black Seed B1 TOP 5")}


def test_link_cut_mid_id_still_finds_the_new_accounts_ad():
    assert attribution.identify(_cut(""), CAT)["ad_id"] == "120254630398690702"
    assert attribution.identify(_cut("1202"), CAT)["ad_id"] == "120254630398690702"
    # an id the named ad doesn't start with is never swapped for it
    assert attribution.identify(_cut("999"), CAT)["ad_id"] == "999"
