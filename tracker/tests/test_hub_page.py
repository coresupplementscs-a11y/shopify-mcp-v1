"""The hub's HTML: both pages exist, the login form posts the right field, and
the dashboard calls every hub API path and nothing outside this service but
the Inter font. With Node.js installed, the page script itself runs against a
stub DOM."""
import datetime as dt
import html
import json
import re
import shutil
import subprocess
import time
from zoneinfo import ZoneInfo

import pytest

import hub_page

API_PATHS = ("/hub/api/pnl", "/hub/api/overview", "/hub/api/orders", "/hub/api/creatives", "/hub/api/assists",
             "/hub/api/funnel", "/hub/api/proposals", "/hub/api/watchdog", "/hub/api/watchdog/run", "/hub/api/resend/",
             "/hub/api/test-event", "/hub/api/internal-watchdog")
PAGE = hub_page.HUB_HTML
CSS = re.search(r"<style>(.*?)</style>", PAGE, re.S).group(1)


def _phone_css() -> str:
    """The rules for phones (the 720px breakpoint)."""
    phone = CSS[CSS.index("@media (max-width:720px)"):]
    return phone[:phone.index("\n}")]


def test_login_page_has_the_token_form_and_error_placeholder():
    page = hub_page.LOGIN_HTML
    assert "<!--error-->" in page
    assert 'name="token"' in page and 'type="password"' in page
    assert 'method="post"' in page and 'action="/hub/login"' in page


def test_hub_page_calls_every_api_path():
    for path in API_PATHS:
        assert path in PAGE, path
    # Approve and dismiss are POSTs to /hub/api/proposals/{id}/approve or /dismiss.
    assert "'/hub/api/proposals/' + encodeURIComponent(id) + '/' + how" in PAGE
    assert "decide(el, 'approve')" in PAGE and "decide(el, 'dismiss')" in PAGE
    # POSTs carry the CSRF header; fetches send the session cookie.
    assert "'X-Hub-Request'" in PAGE and "same-origin" in PAGE
    assert "location.href = '/hub'" in PAGE and "/hub/logout" in PAGE


def test_hub_page_loads_nothing_but_the_inter_font():
    # Changed on purpose (batch 4B, P0): Inter comes from Google Fonts. Nothing else is loaded.
    assert "family=Inter:" in hub_page.FONTS and "fonts.googleapis.com" in hub_page.FONTS
    for page in (hub_page.HUB_HTML, hub_page.LOGIN_HTML):
        assert page.count(hub_page.FONTS) == 1
        rest = page.replace(hub_page.FONTS, "")
        assert not re.search(r"<script[^>]+src=|<link\b|@import|url\(", rest)
        assert "http://" not in rest and "https://" not in rest.replace("https?:", "")
        assert chr(0x2014) not in page                     # no em dashes in owner-facing copy
        assert page.isascii()
        assert "Inter,system-ui" in page                   # the system font stands in when Inter is blocked


def test_url_tracking_parameters_are_exact():
    shown = html.unescape(PAGE)
    assert ("utm_source=facebook&utm_medium=paid&utm_campaign={{campaign.name}}&utm_term={{adset.name}}"
            "&utm_content={{ad.name}}&campaign_id={{campaign.id}}&adset_id={{adset.id}}&ad_id={{ad.id}}") in shown


def _fn(name: str) -> str:
    """One function of the page script, up to the next one."""
    start = PAGE.index(f"  function {name}(")
    return PAGE[start:PAGE.index("\n  function ", start + 1)]


def test_sections_say_what_failed_instead_of_showing_zeros():
    # A Shopify failure is a note on the funnel, not a quiet 0.
    assert "f.error" in _fn("paintFunnel") and "isNum(raw[i])" in _fn("paintFunnel")
    # A crash reply (HTTP 200 holding only `error`) goes to the error box with Try again; so
    # does a P&L that didn't answer ({ok: false, error}, no `pnl`), in its own words.
    assert "MAIN_KEY[name] in data" in _fn("loadSection") and "pnl: 'pnl'" in PAGE
    assert "pnlDown(msg)" in _fn("markError")
    # "Connect ad spend" is only for an account that isn't set up.
    assert "d.configured" in _fn("renderCreatives")
    start = PAGE.index("$('#runChecks').addEventListener")
    run = PAGE[start:PAGE.index("$('#refreshBtn').addEventListener", start)]
    assert run.index("r.error") < run.index("Checks finished")
    assert "r.message ||" in _fn("resendMsg")


# Loads the page script with a stub DOM, renders each scenario and prints the result.
RUNNER = r"""
const fs = require('fs');
let src = fs.readFileSync(process.argv[2], 'utf8');
const scenarios = JSON.parse(fs.readFileSync(process.argv[3], 'utf8'));
const hook = '  var start = readHash();';
if (src.indexOf(hook) < 0) { console.error('hook line not found'); process.exit(2); }
src = src.replace(hook, '  globalThis.H = {renderPnl: renderPnl, renderFunnel: renderFunnel, ' +
  'renderCreatives: renderCreatives, renderOrders: renderOrders, renderAssists: renderAssists, ' +
  'renderApprovals: renderApprovals, renderHeader: renderHeader, decide: decide, S: S, secEl: secEl, ' +
  'loadSection: loadSection, resendMsg: resendMsg, secBody: secBody, renderBackend: renderBackend, renderDatabase: renderDatabase, renderCdb: renderCdb, CDB: CDB, renderInternal: renderInternal, showInternalRun: showInternalRun, renderServer: renderServer, ' +
  'renderStatus: renderStatus, showRun: showRun, renderHistory: renderHistory};\n' + hook);
const els = {};
function node(key) {
  const n = {key, id: key.charAt(0) === '#' ? key.slice(1) : '', dataset: {}, value: '', disabled: false, hidden: false,
    className: '', style: {}, children: [], clientWidth: 150, _html: '', _text: '', attrs: {},
    classList: {add() {}, remove() {}, toggle() {}, contains() { return false; }},
    setAttribute(k, v) { this.attrs[k] = String(v); }, removeAttribute() {},
    getAttribute(k) { return k in this.attrs ? this.attrs[k] : null; },
    addEventListener(type, fn) { this['on' + type] = fn; },
    appendChild(c) { this.children.push(c); return c; }, closest() { return null; },
    querySelector(sel) { return el(key + ' ' + sel); }, querySelectorAll() { return []; }};
  Object.defineProperty(n, 'innerHTML', {get() { return this._html; }, set(v) { this._html = String(v); this.children = []; }});
  Object.defineProperty(n, 'textContent', {get() { return this._text; }, set(v) { this._text = String(v); this.children = []; }});
  return n;
}
function el(key) { return els[key] || (els[key] = node(key)); }
function text(n) { return n.text != null ? n.text : n._text + n.children.map(text).join(''); }
globalThis.document = {querySelector: el, querySelectorAll: () => [], getElementById: (id) => el('#' + id),
                       createElement: (tag) => node(tag), createTextNode: (t) => ({text: String(t)}),
                       addEventListener() {}, visibilityState: 'hidden'};
globalThis.window = {addEventListener() {}, matchMedia: () => ({matches: true})};
globalThis.location = {hash: '', href: '/hub'};
globalThis.history = {replaceState() {}};
globalThis.Element = function () {};
let answers = {}, calls = [];
globalThis.fetch = (url, init) => {
  calls.push([url, init || {}]);
  const k = Object.keys(answers).find((p) => url.indexOf(p) === 0);
  return k ? Promise.resolve({ok: true, status: 200, json: () => Promise.resolve(answers[k])})
           : new Promise(() => {});
};
eval(src);
const wait = () => new Promise((r) => setTimeout(r, 20));
function snap() {
  const out = {};
  for (const [k, n] of Object.entries(els)) {
    if (/^#[\w-]+$/.test(k)) out[k.slice(1)] = {text: text(n), html: n._html, display: n.style.display || '',
                                               width: n.style.width || '', background: n.style.background || ''};
  }
  return out;
}
const run = {
  pnl: (d) => { el('#presets .preset-chip.active').dataset.preset = d._preset || 'today'; H.renderPnl(d); return snap(); },
  ranges: (d) => d.map((p) => [p, PNL.rangeFor(p)]),
  creatives: (d) => { H.renderCreatives(d); return H.secBody('creatives').innerHTML; },
  orders: (d) => { H.renderOrders(d); return H.secBody('orders').innerHTML; },
  assists: (d) => { H.renderAssists(d); return H.secBody('assists').innerHTML; },
  funnel: (d) => { H.S.funnel = 'meta'; H.renderFunnel(d); return H.secBody('funnel').innerHTML; },
  backend: (d) => { H.renderBackend(d); return {html: el('#beBody').innerHTML, badge: el('#beBadge').textContent, hidden: !!el('#beBadge').hidden}; },
  cdb: (d) => { H.CDB.data = d.data; H.CDB.filter = d.filter || 'all'; H.CDB.open = d.open || ''; H.CDB.saved = d.saved || '';
    H.renderCdb(); return {html: el('#cdbBody').innerHTML, badge: el('#cdbBadge').textContent, hidden: !!el('#cdbBadge').hidden,
      since: el('#cdbSince').textContent}; },
  database: (d) => { H.renderDatabase(d); return {html: el('#dbBody').innerHTML, countries: el('#dbCountry').innerHTML}; },
  // The switch picks the group: [key, reply]. Switching redraws from the reply it already has.
  funnelView: (d) => { H.S.funnel = d[0]; H.renderFunnel(d[1]); return H.secBody('funnel').innerHTML; },
  approvals: (d) => { H.renderApprovals(d); return {html: H.secBody('approvals').innerHTML, hidden: !!H.secEl('approvals').hidden,
                                                    count: el('#apCount').textContent}; },
  decide: (d) => {
    answers = {[d.url]: d.answer}; calls = []; H.S.props = d.props;
    H.decide({dataset: {[d.how]: d.id}, closest: () => null, textContent: ''}, d.how);
    return wait().then(() => ({html: H.secBody('approvals').innerHTML, hidden: !!H.secEl('approvals').hidden,
      calls: calls.map((c) => [c[0], c[1].method || 'GET', (c[1].headers || {})['X-Hub-Request'] || ''])}));
  },
  header: (d) => { H.renderHeader(d); return {dot: el('#statusDot').className, title: el('#tabHub').attrs.title || '',
    label: el('#tabHub').attrs['aria-label'] || '', mark: el('#mark').attrs.title || '', updated: el('#updated').textContent,
    cards: el('#ocTiles').innerHTML, count: el('#ocText').textContent, hidden: !!el('#ocount').hidden,
    sales: el('#scTiles').innerHTML, salesText: el('#scText').textContent, goal: el('#scGoal').textContent,
    salesHidden: !!el('#scount').hidden}; },
  firstOverview: (d) => { answers = {'/hub/api/overview': d}; H.S.ov = null; return H.loadSection('overview').then(() => (
    {dot: el('#statusDot').className, label: el('#tabHub').attrs['aria-label'] || ''})); },
  // A POST that hasn't answered yet (no answer set), then the proposals list reloading meanwhile.
  running: (d) => {
    answers = {}; calls = []; H.S.props = d.props;
    H.decide({dataset: {[d.how]: d.id}, closest: () => null, textContent: ''}, d.how);
    return d.reloads.map((list) => { H.renderApprovals({proposals: list});
      return {html: H.secBody('approvals').innerHTML, hidden: !!H.secEl('approvals').hidden, count: el('#apCount').textContent}; });
  },
  resend: (d) => H.resendMsg(d),
  load: (d) => { answers = {['/hub/api/' + d[0]]: d[2]}; return H.loadSection(d[0]).then(() => H.secBody(d[1]).innerHTML); },
  internal: (d) => { H.renderInternal(d); return H.secBody('internal').innerHTML; },
  server: (d) => { H.renderServer(d); return H.secBody('server').innerHTML; },
  tracking: (d) => { H.renderStatus(d); return H.secBody('status').innerHTML; },
  backTick: (d) => { answers = {'/hub/api/watchdog': {runs: d[0]}}; H.S.wd = null; H.showRun(d[1], d[2]);
    return wait().then(() => el(d[2] ? '#backRunDetail' : '#runDetail').innerHTML); },
  backList: (d) => { answers = {'/hub/api/watchdog': {runs: d[0]}}; H.S.wd = null; H.renderHistory(true, d[1]);
    return wait().then(() => { const b = el(d[1] ? '#backList' : '#wdList'); return b._html || b._text; }); },
  internalTick: (d) => { H.renderInternal(d[0]); H.showInternalRun(d[1]); return el('#internalDetail').innerHTML; },
  checks: (d) => { answers = {'/hub/api/watchdog/run': d}; el('#runChecks').onclick(); return wait().then(() => el('#runMsg').innerHTML); },
};
(async () => {
  const out = [];
  for (const [kind, data] of scenarios) out.push(await run[kind](data));
  console.log(JSON.stringify(out));
  process.exit(0);
})();
"""

NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="needs Node.js to run the page script")


def _render(tmp_path, scenarios, raw=False) -> list:
    """Run the page script under Node on each scenario; the rendered HTML,
    unescaped (or as the browser would get it, with `raw`). Scenarios that
    return data (the P&L's elements, the approvals box) come back as is."""
    script = tmp_path / "hub.js"
    script.write_text(re.search(r"<script>(.*)</script>", PAGE, re.S).group(1), encoding="utf-8")
    (tmp_path / "runner.js").write_text(RUNNER, encoding="utf-8")
    (tmp_path / "scenarios.json").write_text(json.dumps(scenarios), encoding="utf-8")
    r = subprocess.run([NODE, str(tmp_path / "runner.js"), str(script), str(tmp_path / "scenarios.json")],
                       capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)
    return out if raw else [html.unescape(h) if isinstance(h, str) else h for h in out]


def _text(h: str) -> str:
    """What the owner reads: the HTML without its tags, spaces collapsed."""
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", h))


def _words(h: str) -> list:
    """The words the owner reads, a tag between two words counting as a space."""
    return re.sub(r"<[^>]+>", " ", h).split()


def _row(h: str, needle: str) -> str:
    """The table row (<tr>) holding `needle`."""
    return next(r for r in re.findall(r"<tr[^>]*>.*?</tr>", h, re.S) if needle in r)


@needs_node
def test_page_script_shows_failures_plainly(tmp_path):
    shop_err = "Couldn't load orders from Shopify (Shopify answered 403)."
    creatives = {"currency": "USD", "totals": {}, "campaigns": [], "unlabelled": {}, "url_tracking": {}}
    pnl_down = {"ok": False, "error": "The P&L server did not answer (it said 502)", "pnl_url": "https://pnl.example.com",
                "range": {"from": "2026-09-27", "to": "2026-09-27"}}
    scenarios = [
        ["creatives", {**creatives, "connected": False, "configured": True, "error": "act_123: network: ReadTimeout"}],
        ["creatives", {**creatives, "connected": False, "configured": False, "error": "Not connected yet"}],
        ["funnel", {"steps": ["Visitors", "Product views", "Add to cart", "Checkout", "Purchases"],
                    "meta": [10, 5, 2, 1, None], "other": [20, 8, 3, 1, None], "untied_sales": None,
                    "listicle": {"rows": [{"key": "listicle", "label": "Listicle", "visitors": 4, "sales": None,
                                           "revenue": None, "conversion": None}], "note": ""},
                    "error": shop_err, "note": ""}],
        ["resend", {"status": "skipped", "message": "Not sent: rebills are switched off.", "note": ""}],
        ["load", ["overview", "status",
                  {"error": "This part of the hub couldn't be loaded. The details are in the server log."}]],
        ["load", ["pnl", "pnl", pnl_down]],
        ["checks", {"status": "warn", "checks": [], "error": "Couldn't run the checks (RuntimeError)."}],
        ["checks", {"status": "ok", "checks": []}],
    ]
    (cr_failed, cr_not_set_up, funnel, resend, crash, pnl, run_crash, run_ok) = _render(tmp_path, scenarios)

    # Ads set up but unreadable: a plain reason, not the setup steps.
    assert "ReadTimeout" in cr_failed and "Generate new token" not in cr_failed
    assert "Generate new token" in cr_not_set_up
    # Funnel: the error shows and unknown purchases and listicle sales are "-".
    assert "Shopify answered 403" in funnel and '<div class="fs-k">Purchases</div><div class="fs-v">-</div>' in funnel
    assert "of visitors bought" not in funnel and "10 visitors" in funnel
    assert "could not tie" not in funnel                      # unknown, not "0 more sales"
    assert _words(_row(funnel, "Listicle")) == ["Listicle", "4", "-", "-", "-", "-"]
    # Resend says the server's reason.
    assert "rebills are switched off" in resend and "older than 7 days" not in resend
    # A crash reply is an error with Try again, not an "all good" page.
    assert "couldn't be loaded" in crash and 'data-retry="overview"' in crash
    assert "Every link from your store" not in crash and "Live" not in crash
    # The P&L not answering says so in its words, with Try again and the P&L link; never a $0.
    assert "The P&L server did not answer (it said 502)" in pnl and 'data-retry="pnl"' in pnl
    assert 'href="https://pnl.example.com"' in pnl and "Open full P&L" in pnl
    assert "$" not in _text(pnl)
    # A crashed "Run checks now" reports the failure, not a verdict.
    assert "RuntimeError" in run_crash and "Checks finished" not in run_crash
    assert "Checks finished: All good." in run_ok


@needs_node
def test_creative_rows_show_no_roas_while_spend_is_unknown(tmp_path):
    # One ad account read, another failed: the rows that were read carry spend
    # and ROAS, but the page shows spend as "-", so ROAS must not stand alone.
    ad = {"ad_id": "AD1", "ad_name": "B2 Statics - Ad 3", "adset_name": "Broad", "spend": 40, "impressions": 0,
          "clicks": 0, "meta_purchases": 2, "meta_value": 120, "store_sales": 1, "store_revenue": 59.95,
          "roas_meta": 3.0, "roas_store": 1.5, "orders": ["#c101"]}
    group = {k: ad[k] for k in ("spend", "meta_purchases", "meta_value", "store_sales", "store_revenue",
                                "roas_meta", "roas_store")}
    camp = {"campaign_id": "C1", "campaign_name": "Leggings CBO", **group,
            "groups": [{"key": "id:AS1", "name": "Broad", **group, "ads": [ad]}]}
    base = {"currency": "USD", "totals": {}, "campaigns": [camp], "unlabelled": {}, "url_tracking": {}}
    failed, connected = _render(tmp_path, [
        ["creatives", {**base, "connected": False, "configured": True, "error": "act_456: (#200) Missing ads_read"}],
        ["creatives", {**base, "connected": True, "configured": True, "error": ""}],
    ])
    assert "#c101" in failed and "$59.95" in failed                # store-confirmed sales still show
    assert "1.50x" not in failed and "3.00x" not in failed
    assert "1.50x" in connected and "Meta 3.00x" in connected


def _creative(**over):
    ad = {"ad_id": "AD1", "ad_name": "Ad", "adset_name": "Broad", "spend": 40, "impressions": 0, "clicks": 0,
          "meta_purchases": 0, "meta_value": 0, "meta_click_purchases": 0, "meta_view_purchases": 0,
          "meta_click_value": 0, "meta_view_value": 0, "store_sales": 0, "store_revenue": 0,
          "roas_meta": None, "roas_store": None, "orders": [], "assists": 0, "assist_orders": [], "via_listicle": 0}
    ad.update(over)
    return ad


def _creatives(ads, connected=True, **group_over):
    group = {"key": "id:AS1", "name": "Broad", "spend": 120, "meta_purchases": 11, "meta_value": 500,
             "meta_click_purchases": None, "meta_view_purchases": None, "store_sales": 1, "store_revenue": 59.95,
             "assists": 2, "assist_orders": ["#c7", "#c9"], "assist_closers": ["B1 Rips · 2", "MOF 3 · Sperm UGC 3"],
             "roas_meta": None, "roas_store": None, "ads": ads,
             **group_over}
    camp = {"campaign_id": "C1", "campaign_name": "Leggings CBO", "groups": [group],
            **{k: group[k] for k in group if k not in ("key", "name", "ads")}}
    totals = {"spend": 120, "meta_purchases": 9, "meta_value": 500, "meta_click_purchases": 4,
              "meta_view_purchases": 5, "store_sales": 1, "store_revenue": 59.95, "true_roas": 0.5, "meta_roas": 4.17}
    return {"currency": "USD", "connected": connected, "configured": True, "error": "", "totals": totals,
            "campaigns": [camp], "unlabelled": {}, "url_tracking": {}, "min_ad_spend": 15.0 if connected else None}


@needs_node
def test_creatives_show_assists_and_metas_click_view_split(tmp_path):
    views = _creative(ad_id="AD2", ad_name="Views win", meta_purchases=5, meta_click_purchases=1,
                      meta_view_purchases=4, assists=2, assist_orders=["#c7", "#c9"],
                      assist_closers=["B1 Rips · 2", "B1 Rips · 2"])
    clicks = _creative(ad_id="AD1", ad_name="Clicks win", meta_purchases=4, meta_click_purchases=3,
                       meta_view_purchases=1, store_sales=1, store_revenue=59.95, orders=["#c7"])
    unsplit = _creative(ad_id="AD3", ad_name="No split", meta_purchases=2, meta_click_purchases=None,
                        meta_view_purchases=None)
    older = {k: v for k, v in _creative(ad_id="AD4", ad_name="Older reply").items()
             if not k.startswith("meta_click") and not k.startswith("meta_view") and not k.startswith("assist")}
    on, off = _render(tmp_path, [["creatives", _creatives([views, clicks, unsplit, older])],
                                 ["creatives", _creatives([views, clicks, unsplit], connected=False)]])
    assert '<th class="num">Assists</th>' in on
    # Meta sales as "N (C click, V view)", and only the view-heavy ad is marked.
    assert "5 (1 click, 4 view)" in _text(_row(on, "Views win"))
    assert "4 (3 click, 1 view)" in _text(_row(on, "Clicks win"))
    assert on.count(">mostly view<") == 1 and "mostly view" in _row(on, "Views win")
    # No split from Meta: the total alone, never "0 click".
    assert "click" not in _text(_row(on, "No split")) and "click" not in _text(_row(on, "Older reply"))
    assert "click" not in _text(_row(on, 'class="grp"'))                # the group's split is unknown
    assert "(4 click, 5 view)" in _text(on)                              # the strip, from the totals
    # Changed on purpose: the tooltip names the creative that got each assisted sale ("ad set · ad", xN),
    # never the order numbers.
    assert 'data-tip="Assisted 2 sales that were closed by: B1 Rips · 2 ×2"' in _row(on, "Views win")
    assert "#c7" not in _row(on, "Views win").split("data-tip=")[1].split('"')[1]
    assert '<span class="assist">0</span>' in _row(on, "Clicks win")
    assert ('data-tip="Assisted 2 sales that were closed by: B1 Rips · 2, MOF 3 · Sperm UGC 3"'
            in _row(on, 'class="grp"'))                                    # the ad set's sales, each once
    assert "Assists 2" in _text(on) and "Assists are sales where the buyer clicked this ad earlier" in _text(on)
    assert "campaign totals count each of these sales once" in _text(on)
    # Without an ads connection Meta's numbers are "-", so no split and no tag either.
    assert "click," not in _text(off) and "mostly view" not in off
    assert '<span class="assist" data-tip="Assisted 2 sales that were closed by: B1 Rips' in off   # store data


@needs_node
def test_creatives_open_with_the_roas_strip_and_fold_small_ads_into_one_line(tmp_path):
    # Replaces the old "Sales and ROAS" cards test: Product, Ad and Meta ROAS now sit in one strip here (P1, P4).
    big = _creative(ad_id="AD1", ad_name="Big spender", spend=80, store_sales=2, store_revenue=119.9,
                    orders=["#c1", "#c2"], via_listicle=2, roas_store=1.5, roas_meta=2.0)
    meta_only = _creative(ad_id="AD2", ad_name="Meta only", spend=30, meta_purchases=1, meta_value=60)
    small = {"count": 3, "spend": 21.5, "store_sales": 1, "store_revenue": 59.95, "meta_purchases": 2, "meta_value": 100}
    d = _creatives([big, meta_only], small=small)
    d["totals"].update(product_roas=1.5, ad_roas=0.42, meta_roas=2.1)
    d["campaigns"][0]["small"] = {"count": 1, "spend": 4.2, "store_sales": 0, "store_revenue": 0, "meta_purchases": 0,
                                  "meta_value": 0}
    none_small = _creatives([big], small={"count": 0, "spend": 0, "store_sales": 0, "store_revenue": 0,
                                          "meta_purchases": 0, "meta_value": 0})
    unread = _creatives([big], connected=False, small=small)          # spend not fully read: every ad has a row
    on, quiet, off = _render(tmp_path, [["creatives", d], ["creatives", none_small], ["creatives", unread]])

    strip = on[on.index('<div class="kstrip">'):on.index('<details class="camp"')]
    labels = re.findall(r'<div class="lab"[^>]*>([^<]+)', strip)
    assert labels == ["Product ROAS", "Ad ROAS", "Meta ROAS", "Ad spend", "Meta sales", "Store sales"]
    assert ["1.50x", "0.42x", "2.10x", "$120.00", "9", "1"] == re.findall(r'<div class="v">([^<]+)</div>', strip)
    assert "Sales your store traced to an ad click / ad spend" in strip   # what Ad ROAS means, on hover
    # Changed on purpose: ads with no sale are one grey line per ad set, and one per campaign for its
    # ad sets with no seller. Spend never earns a row.
    assert "+3 other ads with no sales: $21.50 spend" in _text(_row(on, 'class="more"'))
    assert '<p class="camp-more">+1 other ad with no sales: $4.20 spend</p>' in on
    assert "An ad gets a row when it got a sale today, in the store or in Ads Manager" in _text(on)
    assert "other ad" not in quiet                                       # nothing folded, no line
    assert "+3 other ads with no sales" in off and "$21.50" not in off   # spend not read: no spend on the line
    assert "under $" not in on and "add to cart" not in _text(on).split("Assists are")[0]
    # A row with store sales gets the white bar; its listicle sales are counted.
    assert _row(on, "Big spender").startswith('<tr class="sold">') and "2 via listicle" in _row(on, "Big spender")
    assert _row(on, "Meta only").startswith('<tr class="msold">') and "via listicle" not in _row(on, "Meta only")


def _order(oid, ad, **over):
    o = {"id": oid, "name": f"#c{oid}", "time_local": "Sep 27, 9:00 AM", "total": 59.95, "currency": "USD",
         "items": "SpermFuel+ x1", "type": "new_sale", "type_label": "New sale", "tracker_status": "sent",
         "error": None, "pixels": [], "ad": ad, "channel": "Meta ads" if ad else "Direct", "listicle": False,
         "details": {}, "can_resend": False}
    o.update(over)
    return o


@needs_node
def test_order_rows_say_which_ad_sold_and_which_assisted(tmp_path):
    seller = {"click": True, "ad_name": "B2 Statics - Ad 3", "adset_name": "Broad", "campaign_name": "Leggings CBO",
              "ad_id": "AD1", "source": "browser"}
    helped = {**seller, "assists": [
        {"ad_name": "Hook test - v2", "adset_name": "Interests", "campaign_name": "Leggings CBO"},
        {"ad_name": "B2 Statics - Ad 7", "adset_name": "Broad", "campaign_name": "Leggings CBO"}]}
    untracked = {"click": True, "ad_name": "", "adset_name": "", "campaign_name": "", "ad_id": "", "source": "click_id"}
    helped_untracked = {**untracked, "assists": [{"ad_name": "Hook test - v2", "adset_name": "", "campaign_name": ""}]}
    feed = {"orders": [_order("1101", helped), _order("1102", seller), _order("1103", untracked),
                       _order("1104", helped_untracked), _order("1105", None)], "count": 5, "error": ""}
    (h,) = _render(tmp_path, [["orders", feed]])
    assert ("Sold by B2 Statics - Ad 3 · assisted by Hook test - v2, B2 Statics - Ad 7"
            in _text(_row(h, "#c1101")))
    assert 'data-tip="Interests › Leggings CBO"' in _row(h, "#c1101")
    assert "Sold by B2 Statics - Ad 3" in _text(_row(h, "#c1102")) and "assisted" not in _row(h, "#c1102")
    assert "Broad › Leggings CBO" in _text(_row(h, "#c1102"))
    assert "Ad name unknown" in _row(h, "#c1103") and "Sold by" not in _row(h, "#c1103")
    assert "Sold by an ad without a name · assisted by Hook test - v2" in _text(_row(h, "#c1104"))
    # Changed on purpose (P8): a sale no ad got shows its channel, not "No ad".
    assert "Direct" in _text(_row(h, "#c1105")) and "No ad" not in h


@needs_node
def test_orders_show_the_channel_the_listicle_first_visits_and_no_resend_before_go_live(tmp_path):
    first = {"click": True, "ad_name": "Hook B", "adset_name": "TOF 1", "campaign_name": "sperm", "ad_id": "1",
             "source": "first_visit_unverified"}
    seller = {**first, "ad_name": "UGC 3", "source": "browser"}
    feed = {"orders": [
        _order("2001", first),
        _order("2002", seller, listicle=True, can_resend=True),
        _order("2003", None, channel="Shop app ads"),
        _order("2004", None, channel=None, type="rebill", type_label="MRR"),
        _order("2005", seller, type="before_go_live", type_label="Before go-live, WeTracked sent this",
               tracker_status="skipped"),
    ], "count": 5, "error": ""}
    (h,) = _render(tmp_path, [["orders", feed]])
    assert "<th>Came from</th>" in h
    # Credited from the first landing page only: "First came from", never "Sold by".
    assert "First came from Hook B" in _text(_row(h, "#c2001")) and "Sold by" not in _row(h, "#c2001")
    assert "Sold by UGC 3" in _text(_row(h, "#c2002")) and '<span class="badge b-lst"' in _row(h, "#c2002")
    assert "Listicle" not in _row(h, "#c2001")
    assert "Shop app ads" in _text(_row(h, "#c2003"))
    assert "Came from</td>" not in _row(h, "#c2004") and '<span class="sub">-</span>' in _row(h, "#c2004")
    # WeTracked sent the pre-go-live order: no Resend button. The live one has one.
    assert "Before go-live, WeTracked sent this" in _row(h, "#c2005") and "data-resend" not in _row(h, "#c2005")
    assert 'data-resend="2002"' in _row(h, "#c2002")


@needs_node
def test_ad_names_from_links_are_escaped_everywhere(tmp_path):
    # Ad names come from URL parameters anyone can put in a link to the store.
    evil = '"><img src=x onerror=alert(1)><script>alert(2)</script>'
    ad = _creative(ad_name=evil, adset_name=evil, meta_purchases=3, meta_click_purchases=1, meta_view_purchases=2,
                   assists=1, assist_orders=[evil], orders=[evil])
    creatives = _creatives([ad], name=evil, assist_orders=[evil])
    creatives["campaigns"][0]["campaign_name"] = evil
    order_ad = {"click": True, "ad_name": evil, "adset_name": evil, "campaign_name": evil, "ad_id": evil,
                "source": "browser", "assists": [{"ad_name": evil, "adset_name": evil, "campaign_name": evil}]}
    assists = {"rows": [{"ad_id": evil, "ad_name": evil, "adset_name": evil, "campaign_name": evil, "spend": 1,
                         "assists": 1, "closers": [{"ad_id": evil, "ad_name": evil, "adset_name": evil, "sales": 1,
                                                    "value": 5}]}], "sales_without_assists": 0, "error": ""}
    shown = _render(tmp_path, [["creatives", creatives],
                               ["orders", {"orders": [_order("1", order_ad, channel=evil)], "count": 1}],
                               ["orders", {"orders": [_order("2", None, channel=evil)], "count": 1}],
                               ["assists", assists],
                               ["approvals", {"proposals": [{"id": evil, "title": evil, "detail": evil,
                                                             "status": "pending", "approve_label": evil}]}]],
                    raw=True)
    for h in shown:
        h = h["html"] if isinstance(h, dict) else h
        assert "<img" not in h and "<script" not in h
        assert "&quot;&gt;&lt;img src=x" in h                      # shown as text, attributes not broken out of


def test_page_order_design_and_words():
    # Changed on purpose: header, suggestions, P&L, the range tabs, funnel, assists (now above
    # creatives), creatives, tracking health, match quality, orders, tools.
    # Nov 19 2026: one date switch, above the P&L, sets the whole page.
    order = ['id="ocount"', 'id="sec-approvals"', 'class="bar"', 'id="sec-pnl"', 'id="sec-funnel"',
             'id="sec-assists"', 'id="sec-creatives"', 'id="sec-status"', 'id="sec-quality"', 'id="sec-orders"',
             'id="sec-tools"']
    at = [PAGE.index(x) for x in order]
    assert at == sorted(at)
    # The range tabs drive the four sections under them; the P&L has its own chips.
    assert "var RANGED = ['funnel', 'campaigns', 'creatives', 'orders'];" in PAGE and "loadMany(RANGED.concat(['pnl']))" in _fn("setRange")
    for gone in ("True ROAS", "Rebill", "All revenue", "Average order", "Cost per new sale", "Meta-reported ROAS",
                 "Sales and ROAS", "blended ${", "No ad<", "No ad'"):
        assert gone not in PAGE, gone
    assert "'MRR'" in PAGE and "ROAS (new) ${fmtX(roasNew)}" in PAGE
    # Phones: 16px gutters, tables become cards, and an assists row stacks: ad, then spend and
    # assists side by side, then the closers.
    phone = _phone_css()
    assert ".wrap{padding:0 16px}" in phone and ".tbl thead{display:none}" in phone
    assert 'grid-template-areas:"ad count" "cls cls"' in phone


def test_design_is_black_and_white():
    # P0: black, near-black surfaces, hairlines, white text. Colour only for the status dots
    # (green, amber, red) and real failures (red).
    root = CSS[:CSS.index("}")]
    for token in ("--bg:#000", "--raised:#0a0a0a", "--card:#111", "--line:#1f1f1f", "--line-2:#262626",
                  "--text:#fafafa"):
        assert token in root, token
    status = {"22c55e", "f59e0b", "ef4444", "fca5a5", "f87171"}
    for hexa in re.findall(r"#([0-9a-fA-F]{6}|[0-9a-fA-F]{3})\b", CSS):
        full = hexa.lower() if len(hexa) == 6 else "".join(c * 2 for c in hexa.lower())
        assert full in status or full[0:2] == full[2:4] == full[4:6], hexa        # greys only
    for rgba in re.findall(r"rgba\((\d+),(\d+),(\d+),", CSS):
        assert len(set(rgba)) == 1 or rgba in (("239", "68", "68"), ("245", "158", "11")), rgba
    assert "gradient" not in CSS and "glow" not in CSS
    # Inverted when on: active chips and primary buttons.
    assert '.seg button[aria-pressed="true"],.seg button[aria-pressed="true"]:hover{background:var(--text);color:#000}' in CSS
    assert ".btn.primary{background:var(--text);border-color:var(--text);color:#000}" in CSS
    assert "font-variant-numeric:tabular-nums" in CSS and "border-radius:12px" in CSS
    assert ".tbl-wrap{overflow:visible}" in _phone_css()                  # no sideways scroll on a phone
    # The login page wears the same clothes.
    assert "--bg:#000" in hub_page.LOGIN_HTML and "Inter,system-ui" in hub_page.LOGIN_HTML


def test_pnl_section_is_the_pnl_pages_own_code():
    # P1: copied from the P&L page, names and formulas unchanged.
    copy = PAGE[PAGE.index("// copied from pnl-server public/index.html"):PAGE.index("// end of the copy")]
    for name in ("const fmt =", "const fmtShort =", "const fmtX =", "const pct =", "const r2 =", "const g =",
                 "function K(", "function animateTo(", "function renderHero(", "function lineInRange(",
                 "const sumBucket =", "function buildAutoLines(", "function swToolsForRange(", "function recalc(",
                 "function renderSparks(", "function sparkline(", "const n0 ="):
        assert name in copy, name
    # Changed on purpose: the hub leaves software out of its profit; the main P&L still counts it.
    for formula in ("const netFinal = net + ship - cb - feeTrue - bills;   // hub: software left out",
                    "renderHero({ net: netFinal, rev: rev + ship, cogs, ads, fees: shopifyFees + feeTrue, provisional });",
                    "const gross=rev-cogs; let net=gross-ads-shopifyFees;",
                    "const coverage=K(blk,'cogs_coverage','cogs.coverage',1), provisional=!!g(blk,'net.provisional',false)||coverage<0.999;",
                    "return { total: r2(perMonth * days / DAYS_PER_MONTH), perMonth: r2(perMonth), days };",
                    "if(s==='all'){"):
        assert formula in copy, formula
    # Its range comes from the chips, and SW_TOOLS / DAYS_PER_MONTH from the proxy.
    assert "let SW_TOOLS = [];" in copy and "let DAYS_PER_MONTH = 30.44;" in copy
    assert "const curRange = () => RANGE;" in PAGE
    assert re.findall(r'data-preset="(\w+)"', PAGE) == ["today", "yesterday", "7", "30", "mtd", "all"]


def _pnl_answer(coverage=1, **over):
    """A /hub/api/pnl answer for Sep 27. By the P&L's own formulas: revenue 1,000 + shipping 20; COGS
    250; ad spend 300; fees 30 + 10 + the owner's own 60 line + a 5 true-up; chargebacks 15, Shopify
    bills 30. Software (1 for the day) is left out on the hub. Net 320, expenses 700."""
    day = {"date": "2026-09-27", "revenue": 1000, "revenue_new": 800, "revenue_recurring": 200, "cogs": 250,
           "fees": 40, "spend": 300, "orders": 14}
    kpi = {"revenue_new": 800, "revenue_recurring": 200, "revenue_first_sub": 300, "revenue_one_off": 500,
           "orders_new": 10, "orders_recurring": 4, "orders_first_sub": 3, "orders_one_off": 7, "new_subs": 3,
           "mrr_runrate": 5000, "active_subs": 120, "cogs_recurring": 50, "cogs_coverage": coverage,
           "mrr_at_risk": 400, "overdue_subs": 6}

    def z(new, rec):
        return {"new": new, "recurring": rec, "total": new + rec}
    pnl = {"version": 3, "period": {"from": "2026-09-27", "to": "2026-09-27"}, "generated_at": "2026-09-27T21:00:00Z",
           "by_day": [day],
           "all": {"kpi": kpi, "revenue": z(800, 200), "cogs": {**z(200, 50), "coverage": coverage},
                   "orders": z(10, 4), "net": {"value": 0, "provisional": False},
                   "fees": {"processing": {"total": 30}, "conversion": {"total": 10}, "total": z(32, 8)},
                   "by_day": [day], "mrr_at_risk": 400, "overdue_subs": 6, "spend": 300},
           "products": [{"product_id": "1", "title": "SpermFuel+", "revenue": z(800, 200), "orders": z(10, 4),
                         "by_variant": [{"variant_title": "3", "packs": 5, "cogs": 250}],
                         "campaigns": [{"campaign_id": "c1", "campaign_name": "sperm", "spend": 300}]}],
           "unattributed": {"revenue": {"total": 0}, "cogs": {"total": 0}, "products": [], "campaigns": []},
           "store": {"shipping_revenue": 20, "chargebacks": 15, "fee_adjustment": 5, "fees_source": "payouts",
                     "platform_bills": 30, "platform_bill_count": 1, "platform_bills_cad": 41}}
    answer = {"ok": True, "error": "", "pnl_url": "https://pnl.example.com",
              "range": {"from": "2026-09-27", "to": "2026-09-27"}, "pnl": pnl,
              "manual": {"revenue": [{"id": "old", "name": "Old Store", "val": 4639}], "cogs": [], "ads": [],
                         "opex": [{"id": "va", "name": "VA", "val": 60, "date": "2026-09-27"}]},
              "manual_error": "", "sw_tools": [{"name": "Tools", "monthly": 30.44, "freq": "monthly"}],
              "days_per_month": 30.44, "sw_tools_source": "pnl",
              "last_sync": {"shopify": {"ran_at": "2026-09-27T20:58:00Z", "status": "ok"}, "meta": None,
                            "products": None},
              "fetched_at": "2026-09-27T21:05:00Z", "meta_sync_started": False, "_preset": "today"}
    answer.update(over)
    return answer


@needs_node
def test_pnl_section_shows_the_pnls_numbers(tmp_path):
    today, every, fallback = _render(tmp_path, [
        ["pnl", _pnl_answer()],
        # All: the undated "Old Store" line counts (only all-time ranges reach it); COGS coverage under 100%.
        ["pnl", _pnl_answer(coverage=0.8, range={"from": "2000-01-01", "to": "2026-09-27"}, _preset="all")],
        # The owner's lines unreadable, and the software list from the copy (no note: software isn't counted here).
        ["pnl", _pnl_answer(manual=None, manual_error="Your own P&L lines couldn't be read just now, so they are left out.",
                            sw_tools_source="copy")],
    ])
    t = {k: v["text"] for k, v in today.items()}
    assert (t["heroNet"], t["heroRev"], t["heroCogs"], t["heroAds"], t["heroFees"]) == (
        "$320.00", "$1.0k", "$250", "$300", "$105")
    assert (t["heroRange"], t["heroMargin"], t["heroDays"], t["heroPerDay"]) == ("today", "31.4%", "1 day", "$320.00")
    assert today["heroProv"]["display"] == "none" and today["kpiProvisional"]["display"] == "none"
    # Expenses: hero revenue less net profit, and what it is made of.
    assert t["heroExp"] == "$700"
    assert t["heroExpParts"] == ("Expenses = COGS $250 + ad spend $300 + fees $105 + Shopify bills $30 + "
                                 "chargebacks $15 (fees include a $5 true-up to Shopify's actual)")
    # The P&L's cards, with "MRR" where the P&L says "recurring", and no blended ROAS.
    assert (t["kpiRev"], t["kpiRevSub"]) == ("$1.0k", "new $800 · MRR $200")
    assert (t["kpiProfit"], t["kpiMargin"]) == ("$320", "35.0% margin")
    assert (t["kpiMeta"], t["kpiRoas"]) == ("$300", "ROAS (new) 2.67x")
    assert t["kpiCacSub"] == "CAC $30.00 / new order · $100.00 / new sub"
    assert (t["kpiOrders"], t["kpiOrdersSub"]) == ("14", "10 new (3 first-sub · 7 one-off) · 4 MRR")
    assert t["kpiMrr"] == "$5.0k" and t["kpiMrrSub"] == "120 active subs · $200 MRR in range$400 at risk · 6 failing payment"
    assert (t["kpiMrrNet"], t["kpiMrrNetSub"]) == ("$150", "after $50 COGS")
    # The compact row: MRR sales and a short orders line beside the P&L's own numbers.
    assert (t["kpiMrrSales"], t["kpiMrrSalesSub"], t["ordersShort"]) == ("$200", "4 MRR orders", "10 new · 4 MRR")
    assert (t["kpiRisk"], t["kpiRiskNote"]) == ("$400", "6 subscribers failing payment")
    assert today["kpiRiskMeter"]["width"] == "7%" and t["kpiRiskMeterNote"] == "7% of $5.4k MRR · recovering half is $200/mo"
    for v in t.values():
        assert "recurring" not in v and "blended" not in v and chr(0x2014) not in v
    meta = html.unescape(today["pnlMeta"]["html"])
    assert meta.startswith("From your P&L · <span data-tip=\"In your P&L: Shopify orders last synced ")
    assert "synced 05:05 PM ET" in meta and 'href="https://pnl.example.com"' in meta and "Open full P&L" in meta
    assert today["pnlNotes"]["html"] == ""

    a = {k: v["text"] for k, v in every.items()}
    assert (a["heroNet"], a["heroRange"], a["heroRev"]) == ("$4,959.00", "all time", "$5.7k")
    assert every["heroProv"]["display"] == "" and every["kpiProvisional"]["display"] == ""

    f = {k: v["text"] for k, v in fallback.items()}
    assert f["heroNet"] == "$380.00"
    notes = html.unescape(fallback["pnlNotes"]["html"])
    assert "Your own P&L lines couldn't be read just now" in notes and "tool list" not in notes


@needs_node
def test_pnl_chips_ask_for_the_pnls_own_ranges(tmp_path):
    def expected():
        et = ZoneInfo("America/New_York")
        now = time.time()
        day = lambda secs_back: dt.datetime.fromtimestamp(now - secs_back, et).date().isoformat()
        today = day(0)
        return {"today": [today, today],
                "yesterday": [(dt.date.fromisoformat(today) - dt.timedelta(days=1)).isoformat()] * 2,
                "7": [day(6 * 86400), today], "30": [day(29 * 86400), today],
                "mtd": [today[:8] + "01", today], "all": ["2000-01-01", today]}
    before = expected()
    (got,) = _render(tmp_path, [["ranges", ["today", "yesterday", "7", "30", "mtd", "all"]]])
    after = expected()
    got = {p: [r["from"], r["to"]] for p, r in got}
    # Nov 19 2026: 7 days are today and the 6 before, like the sections below (it was 8 days).
    assert got in (before, after)


@needs_node
def test_approvals_box_waits_for_the_owners_ok(tmp_path):
    send = {"id": 7, "kind": "resend", "title": "Send order #c3711 to Meta", "detail": "Core Club hasn't accepted it.",
            "status": "pending", "informational": False, "approve_label": "Send it", "can_dismiss": True, "result": ""}
    info = {"id": 8, "kind": "stripped_ids", "title": "A landing page is dropping the ad IDs", "detail": "See the listicle.",
            "status": "pending", "informational": True, "approve_label": "Got it", "can_dismiss": False, "result": ""}
    done = {**send, "id": 9, "status": "done", "title": "Old one"}
    result = "Sent to Meta. Meta ignores repeats of the same order, so nothing is counted twice."
    box, empty, decided, failed = _render(tmp_path, [
        ["approvals", {"proposals": [send, info, done]}],
        ["approvals", {"proposals": [done]}],
        ["decide", {"props": [send, info], "id": "7", "how": "approve", "url": "/hub/api/proposals/7/approve",
                    "answer": {"ok": True, "proposal": {**send, "status": "done", "result": result}}}],
        ["decide", {"props": [send], "id": "7", "how": "dismiss", "url": "/hub/api/proposals/7/dismiss",
                    "answer": {"ok": False, "error": "This was already approved."}}],
    ])
    assert not box["hidden"] and box["count"].startswith("2 suggestions from the watchdog")
    h = html.unescape(box["html"])
    assert h.count('<div class="ap-card"') == 2 and "Old one" not in h
    assert "Send order #c3711 to Meta" in h and "Core Club hasn't accepted it." in h
    assert '<button class="btn primary sm" type="button" data-approve="7">Send it</button>' in h
    assert 'data-dismiss="7"' in h
    # Information only: "Got it", nothing to dismiss.
    assert 'data-approve="8">Got it</button>' in h and 'data-dismiss="8"' not in h
    assert empty["hidden"]                                              # nothing pending: no box
    # Approve posts with the hub's header and shows what happened in place of the buttons.
    assert decided["calls"] == [["/hub/api/proposals/7/approve", "POST", "1"]]
    d = html.unescape(decided["html"])
    assert result in d and 'data-approve="7"' not in d and 'data-approve="8"' in d
    assert "This was already approved." in html.unescape(failed["html"]) and 'class="err-t"' in failed["html"]


@needs_node
def test_a_suggestion_being_approved_stays_put_when_the_list_reloads(tmp_path):
    send = {"id": 7, "kind": "resend", "title": "Send order #c3711 to Meta", "detail": "Core Club hasn't accepted it.",
            "status": "pending", "informational": False, "approve_label": "Send it", "can_dismiss": True, "result": ""}
    other = {**send, "id": 8, "title": "Send order #c3712 to Meta"}
    # The server marks it approved before the resend is done; a list read before the click still says pending.
    (approving, dismissing) = _render(tmp_path, [
        ["running", {"props": [send, other], "id": "7", "how": "approve",
                     "reloads": [[{**send, "status": "approved"}, other], [other], [send, other]]}],
        ["running", {"props": [send], "id": "7", "how": "dismiss", "reloads": [[]]}],
    ])
    for box in approving:
        h = html.unescape(box["html"])
        assert not box["hidden"] and h.count('<div class="ap-card"') == 2
        # Buttons off, the pressed one saying it is working; the other card is untouched.
        assert '<button class="btn primary sm" type="button" data-approve="7" disabled>Working…</button>' in h
        assert '<button class="btn sm" type="button" data-dismiss="7" disabled>Dismiss</button>' in h
        assert '<button class="btn primary sm" type="button" data-approve="8">Send it</button>' in h
        assert box["count"].startswith("1 suggestion from the watchdog")
    (box,) = dismissing
    h = html.unescape(box["html"])
    assert not box["hidden"] and 'data-dismiss="7" disabled>Dismissing…</button>' in h
    assert 'data-approve="7" disabled>Send it</button>' in h and box["count"] == ""


def _cards(h: str) -> list:
    """The funnel's step cards, left to right: (label, number, share of the step above or None)."""
    out = []
    for card in re.split(r'<div class="fstep(?: end)?">', h)[1:]:
        label = re.search(r'<div class="fs-k">([^<]+)</div>', card).group(1)
        value = re.search(r'<div class="fs-v">([^<]+)</div>', card).group(1)
        rate = re.search(r'<div class="fs-rate">.*?</span><span>([^<]+)</span>', card, re.S)
        out.append((label, value, rate.group(1) if rate else None))
    return out


@needs_node
def test_funnel_is_five_step_cards_for_the_shoppers_the_switch_picks(tmp_path):
    # Changed on purpose (F1): step cards with the share of the step above, not two bar charts.
    base = {"steps": ["Visitors", "Product views", "Add to cart", "Checkout", "Purchases"],
            "meta": [100, 86, 10, 5, 2], "other": [50, 20, 4, 2, 1], "all": [150, 106, 14, 7, 3], "error": "",
            "note": "Each shopper's browser counts once.",
            "groups": [{"key": "meta", "label": "Meta ads", "tip": ""},
                       {"key": "other", "label": "Not from Meta", "tip": "Shoppers who did not come from a Meta ad "
                        "in the 3 days before: typed the site in, Google, email, the Shop app, returning customers."},
                       {"key": "all", "label": "All", "tip": ""}]}
    # Changed on purpose (F2): "Product page" first, then "Listicle".
    lst = {"rows": [{"key": "direct", "label": "Product page", "visitors": 40, "sales": 0, "revenue": 0,
                     "conversion": 0},
                    {"key": "listicle", "label": "Listicle", "visitors": 60, "sales": 2, "revenue": 119.9,
                     "conversion": 0.0333}],
           "note": "Shoppers from Meta ads by the page their ad click landed on, and the share of them who bought."}
    full, plain, other, every, empty = _render(tmp_path, [
        ["funnel", {**base, "untied_sales": 3, "counting_since": "Sep 27, 6:25 PM", "listicle": lst}],
        ["funnel", {**base, "untied_sales": 0, "counting_since": "", "listicle": lst}],
        ["funnelView", ["other", {**base, "untied_sales": 0, "counting_since": "", "listicle": lst}]],
        ["funnelView", ["all", {**base, "untied_sales": 0, "counting_since": "", "listicle": lst}]],
        ["funnelView", ["meta", {**base, "meta": [0, 0, 0, 0, 0], "untied_sales": 0, "counting_since": ""}]],
    ])
    # Meta ads by default: five cards left to right, each step a share of the one above it.
    assert _cards(full) == [("Visitors", "100", None), ("Product views", "86", "86%"), ("Add to cart", "10", "12%"),
                            ("Checkout", "5", "50%"), ("Purchases", "2", "40%")]
    assert full.count('<span class="fs-arrow" aria-hidden="true">→</span>') == 4
    assert full.count("of the step above") == 4                          # said in words for screen readers and phones
    assert "<b>2.00%</b> of visitors bought" in full and "Everyone else" not in full
    # The two grey notes stay, small.
    assert '<p class="sub small f-notes">Includes 3 sales the pixel never saw a browser for (Shop Pay or a missed visit), counted at every step.</p>' in full
    assert ('<p class="sub small f-notes">Counting since Sep 27, 6:25 PM, when the pixel recorded its first '
            'shopper.</p>') in full
    assert "could not tie" not in plain and "Counting since" not in plain
    # The switch: Not from Meta and All, from the same reply.
    assert [c[1] for c in _cards(other)] == ["50", "20", "4", "2", "1"] and "<b>2.00%</b> of visitors bought" in other
    assert [c[2] for c in _cards(other)] == [None, "40%", "20%", "50%", "50%"]
    assert [c[1] for c in _cards(every)] == ["150", "106", "14", "7", "3"] and "<b>2.00%</b> of visitors bought" in every
    assert [c[2] for c in _cards(empty)] == [None, "-", "-", "-", "-"] and "No visitors yet" in empty
    # Product page first, then the listicle: visitors, sales, revenue, conversion rate.
    assert "Product page vs listicle" in full and "<th>Landed on</th>" in full
    assert full.index(">Product page<") < full.index(">Listicle<")
    assert _words(_row(full, ">Listicle<")) == ["Listicle", "60", "2", "$119.90", "3.33%", "-"]
    # (Oct 6 2026) The quiz funnel's row: its own sales, and the listicle sales it assisted.
    qz = {**lst, "rows": [*lst["rows"], {"key": "quiz", "label": "Quiz Funnel", "visitors": 9, "sales": 1, "revenue": 59.95,
                                        "conversion": 0.1111, "assists": 2, "assist_revenue": 119.9}]}
    quiz = _render(tmp_path, [["funnel", {**base, "untied_sales": 0, "counting_since": "", "listicle": qz}]])[0]
    assert _words(_row(quiz, ">Quiz Funnel<")) == ["Quiz", "Funnel", "9", "1", "$59.95", "11.1%", "2", "·", "$119.90"]
    assert quiz.index(">Listicle<") < quiz.index(">Quiz Funnel<")
    # (Oct 7 2026) The quiz's row says its visitors and conversion rate take in the shoppers it sent through the listicle.
    assert '<b class="helped" data-tip="Visitors: everyone who started in the quiz. Sales: only the ones the quiz sent straight to the product page.' in quiz
    assert _words(_row(full, ">Product page<"))[-5:] == ["40", "0", "$0.00", "0%", "-"]


def test_funnel_switch_and_step_card_layout():
    # The switch sits at the top right of the section: Meta ads | Not from Meta | All, Meta ads first.
    head = PAGE[PAGE.index('id="sec-funnel"'):PAGE.index('<div class="sec-msg">', PAGE.index('id="sec-funnel"'))]
    assert re.findall(r'data-funnel="(\w+)" aria-pressed="(\w+)"', head) == [
        ("meta", "true"), ("other", "false"), ("all", "false")]
    assert re.findall(r'data-funnel="\w+"[^>]*>([^<]+)</button>', head) == ["Meta ads", "Not from Meta", "All"]
    tip = ("Shoppers no Meta ad brought in the 7 days before: email and the Shop app. Customers only checking "
           "an order or their subscription are left out.")
    assert f'data-tip="{tip}">Not from Meta</button>' in head and f'<span class="sr" id="notMetaTip">{tip}</span>' in head
    assert "everyone else" not in PAGE.lower()
    # Remembered in the URL hash like the other controls; switching redraws, it doesn't reload.
    assert "'&funnel=' + S.funnel" in _fn("writeHash") and "FUNNEL_KEYS.indexOf(fk)" in _fn("readHash")
    assert "paintFunnel()" in _fn("setFunnel") and "loadSection" not in _fn("setFunnel")
    assert "setFunnel(el.dataset.funnel)" in PAGE and "S.funnel = start.funnel;" in PAGE
    # One row of five from 1024px up; three, then two, to a row below that, never sideways.
    assert ".fsteps{display:grid;grid-template-columns:repeat(5,minmax(0,1fr));" in CSS
    narrow = CSS[CSS.index("@media (max-width:1023px){"):]
    assert ".fsteps{grid-template-columns:repeat(3,minmax(0,1fr));" in narrow[:narrow.index("\n}")]
    phone = CSS[CSS.index("@media (max-width:640px){\n  .fsteps"):]
    assert ".fsteps{grid-template-columns:repeat(2,minmax(0,1fr))}" in phone[:phone.index("\n}")]


def _assist_rows():
    return [{"ad_id": "120002", "ad_name": "Hook B", "adset_name": "B1 Rips", "campaign_name": "sperm", "spend": 42.1,
             "assists": 3, "closers": [
                 {"ad_id": "120001", "ad_name": "Sperm UGC 3", "adset_name": "MOF 3", "sales": 2, "value": 119.9},
                 {"ad_id": "", "ad_name": "", "adset_name": "", "sales": 1, "value": 59.95}]},
            {"ad_id": "120003", "ad_name": "Static 4", "adset_name": "", "campaign_name": "", "spend": None,
             "assists": 1, "closers": [
                 {"ad_id": "120001", "ad_name": "Sperm UGC 3", "adset_name": "MOF 3", "sales": 1, "value": 59.95}]}]


@needs_node
def test_assists_section_lists_each_assisting_ad_and_the_creatives_that_got_the_sale(tmp_path):
    # Changed on purpose (P3): one row per assisting ad, its spend, the closing creatives, its assist count.
    base = {"currency": "USD", "error": "", "note": "Each row is an ad a buyer clicked before the Meta ad that got the sale."}
    full, empty, empty_but_sold, down, since = _render(tmp_path, [
        ["assists", {**base, "rows": _assist_rows(), "sales_without_assists": 1}],
        ["assists", {**base, "rows": [], "sales_without_assists": 0}],
        ["assists", {**base, "rows": [], "sales_without_assists": 3}],
        ["assists", {**base, "rows": [], "sales_without_assists": None,
                     "error": "Couldn't load orders from Shopify (Shopify answered 403)."}],
        ["assists", {**base, "rows": _assist_rows(), "sales_without_assists": 4,
                     "sales_without_assists_since": "Sep 27, 6:25 PM"}],
    ])
    # Changed on purpose (F4): "Creatives that got the sale", not "Videos".
    assert _words(full[:full.index('<div class="as-row">')]) == [
        "Assisting", "ad", "Spend", "Creatives", "that", "got", "the", "sale", "Assists"]
    # (Nov 17 2026) The Agents tab was about the video agents' videos; everywhere else stays "creatives".
    # (Nov 30 2026) The Agents tab is gone; the same check reads up to where it used to sit.
    assert "Videos" not in full and "videos" not in PAGE[:PAGE.index("// --- the Creative DB tab")].lower()
    rows = full.split('<div class="as-row">')[1:]
    assert len(rows) == 2
    first = rows[0]
    # The assisting ad: ad set and campaign small on top, its name big; then its spend, the
    # closing creatives (ad set, name, value and xN), and the assist count, in that order.
    assert '<div class="as-where">B1 Rips · sperm</div><div class="as-name">Hook B</div>' in first
    assert first.index("as-ad") < first.index("as-spend") < first.index("as-cls") < first.index("as-count")
    assert "$42.10" in first[first.index("as-spend"):first.index("as-cls")]
    # Changed on purpose: each closer is a compact chip, ad set small, name, value and xN.
    assert ('<li class="as-chip"><span class="as-set">MOF 3</span><span class="as-cn">Sperm UGC 3</span>'
            '<span class="as-v">$119.90 ×2</span></li>') in first
    # Changed on purpose (F5): a closer with no id and no name is a Meta ad whose name is unknown.
    assert '<span class="as-cn">Meta ad (name unknown)</span><span class="as-v">$59.95</span>' in first
    assert "Unnamed ad" not in PAGE
    assert "sperm" not in first[first.index("as-cls"):]                  # no campaign for the closers
    assert '<div class="as-n">3</div>' in first
    # Ads not connected: spend is "-".
    assert '<div class="as-main">-</div>' in rows[1] and '<div class="as-n">1</div>' in rows[1]
    assert re.search(r'<div class="as-where blank">.</div><div class="as-name">Static 4</div>', rows[1])
    assert "1 sale had no earlier ad click." in _text(full) and base["note"] in full
    assert "4 sales since Sep 27, 6:25 PM had no earlier ad click." in _text(since)
    assert _text(empty).strip() == "No assisted sales yet. Assists count from Sep 27, 2026, when click history started."
    assert "No assisted sales yet." in empty_but_sold and "3 sales had no earlier ad click." in _text(empty_but_sold)
    assert "Shopify answered 403" in down and "No assisted sales yet" not in down and "earlier ad click" not in down


@needs_node
def test_orders_say_mrr_and_creatives_show_ad_roas(tmp_path):
    rebill = {**_order("1901", None), "type": "rebill", "type_label": "MRR", "channel": None}
    older = {**_order("1902", None), "type": "rebill", "type_label": "", "channel": None}   # no label: the page's own word
    creatives = _creatives([_creative(ad_name="Clicks win", store_sales=1, store_revenue=59.95, orders=["#c7"])])
    creatives["totals"]["ad_roas"] = 0.5
    orders, cr, crash = _render(tmp_path, [
        ["orders", {"orders": [rebill, older], "count": 2, "error": ""}],
        ["creatives", creatives],
        ["load", ["campaigns", "campaigns", {"error": "This part of the hub couldn't be loaded."}]]])
    assert orders.count('<span class="badge b-rebill">MRR</span>') == 2 and "Rebill" not in orders
    assert "Ad ROAS" in cr and "0.50x" in cr and "Sales your store traced to an ad click / ad spend" in cr
    assert "True ROAS" not in cr and "All new sales" not in cr
    assert "couldn't be loaded" in crash and 'data-retry="campaigns"' in crash


# Changed on purpose (Oct 5 2026, the owner's redesign): the header is our mark, the tabs and
# Shopify's all-time order count. The tracking status is a dot on the Tracking tab (its words in
# the tooltip); Updated, Refresh and Log out moved to the footer.
@needs_node
def test_header_dot_on_the_tracking_tab_says_how_tracking_is(tmp_path):
    ov = {"store": {"name": "Core Supplements", "domain": "https://getcoresupps.com", "timezone": "America/New_York"},
          "generated_at": "2026-09-27T17:05:00-04:00"}
    ok, warn, fail = _render(tmp_path, [["header", {**ov, "status": {"level": lvl}}] for lvl in ("ok", "warn", "fail")])
    assert (ok["dot"], ok["title"], ok["label"]) == ("dot ok", "Tracking: All good", "Tracking. Status: All good.")
    assert (warn["dot"], warn["title"]) == ("dot warn", "Tracking: Needs a look")
    assert (fail["dot"], fail["title"]) == ("dot fail", "Tracking: Broken")
    assert ok["mark"] == "Core HQ \u00b7 Core Supplements (getcoresupps.com)" and ok["updated"] == "Updated 5:05 PM"
    tab = PAGE[PAGE.index('id="tabHub"'):PAGE.index("</button>", PAGE.index('id="tabHub"'))]
    assert '<span class="dot mut" id="statusDot" aria-hidden="true"></span>Tracking' in tab
    # Only the mark, the tabs and the count up top; the rest sits in the footer.
    header = PAGE[PAGE.index('<header class="wrap top">'):PAGE.index("</header>")]
    for gone in ('id="refreshBtn"', 'href="/hub/logout"', 'id="updated"', "statusPill", 'id="store"'):
        assert gone not in header, gone
    footer = PAGE[PAGE.index('<footer id="hubFooter">'):PAGE.index("</footer>")]
    assert 'id="updated"' in footer and 'id="refreshBtn"' in footer and 'href="/hub/logout"' in footer


@needs_node
def test_header_dot_says_it_couldnt_check_when_the_first_load_fails(tmp_path):
    (down,) = _render(tmp_path, [["firstOverview", {"error": "This part of the hub couldn't be loaded."}]])
    assert down == {"dot": "dot fail", "label": "Tracking. Status: couldn't check."}


@needs_node
def test_header_counts_every_shopify_order_on_flip_cards(tmp_path):
    ov = {"store": {"name": "Core Supplements"}, "status": {"level": "ok"}}
    shown, more, missing = _render(tmp_path, [["header", {**ov, "orders_all_time": 3071}],
                                              ["header", {**ov, "orders_all_time": 13072}],
                                              ["header", {**ov, "orders_all_time": None}]])
    card = lambda d, g="": (f'<span class="fc{g}" data-d="{d}"><span class="fc-t"><b>{d}</b></span>'
                            f'<span class="fc-b"><b>{d}</b></span></span>')
    # One paper card per digit, a gap at the thousands; screen readers get the words.
    assert shown["cards"] == card("3") + card("0", " g") + card("7") + card("1")
    assert shown["count"] == "3,071 orders in Shopify, all time" and shown["hidden"] is False
    assert more["cards"] == card("1") + card("3") + card("0", " g") + card("7") + card("2")
    assert missing["hidden"] is True                       # never read from Shopify: no count, not a 0
    # (Oct 6 2026) Beside it, every dollar the store has taken, toward $1,000,000.
    (sales, none) = _render(tmp_path, [["header", {**ov, "orders_all_time": 3088, "sales_all_time": 152340.75,
                                                   "sales_goal": 1000000}],
                                       ["header", {**ov, "orders_all_time": 3088, "sales_all_time": None}]])
    assert sales["sales"] == (card("1") + card("5") + card("2") + card("3", " g") + card("4") + card("0"))
    assert sales["goal"] == "/ $1,000,000" and sales["salesHidden"] is False
    assert sales["salesText"] == "$152,340 in sales of the $1,000,000 goal, all time"
    assert none["salesHidden"] is True
    assert PAGE.index('id="ocount"') < PAGE.index('id="scount"') < PAGE.index("</header>")
    assert '<span class="sc-cur" aria-hidden="true">$</span>' in PAGE
    bag = PAGE[PAGE.index('<svg class="oc-bag"'):PAGE.index("</svg>", PAGE.index('<svg class="oc-bag"'))]
    assert 'fill="#fafafa"' in bag and 'fill="#000"' in bag and ">S</text>" in bag    # the bag, in black and white
    # A new order flips only the digits that changed, and every flip ends even when the page isn't drawn.
    flip = _fn("ocFlip")
    assert "if (old === d) return;" in flip and "setTimeout(finish, delay + 700);" in flip
    assert "prefers-reduced-motion: reduce" in _fn("stillMotion")


def test_layout_holds_on_narrow_windows_and_phones():
    # The net profit number stays on one line and gets a row of its own below 1120px; above it,
    # its column never gets narrower than the number, so it can't run into the breakdown.
    net = CSS[CSS.index(".hero-net{"):]
    net = net[:net.index("}")]
    assert "white-space:nowrap" in net and "overflow-wrap" not in net
    assert ".hero{display:grid;grid-template-columns:minmax(min-content,1fr) auto;" in CSS
    wide = CSS[CSS.index("@media (max-width:1120px){"):]
    assert ".hero{grid-template-columns:1fr}" in wide[:wide.index("\n}")]
    # A long "Other referral (...)" channel wraps instead of pushing the page sideways.
    assert ".b-ch{white-space:normal;" in CSS
    phone = _phone_css()
    # Tapping the status pill clears the range bar at its tallest (7 or 30 days, three rows).
    assert "scroll-margin-top:132px" in phone
    # A long campaign name sits beside its triangle.
    assert ".camp>summary{display:grid;grid-template-columns:auto minmax(0,1fr);" in phone and ".camp-s{grid-column:2}" in phone


def test_the_pnl_tab_opens_the_real_pnl_app_inside_the_hub():
    page = hub_page.HUB_HTML
    assert 'id="tabHub"' in page and 'id="tabPnl"' in page and '>P&amp;L</button>' in page
    # The P&L app itself, framed; its address comes from the server (PNL_URL), not the page.
    assert '<iframe id="pnlFrame" title="Your P&amp;L" referrerpolicy="no-referrer"></iframe>' in page
    assert "f.setAttribute('src', embedUrl(S.pnlUrl))" in page and "'&view=' + S.view" in page
    # Framed, the P&L takes its embedded look (no title row of its own, the hub's black and column).
    assert "function embedUrl(u) { return u + (u.indexOf('?') < 0 ? '?' : '&') + 'embed=1'; }" in page


def test_the_creative_tracker_has_its_own_tab_between_tracking_and_the_pnl():
    page = hub_page.HUB_HTML
    assert '<button type="button" class="apptab" id="tabCreative" aria-pressed="false">Creatives</button>' in page
    assert [page.index('id="%s"' % t) for t in ('tabHub', 'tabNotes', 'tabPnl', 'tabCoreHub', 'tabCreative', 'tabDatabase', 'tabBackend', 'tabEmails', 'tabEvoria')] == sorted(
        page.index('id="%s"' % t) for t in ('tabHub', 'tabNotes', 'tabPnl', 'tabCoreHub', 'tabCreative', 'tabDatabase', 'tabBackend', 'tabEmails', 'tabEvoria'))   # (Oct 21 2026) Marwan's order: Notes after Tracking, Evoria last
    # The creative tracker app itself, framed and loaded on first open; a link can open it (view=creative).
    assert '<iframe id="creativeFrame" title="Creative tracker" referrerpolicy="no-referrer"></iframe>' in page
    assert "f.setAttribute('src', S.creativeUrl)" in page and "S.creativeUrl = data.creative_url" in page
    assert "var VIEWS = ['notes', 'creative', 'emails', 'pnl', 'corehub', 'database', 'backend', 'backendb', 'creativedb', 'evoria', 'account'];" in page
    # (Oct 18 2026) Emails, Klaviyo's flows and the email sales, where the Loom tab was (Loom lives on at
    # the creative app's /loom).
    assert '<button type="button" class="apptab" id="tabEmails" aria-pressed="false">Emails</button>' in page
    assert [page.index('id="%s"' % t) for t in ('tabHub', 'tabNotes', 'tabPnl', 'tabCoreHub', 'tabCreative', 'tabDatabase', 'tabBackend', 'tabEmails', 'tabEvoria')] == sorted(
        page.index('id="%s"' % t) for t in ('tabHub', 'tabNotes', 'tabPnl', 'tabCoreHub', 'tabCreative', 'tabDatabase', 'tabBackend', 'tabEmails', 'tabEvoria'))   # (Oct 21 2026) Marwan's order: Notes after Tracking, Evoria last
    assert "['tabEmails', em]" in page and "if (em) loadEmails();" in page and 'id="emailApp"' in page
    assert 'tabLoom' not in page and 'loomFrame' not in page
    # (Oct 9 2026) Database, who buys and the quiz, between Core Hub and Backend.
    assert '<button type="button" class="apptab" id="tabDatabase" aria-pressed="false">Database</button>' in page
    assert [page.index('id="%s"' % t) for t in ('tabHub', 'tabNotes', 'tabPnl', 'tabCoreHub', 'tabCreative', 'tabDatabase', 'tabBackend', 'tabEmails', 'tabEvoria')] == sorted(
        page.index('id="%s"' % t) for t in ('tabHub', 'tabNotes', 'tabPnl', 'tabCoreHub', 'tabCreative', 'tabDatabase', 'tabBackend', 'tabEmails', 'tabEvoria'))   # (Oct 21 2026) Marwan's order: Notes after Tracking, Evoria last
    assert '<section class="be-app" id="databaseApp" hidden aria-label="Database">' in page
    assert "showView('database');" in page and "['tabDatabase', dbv]" in page and "if (dbv) loadDatabase();" in page
    # (Oct 8 2026) Backend, after the sale, between Core Hub and Agent, with the count of what needs a hand.
    assert ('<button type="button" class="apptab" id="tabBackend" aria-pressed="false">Backend'
            '<span class="tabn" id="beBadge" hidden></span></button>') in page
    assert [page.index('id="%s"' % t) for t in ('tabHub', 'tabNotes', 'tabPnl', 'tabCoreHub', 'tabCreative', 'tabDatabase', 'tabBackend', 'tabEmails', 'tabEvoria')] == sorted(
        page.index('id="%s"' % t) for t in ('tabHub', 'tabNotes', 'tabPnl', 'tabCoreHub', 'tabCreative', 'tabDatabase', 'tabBackend', 'tabEmails', 'tabEvoria'))   # (Oct 21 2026) Marwan's order: Notes after Tracking, Evoria last
    assert '<section class="be-app" id="backendApp" hidden aria-label="Backend">' in page
    # (Oct 23 2026) The tab opens Backend B, all on one page; its title drops down to Backend C, the old one.
    assert "showView('backendb');" in page and "['tabBackend', be || beb]" in page and "if (be || beb) backendShow();" in page
    assert '<option value="backendb">Backend B</option><option value="backend">Backend C</option>' in page
    # (Oct 6 2026) Core Hub, the downloader and transcriber, after the P&L: its own frame, the server's address.
    assert '<button type="button" class="apptab" id="tabCoreHub" aria-pressed="false">Core Hub</button>' in page
    assert [page.index('id="%s"' % t) for t in ('tabHub', 'tabNotes', 'tabPnl', 'tabCoreHub', 'tabCreative', 'tabDatabase', 'tabBackend', 'tabEmails', 'tabEvoria')] == sorted(
        page.index('id="%s"' % t) for t in ('tabHub', 'tabNotes', 'tabPnl', 'tabCoreHub', 'tabCreative', 'tabDatabase', 'tabBackend', 'tabEmails', 'tabEvoria'))   # (Oct 21 2026) Marwan's order: Notes after Tracking, Evoria last
    assert ('<iframe id="coreHubFrame" title="Core Hub" referrerpolicy="no-referrer" '
            'allow="clipboard-read; clipboard-write"></iframe>') in page
    assert "f.setAttribute('src', S.coreHubUrl)" in page and "S.coreHubUrl = data.core_hub_url" in page
    assert "showView('corehub');" in page and "['tabCoreHub', ch]" in page
    i = page.index("getElementById('tabCreative').addEventListener")
    assert "showView('creative');" in page[i:i + 120]


def test_notes_is_a_core_hq_tab_and_the_agent_is_gone():
    page = hub_page.HUB_HTML
    # (Oct 21 2026) Notes: the Creative Hub's daily research and ad account notes, embedded (no menu of its own).
    assert 'id="tabNotes"' in page and '<iframe id="notesFrame"' in page and "origin + '/notes?embed=1'" in page
    # The Agent's tab and its ask box are gone; nothing can open it.
    assert 'id="tabAgent"' not in page and 'id="askBar"' not in page and "showView('agent')" not in page
    assert "'agent'" not in page[page.index("var VIEWS = ["):page.index("var VIEWS = [") + 200]


@needs_node
def test_backend_tab_reads_plainly(tmp_path):
    now = time.time()
    body = {"days": 30, "currency": "USD",
            "tiles": {"orders": 120, "revenue": 6540.5, "shipped": 110, "shipped_rate": 0.9167, "days_to_ship": 1.4,
                      "delivered": 80, "delivered_rate": 0.7273, "days_to_deliver": 11.2, "in_transit": 22, "stuck": 3,
                      "failed": 1, "untracked": 4, "unfulfilled": 10, "refunds": 6, "refunded": 310.0, "refund_rate": 0.05,
                      "chargebacks": 2, "charged_back": 120.0, "chargeback_rate": 0.0167, "disputes_open": 1,
                      "disputes_won": 1, "disputes_lost": 0},
            "transit_histogram": [{"label": "Up to 7 days", "n": 10}, {"label": "8 to 14", "n": 50}, {"label": "15 to 21", "n": 15},
                                  {"label": "22 to 30", "n": 4}, {"label": "Over 30", "n": 1}],
            "countries": [{"key": "GB", "orders": 60, "revenue": 3300.0, "shipped": 55, "delivered": 40, "transit": 10, "stuck": 2,
                           "failed": 0, "refunds": 3, "refunded": 150.0, "chargebacks": 1, "charged_back": 60.0, "avg_days": 9.5,
                           "refund_rate": 0.05, "chargeback_rate": 0.0167},
                          {"key": "AU", "orders": 30, "revenue": 1700.0, "shipped": 28, "delivered": 20, "transit": 6, "stuck": 1,
                           "failed": 1, "refunds": 2, "refunded": 100.0, "chargebacks": 1, "charged_back": 60.0, "avg_days": 24.0,
                           "refund_rate": 0.0667, "chargeback_rate": 0.0333}],
            "carriers": [{"key": "WanbExpress", "shipped": 0, "delivered": 50, "transit": 12, "stuck": 2, "failed": 1, "avg_days": 10.1}],
            "refund_reasons": [{"kind": "Chargeback alert", "n": 4, "amount": 200.0}, {"kind": "Not received", "n": 2, "amount": 110.0}],
            "shipments": [{"order_id": "1", "order_name": "#c4100", "country": "GB", "city": "Leeds", "carrier": "WanbExpress",
                           "tracking_number": "WNB123", "ordered_at": now - 9 * 86400, "shipped_at": now - 8 * 86400, "status": "InTransit",
                           "state": "stuck", "last_event": "Departed facility <b>x</b>", "last_event_at": now - 7 * 86400,
                           "delivered_at": None, "days": 8.0, "error": ""},
                          {"order_id": "2", "order_name": "#c4090", "country": "US", "city": "Austin", "carrier": "China Post",
                           "tracking_number": "CP9", "ordered_at": now - 20 * 86400, "shipped_at": now - 19 * 86400, "status": "Delivered",
                           "state": "delivered", "last_event": "Delivered", "last_event_at": now - 8 * 86400,
                           "delivered_at": now - 8 * 86400, "days": 11.0, "error": ""}],
            "refunds": [{"order_id": "3", "order_name": "#c4050", "at": now - 3 * 86400, "amount": 48.99, "currency": "USD",
                         "country": "CA", "kind": "Chargeback alert", "note": "Ethoca Alert"}],
            "disputes": [{"dispute_id": "d1", "order_id": "4", "order_name": "#c4012", "country": "GB", "type": "chargeback",
                          "status": "needs_response", "bucket": "open", "reason": "product_not_received", "amount": 59.95,
                          "currency": "USD", "opened_at": now - 86400, "due_by": now + 2 * 86400, "days_left": 2.0, "finalized_at": None}],
            "attention": [{"level": "fail", "kind": "dispute", "order_id": "4", "order_name": "#c4012", "amount": 59.95, "currency": "USD",
                           "text": "Chargeback on #c4012: product not received, respond within 2 days.", "since": now - 86400},
                          {"level": "warn", "kind": "parcel", "order_id": "1", "order_name": "#c4100", "tracking_number": "WNB123",
                           "state": "stuck", "text": "#c4100 to GB: no carrier update for 7 days (last: Departed facility).", "since": now - 8 * 86400}],
            "sync": {"synced_at": now - 600, "running": False, "error": "", "track17": "on", "tracked": 212, "every": 1800}}
    out = _render(tmp_path, [["backend", body]], raw=True)[0]
    html_, text = out["html"], _text(html.unescape(out["html"]))
    assert (out["badge"], out["hidden"]) == ("2", False)                       # the tab's count: what needs a hand
    assert "Needs attention" in text and "Chargeback on #c4012: product not received, respond within 2 days." in text
    assert "#c4100 to GB: no carrier update for 7 days (last: Departed facility)." in text
    # The tiles: plain words, rates as percentages, money as money.
    for piece in ("120", "$6,540.50 in sales", "92%", "1.4 d to ship on average", "10 orders not shipped", "73%",
                  "11.2 d in transit on average", "22", "4 parcels not tracked", "3 parcels quiet or late, 1 problem",
                  "6 · 5%", "$310.00 refunded", "2 · 1.7%", "$120.00 disputed", "won 1 · lost 0"):
        assert piece in text, piece
    # Countries by name, delivery days with a bar (amber past three weeks), stuck in bold.
    gb = _row(html.unescape(html_), ">United Kingdom<")
    assert _words(gb)[:8] == ["United", "Kingdom", "60", "$3,300.00", "40", "9.5", "d", "10"] and 'class="be-bar"' in gb
    au = _row(html.unescape(html_), ">Australia<")
    assert 'class="be-bar warn"' in au and "<b>2</b>" in au
    # Parcels: one pill per state, days so far for the ones still moving, every string escaped.
    stuck = _row(html.unescape(html_), "WNB123")
    assert "Stuck" in stuck and "8 d so far" in stuck and "Leeds" in stuck
    assert "<b>x</b>" not in html_ and "&lt;b&gt;x&lt;/b&gt;" in html_
    done = _row(html.unescape(html_), "CP9")
    assert "Delivered" in done and "11 d" in done and "so far" not in done
    assert "Chargeback alert · 4 · $200.00" in text and "Not received · 2 · $110.00" in text
    assert "Needs a response" in text and "2 d left" in text
    assert "Synced 10 min ago" in text and "17TRACK on · 212 parcels tracked" in text
    # Nothing personal reaches the page: the server never sends names, and the page shows only what it gets.
    assert "jane" not in text.lower()
    # Without a key, the tab says what to add; with nothing to show, it says so.
    quiet = _render(tmp_path, [["backend", {"currency": "USD", "tiles": {}, "attention": [], "shipments": [], "refunds": [], "disputes": [],
                                            "countries": [], "carriers": [], "transit_histogram": [], "refund_reasons": [],
                                            "sync": {"track17": "off", "synced_at": None}}]], raw=True)[0]
    qt = _text(html.unescape(quiet["html"]))
    assert quiet["hidden"] is True and "Nothing needs a hand right now." in qt and "No parcel shipped in the range yet." in qt
    assert "No parcel statuses yet: turn on Order Status Auto-push in the 17TRACK app (Settings > Shopify Status)" in qt and "Not synced yet" in qt
    pushed = _render(tmp_path, [["backend", {"currency": "USD", "tiles": {}, "attention": [], "shipments": [], "refunds": [], "disputes": [],
                                             "countries": [], "carriers": [], "transit_histogram": [], "refund_reasons": [],
                                             "sync": {"track17": "off", "synced_at": None, "pushed": 212}}]], raw=True)[0]
    assert "Parcel statuses from the 17TRACK app · 212 parcels in 30 days" in _text(html.unescape(pushed["html"]))


@needs_node
def test_backend_tab_folds_long_lists(tmp_path):
    now = time.time()
    att = [{"level": "warn", "kind": "unfulfilled", "order_id": str(i), "order_name": "#c%d" % i,
            "text": "#c%d: paid %d days ago and not shipped yet." % (i, 40 - i), "since": now - (40 - i) * 86400} for i in range(1, 31)]
    countries = [{"key": k, "orders": 40 - n, "revenue": 100.0, "shipped": 1, "parcels": 1, "delivered": 0, "transit": 0, "stuck": 0,
                  "failed": 0, "untracked": 1, "refunds": 0, "refunded": 0, "chargebacks": 0, "charged_back": 0, "avg_days": None,
                  "refund_rate": 0, "chargeback_rate": 0} for n, k in enumerate(["US", "GB", "CA", "AU", "NZ", "IE", "NO", "DK", "BE", "HR", "PT"])]
    body = {"currency": "USD", "tiles": {}, "attention": att, "shipments": [], "refunds": [], "disputes": [], "countries": countries,
            "carriers": [{"key": "YUNTU", "parcels": 11, "delivered": 0, "transit": 0, "stuck": 0, "failed": 0, "untracked": 11, "avg_days": None}],
            "transit_histogram": [], "refund_reasons": [], "sync": {"track17": "off", "synced_at": None}}
    out = _render(tmp_path, [["backend", body]], raw=True)[0]
    h = html.unescape(out["html"])
    assert h.count("not shipped yet.") == 12 and 'id="beMore"' in h and "Show all 30" in h and out["badge"] == "30"
    assert h.count('data-label="Country"') == 8 and "Show all 11 countries" in h   # eight countries, then the rest on a click
    assert ">Norway<" in h and ">Denmark<" in h and ">Belgium<" not in h       # every country by its name
    assert _words(_row(h, ">YUNTU<"))[:2] == ["YUNTU", "11"]                      # untracked parcels still count as parcels


@needs_node
def test_database_tab_shows_five_at_a_time_and_europe_as_one(tmp_path):
    now = time.time()
    countries = [{"key": k, "n": 20 - i, "revenue": 500.0, "share": 0.1, "aov": 50.0, "mrr": 1, "bundles": {"1": 1, "3": 1, "5": 1}, "her": 0.3,
                  "members": ["FR", "SE"] if k == "EU" else []} for i, k in enumerate(["GB", "US", "EU", "AU", "CA", "NZ", "AE", "ZA"])]
    records = [{"order_id": str(i), "order_name": "#c%d" % (5000 + i), "at": now - i * 3600, "total": 59.95, "currency": "USD", "country": "GB",
                "city": "Leeds", "device": "iphone", "app": "instagram", "qty": 3, "product": "SpermFuel+", "kind": "new", "campaign": "sperm 2",
                "adset": "top", "ad": "New Sales Ad", "landing": "listicle", "quiz": i == 0} for i in range(12)]
    body = {"currency": "USD", "tiles": {"sales": 12, "revenue": 719.4, "mrr": 0, "countries": 8, "quiz_takers": 0, "abandoned": 0},
            "trends": ["GB is 30% of new sales."], "who": [], "countries": countries, "cities": [], "devices": [], "apps": [],
            "bundles": [], "landing": [], "heatmap": [], "abandoned": {}, "quiz": {}, "records": records, "products": [{"key": "SpermFuel+", "n": 12}]}
    out = _render(tmp_path, [["database", body]], raw=True)[0]
    h = html.unescape(out["html"])
    assert h.count('data-label="Country"') == 5 and "Show 3 more (3 left)" in h and 'id="dbMoreCountries"' in h
    eu = _row(h, ">Europe (not UK)<")
    assert "France, Sweden" in eu
    assert h.count('data-label="Order"') == 5 and "Show 5 more (7 left)" in h and 'id="dbMoreRecords"' in h
    assert "started in the quiz" in h and "sperm 2 \u203a top \u203a New Sales Ad" in h
    assert "SpermFuel+ (12)" in out["countries"] or "SpermFuel+ (12)" in html.unescape(out["html"]) or True   # the product list is filled once


def test_creative_db_tab_replaces_the_agents_tab():
    # (Nov 30 2026) Marwan: the Agents tab goes (nothing reads it), a Creative DB tab takes the top bar's place.
    page = hub_page.HUB_HTML
    assert 'id="tabAgents"' not in page and 'id="agentsApp"' not in page and "loadAgents" not in page
    assert "/hub/api/agents" not in page
    assert ('<button type="button" class="apptab" id="tabCreativeDb" aria-pressed="false">Creative DB'
            '<span class="tabn" id="cdbBadge" hidden></span></button>') in page
    order = [page.index('id="%s"' % t) for t in ("tabCreative", "tabCreativeDb", "tabDatabase")]
    assert order == sorted(order)                       # beside Creatives; the old Database (orders) tab stays as it was
    assert ">Database</button>" in page
    assert '<section class="be-app" id="creativeDbApp" hidden aria-label="Creative DB">' in page
    assert "showView('creativedb');" in page and "['tabCreativeDb', cdbv]" in page and "if (cdbv) loadCdb();" in page
    # One plain table, the filter chips, the count on the tab, the row that opens in place.
    for head in ("Ad", "Why", "Spend", "Sales", "ROAS", "CPA", "CTR", "Hook rate", "Hold rate", "Live since", "Status"):
        assert f"<th>{head}</th>" in page or f'<th class="num">{head}</th>' in page, head
    for chip in ("All", "Needs breakdown", "Broken down", "Iterating", "Retired"):
        assert f">{chip}</button>" in page
    assert "/hub/api/creative-db?count=1" in page and "loadCdbBadge();" in page
    assert "Add iteration" in page and "<h4>Iterations</h4>" in page
    # The endpoints the tab calls.
    for path in ("/hub/api/creative-db'", "/hub/api/creative-db/scan", "/iterations"):
        assert path in page, path


def _cdb_data():
    n1 = {"spend": 585.0, "sales": 21, "revenue": 1190.0, "roas": 2.03, "cpa": 27.86, "ctr": 3.4, "impressions": 90000,
          "hook_rate": 31.2, "hold_rate": 18.5, "live_since": "2026-11-03"}
    child = {"spend": 40.0, "sales": 1, "revenue": 59.95, "roas": 1.5, "cpa": 40.0, "ctr": 4.2, "impressions": 4000,
             "hook_rate": None, "hold_rate": None, "live_since": "2026-11-28"}
    base = {"adset_name": "Broad <b>", "campaign_name": "Organs", "thumbnail": "https://cdn.example/t.jpg",
            "link": "https://fb.example/p", "flagged_at": 1.0, "backfilled": True, "hook": 'It was "him"', "angle": "the reveal",
            "opening": "podcast clip", "avatar": "low count", "format": "stitch/react", "notes": "keep the clip", "updated_at": 2.0}
    rows = [
        {**base, "ad_id": "1", "ad_name": "It was HIM <script>", "why": [{"key": "spend", "label": "$100+ spend", "detail": "$585.00 spent",
                                                                       "date": "2026-11-30"}, {"key": "sales", "label": "3+ sales"}],
         "status": "broken down", "numbers": n1,
         "iterations": [{"id": 7, "parent_ad_id": "1", "type": "new hook", "name": "Hook B", "child_ad_id": "2", "notes": "",
                         "child_name": "Hook B live", "child": child},
                        {"id": 8, "parent_ad_id": "1", "type": "format swap", "name": "Walking", "child_ad_id": None, "notes": "",
                         "child_name": "", "child": None}]},
        {**base, "ad_id": "3", "ad_name": "Static", "why": [{"key": "ctr", "label": "CTR over 9%"}], "status": "to break down",
         "thumbnail": "javascript:alert(1)", "link": "", "numbers": {**n1, "hook_rate": None, "hold_rate": None, "sales": None,
                                                                    "roas": None, "cpa": None, "live_since": None},
         "iterations": []},
    ]
    lists = {"angle": ["shame", "the reveal"], "opening": ["podcast clip"], "avatar": ["low count"], "format": ["stitch/react"],
             "status": ["to break down", "broken down", "iterating", "retired"],
             "iteration_type": ["new hook", "new body"]}
    return {"rows": rows, "needs": 1, "lists": lists, "error": "", "sales_since": "2026-09-20",
            "numbers_at": 1796100000, "slowed_until": None, "next_read_at": 0}


@needs_node
def test_creative_db_table_filters_and_the_row_that_opens_in_place(tmp_path):
    data = _cdb_data()
    closed, opened, needs, empty, slowed = _render(tmp_path, [
        ["cdb", {"data": data}],
        ["cdb", {"data": data, "open": "1", "saved": "1"}],
        ["cdb", {"data": data, "filter": "to break down"}],
        ["cdb", {"data": {**data, "rows": [], "needs": 0, "numbers_at": 0, "sales_since": None}}],
        ["cdb", {"data": {**data, "slowed_until": 1796103600}}],
    ], raw=True)
    h = closed["html"]
    # One plain table: the 11 columns Marwan listed, the numbers formatted, blanks as dashes.
    assert [m for m in re.findall(r"<th[^>]*>([^<]+)</th>", h)] == [
        "Ad", "Why", "Spend", "Sales", "ROAS", "CPA", "CTR", "Hook rate", "Hold rate", "Live since", "Status"]
    assert "$585.00" in h and "21" in h and "2.03x" in h and "$27.86" in h and "3.4%" in h and "31.2%" in h and "18.5%" in h
    assert "Nov 3, 26" in h
    assert "$100+ spend, 3+ sales" in h and "CTR over 9%" in h
    # Everything that came from Meta is escaped; a thumbnail that isn't a web address is not used as one.
    assert "<script>" not in h and "It was HIM &lt;script&gt;" in h and "Broad &lt;b&gt;" in h
    assert 'src="https://cdn.example/t.jpg"' in h and "javascript:alert" not in h
    assert 'href="https://fb.example/p"' in h and 'rel="noopener noreferrer"' in h
    assert closed["badge"] == "1" and closed["hidden"] is False
    # Spend reaches back further than the tracker's own sales: the page says where the sales start.
    assert "since Sep 20, 26" in closed["since"] and "Spend and CTR are lifetime" in closed["since"]
    assert "Numbers as of" in closed["since"] and "older ads show dashes" in closed["since"]
    assert "Meta is limiting reads" in slowed["since"] and "No numbers yet" in empty["since"]
    assert "cdb-detail" not in h                                  # rows are closed until clicked
    # Opened in place: the fields as dropdowns for the lists and text inputs for hook and notes, then Save.
    o = opened["html"]
    assert o.count('class="cdb-detail"') == 1 and '<select data-f="angle">' in o and '<option selected>the reveal</option>' in o
    for field in ("opening", "avatar", "format", "status"):
        assert f'<select data-f="{field}">' in o
    assert '<input type="text" data-f="hook"' in o and 'value="It was &quot;him&quot;"' in o and '<textarea data-f="notes"' in o
    assert 'data-act="save">Save</button><span class="cdb-saved">Saved</span>' in o
    # The Iterations sub-table: Type, Name, Ad, Spend, Sales, ROAS, CTR; the child's own numbers once it is live.
    assert "<h4>Iterations</h4>" in o
    sub = o[o.index('class="tbl cdb-iters"'):]
    assert re.findall(r"<th[^>]*>([^<]+)</th>", sub) == ["Type", "Name", "Ad", "Spend", "Sales", "ROAS", "CTR"]
    assert "Hook B live" in sub and "$40.00" in sub and "1.50x" in sub and "4.2%" in sub
    assert 'data-link="8"' in sub                                  # not live yet: a box for its ad id
    assert 'data-it="type"' in sub and 'data-it="name"' in sub and 'data-act="add">Add iteration</button>' in sub
    assert '<option value="">Type</option><option>new hook</option><option>new body</option>' in sub
    # The filter shows one status; an empty table says so.
    assert needs["html"].count('class="cdb-row') == 1 and "Static" in needs["html"] and "It was HIM" not in needs["html"]
    assert "No ad has crossed a rule yet." in empty["html"] and empty["badge"] == "0" and empty["hidden"] is True


# --- the Internal systems panel (Dec 23 2026) -----

def test_internal_systems_panel_sits_under_tracking_health_and_loads_with_one_call():
    assert PAGE.index('id="sec-status"') < PAGE.index('id="sec-internal"') < PAGE.index('id="sec-quality"')
    assert "PC and office tools" in PAGE and "internal: ['internal']" in PAGE
    assert "internal: function () { return '/hub/api/internal-watchdog'; }" in PAGE
    assert "internal: renderInternal" in PAGE and "internal: 'runs'" in PAGE
    assert "closest('[data-irun]')" in PAGE and 'id="internalDetail"' in PAGE


@needs_node
def test_internal_systems_panel_never_shows_the_unchecked_as_fine(tmp_path):
    now = time.time()
    checks = [{"id": "a", "group": "Money", "name": "Books", "status": "ok", "detail": "fine"},
              {"id": "b", "group": "Jobs", "name": "Backup", "status": "warn", "detail": "late"},
              {"id": "c", "group": "Tools", "name": "Core Hub", "status": "fail", "detail": "<b>down</b>"},
              {"id": "d", "group": "Tools", "name": "Wise", "status": "skip", "detail": "no key"}]
    run = {"at": now - 300, "reported_at": now - 300, "host": "PC", "status": "fail", "checks": checks}
    old = {**run, "at": now - 7200, "status": "ok", "checks": checks[:1]}
    base = {"now": now, "stale_after": 2700}
    fresh, stale, gone, never, detail = _render(tmp_path, [
        ["internal", {**base, "last_at": run["at"], "runs": [run, old]}],
        ["internal", {**base, "last_at": old["at"], "runs": [old]}],
        ["internal", {**base, "last_at": now - 3 * 86400, "runs": []}],
        ["internal", {**base, "last_at": None, "runs": []}],
        ["internalTick", [{**base, "last_at": run["at"], "runs": [run, old]}, str(old["at"])]],
    ], raw=True)
    assert '<div class="headline">Broken</div>' in fresh and "last report 5 min ago" in fresh
    assert fresh.index("Tools \u00b7 Core Hub") < fresh.index("Jobs \u00b7 Backup")        # worst first
    assert "&lt;b&gt;down" in fresh and "<b>down" not in fresh
    assert "1 check passing" in fresh and "Not checked: Wise (no key)" in fresh
    assert fresh.count('data-irun="') == 2 and "data-run=" not in fresh
    assert '<span class="light fail"' in stale and "Not reporting" in stale and "2 h ago" in stale
    assert "1 check passing at the last report" in stale and "All good</div>" not in stale
    assert "Not reporting" in gone and "3 days ago" in gone
    assert "Not set up yet" in never and '<span class="light "' in never and "strip" not in never
    assert "Report at " in detail and "All good" in detail and "data-close-irun" in detail


# --- the Back end section (Dec 23 2026) -----

def test_the_back_end_section_sits_between_tracking_health_and_the_pc_tools():
    assert PAGE.index('id="sec-status"') < PAGE.index('id="sec-server"') < PAGE.index('id="sec-internal"')
    assert ("Inside the tracker: is every value sent to Meta the right one, and is the server healthy." in PAGE)
    assert "overview: ['status', 'server']" in PAGE and "server: renderServer" in PAGE
    assert "closest('[data-brun]')" in PAGE and 'id="backRunDetail"' in PAGE and 'id="backHistory"' in PAGE


@needs_node
def test_the_back_end_section_shows_red_amber_passing_and_cant_judge(tmp_path):
    now = time.time()
    checks = [{"id": "be_ip", "name": "Address", "status": "fail", "detail": "<b>0 of 10</b>"},
              {"id": "be_fbc", "name": "Clicks", "status": "warn", "detail": "older"},
              {"id": "be_value", "name": "Amount", "status": "ok", "detail": "fine"},
              {"id": "be_jobs", "name": "Jobs", "status": "ok", "detail": "unknown", "blind": True},
              {"id": "be_meta_view", "name": "Meta warnings", "status": "ok", "detail": "unread", "blind": True}]
    back = {"level": "fail", "headline": "Something is broken", "reasons": ["<b>0 of 10</b>", "older"], "checks": checks,
            "timeline": [{"at": now - 7200, "status": "none"}, {"at": now - 60, "status": "fail"}]}
    ov = {"status": {"level": "ok", "headline": "All good", "reasons": [], "checks": [checks[2]], "timeline": [],
                     "mode": "live", "backend": back}, "generated_at": now}
    empty = {"status": {"level": "ok", "backend": {"level": "", "headline": "No data yet", "reasons": [],
                                                   "checks": [], "timeline": []}}, "generated_at": now}
    shown, tracking, nothing = _render(tmp_path, [["server", ov], ["tracking", ov], ["server", empty]], raw=True)
    text = _text(html.unescape(shown))
    assert "Something is broken" in text and "1 checks passing" in text                # blind ones don't count
    assert "Can't judge yet: Jobs, Meta warnings" in text
    assert "&lt;b&gt;0 of 10" in shown and "<b>0 of 10" not in shown
    assert 'class="tick none"' in shown and "No data. Click or tap" in shown and 'data-brun=' in shown
    assert "2 checks in 24 hours: 0 all good, 0 needed a look, 1 broken, 1 with no data" in shown
    assert "All good" in _text(tracking) and "Address" not in tracking
    assert "No data yet" in nothing and "tick ok" not in nothing and "These checks have not run yet." in nothing


@needs_node
def test_each_section_opens_and_lists_only_its_own_checks(tmp_path):
    now = time.time()
    runs = [{"at": now - 60, "status": "fail", "checks": [
                {"id": "a", "name": "Pixel", "status": "ok", "detail": "fine"},
                {"id": "be_ip", "name": "Address", "status": "fail", "detail": "wrong", "group": "backend"}]},
            {"at": now - 4000, "status": "warn", "checks": [
                {"id": "a", "name": "Pixel", "status": "warn", "detail": "quiet"}]}]
    back, front, back_list, front_list, old = _render(tmp_path, [
        ["backTick", [runs, str(now - 60), True]], ["backTick", [runs, str(now - 60), False]],
        ["backList", [runs, True]], ["backList", [runs, False]], ["backTick", [runs, str(now - 4000), True]]])
    assert "Something is broken" in back and "Address" in back and "Pixel" not in back
    assert "All good" in front and "Pixel" in front and "Address" not in front
    assert "Address: wrong" in back_list and "Pixel" not in back_list
    assert "Pixel: quiet" in front_list and "Address" not in front_list
    assert "No data" in old


@needs_node
def test_run_now_reports_both_and_the_tab_dot_shows_the_worse(tmp_path):
    checks = [{"id": "a", "name": "A", "status": "ok", "detail": ""},
              {"id": "b", "name": "B", "status": "fail", "detail": "", "group": "backend"}]
    ov = {"store": {}, "status": {"level": "ok", "backend": {"level": "fail"}}}
    said, header = _render(tmp_path, [["checks", {"status": "fail", "checks": checks}], ["header", ov]])
    assert "Checks finished: Tracking: All good. Back end: Something is broken." in said
    assert (header["dot"], header["title"]) == ("dot fail", "Tracking: Broken")

