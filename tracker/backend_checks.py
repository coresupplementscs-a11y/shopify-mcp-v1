"""
(Dec 23 2026) The back-end watchdog: is every value the tracker sent Meta the RIGHT one, and is
the server healthy? For 30 days Meta got a proxy's address for every visitor while every check was
green, because each asked only whether a value was there.

Each check judges a value against a second source the tracker did not produce (Shopify's order
record, Meta's own numbers, the visitor's landing address, the operating system). One that cannot
judge says so (`blind`) and stays ok. Every check only reads what is stored: nothing here changes
what is sent to Meta. watchdog.run_checks calls run(); hub_page shows them under "Back end".

Words in a detail are read by the owner: plain, short, with numbers. No customer details, ever.
"""
import asyncio
import datetime as dt
import hashlib
import ipaddress
import json
import logging
import os
import pathlib
import re
import shutil
import sqlite3
import time
import traceback
import unicodedata
from functools import cached_property
from typing import Any, Optional
from urllib.parse import unquote_plus, urlsplit

import httpx
import phonenumbers

import attribution
import config
import db
import meta_ads
import meta_capi
import tracking
import vitals

log = logging.getLogger("tracker.backend_checks")

GROUP = "backend"
NAMES = {
    "be_value": "Sale amount matches Shopify",
    "be_ip": "Buyer's address agrees with Shopify's",
    "be_ua": "Buyer's browser agrees with Shopify's",
    "be_hash": "Email and phone scrambled Meta's way",
    "be_time": "Sale time matches Shopify",
    "be_once": "Each sale sent once",
    "be_right_person": "Sale tied to the right shopper",
    "be_event_id": "One name for each event",
    "be_fbp": "Browser IDs look right",
    "be_fbc": "Ad click IDs passed on untouched",
    "be_ua_events": "Visitors' own browsers",
    "be_urls": "Page addresses are ours",
    "be_clock": "Event clock",
    "be_meta_counts": "Meta received what we sent",
    "be_meta_view": "Meta's own warnings",
    "be_meta_blocking": "Websites Meta blocks",
    "be_process": "Server memory and restarts",
    "be_queue": "Nothing stuck",
    "be_lag": "How fast sales reach Meta",
    "be_jobs": "Background jobs running",
    "be_db": "Database health",
    "be_exposure": "Nothing private on the public address",
    "be_errors": "Server errors",
    "be_blind": "Checks that can't judge yet",
}

DAY = 86400
SALES_DAYS = 7
SHOPPER_DAYS = 30
EVENTS_HOURS = 48
FUTURE_SKEW = 300                    # this far ahead of the server is a wrong clock, not noise


def result(cid: str, status: str, detail: str, blind: bool = False) -> dict:
    out = {"id": cid, "name": NAMES[cid], "status": status, "detail": detail, "group": GROUP}
    if blind and status == "ok":
        out["blind"] = True
    return out


def blind(cid: str, detail: str) -> dict:
    """Could not judge: ok, marked, and listed by the page and by be_blind."""
    return result(cid, "ok", detail, blind=True)


def crashed(cid: str, e: BaseException) -> dict:
    """A check that raised is a failed check, never a missing one. The log gets the place, never the
    message: it could hold a customer's value."""
    where = traceback.extract_tb(e.__traceback__)[-1] if e.__traceback__ else None
    log.error("check %s crashed: %s at %s", cid, type(e).__name__,
              f"{os.path.basename(where.filename)}:{where.lineno}" if where else "?")
    return result(cid, "fail", f"This check crashed ({type(e).__name__}).")


# --- words -------------------------------------------------------------------------------

def _n(n: int, word: str, many: str = "") -> str:
    return f"{n:,} {word if n == 1 else many or word + 's'}"


def _span(seconds: float) -> str:
    s = abs(float(seconds))
    if s < 90:
        return f"{round(s)} s"
    if s < 5400:
        return f"{round(s / 60)} min"
    if s < 2 * DAY:
        return f"{round(s / 3600)} h"
    return f"{round(s / DAY)} days"


def _pct(part: float, whole: float) -> str:
    if not whole:
        return "0%"
    p = 100 * part / whole
    return "under 1%" if 0 < p < 1 else f"{round(p)}%"


def _some(names: list, n: int = 4) -> str:
    names = list(dict.fromkeys(str(x) for x in names))
    return ", ".join(names[:n]) + (f" and {len(names) - n} more" if len(names) > n else "")


_EMAIL = re.compile(r"[^\s@]+@[^\s@]+")
_LONG_NUMBER = re.compile(r"\d[\d .()+-]{5,}\d")
_ADDRESS = re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b|\b(?:[0-9a-f]{1,4}:){3,}[0-9a-f:]*", re.I)


def scrub(text: Any, limit: int = 160) -> str:
    """Someone else's text (Meta's, a web address) with anything that could be personal taken out."""
    s = _EMAIL.sub("[email]", str(text or ""))
    s = _ADDRESS.sub("[address]", s)
    s = _LONG_NUMBER.sub("[number]", s)
    return " ".join(s.split())[:limit]


def _judge(fail: bool, warn: bool) -> str:
    return "fail" if fail else "warn" if warn else "ok"


# --- reading -----------------------------------------------------------------------------

def _connect() -> sqlite3.Connection:
    """A read-only connection of its own, so a long read never makes an event wait."""
    conn = sqlite3.connect(pathlib.Path(db.DB_PATH).absolute().as_uri() + "?mode=ro", uri=True, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def _loads(text: Any) -> dict:
    try:
        v = json.loads(text) if text else {}
    except (TypeError, ValueError):
        return {}
    return v if isinstance(v, dict) else {}


def _d(v: Any) -> dict:
    return v if isinstance(v, dict) else {}


class Data:
    """What one run reads, each thing once. A read that fails, fails the checks that use it."""

    def __init__(self, now: float, conn: sqlite3.Connection):
        self.now, self.conn = now, conn

    def rows(self, sql: str, params: tuple = ()) -> list[dict]:
        return [dict(r) for r in self.conn.execute(sql, params)]

    @cached_property
    def main(self) -> str:
        return config.META_PIXEL_ID

    @cached_property
    def pixels(self) -> list[str]:
        return [p["pixel_id"] for p in meta_capi.destinations()]

    @cached_property
    def purchases(self) -> list[dict]:
        """Every Purchase Meta accepted in the last SHOPPER_DAYS, all datasets."""
        out = []
        for pid in self.pixels:
            for r in self.rows("SELECT pixel_id, event_id, order_id, source, created_at, payload FROM events "
                               "WHERE pixel_id=? AND created_at>=? AND event_name='Purchase' AND status='sent'",
                               (pid, self.now - SHOPPER_DAYS * DAY)):
                r["event"] = _loads(r.pop("payload"))
                out.append(r)
        return out

    @cached_property
    def orders(self) -> dict[str, dict]:
        ids = list({str(r["order_id"]) for r in self.purchases if r["order_id"]})
        out: dict[str, dict] = {}
        for i in range(0, len(ids), 500):
            chunk = ids[i:i + 500]
            for r in self.rows("SELECT order_id, order_name, kind, forced, order_json FROM orders "
                               f"WHERE order_id IN ({','.join('?' * len(chunk))})", tuple(chunk)):
                r["order"] = _loads(r.pop("order_json"))
                out[r["order_id"]] = r
        return out

    @cached_property
    def sales(self) -> list[tuple[dict, dict]]:
        """(event row, stored order) of each new sale Meta accepted on the main dataset in SALES_DAYS."""
        out = []
        for r in self.purchases:
            o = self.orders.get(str(r["order_id"]))
            if r["pixel_id"] == self.main and r["created_at"] >= self.now - SALES_DAYS * DAY and o \
                    and o["kind"] == "purchase":
                out.append((r, o))
        return out

    @cached_property
    def events(self) -> list[dict]:
        """The browsing events Meta accepted in the last EVENTS_HOURS (main dataset)."""
        out = []
        for r in self.rows("SELECT event_name, event_id, source, client_id, created_at, payload FROM events "
                           "WHERE pixel_id=? AND created_at>=? AND status='sent' "
                           "AND source IN ('pixel','landing','checkout')",
                           (self.main, self.now - EVENTS_HOURS * 3600)):
            r["event"] = _loads(r.pop("payload"))
            r["user"] = _d(r["event"].get("user_data"))
            out.append(r)
        return out


def _name_of(o: dict) -> str:
    return str(o.get("order_name") or o.get("order_id"))


# --- A. sales against Shopify's own record ------------------------------------------------

def be_value(data: Data) -> dict:
    field = config.PURCHASE_VALUE_FIELD           # what the sender is meant to mirror (tracking.build_order_event)
    basis = {"total_price": "the order total", "subtotal_price": "the order subtotal"}.get(field, field)
    if not data.sales:
        return blind("be_value", f"No sale in the last {SALES_DAYS} days to compare.")
    bad = []
    for row, o in data.sales:
        sent, shop = _d(row["event"].get("custom_data")), o["order"]
        try:
            want = shop.get(field)
            want = float(want if want not in (None, "") else shop["total_price"])
            right = abs(float(sent["value"]) - want) <= 0.01 + 1e-9
        except (KeyError, TypeError, ValueError):
            right = False
        if not right or str(sent.get("currency") or "").upper() != str(shop.get("currency") or "USD").upper():
            bad.append(_name_of(o))
    if bad:
        return result("be_value", "fail", f"{len(bad)} of {_n(len(data.sales), 'sale')} told Meta a different amount "
                                          f"or currency than Shopify's {basis}: {_some(bad)}.")
    return result("be_value", "ok", f"All {_n(len(data.sales), 'sale')} of {SALES_DAYS} days told Meta {basis} "
                                    "in Shopify's currency, to the cent.")


def shop_address(order: dict) -> str:
    """The buyer's address on Shopify's record: its own, else the one the COD form wrote on the order."""
    own = order.get("browser_ip") or _d(order.get("client_details")).get("browser_ip")
    if own:
        return str(own)
    for a in order.get("note_attributes") or []:
        if isinstance(a, dict) and str(a.get("name")).strip().lower() == "ip address":
            return str(a.get("value") or "")
    return ""


def same_address(a: str, b: str) -> bool:
    """Equal, or (IPv6) in the same /64: a phone changes the rest by itself."""
    try:
        x, y = ipaddress.ip_address(str(a).strip()), ipaddress.ip_address(str(b).strip())
    except ValueError:
        return False
    x, y = getattr(x, "ipv4_mapped", None) or x, getattr(y, "ipv4_mapped", None) or y
    if x.version != y.version:
        return False
    return x == y if x.version == 4 else int(x) >> 64 == int(y) >> 64


AGREE_MIN_SALES = 5
AGREE_FAIL = 0.20                    # fewer of our own readings than this agreeing with Shopify: broken
AGREE_WARN = 0.50                    # fewer than this: worth a look (a phone does change networks)


def _agreement(cid: str, data: Data, thing: str, things: str, sent_key: str, column: str, shop_of, same,
               not_before: float) -> dict:
    """Two judgements of one value. The sale itself must carry Shopify's value whenever Shopify has one
    (the tracker prefers it). And what the tracker's own browsing session holds for that order, which is
    what every browsing event of that shopper sent Meta, must mostly agree with Shopify: the sale alone
    can't show a capture fault, because it copies Shopify's value."""
    wrong, seen, agree = [], [], 0
    for row, o in data.sales:
        shop = shop_of(o["order"])
        if not shop:
            continue
        sent = _d(row["event"].get("user_data")).get(sent_key)
        if row["event"].get("action_source") == "website" or sent:
            if not sent or not same(sent, shop):
                wrong.append(_name_of(o))
        created = tracking._parse_time(o["order"].get("created_at")) or 0
        if created < not_before:
            continue
        # Only a session found by the order's checkout: one found by address or email proves nothing.
        session = db.find_session_by_checkout(str(o["order"].get("checkout_token") or ""))
        ours = (session or {}).get(column)
        if not ours:
            continue
        seen.append(_name_of(o))
        if same(ours, shop):
            agree += 1
    n = len(seen)
    own = ""
    status = "ok"
    if n >= AGREE_MIN_SALES:
        share = agree / n
        status = _judge(share < AGREE_FAIL, share < AGREE_WARN)
        own = f"Our own reading of the {thing} agreed with Shopify's on {agree} of {n} sales ({_pct(agree, n)})."
        if status != "ok":
            own += f" The {things} we send with page views and checkouts may be wrong."
    if wrong:
        said = f"{_n(len(wrong), 'sale')} sent Meta a different {thing} than Shopify recorded: {_some(wrong)}."
        return result(cid, "fail", f"{said} {own}".strip())
    if n < AGREE_MIN_SALES:
        since = " since the Dec 23 fix" if not_before else ""
        return blind(cid, f"Too few sales to compare our own reading of the {thing}{since} ({n}, needs "
                          f"{AGREE_MIN_SALES}).")
    return result(cid, status, own)


def be_ip(data: Data, gate: bool = True) -> dict:
    import watchdog                                # late: watchdog imports this module
    return _agreement("be_ip", data, "address", "addresses", "client_ip_address", "ip", shop_address,
                      same_address, watchdog.ADDRESS_FIX_AT if gate else 0.0)


def be_ua(data: Data) -> dict:
    return _agreement("be_ua", data, "browser", "browser names", "client_user_agent", "user_agent",
                      lambda o: str(_d(o.get("client_details")).get("user_agent") or "")[:400],
                      lambda a, b: str(a).strip()[:400] == str(b).strip()[:400], 0.0)


# Meta's rules for customer details, written here on their own so the sender is not marking its own work:
# https://developers.facebook.com/docs/marketing-api/conversions-api/parameters/customer-information-parameters

def _sha(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _words(value: Any, keep_spaces: bool = False, keep_digits: bool = True) -> str:
    """Lower case, no punctuation or symbols; letters of every alphabet (and their marks) stay."""
    text = unicodedata.normalize("NFC", str(value or "").strip().lower())
    keep = {"L", "M", "N"} if keep_digits else {"L", "M"}
    out = "".join(c for c in text if unicodedata.category(c)[0] in keep or (keep_spaces and c == " "))
    return " ".join(out.split())


def meta_phones(raw: Any, country: str) -> set[str]:
    """The ways this number may be written under Meta's rule: digits only, country code first, no
    leading zeros. Empty when it can't be known (no country code and no + sign)."""
    text = str(raw or "").strip()
    digits = re.sub(r"\D", "", text)
    if not digits:
        return set()
    code = str(phonenumbers.country_code_for_region((country or "").upper()) or "")
    code = "" if code == "0" else code
    if text.startswith("+") or digits.startswith("00"):
        full = digits.lstrip("0")
        if code and code != "39" and full.startswith(code + "0"):          # +44 (0)7...: the zero goes
            full = code + full[len(code):].lstrip("0")
        return {full}
    if not code:
        return set()
    national = digits.lstrip("0")
    out = set()
    if digits.startswith(code) and len(digits) > 10:                       # already starts with the code
        out.add(digits)
    else:
        out.add(code + national)
        if code == "39":
            out.add(code + digits)                                         # Italy keeps its zero
        trunk = {"7": "8", "36": "06"}.get(code)                           # not every trunk prefix is a zero
        if trunk and digits.startswith(trunk) and len(digits) > 10:
            out.add(code + digits[len(trunk):])
    return out


def be_hash(data: Data) -> dict:
    if not data.sales:
        return blind("be_hash", f"No sale in the last {SALES_DAYS} days to compare.")
    main_bad: dict[str, list] = {}             # email / phone that differ
    other_bad: dict[str, list] = {}            # other details that differ, or details not sent
    emails = phones = 0
    for row, o in data.sales:
        sent, order, name = _d(row["event"].get("user_data")), o["order"], _name_of(o)
        bill, ship, cust = (_d(order.get(k)) for k in ("billing_address", "shipping_address", "customer"))
        default = _d(cust.get("default_address"))
        used = bill if bill.get("zip") or bill.get("city") else ship
        country = str(used.get("country_code") or default.get("country_code") or "")
        got = set(sent.get("em") or [])
        shop_emails = [str(v).strip().lower() for v in (order.get("email"), cust.get("email")) if v and "@" in str(v)]
        if shop_emails:
            emails += 1
            if not got & {_sha(v) for v in shop_emails}:
                main_bad.setdefault("email", []).append(name)
        numbers = [p for p in (order.get("phone"), bill.get("phone"), ship.get("phone"), cust.get("phone")) if p]
        countries = {c for c in (country, bill.get("country_code"), ship.get("country_code")) if c} or {""}
        right = {_sha(x) for p in numbers for c in countries for x in meta_phones(p, c)}
        got = set(sent.get("ph") or [])
        if numbers:
            phones += 1
            if got - right:
                main_bad.setdefault("phone", []).append(name)
            elif not got and right:
                other_bad.setdefault("phone not sent", []).append(name)
        places = [p for p in (bill, ship, cust, default) if p]

        def check(key: str, label: str, forms) -> None:
            got = set(sent.get(key) or [])
            if got:
                if not got & {_sha(f) for p in places for f in forms(p) if f}:
                    other_bad.setdefault(label, []).append(name)
            elif any(forms(used)):
                other_bad.setdefault(label + " not sent", []).append(name)

        for key, field, label in (("fn", "first_name", "first name"), ("ln", "last_name", "last name")):
            check(key, label, lambda p, f=field: {_words(p.get(f)), _words(p.get(f), keep_spaces=True)})
        check("ct", "city", lambda p: {_words(p.get("city")), _words(p.get("city"), keep_digits=False)})
        check("st", "state", lambda p: {_words(p.get("province_code"))})

        def postcode(p: dict) -> set:
            z = re.sub(r"[\s\-]", "", str(p.get("zip") or "").lower())
            us = str(p.get("country_code") or country).upper() == "US"
            return {z[:5] if us else z}

        check("zp", "zip", postcode)
        check("country", "country", lambda p: {str(p.get("country_code") or "").strip().lower()[:2]})
    parts = []
    for bad in (main_bad, other_bad):
        parts += [f"{label}: {_some(names, 3)} ({len(names)})" for label, names in bad.items()]
    of = f"{_n(len(data.sales), 'sale')} ({emails} with an email, {phones} with a phone)"
    if main_bad:
        return result("be_hash", "fail", f"Of {of}, these don't match Shopify's record scrambled Meta's way. "
                      + "; ".join(parts) + ".")
    if other_bad:
        return result("be_hash", "warn", f"Email and phone match on all sales. Other details differ. Of {of}: "
                      + "; ".join(parts) + ".")
    return result("be_hash", "ok", f"Every detail sent matches Shopify's record scrambled Meta's way, on {of}.")


def be_time(data: Data) -> dict:
    if not data.sales:
        return blind("be_time", f"No sale in the last {SALES_DAYS} days to compare.")
    off, future, old = [], [], []
    for row, o in data.sales:
        order = o["order"]
        placed = tracking._parse_time(order.get("created_at"))
        told = row["event"].get("event_time")
        if not placed or not isinstance(told, (int, float)):
            off.append(_name_of(o))
            continue
        if told > row["created_at"] + FUTURE_SKEW:
            future.append(_name_of(o))
        elif row["created_at"] - told > meta_capi.MAX_EVENT_AGE_SECONDS:
            old.append(_name_of(o))
        elif abs(told - placed) > 600:
            off.append(_name_of(o))
    parts = []
    if off:
        parts.append(f"more than 10 min away from Shopify's order time: {_some(off)}")
    if future:
        parts.append(f"in the future: {_some(future)}")
    if old:
        parts.append(f"older than the 7 days Meta accepts: {_some(old)}")
    if parts:
        return result("be_time", _judge(bool(future or old) or len(off) >= 2, True),
                      f"Of {_n(len(data.sales), 'sale')}, the time told to Meta was " + "; ".join(parts) + ".")
    return result("be_time", "ok", f"All {_n(len(data.sales), 'sale')} told Meta Shopify's order time.")


def be_once(data: Data) -> dict:
    since = data.now - SALES_DAYS * DAY
    orders = data.rows("SELECT order_id, order_name, sent_at, json_extract(order_json, '$.created_at') AS created "
                       "FROM orders WHERE status='sent' AND kind='purchase' AND sent_at>=?", (since,))
    starts: dict[str, float] = {data.main: 0.0}
    for pid in data.pixels:
        if pid != data.main:
            stamp = db.kv_get(f"pixel_start:{pid}")          # read only: tracking.pixel_start would write it
            if stamp:
                starts[pid] = float(stamp)
    sent: dict[tuple, set] = {}
    for r in data.purchases:
        sent.setdefault((str(r["order_id"]), r["pixel_id"]), set()).add(r["event_id"])
    missing, twice, renamed = [], [], []
    for o in orders:
        created = tracking._parse_time(o["created"]) or o["sent_at"]
        for pid, start in starts.items():
            if created < start:
                continue
            ids = sent.get((str(o["order_id"]), pid), set())
            if not ids:
                missing.append(_name_of(o))
            elif len(ids) > 1:
                twice.append(_name_of(o))
            elif ids != {f"order_{o['order_id']}"}:
                renamed.append(_name_of(o))
    stored = {r["order_id"] for r in data.rows("SELECT order_id FROM orders")}
    orphans = [r for r in data.purchases if r["created_at"] >= since and r["source"] != "test"
               and str(r["order_id"] or "") not in stored]
    parts = []
    if twice:
        parts.append(f"sent twice under two IDs: {_some(twice)}")
    if missing:
        parts.append(f"marked sent but Meta never accepted the sale: {_some(missing)}")
    if renamed:
        parts.append(f"sent under an unexpected ID: {_some(renamed)}")
    if orphans:
        parts.append(f"{_n(len(orphans), 'sale')} accepted by Meta with no order behind it")
    if parts:
        return result("be_once", "fail", "; ".join(parts) + ".")
    if not orders:
        return blind("be_once", f"No sale sent in the last {SALES_DAYS} days to count.")
    return result("be_once", "ok", f"All {_n(len(orders), 'sale')} of {SALES_DAYS} days reached each of "
                                   f"{_n(len(starts), 'dataset')} exactly once, each with an order behind it.")


MATCH_WORDS = {"checkout_token": "their checkout", "note_attributes": "a browser ID on the order",
               "easysell_click": "the ad click on the order's page", "easysell_ip": "address and product page",
               "email": "email", "none": "no browsing found"}
_matched: dict[tuple, str] = {}       # (database, order id) -> how match_session found its browser
SHARED_FAIL_PEOPLE = 5               # one browser on this many different customers' sales is broken
SHARED_FAIL_SHARE = 0.10


def be_right_person(data: Data) -> dict:
    sales = [(r, data.orders[str(r["order_id"])]) for r in data.purchases
             if r["pixel_id"] == data.main and str(r["order_id"]) in data.orders
             and data.orders[str(r["order_id"])]["kind"] == "purchase"]
    if not sales:
        return blind("be_right_person", f"No sale in the last {SHOPPER_DAYS} days to compare.")
    parent: dict[str, str] = {}

    def find(x: str) -> str:
        while parent.setdefault(x, x) != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    keys_of: list[tuple[str, list, str, set]] = []
    how: dict[str, int] = {}
    recent = 0
    for row, o in sales:
        order, oid = o["order"], str(o["order_id"])
        cust = _d(order.get("customer"))
        who = [f"id:{cust['id']}"] if cust.get("id") else []
        email = str(order.get("email") or cust.get("email") or "").strip().lower()
        who += [f"em:{email}"] if email else []
        for p in (order.get("phone"), _d(order.get("billing_address")).get("phone"), cust.get("phone")):
            digits = re.sub(r"\D", "", str(p or ""))[-9:]
            if len(digits) >= 7:
                who.append(f"ph:{digits}")
        who = who or [f"order:{oid}"]
        for other in who[1:]:
            parent[find(other)] = find(who[0])
        user = _d(row["event"].get("user_data"))
        browsers = {str(x) for x in user.get("external_id") or []}
        browsers.discard(_sha(str(cust.get("id"))) if cust.get("id") else "")
        if user.get("fbp"):
            browsers.add(str(user["fbp"]))
        keys_of.append((oid, who, _name_of(o), browsers))
        if row["created_at"] >= data.now - SALES_DAYS * DAY:
            recent += 1
            key = (db.DB_PATH, oid)
            if key not in _matched:
                _matched[key] = tracking.match_session(order)[1]
            how[_matched[key]] = how.get(_matched[key], 0) + 1
    shared: dict[str, dict[str, list]] = {}
    for _, who, name, browsers in keys_of:
        for b in browsers:
            shared.setdefault(b, {}).setdefault(find(who[0]), []).append(name)
    shared = {b: people for b, people in shared.items() if len(people) > 1}
    names = sorted({n for people in shared.values() for ns in people.values() for n in ns})
    matched = ", ".join(f"{MATCH_WORDS.get(k, k)} {v}" for k, v in sorted(how.items(), key=lambda kv: -kv[1]))
    matched = f" The {_n(recent, 'sale')} of {SALES_DAYS} days found the shopper by: {matched}." if recent else ""
    if not shared:
        return result("be_right_person", "ok", f"No browser is tied to two customers' sales, across "
                                               f"{_n(len(sales), 'sale')} in {SHOPPER_DAYS} days.{matched}")
    worst = max(len(p) for p in shared.values())
    fail = worst >= SHARED_FAIL_PEOPLE or (len(names) >= 5 and len(names) / len(sales) >= SHARED_FAIL_SHARE)
    return result("be_right_person", "fail" if fail else "warn",
                  f"One browser is tied to sales of different customers: {_some(names, 6)} (up to {worst} "
                  f"customers on one browser, of {_n(len(sales), 'sale')} in {SHOPPER_DAYS} days). Could be a "
                  f"shared phone or a team test.{matched}")


# --- B. browsing events --------------------------------------------------------------------

DOUBLE_SECONDS = 2
DOUBLE_MIN = 20                      # an event needs this many before its double share means anything
DOUBLE_WARN = 0.05
DOUBLE_FAIL = 0.30                   # for the shopping steps only
STEP_EVENTS = ("PageView", "ViewContent", "AddToCart", "InitiateCheckout")


def expected_id_start(source: str, name: str) -> str:
    """How an event's ID must begin. The store pixel (pixel/custom-pixel.js) posts Shopify's own event
    id and the server names it "<Meta name>_<id>"; a checkout standing in for an add to cart uses
    atc_checkout_<token>. A landing page's ID is its browser pixel's own and passes through unchanged."""
    return f"{name}_" if source == "pixel" else "atc_checkout_" if source == "checkout" else ""


def be_event_id(data: Data) -> dict:
    events = data.events
    if not events:
        return blind("be_event_id", f"No browsing events in the last {EVENTS_HOURS} h.")
    misnamed = 0
    ids: dict[str, set] = {}
    total: dict[str, int] = {}
    double: dict[str, int] = {}
    last: dict[tuple, tuple] = {}
    for r in sorted(events, key=lambda r: r["created_at"]):
        name, eid = r["event_name"], str(r["event_id"])
        if not eid.startswith(expected_id_start(r["source"], name)) or r["event"].get("event_id") != eid \
                or r["event"].get("event_name") != name:
            misnamed += 1
        ids.setdefault(eid, set()).add((name, r["client_id"]))
        total[name] = total.get(name, 0) + 1
        key, at = (r["client_id"], name), r["event"].get("event_time") or 0
        before = last.get(key)
        if before and before[1] != eid and abs(at - before[0]) <= DOUBLE_SECONDS:
            double[name] = double.get(name, 0) + 1
        last[key] = (at, eid)
    reused = sum(len(v) > 1 for v in ids.values())
    doubled = {n: c for n, c in double.items() if total[n] >= DOUBLE_MIN and c / total[n] > DOUBLE_WARN}
    broken = any(n in STEP_EVENTS and c / total[n] > DOUBLE_FAIL for n, c in doubled.items())
    named_bad = misnamed >= 3 and misnamed / len(events) > 0.01
    parts = []
    if misnamed:
        parts.append(f"{_n(misnamed, 'event')} named differently from what the browser calls it")
    if reused:
        parts.append(f"{_n(reused, 'ID')} used by two different events or visitors")
    if doubled:
        parts.append("the same visitor's event sent twice within 2 s under two IDs, so Meta counts it twice: "
                     + ", ".join(f"{n} {c} of {total[n]} ({_pct(c, total[n])})"
                                 for n, c in sorted(doubled.items(), key=lambda kv: -kv[1])))
    status = _judge(named_bad or broken, bool(misnamed or reused or doubled))
    if parts:
        return result("be_event_id", status, f"In {EVENTS_HOURS} h: " + "; ".join(parts) + ".")
    return result("be_event_id", "ok", f"All {_n(len(events), 'event')} of {EVENTS_HOURS} h are named the way the "
                                       "browser names them, each ID used once.")


FBP = re.compile(r"fb\.[012]\.\d{13}\.\d{1,25}(\.[A-Za-z0-9_-]{1,20})?")
SHARED_FBP_VISITORS = 4              # one browser ID on this many visitors is not a shared tablet any more
TWO_IDS_WARN = 0.05


def be_fbp(data: Data) -> dict:
    with_id = [r for r in data.events if r["user"].get("fbp")]
    if not with_id:
        return blind("be_fbp", f"No event with a browser ID in the last {EVENTS_HOURS} h.")
    shape = future = 0
    owners: dict[str, set] = {}
    first: dict[str, tuple] = {}
    repeat_visitors, two_ids = set(), set()
    for r in sorted(with_id, key=lambda r: r["created_at"]):
        fbp = str(r["user"]["fbp"])
        if not FBP.fullmatch(fbp):
            shape += 1
        elif int(fbp.split(".")[2]) / 1000 > r["created_at"] + FUTURE_SKEW:
            future += 1
        if r["client_id"] != fbp:                  # a landing page's visitor is named by its own ID
            owners.setdefault(fbp, set()).add(r["client_id"])
        if r["source"] == "pixel":
            cid = r["client_id"]
            if cid not in first:
                first[cid] = (r["created_at"], fbp)
            else:
                repeat_visitors.add(cid)
                if fbp != first[cid][1] and r["created_at"] - first[cid][0] <= 10:
                    two_ids.add(cid)
    n = len(with_id)
    biggest = max((len(v) for v in owners.values()), default=0)
    shared = sum(len(v) >= SHARED_FBP_VISITORS for v in owners.values())
    two = len(two_ids) / len(repeat_visitors) if len(repeat_visitors) >= 20 else 0.0
    parts = []
    if shape:
        parts.append(f"{shape:,} of {n:,} are not shaped like Meta's")
    if shared:
        parts.append(f"{_n(shared, 'browser ID')} shared by {SHARED_FBP_VISITORS} or more visitors (up to {biggest})")
    if future:
        parts.append(f"{future:,} say they were created in the future")
    if two > TWO_IDS_WARN:
        parts.append(f"{len(two_ids)} of {len(repeat_visitors)} store visitors ({_pct(len(two_ids), len(repeat_visitors))}) "
                     "got two different browser IDs within 10 s")
    fail = (shape >= 5 and shape / n > 0.05) or biggest >= 20
    warn = shape >= 3 or shared > 0 or (future >= 3 and future / n > 0.01) or two > TWO_IDS_WARN
    if parts:
        return result("be_fbp", _judge(fail, warn), f"Browser IDs in {EVENTS_HOURS} h: " + "; ".join(parts) + ".")
    return result("be_fbp", "ok", f"All {n:,} browser IDs of {EVENTS_HOURS} h are shaped right and none is shared "
                                  "by many visitors.")


FBC = re.compile(r"fb\.[012]\.(\d{13})\.(.+)", re.S)
FBC_MAX_AGE = 90 * DAY
STALE_WARN = 0.005                   # landing events sending an older click than their own page address names
STALE_FAIL = 0.25
LANDING_CLICK_FIX_AT = 1798075286 + 900     # Dec 23 2026: from here on landing pages send the link's click
#                                             (landing._fbc); what was sent before is not held against its page


_FBCLID = re.compile(r"[?&]fbclid=([^&#]*)")


def _click_of(url: Any) -> str:
    """The fbclid in an address ('' when none). A search, not a full parse: run thousands of times."""
    m = _FBCLID.search(str(url or ""))
    return unquote_plus(m.group(1)).strip() if m else ""


def _landing_clicks(data: Data, rows: list[dict]) -> dict[str, set]:
    """The click IDs in the page addresses each visitor was seen on, by every name the visitor has
    (store client, browser ID, the landing page's browser ID it came with)."""
    clicks: dict[str, set] = {}
    links: dict[str, set] = {}

    def note(key: Any, url: Any) -> None:
        click = _click_of(url)
        if key and click:
            clicks.setdefault(str(key), set()).add(click)

    for r in data.events:
        url = r["event"].get("event_source_url")
        note(r["client_id"], url)
        note(r["user"].get("fbp"), url)
    cids = list({str(r["client_id"]) for r in rows if r["client_id"]})
    for i in range(0, len(cids), 500):
        chunk = cids[i:i + 500]
        for s in data.rows("SELECT client_id, fbp, landing_fbp, landing_url FROM sessions "
                           f"WHERE client_id IN ({','.join('?' * len(chunk))})", tuple(chunk)):
            note(s["client_id"], s["landing_url"])
            links.setdefault(s["client_id"], set()).update(x for x in (s["fbp"], s["landing_fbp"]) if x)

    def names(r: dict) -> set:
        return {str(x) for x in (r["client_id"], r["user"].get("fbp")) if x} | links.get(r["client_id"], set())

    def known(r: dict) -> set:
        return set().union(*(clicks.get(k, set()) for k in names(r)))

    # Only the visitors whose click isn't explained yet have their older pages read.
    older = set()
    for r in rows:
        if str(r["user"]["fbc"]).split(".", 3)[-1] not in known(r):
            older |= names(r)
    older = list(older)
    for i in range(0, len(older), 500):
        chunk = older[i:i + 500]
        for s in data.rows("SELECT client_id, json_extract(payload, '$.event_source_url') AS url FROM events "
                           "WHERE pixel_id=? AND created_at>=? AND instr(payload, 'fbclid=')>0 "
                           f"AND client_id IN ({','.join('?' * len(chunk))})",
                           (data.main, data.now - SHOPPER_DAYS * DAY, *chunk)):
            note(s["client_id"], s["url"])
    for r in rows:
        r["clicks"] = known(r)
    return clicks


def be_fbc(data: Data, gate: bool = True) -> dict:
    rows = [r for r in data.events if r["user"].get("fbc")]
    if not rows:
        return blind("be_fbc", f"No event with an ad click in the last {EVENTS_HOURS} h.")
    _landing_clicks(data, rows)
    shape = changed = other = future = old = compared = stale = named = 0
    stale_visitors: set = set()
    for r in rows:
        m = FBC.fullmatch(str(r["user"]["fbc"]))
        if not m:
            shape += 1
            continue
        made, click = int(m.group(1)) / 1000, m.group(2)
        if made > r["created_at"] + FUTURE_SKEW:
            future += 1
        elif r["created_at"] - made > FBC_MAX_AGE:
            old += 1
        # A landing page's event comes straight from the page whose address names the newest click.
        # (A store page can rightly keep a newer click than an old tab's address, so not there.)
        here = _click_of(r["event"].get("event_source_url")) if r["source"] == "landing" else ""
        if here and (attribution.stand_in(here) or attribution.link_tag(here)
                     or attribution.organic_fbclid(r["event"].get("event_source_url"))):
            here = ""                               # an organic link's click rightly leaves an ad's click in place
        if here and gate and r["created_at"] < LANDING_CLICK_FIX_AT:
            continue                                # sent under the old rule (the cookie's click first)
        mine = r["clicks"] | ({here} if here else set())      # a visitor with no browser ID has only this page
        if not mine:
            continue                                # no landing address of this visitor left to compare
        compared += 1
        named += bool(here)
        if click == here or (not here and click in mine):
            continue
        low = click.lower()
        if click not in mine and any(low == c.lower() or c.startswith(click) or click.startswith(c) for c in mine):
            changed += 1                            # the same click, altered: capitals, cut off or added to
        elif here:
            stale += 1
            stale_visitors.add(r["client_id"])
        else:
            other += 1
    n = len(rows)
    parts = []
    if changed:
        parts.append(f"{changed:,} click IDs were altered on the way (capitals changed, cut short or added to)")
    if shape:
        parts.append(f"{shape:,} are not shaped like Meta's")
    older = stale >= 5 and stale / max(1, named) > STALE_WARN
    if older:
        parts.append(f"{stale:,} of {named:,} landing page events sent an older ad click than the one in the page's "
                     f"own address ({_n(len(stale_visitors), 'visitor')}), so Meta gets their previous click")
    if other >= 5 and other / max(1, compared) > 0.10:
        parts.append(f"{other:,} of {compared:,} carry a different click from the one in the visitor's page address")
    bad_time = future + old
    said = (f"{future:,} of {n:,} say they were clicked in the future (a visitor's clock is off)" if future else "")
    if old:
        said += f"{'; ' if said else ''}{old:,} are older than 90 days"
    fail = changed >= 3 or (shape >= 5 and shape / n > 0.05) or (bad_time >= 20 and bad_time / n > 0.10) \
        or (older and stale >= 20 and stale / named > STALE_FAIL)
    warn = changed >= 1 or shape >= 1 or (bad_time >= 3 and bad_time / n > 0.01) or bool(parts)
    status = _judge(fail, warn)
    if status != "ok":
        return result("be_fbc", status, f"Click IDs in {EVENTS_HOURS} h: " + "; ".join(parts + ([said] if said else []))
                      + ".")
    if not compared:
        return blind("be_fbc", f"{n:,} click IDs, but no page address left to compare them with.")
    return result("be_fbc", "ok", f"{compared - other - stale:,} of {compared:,} click IDs checked against the "
                                  "visitor's page address are letter for letter the same, none altered."
                                  + (f" {said}." if said else ""))


BOT = re.compile(r"python|curl/|node-fetch|\bnode\b|undici|go-http|headless|okhttp|axios|wget|java/|libwww|httpx|"
                 r"(?<!cu)bot\b|spider|crawl|facebookexternalhit", re.I)      # "CUBOT" is a phone maker
IN_APP = re.compile(r"FBAN/|FB_IAB|FBAV/|Instagram", re.I)                   # these leave out "Mozilla/"


def real_browser(ua: str) -> bool:
    return bool(ua) and not BOT.search(ua) and (ua.startswith(("Mozilla/", "Opera/")) or bool(IN_APP.search(ua)))


def be_ua_events(data: Data) -> dict:
    seen: dict[str, str] = {}
    for r in data.events:
        if r["source"] in ("pixel", "landing"):
            seen[r["client_id"]] = str(r["user"].get("client_user_agent") or "")
    n = len(seen)
    if not n:
        return blind("be_ua_events", f"No visitor in the last {EVENTS_HOURS} h.")
    bad = sum(not real_browser(u) for u in seen.values())
    counts: dict[str, int] = {}
    for u in seen.values():
        counts[u] = counts.get(u, 0) + 1
    top = max(counts.values())
    one = top / n if n >= 100 else 0.0
    parts = []
    if bad >= 5 and bad / n > 0.05:
        parts.append(f"{bad:,} of {n:,} visitors ({_pct(bad, n)}) are a server or a bot, not a browser")
    if one > 0.50:
        parts.append(f"one and the same browser name is on {_pct(top, n)} of {n:,} visitors")
    if parts:
        return result("be_ua_events", _judge(one > 0.80 or (bad >= 20 and bad / n > 0.30), True),
                      f"In {EVENTS_HOURS} h: " + "; ".join(parts) + ".")
    return result("be_ua_events", "ok", f"{n - bad:,} of {n:,} visitors in {EVENTS_HOURS} h are real browsers; the "
                                        f"most common one is on {_pct(top, n)}.")


def _our_hosts() -> set[str]:
    """Hosts the tracker already knows are ours, besides the store and its subdomains."""
    import watchdog
    pages = watchdog.landing_pages(meta_ads.cached_links())
    return {attribution._host(p) for p in pages} | {d.lower() for d in config.EXTRA_LANDING_DOMAINS}


def be_urls(data: Data) -> dict:
    if not data.events:
        return blind("be_urls", f"No browsing events in the last {EVENTS_HOURS} h.")
    store = attribution._host(config.STORE_URL)
    known = _our_hosts()
    never = config.PUBLIC_EVENT_HOSTS | {"localhost", "127.0.0.1", attribution._host(config.PUBLIC_URL)} - {""}
    bad: dict[str, int] = {}
    for r in data.events:
        host = attribution._host(r["event"].get("event_source_url"))
        ours = bool(host) and host not in never and not host.endswith(".railway.app") and (
            host == store or host.endswith("." + store) or host in known or attribution._own_host(host)
            or attribution.landing_host(host))
        if not ours:
            key = scrub(host, 60) or "no address"
            bad[key] = bad.get(key, 0) + 1
    n, off = len(data.events), sum(bad.values())
    if not off:
        return result("be_urls", "ok", f"All {n:,} events of {EVENTS_HOURS} h name a page on our own sites.")
    listed = ", ".join(f"{h} ({c})" for h, c in sorted(bad.items(), key=lambda kv: -kv[1])[:5])
    status = _judge(off >= 5 and off / n >= 0.05, off >= 3)
    return result("be_urls", status, f"{off:,} of {n:,} events in {EVENTS_HOURS} h name a page that isn't ours: "
                                     f"{listed}.")


def be_clock(data: Data) -> dict:
    delays = sorted(r["created_at"] - r["event"]["event_time"] for r in data.events
                    if isinstance(r["event"].get("event_time"), (int, float)))
    if not delays:
        return blind("be_clock", f"No browsing events in the last {EVENTS_HOURS} h.")
    n = len(delays)
    future = sum(d < -FUTURE_SKEW for d in delays)
    old = sum(d > meta_capi.MAX_EVENT_AGE_SECONDS for d in delays)
    typical = delays[n // 2]
    wrong = future + old
    status = _judge(wrong >= 5 and wrong / n > 0.05, (wrong >= 3 and wrong / n > 0.005) or typical > 600)
    return result("be_clock", status, f"Typical delay from the visitor's action to our server: {_span(typical)}. "
                  f"Of {n:,} events in {EVENTS_HOURS} h, {future:,} were timed in the future and {old:,} older than "
                  "7 days.")


# --- D. the machine: the queue and the speed of sales ---------------------------------------

STUCK_WARN = 30 * 60
STUCK_FAIL = 2 * 3600


def be_queue(data: Data) -> dict:
    waiting = data.rows("SELECT order_id, order_name, received_at FROM orders WHERE status IN ('pending','failed') "
                        "AND received_at<? ORDER BY received_at", (data.now - STUCK_WARN,))
    since = data.now - DAY
    total = refused = dropped = 0
    reasons: dict[str, int] = {}
    for pid in data.pixels:
        total += data.rows("SELECT COUNT(*) AS n FROM events WHERE pixel_id=? AND created_at>=? "
                           "AND status IN ('sent','failed')", (pid, since))[0]["n"]
        for r in data.rows("SELECT e.error, EXISTS (SELECT 1 FROM events s WHERE s.pixel_id=e.pixel_id AND "
                           "s.event_name=e.event_name AND s.event_id=e.event_id AND s.status='sent') AS later "
                           "FROM events e WHERE e.pixel_id=? AND e.created_at>=? AND e.status='failed'", (pid, since)):
            if r["later"]:
                continue
            if str(r["error"] or "").startswith("network:"):
                dropped += 1
                continue
            refused += 1
            key = scrub(r["error"], 90) or "no reason given"
            reasons[key] = reasons.get(key, 0) + 1
    parts = []
    longest = 0.0
    if waiting:
        longest = data.now - waiting[0]["received_at"]
        parts.append(f"{_n(len(waiting), 'order')} waiting over 30 min, the longest {_span(longest)}: "
                     f"{_some([_name_of(o) for o in waiting])}")
    if refused:
        parts.append(f"Meta refused {refused:,} of {total:,} events in 24 h: "
                     + "; ".join(f"{k} ({v})" for k, v in sorted(reasons.items(), key=lambda kv: -kv[1])[:3]))
    if dropped >= 5:
        parts.append(f"{dropped:,} events never got through because the connection failed")
    fail = longest > STUCK_FAIL or (refused >= 5 and refused / max(1, total) > 0.02)
    if parts:
        return result("be_queue", "fail" if fail else "warn", "; ".join(parts) + ".")
    return result("be_queue", "ok", f"No sale waiting and nothing refused: {total:,} events in 24 h.")


LAG_MIN_SALES = 5


def be_lag(data: Data) -> dict:
    """Shopify's order time to Meta's first yes. A sale the tracker can't tie to a browser waits on
    purpose, up to PURCHASE_GRACE_SECONDS, so only a typical wait past that (plus two looks at Shopify)
    is a sign of trouble. A resend by hand replaces the first time, so those are left out."""
    first: dict[str, tuple] = {}
    for row, o in data.sales:
        placed = tracking._parse_time(o["order"].get("created_at"))
        if placed and not o["forced"]:
            first[str(o["order_id"])] = (row["created_at"] - placed, _name_of(o))
    lags = sorted(first.values())
    if len(lags) < LAG_MIN_SALES:
        return blind("be_lag", f"Too few sales in {SALES_DAYS} days to time ({len(lags)}, needs {LAG_MIN_SALES}).")
    typical, worst = lags[len(lags) // 2][0], lags[-1]
    grace = config.PURCHASE_GRACE_SECONDS + 2 * config.POLL_INTERVAL_SECONDS
    status = _judge(typical > 1800, typical > grace or worst[0] > 3600)
    return result("be_lag", status, f"Typical {_span(typical)}, slowest {_span(worst[0])} ({worst[1]}), over "
                  f"{_n(len(lags), 'sale')} in {SALES_DAYS} days. A sale with no browsing found waits up to "
                  f"{_span(config.PURCHASE_GRACE_SECONDS)} on purpose.")


# --- D. the machine: process, jobs, database, public address, answers -----------------------

CGROUP = pathlib.Path("/sys/fs/cgroup")
MEMORY_WARN = 0.75


def memory_use() -> Optional[tuple[int, int]]:
    """(bytes in use, the container's limit) from the cgroup files; None where there are none
    (Windows) or no limit is set. File cache the system can drop at once is not counted as used."""
    for used, limit, stat, key in (("memory.current", "memory.max", "memory.stat", "inactive_file"),
                                   ("memory/memory.usage_in_bytes", "memory/memory.limit_in_bytes",
                                    "memory/memory.stat", "total_inactive_file")):
        try:
            now = int((CGROUP / used).read_text().strip())
            top = int((CGROUP / limit).read_text().strip())
        except (OSError, ValueError):
            continue
        if not 0 < top < 1 << 50:
            return None
        try:
            lines = dict(line.split()[:2] for line in (CGROUP / stat).read_text().splitlines() if line)
            now -= int(lines.get(key, 0))
        except (OSError, ValueError):
            pass
        return max(0, now), top
    return None


def be_process(now: float) -> dict:
    marks = sorted(vitals.boot_marks(), key=lambda m: m["at"])
    unplanned = sum(1 for before, m in zip(marks, marks[1:])
                    if m.get("commit") and m.get("commit") == before.get("commit") and now - m["at"] < DAY)
    mem = memory_use()
    share = mem[0] / mem[1] if mem else 0.0
    status = _judge(unplanned >= 3, unplanned >= 1 or share > MEMORY_WARN)
    said = (f"Memory: {mem[0] / 1048576:,.0f} of {mem[1] / 1048576:,.0f} MB ({_pct(*mem)})." if mem else
            "Memory can't be read on this machine.")
    said += (f" {_n(unplanned, 'restart')} without a new version in 24 h." if unplanned else
             " No restart without a new version in 24 h.")
    return result("be_process", status, said, blind=mem is None)


JOB_WORDS = {"send": "sending sales", "poll": "reading new orders", "reconcile": "double-checking orders",
             "retention": "clearing old data", "watchdog": "these checks", "backend": "reading parcels and refunds",
             "creative db": "flagging ads"}
LATE_INTERVALS = 3
LATE_FLOOR = 180                     # a 10-second job waiting on Meta is not late after 30 seconds
SALES_JOBS = ("send", "poll")


def be_jobs(now: float) -> dict:
    if not vitals.jobs:
        return blind("be_jobs", "The background jobs aren't running in this copy.")
    late, stopped = [], False
    for name, interval in vitals.jobs.items():
        since = max(vitals.last_beat(name), vitals.started_at)
        if now - since > max(LATE_INTERVALS * interval, LATE_FLOOR):
            last = vitals.last_beat(name)
            late.append(f"{JOB_WORDS.get(name, name)} (last good run "
                        f"{_span(now - last) + ' ago' if last else 'never'}, due every {_span(interval)})")
            stopped = stopped or (name in SALES_JOBS and now - since > 600)
    if late:
        return result("be_jobs", "fail" if stopped else "warn", "Late: " + "; ".join(late) + ".")
    return result("be_jobs", "ok", f"All {len(vitals.jobs)} background jobs ran on time.")


QUICK_CHECK_EVERY = 6 * 3600
QUICK_CHECK_LIMIT = 5.0
SIZE_KEY = "db_sizes"
DAYS_LEFT_FAIL = 14
DAYS_LEFT_WARN = 60
_quick: dict[str, Any] = {"db": None, "at": 0.0, "answer": None, "stale": []}


def quick_check() -> str:
    """SQLite's own check: "ok", what it found, or "" when it would take over QUICK_CHECK_LIMIT."""
    conn = _connect()
    try:
        stop = time.monotonic() + QUICK_CHECK_LIMIT
        conn.set_progress_handler(lambda: 1 if time.monotonic() > stop else 0, 1000)
        rows = [str(r[0]) for r in conn.execute("PRAGMA quick_check(5)")]
        return "ok" if rows == ["ok"] else scrub("; ".join(rows), 200)
    except sqlite3.OperationalError as e:
        if "interrupt" in str(e).lower():
            return ""
        raise
    except sqlite3.DatabaseError as e:
        return scrub(e, 200)
    finally:
        conn.close()


def _retention(now: float) -> list[str]:
    """Tables still holding rows older than the code means to keep (with a day or two of slack).
    Tables cleared only when something is added are measured from their newest row."""
    rules = (  # table, column, where, days, from newest
        ("visitor sessions", "sessions", "last_seen", "", config.SESSION_RETENTION_DAYS, False),
        ("browsing events", "events", "created_at", "WHERE order_id IS NULL", config.PIXEL_EVENT_RETENTION_DAYS, False),
        ("order events", "events", "created_at", "WHERE order_id IS NOT NULL", config.ORDER_RETENTION_DAYS, False),
        ("orders", "orders", "received_at", "", config.ORDER_RETENTION_DAYS, False),
        ("check history", "watchdog_runs", "run_at", "", 7, True),
        ("PC reports", "internal_runs", "run_at", "", 7, True),
        ("match quality history", "emq_snapshots", "taken_at", "", 90, True),
        ("quiz answers", "quiz_events", "at", "", 180, True),
    )
    conn = _connect()
    try:
        out = []
        for label, table, column, where, days, from_newest in rules:
            # The oldest row, walked in date order so it stops at the first: no scan of the whole table.
            first = conn.execute(f"SELECT {column} FROM {table} {where} ORDER BY {column} LIMIT 1").fetchone()
            low = first[0] if first else None
            high = conn.execute(f"SELECT MAX({column}) FROM {table}").fetchone()[0] if from_newest else now
            if low is not None and high - low > (days + 2) * DAY:
                out.append(f"{label} go back {round((now - low) / DAY)} days (kept for {days})")
        return out
    finally:
        conn.close()


def be_db(now: float) -> dict:
    if _quick["db"] != db.DB_PATH or now - _quick["at"] >= QUICK_CHECK_EVERY:
        _quick.update(db=db.DB_PATH, at=now, answer=quick_check(), stale=_retention(now))
    answer = _quick["answer"]
    size = sum(os.path.getsize(p) for p in (db.DB_PATH, db.DB_PATH + "-wal") if os.path.exists(p))
    main = os.path.getsize(db.DB_PATH)
    try:
        samples = [s for s in json.loads(db.kv_get(SIZE_KEY) or "[]") if now - s[0] <= 14 * DAY]
    except (ValueError, TypeError, IndexError):
        samples = []
    if not samples or now - samples[-1][0] >= 6 * 3600:
        samples.append([now, main])
        db.kv_set(SIZE_KEY, json.dumps(samples))
    days = (now - samples[0][0]) / DAY
    grows = (main - samples[0][1]) / days if days >= 1 else None
    free = shutil.disk_usage(os.path.dirname(os.path.abspath(db.DB_PATH))).free
    left = free / grows if grows and grows > 0 else None
    stale = _quick["stale"]
    said = [("The database passed its own health check." if answer == "ok" else
             "Its own health check takes too long to run here." if not answer else
             f"Its own health check found a fault: {answer}."),
            f"{size / 1048576:,.0f} MB, {free / 1048576:,.0f} MB free."]
    if grows is None:
        said.append("Growth is known after a day.")
    elif left is None:
        said.append("Not growing.")
    else:
        said.append(f"Grows {grows / 1048576:,.1f} MB a day: room for {min(left, 9999):,.0f} days.")
    said.append("Old data not cleared: " + "; ".join(stale) + "." if stale else "Old data is being cleared.")
    fail = bool(answer and answer != "ok") or (left is not None and left < DAYS_LEFT_FAIL)
    warn = bool(stale) or (left is not None and left < DAYS_LEFT_WARN)
    return result("be_db", _judge(fail, warn), " ".join(said), blind=not answer)


PRIVATE_PATHS = ("/hub", "/hub/api/watchdog", "/hub/api/internal-watchdog", "/admin/net", "/admin/backup",
                 "/report", "/mcp")
NEEDS_TOKEN = ("/hub/api/watchdog", "/hub/api/internal-watchdog", "/admin/net", "/admin/backup", "/report", "/mcp")
EXPOSURE_EVERY = 3600
EXPOSURE_RETRY = 600
PROBE_TIMEOUT = 5.0
_exposure: dict[str, Any] = {"until": 0.0, "result": None, "key": None}
_client: Optional[httpx.AsyncClient] = None


def _http() -> httpx.AsyncClient:
    global _client
    if _client is None:
        _client = httpx.AsyncClient(timeout=PROBE_TIMEOUT)
    return _client


async def _status_of(url: str) -> int:
    """The status a GET without any token gets (0: no answer). The body is never read."""
    try:
        async with _http().stream("GET", url, follow_redirects=False, timeout=PROBE_TIMEOUT) as resp:
            return resp.status_code
    except httpx.HTTPError:
        return 0


def private_base() -> str:
    domain = os.environ.get("RAILWAY_PUBLIC_DOMAIN", "")
    return config.PUBLIC_URL or (f"https://{domain}" if domain else "")


async def be_exposure(now: float) -> dict:
    hosts = sorted(config.PUBLIC_EVENT_HOSTS)
    base = private_base()
    if not base and not config.ON_RAILWAY:        # a copy on someone's PC never calls the live server
        return blind("be_exposure", "Not asked from a local copy.")
    key = (tuple(hosts), base)
    if _exposure["key"] == key and now < _exposure["until"]:
        return dict(_exposure["result"])
    public = [f"https://{h}{p}" for h in hosts for p in PRIVATE_PATHS]
    private = [f"{base}{p}" for p in NEEDS_TOKEN] if base else []
    health = [f"https://{h}/health" for h in hosts]
    got = await asyncio.gather(*(_status_of(u) for u in [*health, *public, *private]))
    up, shut, asked = got[:len(health)], got[len(health):len(health) + len(public)], got[len(health) + len(public):]
    open_public = sorted({urlsplit(u).path for u, s in zip(public, shut) if s and s not in (403, 404) and s < 500})
    open_private = sorted({urlsplit(u).path for u, s in zip(private, asked) if 200 <= s < 300})
    unsure = any(s != 200 for s in up) or any(s == 0 or s >= 500 for s in [*shut, *asked])
    if open_public or open_private:
        parts = []
        if open_public:
            parts.append(f"the public address answers private pages: {', '.join(open_public)}")
        if open_private:
            parts.append(f"private pages opened without the password: {', '.join(open_private)}")
        out = result("be_exposure", "fail", "; ".join(parts) + ".")
    elif unsure:
        out = blind("be_exposure", "Couldn't reach the addresses to ask just now.")
    else:
        out = result("be_exposure", "ok", f"{', '.join(hosts)} refused all {len(PRIVATE_PATHS)} private pages"
                     + (" and the private address refused a visitor with no password." if base else
                        "; the private address isn't set, so it wasn't asked."), blind=not base)
    _exposure.update(key=key, result=out, until=now + (EXPOSURE_RETRY if out.get("blind") else EXPOSURE_EVERY))
    return dict(out)


ERRORS_MIN = 50
ERRORS_WARN = 0.005
ERRORS_FAIL = 0.05


def be_errors(now: float) -> dict:
    counts = vitals.answers(now - DAY)
    total = {g: sum(c[:3]) for g, c in counts.items()}
    events = counts.get("events", [0, 0, 0, 0])
    n, bad = total.get("events", 0), events[vitals.SERVER]
    crashes = sum(c[vitals.CRASH] for c in counts.values())
    elsewhere = sum(c[vitals.SERVER] for g, c in counts.items() if g != "events")
    said = (f"{bad:,} server errors in {n:,} answers to event and order posts in 24 h, {elsewhere:,} on other "
            f"pages, {crashes:,} crashes.")
    if bad >= 3 and bad / max(1, n) > ERRORS_WARN:
        return result("be_errors", _judge(bad >= 5 and bad / n > ERRORS_FAIL, True), said)
    if n < ERRORS_MIN:
        return blind("be_errors", f"Too few event posts counted yet ({n:,}, needs {ERRORS_MIN}).")
    return result("be_errors", "ok", said)


# --- C. Meta's own verdict ----------------------------------------------------------------

META_EVERY = 6 * 3600
META_RETRY = 1800
MAIN_EVENTS = ("PageView", "ViewContent", "AddToCart", "InitiateCheckout", "Purchase")
_meta_cache: dict[tuple, tuple[float, dict]] = {}


async def _cached_meta(key: tuple, now: float, make) -> dict:
    hit = _meta_cache.get(key)
    if hit and now < hit[0]:
        return dict(hit[1])
    out = await make()
    if len(_meta_cache) > 8:                       # a new key each day: old days go
        _meta_cache.clear()
    _meta_cache[key] = (now + (META_RETRY if out.get("blind") else META_EVERY), out)
    return dict(out)


def yesterday(now: float) -> tuple[int, int, str]:
    """The last whole UTC day: (start, end, its name)."""
    end = int(now // DAY) * DAY
    day = dt.datetime.fromtimestamp(end - DAY, dt.timezone.utc)
    return end - DAY, end, f"{day:%b} {day.day}"


def _ours(start: int, end: int) -> dict[str, int]:
    conn = _connect()
    try:
        out = {r[0]: r[1] for r in conn.execute(
            "SELECT event_name, COUNT(*) FROM events WHERE pixel_id=? AND created_at>=? AND created_at<? "
            "AND status='sent' AND source<>'test' GROUP BY event_name", (config.META_PIXEL_ID, start, end))}
        try:        # the second store's events go to the same dataset through this server (evoria.send)
            for name, n in conn.execute(
                    "SELECT event_name, COUNT(*) FROM evoria_events WHERE created_at>=? AND created_at<? "
                    "AND status='sent' AND test=0 GROUP BY event_name", (start, end)):
                out[name] = out.get(name, 0) + n
        except sqlite3.OperationalError:
            pass                                    # a database from before that table
        return out
    finally:
        conn.close()


def meta_counts(rows: list, start: int, end: int) -> dict[str, int]:
    """Meta's stats answer (hourly buckets of {value, count}) added up per event name, window only."""
    out: dict[str, int] = {}
    for bucket in rows:
        if not isinstance(bucket, dict):
            continue
        items = bucket.get("data") if isinstance(bucket.get("data"), list) else [bucket]
        try:
            at = dt.datetime.fromisoformat(str(bucket.get("start_time")).replace("Z", "+00:00")).timestamp()
        except ValueError:
            at = None
        if at is not None and not start <= at < end:
            continue
        for item in items:
            name = item.get("value") or item.get("event")
            try:
                count = int(item.get("count"))
            except (TypeError, ValueError):
                continue
            if name:
                out[str(name)] = out.get(str(name), 0) + count
    return out


def _refused_for_permission(e: meta_ads.MetaReadError) -> bool:
    """Meta saying this token may not read that: not a rate limit, a bad request or a dead line."""
    code = e.code
    return code in (3, 10) or (isinstance(code, int) and 200 <= code < 300) or "permission" in str(e).lower()


def _no_token(e: Exception) -> str:
    """Meta's error text for the page: never a token, whole or in part."""
    text = str(e)
    for token in (config.META_ACCESS_TOKEN, config.META_ADS_TOKEN):
        if token:
            text = text.replace(token, "[token]")
    return scrub(re.sub(r"EAA[A-Za-z0-9]{6,}", "[token]", text), 90)


async def _pixel_stats(params: dict) -> tuple[list, str]:
    """GET /{pixel}/stats with the events token and, refused for permission, again with the token ad
    spend is read with (META_ADS_TOKEN). Returns (rows, "") or ([], why neither could read)."""
    path = f"{config.META_PIXEL_ID}/stats"
    try:
        return await meta_ads._paged(path, params, config.META_ACCESS_TOKEN), ""
    except meta_ads.MetaReadError as first:
        other = meta_ads.ads_token()
        if not _refused_for_permission(first):
            return [], _no_token(first)
        if other == config.META_ACCESS_TOKEN:
            return [], f"{_no_token(first)} Tried META_ACCESS_TOKEN only: there is no separate META_ADS_TOKEN."
        try:
            return await meta_ads._paged(path, params, other), ""
        except meta_ads.MetaReadError as second:
            return [], (f"tried both tokens. META_ACCESS_TOKEN: {_no_token(first)}; "
                        f"META_ADS_TOKEN: {_no_token(second)}")


async def be_meta_counts(now: float) -> dict:
    """Our accepted count per event for yesterday against Meta's count of server events for the pixel
    (GET /{pixel}/stats, aggregation=event, event_source=SERVER_ONLY; Meta keeps 7 days)."""
    if config.META_TEST_EVENT_CODE:
        return blind("be_meta_counts", "Test mode: Meta doesn't count test events.")
    start, end, label = yesterday(now)

    async def make() -> dict:
        ours = await asyncio.to_thread(_ours, start, end)
        if not ours:
            return blind("be_meta_counts", f"Nothing sent on {label} (UTC) to compare.")
        rows, why = await _pixel_stats({"aggregation": "event", "event_source": "SERVER_ONLY",
                                        "start_time": start, "end_time": end})
        if why:
            return blind("be_meta_counts", f"Couldn't read Meta's numbers: {why}")
        theirs = meta_counts(rows, start, end)
        if not theirs:
            return blind("be_meta_counts", f"Meta returned no numbers for {label}.")
        # Only events Meta is SHORT of are a fault. More than we sent means another sender also posts
        # to this dataset (a second store's checkout, Shopify's own channel): said, never held against us.
        bad, extra, fail = [], [], False
        for name, n in sorted(ours.items(), key=lambda kv: -kv[1]):
            got = theirs.get(name, 0)
            short = n - got
            if short >= 3 and short / n > 0.10:
                bad.append(f"{name}: we sent {n:,}, Meta counted {got:,}")
                fail = fail or (short >= 5 and short / n > 0.30)
            elif -short >= 3 and -short / n > 0.10:
                extra.append(f"{name} {-short:,}")
        more = (f" Meta also counted more than we sent ({', '.join(extra[:4])}): another sender posts to this "
                "dataset too.") if extra else ""
        if bad:
            return result("be_meta_counts", "fail" if fail else "warn",
                          f"On {label} (UTC): " + "; ".join(bad[:5]) + "." + more)
        return result("be_meta_counts", "ok", f"On {label} (UTC) Meta counted every kind of event we sent "
                      f"({sum(ours.values()):,} sent), none short by over 10%." + more)

    return await _cached_meta(("counts", db.DB_PATH, start), now, make)


META_VIEW_FIELDS = ("web{event_name,event_match_quality{diagnostics{name,description,percentage}},"
                    "dedupe_key_feedback{dedupe_key,server_events_with_dedupe_key{percentage}},"
                    "data_freshness{upload_frequency}}")


async def be_meta_view(now: float) -> dict:
    """Meta's Dataset Quality API on each main event: how many it can de-duplicate by event ID, how
    fresh the data arrives, and every diagnostic it lists, in its own words."""

    async def make() -> dict:
        try:
            data = await meta_ads._get("dataset_quality", {"dataset_id": config.META_PIXEL_ID,
                                                           "fields": META_VIEW_FIELDS}, config.META_ACCESS_TOKEN)
        except meta_ads.MetaReadError as e:
            return blind("be_meta_view", f"Couldn't read Meta's quality report: {scrub(e, 120)}")
        rows = {str(r.get("event_name")): r for r in data.get("web") or [] if isinstance(r, dict)}
        rows = {name: rows[name] for name in MAIN_EVENTS if name in rows}
        if not rows:
            return blind("be_meta_view", "Meta has no quality report for the main events yet.")
        said, issues = [], []
        for name, r in rows.items():
            bits = []
            for k in r.get("dedupe_key_feedback") or []:
                pct = _d(_d(k).get("server_events_with_dedupe_key")).get("percentage")
                if _d(k).get("dedupe_key") == "event_id" and isinstance(pct, (int, float)):
                    bits.append(f"{round(pct)}% can be de-duplicated")
            fresh = _d(r.get("data_freshness")).get("upload_frequency")
            if fresh:
                bits.append("arrives " + {"real_time": "live", "hourly": "hourly", "daily": "once a day"}.get(
                    str(fresh), scrub(fresh, 30).replace("_", " ")))
            if bits:
                said.append(f"{name}: " + ", ".join(bits))
            for d in _d(r.get("event_match_quality")).get("diagnostics") or []:
                d = _d(d)
                if d.get("name"):
                    pct = d.get("percentage")
                    share = f" ({round(pct)}% of {name})" if isinstance(pct, (int, float)) else f" ({name})"
                    issues.append(f"Meta says{share}: {scrub(d['name'], 120)}")
        issues = list(dict.fromkeys(issues))
        if issues:
            more = f" And {len(issues) - 4} more." if len(issues) > 4 else ""
            return result("be_meta_view", "warn", ". ".join(issues[:4]) + "." + more + " " + "; ".join(said) + ".")
        return result("be_meta_view", "ok", "Meta lists no problem. " + "; ".join(said) + ".")

    return await _cached_meta(("view", db.DB_PATH, config.META_PIXEL_ID), now, make)


# Dec 30 2026 (Marwan: "just to protect us"): Meta put uro.getcoresupps.com in a health category and will block
# its data. The store (getcoresupps.com) sends every sale; if Meta ever lists it, every campaign loses its
# purchases, so that is a fail the 15-minute alarm picks up. Any other blocked or restricted site is a warning.
# Read from Meta's own diagnostics on Core Club (the list Events Manager shows under Diagnostics).
STORE_HOSTS = {"getcoresupps.com", "www.getcoresupps.com"}
KNOWN_BLOCKED = {"uro.getcoresupps.com", "loadvadv4gags.pages.dev"}      # listed on Dec 30 2026
_HOST_RE = re.compile(r"\b((?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+(?:com|dev|app|net|org|io|co|shop|store|ca))\b")
_BLOCK_WORDS = ("block", "restrict", "enforcement", "core setup", "category", "health", "medical")


def blocking_items(checks: list) -> list[dict]:
    """Meta's diagnostics that are about blocking or restricting a website's data, each with the sites it names."""
    out = []
    for c in checks or []:
        c = _d(c)
        text = " ".join(str(c.get(k) or "") for k in ("key", "title", "description", "user_message", "result"))
        low = text.lower()
        if str(c.get("result") or "").lower() in ("passed", "pass", "ok"):
            continue
        if not any(w in low for w in _BLOCK_WORDS):
            continue
        hosts = sorted({h for h in _HOST_RE.findall(low) if not h.endswith(("facebook.com", "meta.com", "fb.com"))})
        out.append({"title": scrub(c.get("title") or c.get("key") or "", 120), "hosts": hosts})
    return out


async def be_meta_blocking(now: float) -> dict:
    async def make() -> dict:
        try:
            data = await meta_ads._get(f"{config.META_PIXEL_ID}/da_checks",
                                       {"fields": "key,title,description,result,user_message"},
                                       meta_ads.ads_token() or config.META_ACCESS_TOKEN)
        except meta_ads.MetaReadError as e:
            return blind("be_meta_blocking", f"Couldn't read Meta's diagnostics: {scrub(e, 120)}")
        rows = data.get("data") or []
        items = blocking_items(rows)
        if not items:
            # Meta knows uro.getcoresupps.com is blocked (Dec 30): a list that doesn't say so can't be trusted.
            keys = ", ".join(scrub(_d(r).get("key") or _d(r).get("title") or "?", 60) for r in rows[:12]) or "none"
            return blind("be_meta_blocking", f"Meta's diagnostics list ({len(rows)}: {keys}) doesn't show the blocked "
                                             f"sites Events Manager shows, so this can't judge yet.")
        hosts = sorted({h for i in items for h in i["hosts"]})
        store = [h for h in hosts if h in STORE_HOSTS]
        new = [h for h in hosts if h not in KNOWN_BLOCKED and h not in STORE_HOSTS]
        said = "; ".join(i["title"] for i in items[:3])
        if store:
            return result("be_meta_blocking", "fail",
                          f"Meta lists the STORE ({', '.join(store)}) as blocked or restricted: every sale it sends "
                          f"may stop reaching Meta. Meta says: {said}.")
        if new:
            return result("be_meta_blocking", "warn",
                          f"Meta lists a new site as blocked or restricted: {', '.join(new)} (already known: "
                          f"{', '.join(sorted(KNOWN_BLOCKED))}). The store is not listed. Meta says: {said}.")
        return result("be_meta_blocking", "warn",
                      f"Meta blocks or restricts {', '.join(hosts) or 'some sites'} (known since Dec 30; no sales come "
                      f"from them). The store is not listed. Meta says: {said}.")

    return await _cached_meta(("blocking", db.DB_PATH, config.META_PIXEL_ID), now, make)


# --- what can't be judged -------------------------------------------------------------------

BLIND_KEY = "blind_since"
BLIND_WARN = 72 * 3600


def be_blind(now: float, checks: list[dict]) -> dict:
    """Every check, tracking and back end, that can't judge right now, and for how long in a row."""
    try:
        since = json.loads(db.kv_get(BLIND_KEY) or "{}")
        since = since if isinstance(since, dict) else {}
    except ValueError:
        since = {}
    now_blind = {c["id"]: c["name"] for c in checks if c.get("blind")}
    since = {cid: since.get(cid) or now for cid in now_blind}
    db.kv_set(BLIND_KEY, json.dumps(since))
    if not now_blind:
        return result("be_blind", "ok", "Every check could judge.")
    long = [f"{now_blind[c]} ({_span(now - at)})" for c, at in since.items() if now - at >= BLIND_WARN]
    if long:
        return result("be_blind", "warn", f"Blind for 3 days or more: {', '.join(long)}. "
                                          f"{_n(len(now_blind), 'check')} can't judge right now.")
    return result("be_blind", "ok", f"{_n(len(now_blind), 'check')} can't judge yet: "
                                    f"{', '.join(now_blind.values())}.")


# --- one run --------------------------------------------------------------------------------

DATA_CHECKS = ("be_value", "be_ip", "be_ua", "be_hash", "be_time", "be_once", "be_right_person", "be_event_id",
               "be_fbp", "be_fbc", "be_ua_events", "be_urls", "be_clock", "be_queue", "be_lag")


def data_checks(now: float, gate: bool = True) -> list[dict]:
    """The checks that read stored rows, off the event loop. `gate` False also judges data from before
    the Dec 23 address fix (to prove the address check fires on it)."""
    try:
        conn = _connect()
    except Exception as e:
        return [crashed(cid, e) for cid in DATA_CHECKS]
    out = []
    try:
        data = Data(now, conn)
        for cid in DATA_CHECKS:
            try:
                fn = globals()[cid]
                out.append(fn(data, gate) if cid in ("be_ip", "be_fbc") else fn(data))
            except Exception as e:
                out.append(crashed(cid, e))
    finally:
        conn.close()
    return out


async def _one(cid: str, fn, *args) -> dict:
    try:
        got = fn(*args)
        return await got if asyncio.iscoroutine(got) else got
    except Exception as e:
        return crashed(cid, e)


async def run(now: Optional[float] = None, gate: bool = True, tracking_checks: tuple = ()) -> list[dict]:
    """Every back-end check, in the order the page shows them. One that crashes says so and stops no
    other. `tracking_checks` are this run's other checks, for be_blind."""
    now = time.time() if now is None else now
    found = {c["id"]: c for c in await asyncio.to_thread(data_checks, now, gate)}
    for cid, fn in (("be_meta_counts", be_meta_counts), ("be_meta_view", be_meta_view),
                    ("be_meta_blocking", be_meta_blocking),
                    ("be_process", be_process), ("be_jobs", be_jobs), ("be_exposure", be_exposure),
                    ("be_errors", be_errors)):
        found[cid] = await _one(cid, fn, now)
    try:
        found["be_db"] = await asyncio.to_thread(be_db, now)
    except Exception as e:
        found["be_db"] = crashed("be_db", e)
    out = [found[cid] for cid in NAMES if cid in found]
    out.append(await _one("be_blind", be_blind, now, [*tracking_checks, *out]))
    return out
