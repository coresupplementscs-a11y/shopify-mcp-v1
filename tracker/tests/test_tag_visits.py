"""The overview says how often a visit arrived with a Facebook link tag instead of a click ID, and on how
many of those a real click was kept."""
import asyncio

import db
import watchdog
from test_link_tag import AD_A, REAL, TAG, link, visit
from test_tracker import client, fresh_db, meta, pixel, run_pending  # noqa: F401  (fixtures)


def line():
    checks = asyncio.run(watchdog.run_checks())
    return next(c for c in checks if c["id"] == "link_tags")


def test_the_overview_counts_tagged_visits_and_the_clicks_kept(client, meta):
    assert line()["detail"].startswith("No visit")
    visit(client, link(REAL, ad_id=AD_A))
    visit(client, link(TAG))                                  # this browser keeps its click
    visit(client, link(TAG))                                  # the same visit again: counted once
    visit(client, link(TAG, ad_id=AD_A), cid="other", fbp="fb.1.10.100")     # this one never had one
    visit(client, link("fbclid", ad_id=AD_A), cid="third", fbp="fb.1.10.101")  # a placeholder is not a tag
    got = line()
    assert got["status"] == "ok"
    assert got["detail"] == ("2 visits in 24 h came with a Facebook tag instead of a click ID; a real ad click "
                             "was kept on 1 of them.")
