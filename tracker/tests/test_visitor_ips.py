"""(Dec 23 2026) The watchdog's "Visitors' own addresses" check: how each event request's address was picked,
and how many visitors share an address. Meta had been getting Railway's proxy as everyone's IP."""
import time

import pytest
from starlette.requests import Request

import app
import db
import ipstats
import watchdog
from test_tracker import client, fresh_db, meta  # noqa: F401  (fixtures)

PUBLIC = "api.getcoresupps.com"
RAILWAY = "tracker-production-c839.up.railway.app"
VISITOR = "86.12.40.1"
EVENT_PATHS = ["/collect", "/e", "/quiz", "/q", "/lp", "/l"]
FIXED_AT = watchdog.ADDRESS_FIX_AT            # read before any test moves it


@pytest.fixture(autouse=True)
def no_floor(monkeypatch):
    """The floor is a fixed date; the tests that are not about it must not depend on today's."""
    monkeypatch.setattr(watchdog, "ADDRESS_FIX_AT", 0)


def post(client, path, host=RAILWAY, **headers):
    return client.post(path, content=b"{}", headers={"host": host, **headers})


def picks(named: int = 0, fallback: int = 0) -> None:
    for kind, count in ((ipstats.RAILWAY, named), (ipstats.FALLBACK, fallback)):
        for _ in range(count):
            ipstats.note(kind)


def visitors(ip: str, count: int, age: float = 60) -> None:
    for i in range(count):
        db.upsert_session(f"{ip}-{i}", ip=ip)
    with db._lock:
        db._c().execute("UPDATE sessions SET last_seen=? WHERE ip=?", (time.time() - age, ip))


def spread(addresses: int, each: int, first: int = 0, age: float = 60) -> None:
    for a in range(first, first + addresses):
        visitors(f"10.0.{a // 250}.{a % 250}", each, age)


def busiest() -> None:
    """Three addresses busy enough to be the ones left out, one visitor each above any other in a test."""
    for i in range(3):
        visitors(f"192.0.2.{i + 1}", 10)


def check() -> dict:
    c = watchdog._visitor_ips_check(time.time())
    assert c["id"] == "visitor_ips" and c["name"] == "Visitors' own addresses"
    assert chr(0x2014) not in c["detail"]
    return c


# --- how each request's address was picked -----------------------------------------

@pytest.mark.parametrize("host, headers, kind", [
    (PUBLIC, {"cf-connecting-ip": VISITOR, "x-real-ip": "203.0.113.9"}, "cloudflare"),
    (PUBLIC, {"x-real-ip": VISITOR}, "fallback"),                        # there Railway sees Cloudflare
    (PUBLIC, {"cf-connecting-ip": "not-an-ip", "x-real-ip": VISITOR}, "fallback"),
    (RAILWAY, {"x-real-ip": VISITOR}, "railway"),
    (RAILWAY, {"cf-connecting-ip": VISITOR}, "fallback"),                # believed on the public host only
    (RAILWAY, {"x-forwarded-for": VISITOR}, "fallback"),
    (RAILWAY, {"x-real-ip": "not-an-ip"}, "fallback"),
    (RAILWAY, {}, "fallback"),                                           # the peer
])
def test_each_kind_of_pick_is_told_apart(client, meta, host, headers, kind):
    post(client, "/e", host, **headers)
    assert ipstats.recent() == [kind]


@pytest.mark.parametrize("cf", [None, "not-an-ip"])
def test_without_cloudflares_header_the_public_host_picks_the_same_address_but_names_nobody(client, cf):
    headers = {"host": PUBLIC, "x-real-ip": VISITOR, "x-forwarded-for": "6.6.6.6, 152.233.10.20"}
    if cf:
        headers["cf-connecting-ip"] = cf
    scope = {"type": "http", "headers": [(k.encode(), v.encode()) for k, v in headers.items()]}
    assert app._pick_ip(Request(scope)) == (VISITOR, ipstats.FALLBACK)
    assert app._client_ip(Request(scope)) == VISITOR


@pytest.mark.parametrize("path", EVENT_PATHS)
def test_every_event_route_is_recorded_once_and_its_preflight_is_not(client, meta, path):
    client.options(path, headers={"host": RAILWAY})
    assert ipstats.recent() == []
    post(client, path, **{"x-real-ip": VISITOR})
    assert ipstats.recent() == ["railway"]


def test_other_routes_are_not_recorded(client, meta):
    client.post("/evoria/collect", content=b"{}")
    client.get("/admin/net", headers={"authorization": "Bearer admin-test"})
    client.post("/hub/login", content="token=nope", headers={"content-type": "application/x-www-form-urlencoded"})
    client.get("/health")
    assert ipstats.recent() == []


def test_only_the_latest_500_picks_are_kept():
    picks(fallback=500)
    picks(named=500)
    assert ipstats.recent() == ["railway"] * 500


# --- signal A: the host names the visitor -------------------------------------------

@pytest.mark.parametrize("fallback, total, status", [
    (0, 30, "ok"), (10, 100, "ok"), (11, 100, "warn"), (50, 100, "warn"), (51, 100, "fail"), (30, 30, "fail"),
    (29, 29, "ok"),                                                      # under 30 requests: no verdict
])
def test_the_share_of_unnamed_visitors(fallback, total, status):
    picks(named=total - fallback, fallback=fallback)
    assert check()["status"] == status


def test_the_words_for_unnamed_visitors():
    picks(fallback=40)
    c = check()
    assert c["detail"].startswith("On 40 of the last 40 requests the host did not name the visitor")
    assert "Meta may be getting a shared address" in c["detail"] and "/admin/net" in c["detail"]
    ipstats.clear()
    picks(named=80, fallback=20)
    c = check()
    assert c["status"] == "warn" and "On 20 of the last 100 requests" in c["detail"] and "worth a look" in c["detail"]


# --- signal B: visitors per address -------------------------------------------------

@pytest.mark.parametrize("addresses, each, status", [
    (150, 1, "ok"), (100, 2, "ok"), (60, 3, "warn"), (64, 4, "fail"), (50, 5, "fail"),
])
def test_visitors_per_address(addresses, each, status):
    busiest()
    spread(addresses, each)
    assert check()["status"] == status


@pytest.mark.parametrize("threes, status", [(75, "warn"), (74, "ok")])
def test_the_warning_starts_at_two_and_a_half_per_address(threes, status):
    busiest()
    spread(threes, 3)                                 # 75: 375 visitors on 150 addresses; 74: 374
    spread(150 - threes, 2, first=threes)
    assert check()["status"] == status


def test_the_words_for_shared_addresses():
    busiest()
    spread(40, 5)
    c = check()
    assert c["status"] == "fail"
    assert c["detail"].startswith("200 visitors in 48 h share only 40 addresses. Meta is probably getting")
    assert "as it did until Dec 23 2026" in c["detail"] and "/admin/net" in c["detail"]


def test_under_150_visitors_give_no_verdict():
    busiest()
    spread(21, 7)                                     # 147 visitors, 7 per address...
    spread(2, 1, first=21)                            # ...and 2 more: 149
    c = check()
    assert c["status"] == "ok" and c["detail"] == "Too few visitors in 48 h to compare addresses yet (149)."
    visitors("198.51.100.1", 1)                       # 150 visitors on 24 addresses
    assert check()["status"] == "fail"


def test_the_ok_words():
    assert check()["detail"] == "Too few visitors in 48 h to compare addresses yet (0)."
    picks(named=12)
    assert check()["detail"] == ("Too few visitors in 48 h to compare addresses yet (0). "
                                 "The host named the visitor on all of the last 12 requests.")
    busiest()
    spread(200, 1)
    assert check()["detail"] == ("200 visitors in 48 h came from 200 different addresses, and the host named the "
                                 "visitor on all of the last 12 requests.")
    ipstats.clear()
    assert check()["detail"] == "200 visitors in 48 h came from 200 different addresses."
    picks(named=29, fallback=1)
    assert check()["detail"].endswith("and the host named the visitor on 29 of the last 30 requests.")


def test_the_three_busiest_addresses_are_left_out():
    visitors("192.0.2.1", 2000)                       # a bot
    spread(200, 1)
    c = check()
    assert c["status"] == "ok" and c["detail"].startswith("198 visitors in 48 h came from 198 different addresses")


def test_the_worse_signal_wins_and_both_are_told():
    busiest()
    spread(60, 3)                                     # shared: warn
    picks(fallback=40)                                # unnamed: fail
    c = check()
    assert c["status"] == "fail"
    assert "On 40 of the last 40 requests" in c["detail"] and "180 visitors in 48 h share only 60" in c["detail"]
    ipstats.clear()
    picks(named=40)
    assert check()["status"] == "warn"


def test_sessions_seen_before_the_fix_are_not_counted(monkeypatch):
    busiest()
    spread(40, 5, age=7200)                           # held the proxy address
    assert check()["status"] == "fail"
    monkeypatch.setattr(watchdog, "ADDRESS_FIX_AT", time.time() - 3600)
    c = check()
    assert c["status"] == "ok" and "(0)" in c["detail"]


def test_the_window_is_48_hours():
    busiest()
    spread(40, 5, age=49 * 3600)
    c = check()
    assert c["status"] == "ok" and "(0)" in c["detail"]


def test_sessions_without_an_address_are_not_counted():
    for i in range(300):
        db.upsert_session(f"noip-{i}", fbp="fb.1.1.1")
    assert db.sessions_per_ip(0) == []


def test_the_fix_time_is_the_commit_that_fixed_it_plus_ten_minutes():
    assert FIXED_AT == 1798032683 + 600
