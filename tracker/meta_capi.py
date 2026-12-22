"""
Meta Conversions API: normalise + hash customer data to Meta's spec and send
events. Every send is recorded in the events table with Meta's fbtrace_id.
"""
import asyncio
import hashlib
import json
import logging
import re
import time
import unicodedata
from typing import Any, Iterable, Optional

import httpx
import phonenumbers

import attribution
import config
import db

log = logging.getLogger("tracker.meta")

GRAPH_URL = "https://graph.facebook.com"
MAX_EVENT_AGE_SECONDS = 7 * 24 * 3600          # Meta rejects older website events


# --- normalisation (https://developers.facebook.com/docs/marketing-api/conversions-api/parameters/customer-information-parameters)
# Meta hashes the UTF-8 text, so accented letters are kept (José -> "josé"),
# and only whitespace, punctuation and digits are removed, like Meta's own SDKs.

def _sha(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def norm_email(v: Optional[str]) -> str:
    v = (v or "").strip().lower()
    return v if "@" in v else ""


def norm_phone(v: Optional[str], country: Optional[str] = "") -> str:
    """E.164 digits without the plus (Meta's format). The buyer's country
    resolves national numbers; trunk prefixes like the UK's leading 0 are
    dropped, which a plain digit-strip would get wrong."""
    raw = (v or "").strip()
    if not raw:
        return ""
    region = (country or "").upper() or None
    try:
        parsed = phonenumbers.parse(raw, region)
        if phonenumbers.is_possible_number(parsed):
            return phonenumbers.format_number(parsed, phonenumbers.PhoneNumberFormat.E164).lstrip("+")
    except phonenumbers.NumberParseException:
        pass
    # No usable country: only an explicit international number can be trusted.
    digits = re.sub(r"\D", "", raw)
    if raw.startswith("+") and len(digits) >= 8:
        return digits
    return ""


def norm_name(v: Optional[str]) -> str:
    v = unicodedata.normalize("NFC", (v or "").strip().lower())
    return re.sub(r"[\W\d_]", "", v)


def norm_city(v: Optional[str]) -> str:
    v = unicodedata.normalize("NFC", (v or "").strip().lower())
    return re.sub(r"[\W\d_]", "", v)


def norm_state(v: Optional[str]) -> str:
    return re.sub(r"[^a-z]", "", (v or "").lower())


def norm_zip(v: Optional[str], country: Optional[str] = "") -> str:
    z = re.sub(r"[\s\-]", "", (v or "").lower())
    if (country or "").upper() == "US":
        z = z[:5]
    return z


def norm_country(v: Optional[str]) -> str:
    v = (v or "").strip().lower()
    return v if len(v) == 2 else ""


def _hashed(values: Iterable[str]) -> list[str]:
    out = []
    for v in values:
        if v and v not in out:
            out.append(v)
    return [_sha(v) for v in out]


# --- the first time we saw an ad click (Dec 15 2026) -------------------------------------------
# Meta's fbc is fb.1.<ms the fbclid was first seen>.<fbclid>. A buyer lands on one of our landing pages
# first and the store stamps the same fbclid again when they click through, so store events and the
# Purchase reached Meta with a click time seconds or minutes late. The landing page's own events
# (/lp) remember the earliest time each click was seen; every user_data we build sends that time
# when it is earlier than the one on the fbc. Only the time in what Meta is sent changes: sessions.fbc,
# orders.attribution and the winner logic keep the fbc they decided.
FIRST_CLICK_KEY = "click_first:"
FIRST_CLICK_MAX_AGE = 90 * 86400               # an fbc cookie lives 90 days
FIRST_CLICK_SKEW = 60                          # a landing time this far ahead of us is a bad clock


def note_first_click(fbc: Any, now: Optional[float] = None) -> bool:
    """Remember when a landing page first saw this fbc's click, never later than what is on record.
    Stand-ins, the Facebook browser's link tags and organic clicks are not remembered. Never raises."""
    try:
        now = time.time() if now is None else now
        fbc = attribution.real_fbc(fbc)
        click, at = attribution.fbc_fbclid(fbc), attribution.click_time(fbc)
        if not click or at is None or attribution.organic_click(click):
            return False
        if at > now + FIRST_CLICK_SKEW or at < now - FIRST_CLICK_MAX_AGE:
            return False
        ms = int(at * 1000)
        key = FIRST_CLICK_KEY + attribution.click_key(click)
        try:
            known = int(db.kv_get(key) or 0)
        except ValueError:
            known = 0
        if known and known <= ms:
            return False
        db.kv_set(key, str(ms))
        return True
    except Exception:
        log.exception("could not remember the first time a click was seen")
        return False


def first_seen_fbc(fbc: str) -> str:
    """The fbc with its time replaced by the earliest time a landing page saw the same click, only when
    that is earlier. The fbclid never changes and the time never moves later; any failure sends the fbc as it is."""
    try:
        click = attribution.fbc_fbclid(fbc)
        at = attribution.click_time(fbc)
        if not click or at is None:
            return fbc
        known = int(db.kv_get(FIRST_CLICK_KEY + attribution.click_key(click)) or 0)
        if known <= 0 or known >= int(at * 1000):
            return fbc
        head = fbc.split(".", 3)
        return f"{head[0]}.{head[1]}.{known}.{click}"
    except Exception:
        return fbc


# --- the click a landing page saw, by its browser id (Dec 22 2026) -----------------------------
# A store visit can arrive without its click (the link held Facebook's tag) while the landing page saw
# it. The page's store link carries its browser id (core_fbp), which finds the click again.
LANDING_CLICK_KEY = "lpclick:"                 # meta_kv: lpclick:<the page's _fbp> = {"fbc", "at"}


def note_landing_click(fbp: Any, fbc: Any, now: Optional[float] = None) -> None:
    """Remember the newest ad click a landing page saw for this browser, stamped with the first time it
    was seen. Link tags, stand-ins and organic clicks are not remembered. Never raises."""
    try:
        now = time.time() if now is None else now
        fbp, fbc = str(fbp or ""), str(fbc or "")
        if not attribution.LANDING_FBP.fullmatch(fbp) or not attribution.real_ad_click(fbc):
            return
        at = attribution.click_time(fbc)
        if at is None or at > now + FIRST_CLICK_SKEW or at < now - FIRST_CLICK_MAX_AGE:
            return
        known = landing_click(fbp, now)
        if not known or at >= (attribution.click_time(known) or 0):
            db.kv_set(LANDING_CLICK_KEY + fbp, json.dumps({"fbc": fbc, "at": at}))
    except Exception:
        log.exception("could not remember a landing page's click")


def landing_click(fbp: Any, now: Optional[float] = None) -> str:
    """The fbc a landing page recorded for this browser id, or '' (none, or older than a click cookie lives)."""
    now = time.time() if now is None else now
    try:
        rec = json.loads(db.kv_get(LANDING_CLICK_KEY + str(fbp or "")) or "{}")
        if float(rec.get("at") or 0) < now - FIRST_CLICK_MAX_AGE:
            return ""
        return first_seen_fbc(attribution.real_fbc(rec.get("fbc")))
    except Exception:
        return ""


def build_user_data(*, emails: Iterable[str] = (), phones: Iterable[str] = (),
                    first_name: str = "", last_name: str = "", city: str = "",
                    state: str = "", zip_code: str = "", country: str = "",
                    external_ids: Iterable[str] = (), ip: str = "", user_agent: str = "",
                    fbp: str = "", fbc: str = "", first_seen: bool = True) -> dict:
    """Return Meta user_data with PII normalised and hashed, identifiers raw. The fbc carries the earliest
    time a landing page saw its click (first_seen_fbc); Evoria, a separate store, passes first_seen=False."""
    ud: dict[str, Any] = {}
    em = _hashed(norm_email(e) for e in emails)
    ph = _hashed(norm_phone(p, country) for p in phones)
    if em: ud["em"] = em
    if ph: ud["ph"] = ph
    for key, raw in (("fn", norm_name(first_name)), ("ln", norm_name(last_name)),
                     ("ct", norm_city(city)), ("st", norm_state(state)),
                     ("zp", norm_zip(zip_code, country)), ("country", norm_country(country))):
        if raw:
            ud[key] = [_sha(raw)]
    xid = _hashed(str(x).strip() for x in external_ids if x)
    if xid: ud["external_id"] = xid
    if ip: ud["client_ip_address"] = ip
    if user_agent: ud["client_user_agent"] = user_agent
    if fbp: ud["fbp"] = fbp
    fbc = attribution.real_fbc(fbc)                # never a cookie built from ?fbclid=fbclid
    if fbc: ud["fbc"] = first_seen_fbc(fbc) if first_seen else fbc
    return ud


# --- sending ----------------------------------------------------------------

class MetaError(Exception):
    def __init__(self, message: str, retryable: bool):
        super().__init__(message)
        self.retryable = retryable


_client: Optional[httpx.AsyncClient] = None


def _http() -> httpx.AsyncClient:
    global _client
    if _client is None:
        _client = httpx.AsyncClient(timeout=20.0)
    return _client


def set_http_client(client: httpx.AsyncClient) -> None:
    """Tests inject a mock transport here."""
    global _client
    _client = client


def primary_pixel() -> dict:
    return {"pixel_id": config.META_PIXEL_ID, "token": config.META_ACCESS_TOKEN,
            "test_event_code": config.META_TEST_EVENT_CODE}


def destinations() -> list[dict]:
    """Every dataset an event goes to: Core Club first, then any backups."""
    return [primary_pixel(), *config.EXTRA_PIXELS]


async def _post(events: list[dict], test_event_code: str = "", pixel: Optional[dict] = None) -> dict:
    pixel = pixel or primary_pixel()
    url = f"{GRAPH_URL}/{config.META_API_VERSION}/{pixel['pixel_id']}/events"
    body: dict[str, Any] = {"data": events, "access_token": pixel["token"]}
    code = test_event_code or pixel.get("test_event_code") or ""
    if code:
        body["test_event_code"] = code
    try:
        resp = await _http().post(url, json=body)
    except httpx.HTTPError as e:
        raise MetaError(f"network: {type(e).__name__}: {e}", retryable=True)
    try:
        data = resp.json()
    except ValueError:
        data = {"raw": resp.text[:500]}
    if resp.status_code >= 500 or resp.status_code == 429:
        raise MetaError(f"HTTP {resp.status_code}: {data}", retryable=True)
    if resp.status_code >= 400:
        err = data.get("error", {}) if isinstance(data, dict) else {}
        # Code 1/2 and "is_transient" are Meta's temporary failures.
        transient = bool(err.get("is_transient")) or err.get("code") in (1, 2, 4, 17, 341)
        msg = err.get("error_user_msg") or err.get("message") or str(data)
        raise MetaError(f"HTTP {resp.status_code}: {msg}", retryable=transient)
    if not isinstance(data, dict):
        raise MetaError(f"unexpected response: {str(data)[:300]}", retryable=False)
    return data


def _record(event: dict, source: str, status: str, order_id: str, pixel_id: str,
            client_id: str = "", **kw) -> None:
    """Bookkeeping must never turn an accepted send into a retry storm."""
    try:
        db.record_event(event["event_name"], event["event_id"], source, status, event,
                        order_id=order_id, pixel_id=pixel_id, client_id=client_id, **kw)
    except Exception:
        log.exception("could not record %s %s (%s)", event["event_name"], event["event_id"], status)


async def send_event(event: dict, *, source: str, order_id: str = "",
                     test_event_code: str = "", attempts: int = 3,
                     pixel: Optional[dict] = None, client_id: str = "", recorder: Any = None) -> str:
    """Send one event to one dataset (Core Club unless `pixel` says otherwise),
    retrying transient errors. Returns fbtrace_id. Raises MetaError when it
    ultimately fails; the failure is recorded (by `recorder` when given: Evoria
    keeps its own record, so Core's never sees its events)."""
    pixel = pixel or primary_pixel()
    record = recorder or _record
    name, eid = event["event_name"], event["event_id"]
    delay = 2.0
    last: Optional[MetaError] = None
    for i in range(attempts):
        try:
            data = await _post([event], test_event_code, pixel)
            trace = str(data.get("fbtrace_id", ""))
            try:
                received = int(data.get("events_received", 0))
            except (TypeError, ValueError):
                received = 0
            if received < 1:
                raise MetaError(f"Meta accepted 0 events: {data}", retryable=False)
            record(event, source, "sent", order_id, pixel["pixel_id"], client_id, fbtrace_id=trace)
            return trace
        except MetaError as e:
            last = e
            if not e.retryable or i == attempts - 1:
                break
            await asyncio.sleep(delay)
            delay *= 3
    assert last is not None
    record(event, source, "failed", order_id, pixel["pixel_id"], client_id, error=str(last)[:1000])
    log.warning("Meta %s %s failed for pixel %s: %s", name, eid, pixel["pixel_id"], last)
    raise last
