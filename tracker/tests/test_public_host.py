"""(Dec 22 2026) The public first-party address (api.getcoresupps.com, behind Cloudflare) only takes
storefront events: no data, dashboard, login or admin route answers there. The Railway address is as before."""
import json
import time

import pytest

import config
import db
import hub
from test_tracker import client, fresh_db, meta, run_pending  # noqa: F401  (fixtures)

PUBLIC = "api.getcoresupps.com"
RAILWAY = "tracker-production-c839.up.railway.app"
PAGE = "https://getcoresupps.com/products/spermfuel?fbclid=IwAR" + "x" * 60
UA = "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) FBAN/FBIOS"

PRIVATE_PATHS = [
    "/", "/hub", "/hub/", "/hub/login", "/hub/logout", "/hub/api/overview", "/hub/api/pnl",
    "/hub/api/database/export", "/hub/api/resend/1", "/report", "/admin/backup", "/admin/resend/1", "/admin/net",
    "/api/agents/report", "/webhooks/shopify", "/evoria/collect", "/evoria/webhooks", "/mcp", "/mcp/",
    "/nothing-here", "/favicon.ico", "/robots.txt", "/collect/", "/health/", "/COLLECT", "//hub",
]
METHODS = ["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"]


def ask(client, method, path, host=PUBLIC, **headers):
    return client.request(method, path, headers={"host": host, **headers}, follow_redirects=False)


def assert_bare_404(r):
    assert r.status_code == 404, f"{r.request.method} {r.request.url.path} -> {r.status_code}"
    assert r.content == b""
    for name in ("location", "set-cookie", "www-authenticate"):
        assert name not in r.headers


# --- item 1: what the public address refuses ------------------------------------

@pytest.mark.parametrize("creds", ["none", "bearer", "key", "cookie"])
def test_nothing_private_answers_on_the_public_host(client, monkeypatch, creds):
    monkeypatch.setattr(config, "AGENT_REPORT_TOKEN", config.ADMIN_TOKEN)
    headers, query = {}, ""
    if creds == "bearer":
        headers["authorization"] = f"Bearer {config.ADMIN_TOKEN}"
    elif creds == "key":
        query = f"?key={config.ADMIN_TOKEN}"
    elif creds == "cookie":
        headers["cookie"] = f"{hub.COOKIE}={hub._session_value()}"
    for path in PRIVATE_PATHS:
        for method in METHODS:
            assert_bare_404(ask(client, method, "http://testserver" + path + query, **headers))


def test_the_owners_token_cannot_sign_in_on_the_public_host(client):
    r = client.post("/hub/login", content=f"token={config.ADMIN_TOKEN}", follow_redirects=False,
                    headers={"host": PUBLIC, "content-type": "application/x-www-form-urlencoded"})
    assert_bare_404(r)


def test_the_event_paths_take_no_other_method_on_the_public_host(client):
    for path in ("/collect", "/quiz", "/lp"):
        for method in ("GET", "HEAD", "PUT", "PATCH", "DELETE"):
            assert_bare_404(ask(client, method, path))
    for method in ("HEAD", "POST", "PUT", "DELETE", "OPTIONS"):
        assert_bare_404(ask(client, method, "/health"))


@pytest.mark.parametrize("host", ["API.GetCoreSupps.com", "api.getcoresupps.com:443", "api.getcoresupps.com.",
                                  "api.getcoresupps.com.:8443"])
def test_the_host_is_matched_without_case_port_or_trailing_dot(client, host):
    assert_bare_404(ask(client, "GET", "/hub/login", host=host))


@pytest.mark.parametrize("host", [RAILWAY, "getcoresupps.com", "api.getcoresupps.com.example.com",
                                  "xapi.getcoresupps.com"])
def test_other_hosts_still_have_the_dashboard(client, host):
    assert ask(client, "GET", "/hub", host=host).status_code == 200


def test_the_public_hosts_come_from_the_setting(client, monkeypatch):
    monkeypatch.setattr(config, "PUBLIC_EVENT_HOSTS", {"events.example.com"})
    assert_bare_404(ask(client, "GET", "/hub", host="events.example.com"))
    assert ask(client, "GET", "/hub", host=PUBLIC).status_code == 200


def test_the_setting_is_a_comma_list_and_never_blank(monkeypatch):
    monkeypatch.delenv("PUBLIC_EVENT_HOSTS", raising=False)
    assert config._public_event_hosts() == {PUBLIC}
    monkeypatch.setenv("PUBLIC_EVENT_HOSTS", "  ")
    assert config._public_event_hosts() == {PUBLIC}
    monkeypatch.setenv("PUBLIC_EVENT_HOSTS", " A.example.com:443, b.example.com. ,")
    assert config._public_event_hosts() == {"a.example.com", "b.example.com"}


# --- item 1: what the public address takes --------------------------------------

def test_public_health_says_only_ok(client, monkeypatch):
    monkeypatch.setenv("RAILWAY_GIT_COMMIT_SHA", "abcdef1234567")
    r = ask(client, "GET", "/health")
    assert r.status_code == 200 and r.json() == {"status": "ok"}
    assert ask(client, "GET", "/health", host=RAILWAY).json() == {"status": "ok", "commit": "abcdef1"}


def send_collect(client, path, host, cid, **headers):
    body = {"id": f"evt{time.time_ns()}", "ts": int(time.time() * 1000), "url": PAGE, "name": "page_viewed",
            "cid": cid, "fbp": "fb.1.10.99"}
    return client.post(path, content=json.dumps(body),
                       headers={"host": host, "content-type": "text/plain", "user-agent": UA, **headers})


def send_quiz(client, path, host, session, **headers):
    body = {"session": session, "kind": "start", "tz": "Europe/London"}
    return client.post(path, content=json.dumps(body), headers={"host": host, "user-agent": UA, **headers})


def send_lp(client, path, host, event_id, **headers):
    body = {"name": "PageView", "id": event_id, "ts": int(time.time() * 1000), "url": PAGE, "fbp": "fb.1.10.99"}
    return client.post(path, content=json.dumps(body), headers={"host": host, "user-agent": UA, **headers})


def test_events_reach_their_handlers_on_the_public_host(client, meta):
    assert send_collect(client, "/collect", PUBLIC, "cl-public").status_code == 204
    assert db.get_session("cl-public")["fbp"] == "fb.1.10.99"
    assert send_quiz(client, "/quiz", PUBLIC, "qPublic0001").status_code == 204
    assert [r["session"] for r in db.query("SELECT session FROM quiz_events")] == ["qPublic0001"]
    assert send_lp(client, "/lp", PUBLIC, "PageView_public1").status_code == 204
    run_pending(client)
    assert "PageView_public1" in [e["event_id"] for e in meta.events]


def assert_same_preflight(client, path):
    origin = {"origin": "https://untamed.getcoresupps.com", "access-control-request-method": "POST"}
    public, railway = (ask(client, "OPTIONS", path, host=h, **origin) for h in (PUBLIC, RAILWAY))
    assert public.status_code == railway.status_code == 204
    cors = lambda r: {k: v for k, v in r.headers.items() if k.startswith("access-control-") or k == "vary"}
    assert cors(public) == cors(railway) and cors(public)


def test_the_preflight_answers_as_on_the_railway_host(client):
    for path in ("/collect", "/quiz", "/lp"):
        assert_same_preflight(client, path)


# --- item 2: neutral names (some blockers match "collect") ------------------------

@pytest.mark.parametrize("host", [PUBLIC, RAILWAY])
def test_the_neutral_names_do_the_same_work_on_every_host(client, meta, host):
    assert send_collect(client, "/e", host, "cl-alias").status_code == 204
    assert db.get_session("cl-alias")["fbp"] == "fb.1.10.99"
    assert send_quiz(client, "/q", host, "qAlias00001").status_code == 204
    assert [r["session"] for r in db.query("SELECT session FROM quiz_events")] == ["qAlias00001"]
    assert send_lp(client, "/l", host, "PageView_alias1").status_code == 204
    run_pending(client)
    assert "PageView_alias1" in [e["event_id"] for e in meta.events]


@pytest.mark.parametrize("alias, path", [("/e", "/collect"), ("/q", "/quiz"), ("/l", "/lp")])
def test_the_neutral_names_have_the_same_cors(client, alias, path):
    assert_same_preflight(client, alias)
    for host in (PUBLIC, RAILWAY):
        for origin in ({}, {"origin": "https://untamed.getcoresupps.com"}):
            for method, body in (("OPTIONS", ""), ("POST", "not json")):
                a, p = (client.request(method, u, content=body, headers={"host": host, **origin}) for u in (alias, path))
                cors = lambda r: {k: v for k, v in r.headers.items() if k.startswith("access-control-") or k == "vary"}
                assert (a.status_code, cors(a), a.content) == (p.status_code, cors(p), p.content)


def test_the_neutral_names_take_no_other_method_on_the_public_host(client):
    for path in ("/e", "/q", "/l"):
        for method in ("GET", "HEAD", "PUT", "PATCH", "DELETE"):
            assert_bare_404(ask(client, method, path))


# --- item 3: the visitor's address behind Cloudflare ------------------------------

PROXY_SAW = "172.70.34.10"                      # the hop Railway appends: Cloudflare's own server


def lp_address(client, meta, host, cf):
    event_id = f"PageView_ip{time.time_ns()}"
    headers = {"x-forwarded-for": PROXY_SAW}
    if cf is not None:
        headers["cf-connecting-ip"] = cf
    assert send_lp(client, "/l", host, event_id, **headers).status_code == 204
    run_pending(client)
    return next(e for e in meta.events if e["event_id"] == event_id)["user_data"]["client_ip_address"]


@pytest.mark.parametrize("ip", ["86.12.40.1", "2a02:8440:1234::5", "2a02:8440:abcd:ef01:2345:6789:abcd:ef01"])
def test_the_public_host_sends_meta_the_visitor_cloudflare_names(client, meta, ip):
    assert lp_address(client, meta, PUBLIC, ip) == ip


@pytest.mark.parametrize("path", ["/collect", "/e"])
def test_the_store_pixel_keeps_an_ipv6_visitor_from_cloudflare(client, meta, path):
    ip = "2a02:8440:1234::5"
    assert send_collect(client, path, PUBLIC, "cl-v6", **{"x-forwarded-for": PROXY_SAW, "cf-connecting-ip": ip}
                        ).status_code == 204
    assert db.get_session("cl-v6")["ip"] == ip
    run_pending(client)
    assert [e["user_data"]["client_ip_address"] for e in meta.events] == [ip]


def test_the_quiz_judges_crawlers_by_the_visitors_address(client):
    # Meta's ad review comes from Meta's own network: seen only if the quiz reads Cloudflare's header.
    headers = {"x-forwarded-for": PROXY_SAW, "cf-connecting-ip": "2a03:2880:f0ff::1"}
    assert send_quiz(client, "/q", PUBLIC, "qMetaReview6", **headers).status_code == 204
    assert [r["bot"] for r in db.query("SELECT bot FROM quiz_events")] == [1]


@pytest.mark.parametrize("host", [RAILWAY, "getcoresupps.com"])
def test_other_hosts_ignore_cloudflares_header(client, meta, host):
    assert lp_address(client, meta, host, "86.12.40.1") == PROXY_SAW


@pytest.mark.parametrize("cf", [None, "", "not-an-ip", "86.12.40.1, 9.9.9.9", "86.12.40.999", "86.12.40.1:443",
                                "fe80::1%eth0"])
def test_a_missing_or_malformed_header_changes_nothing(client, meta, cf):
    assert lp_address(client, meta, PUBLIC, cf) == PROXY_SAW


# --- (Dec 23 2026) Railway's edge names the visitor in X-Real-IP ----------------

EDGE_HOP = "152.233.10.20"                      # the hop Railway appends now: its own shared proxy


def net(client, host=RAILWAY, token=None, **headers):
    auth = {"authorization": f"Bearer {token or config.ADMIN_TOKEN}"}
    return client.get("/admin/net", headers={"host": host, **auth, **headers})


@pytest.mark.parametrize("host", [RAILWAY, PUBLIC])
def test_railways_x_real_ip_wins_over_x_forwarded_for(client, meta, host):
    event_id = f"PageView_ip{time.time_ns()}"
    headers = {"x-real-ip": " 86.12.40.1 ", "x-forwarded-for": f"6.6.6.6, {EDGE_HOP}"}
    assert send_lp(client, "/l", host, event_id, **headers).status_code == 204
    run_pending(client)
    assert [e["user_data"]["client_ip_address"] for e in meta.events if e["event_id"] == event_id] == ["86.12.40.1"]


@pytest.mark.parametrize("bad", ["abc", "", "1.2.3.4%eth0", "86.12.40.999", "86.12.40.1, 9.9.9.9", "86.12.40.1:443"])
def test_an_invalid_x_real_ip_falls_back_to_x_forwarded_for(client, bad):
    r = net(client, **{"x-real-ip": bad, "x-forwarded-for": f"6.6.6.6, {EDGE_HOP}"})
    assert r.json()["picked"] == EDGE_HOP


def test_cloudflares_header_still_beats_x_real_ip_on_the_public_host(client, meta):
    headers = {"cf-connecting-ip": "86.12.40.1", "x-real-ip": PROXY_SAW}     # there Railway sees Cloudflare
    event_id = f"PageView_ip{time.time_ns()}"
    assert send_lp(client, "/l", PUBLIC, event_id, **headers).status_code == 204
    run_pending(client)
    assert [e["user_data"]["client_ip_address"] for e in meta.events if e["event_id"] == event_id] == ["86.12.40.1"]


def test_an_ipv6_x_real_ip_is_returned_normalised(client):
    r = net(client, **{"x-real-ip": "2A02:8440:1234:0000:0000:0000:0000:0005", "x-forwarded-for": EDGE_HOP})
    assert r.json()["picked"] == "2a02:8440:1234::5"


# --- (Dec 23 2026) the admin-only address check -----------------------------------

def test_admin_net_needs_the_bearer_token(client):
    for r in (client.get("/admin/net"),
              client.get(f"/admin/net?key={config.ADMIN_TOKEN}"),
              client.get("/admin/net", headers={"cookie": f"{hub.COOKIE}={hub._session_value()}"}),
              net(client, token="nope")):
        assert r.status_code == 401 and r.json() == {"error": "unauthorized"}


def test_admin_net_shows_what_the_server_saw(client):
    r = net(client, **{"x-real-ip": "86.12.40.1", "x-forwarded-for": f" 6.6.6.6 , {EDGE_HOP},",
                       "cf-connecting-ip": "203.0.113.9", "x-railway-edge": "railway/europe-west4"})
    assert r.status_code == 200
    assert r.json() == {"picked": "86.12.40.1", "x_real_ip": "86.12.40.1", "x_forwarded_for": ["6.6.6.6", EDGE_HOP],
                        "cf_connecting_ip": "203.0.113.9", "peer": "testclient", "host": RAILWAY,
                        "railway_edge": "railway/europe-west4"}
    empty = net(client).json()
    assert [empty[k] for k in ("picked", "x_real_ip", "x_forwarded_for", "cf_connecting_ip", "railway_edge")
            ] == ["", "", [], "", ""]


def test_admin_net_is_not_there_on_the_public_host(client):
    assert_bare_404(net(client, host=PUBLIC))
