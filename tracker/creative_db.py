"""
The Creative DB: every ad that earned a breakdown, the breakdown in plain words, and the
iterations tried on it. Built from Marwan's spec (Desktop/spermfuel-plus/creative-database).

An ad earns a row when, over its whole life on the main ad account (QC1), it crosses any rule:

  spend         lifetime spend over $100, whatever the ROAS
  sales         3 or more store sales (the tracker's own per-ad sales, never an assist)
  ctr           link CTR over 9%, with at least 1,000 impressions (so a 1-click ad doesn't flag)

Numbers are not part of a breakdown. They are worked out by the scan (Meta, read-only, and the
tracker's own sales) and the last good set is kept in the database, so a restart or a deploy never
reads Meta again. Only the scan reads Meta, at most every 6 hours and never while Meta has the ad
account slowed down; the tab and the API only show the last saved numbers, "as of" their time.

scan() runs in the worker loop. A newly flagged ad gets one ping through worker.alert, never a
second. A later rule an ad crosses is added to its reasons without a ping. The first scan flags
every ad that ever crossed a rule and pings for none of them (the backfill).

Nothing here writes to Meta: no budget, status or ad edits.
"""
import datetime as dt
import json
import logging
import re
import time
from typing import Any, Optional

import config
import db
import meta_ads
import worker

log = logging.getLogger("tracker.creative_db")

# The fixed lists. A field may be empty; when it is not, it is one of these.
ANGLES = ["shame", "not feeling like a man", "marriage", "the reveal", "tested man", "IVF"]
AVATARS = ["low count", "IVF couple"]
FORMATS = ["UGC talking", "walking UGC", "stitch/react", "VSL", "voiceover + B-roll", "text-on-screen",
           "static", "native"]
OPENINGS = ["podcast clip", "man in car", "whiteboard", "meme", "native text", "other"]
STATUSES = ["to break down", "broken down", "iterating", "retired"]
ITERATION_TYPES = ["new hook", "new body", "different podcast clip", "format swap", "combine two winners", "native"]
LISTS = {"angle": ANGLES, "avatar": AVATARS, "format": FORMATS, "opening": OPENINGS, "status": STATUSES}
FREE_TEXT = {"hook": 2000, "notes": 4000}
NEEDS = "to break down"

# The rules.
SPEND_OVER = 100.0
SALES_AT_LEAST = 3
CTR_OVER = 9.0
CTR_MIN_IMPRESSIONS = 1000
NUMBERS_TTL = meta_ads.LIFETIME_TTL                 # Meta's lifetime numbers are read at most every 6 hours
BACKFILL_KEY = "creative_db:backfilled_at"
SNAPSHOT_KEY = "creative_db:snapshot"
CREATIVES_KEY = "creative_db:creatives_at"
CREATIVES_EVERY = 86400                             # every row's picture is looked at again once a day
CREATIVES_PER_CALL = 50
STATUS_ORDER = {s: i for i, s in enumerate(STATUSES)}

_cache: dict[str, Any] = {"data": None}
_scanning = False


# --- validation ----------------------------------------------------------------------------

def clean_fields(body: Any) -> tuple[dict, str]:
    """The breakdown fields of a request, checked against the fixed lists: (fields, error).
    An empty value clears a field (a status cannot be empty). Unknown keys are an error."""
    if not isinstance(body, dict):
        return {}, "Send a JSON object."
    out: dict[str, str] = {}
    for k, v in body.items():
        if k in LISTS:
            v = "" if v is None else str(v).strip()
            if k == "status" and not v:
                return {}, "A status can't be empty."
            if v and v not in LISTS[k]:
                return {}, f"'{v}' is not a {k}. Pick one of: {', '.join(LISTS[k])}."
            out[k] = v
        elif k in FREE_TEXT:
            v = "" if v is None else str(v).strip()
            if len(v) > FREE_TEXT[k]:
                return {}, f"The {k} is too long (the limit is {FREE_TEXT[k]} characters)."
            out[k] = v
        else:
            return {}, f"'{k}' is not a field of a breakdown."
    return out, ""


def clean_iteration(body: Any, partial: bool = False) -> tuple[dict, str]:
    """An iteration's fields: type (one of the 6), name, notes, child_ad_id (the ad it became in Meta)."""
    if not isinstance(body, dict):
        return {}, "Send a JSON object."
    out: dict[str, Any] = {}
    for k, v in body.items():
        if k == "type":
            v = "" if v is None else str(v).strip()
            if v not in ITERATION_TYPES:
                return {}, f"'{v}' is not an iteration type. Pick one of: {', '.join(ITERATION_TYPES)}."
            out[k] = v
        elif k in ("name", "notes"):
            v = "" if v is None else str(v).strip()
            if len(v) > (300 if k == "name" else 4000):
                return {}, f"The {k} is too long."
            out[k] = v
        elif k == "child_ad_id":
            v = "" if v is None else str(v).strip()
            if v and not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", v):
                return {}, "That isn't an ad id (Meta's are digits)."
            out[k] = v or None
        else:
            return {}, f"'{k}' is not a field of an iteration."
    if not partial and not out.get("type"):
        return {}, "An iteration needs a type."
    return out, ""


# --- the rules -----------------------------------------------------------------------------

def _day() -> str:
    return dt.datetime.now(config.store_tz()).date().isoformat()


def fired(m: dict) -> list[dict]:
    """The rules one ad's lifetime numbers cross: [{key, label, detail}]."""
    out = []
    spend = m.get("spend") or 0.0
    if spend > SPEND_OVER:
        out.append({"key": "spend", "label": "$100+ spend", "detail": f"${spend:,.2f} spent"})
    sales = m.get("sales_seen")                 # what the tracker saw, even for an ad that began before its record
    if sales is not None and sales >= SALES_AT_LEAST:
        out.append({"key": "sales", "label": "3+ sales", "detail": f"{sales} sales"})
    ctr = m.get("ctr")
    if ctr is not None and ctr > CTR_OVER and (m.get("impressions") or 0) >= CTR_MIN_IMPRESSIONS:
        out.append({"key": "ctr", "label": "CTR over 9%", "detail": f"CTR {ctr:.1f}%"})
    return out


def why_text(why: list[dict]) -> str:
    return ", ".join(w.get("detail") or w.get("label") or "" for w in why)


# --- the numbers ---------------------------------------------------------------------------

def _pct(a: float, b: float) -> Optional[float]:
    return round(100.0 * a / b, 2) if b else None


async def _sales(rows: list[dict]) -> tuple[dict[str, dict], str]:
    """Store sales and revenue per ad id, lifetime: the same attribution the Creatives tab uses
    (the tracker's stored credit; Meta's pick only for a sale with no real click, 15 Dec 2026, so a sale
    stays on the ad clicked; cancelled sales counted as there). An assist is never a sale. Orders come
    from the tracker's own record."""
    import hub                                  # late import: hub loads this module on use
    try:
        orders = [r["order_json"] for r in db.orders_since(0.0, ("sent", "skipped", "pending", "failed"))]
        facts = hub.with_cancelled(hub._facts(orders, 0.0, time.time() + 86400))
        try:
            facts = await hub.with_meta_picks(facts)
        except Exception:                       # Meta's picks are a refinement; the store's own click stands
            log.warning("creative db: Meta's picks unavailable", exc_info=True)
        built = hub.build_creatives(facts, rows, "adset", {}, None, every_ad=True)
    except Exception as e:
        log.exception("creative db: sales could not be built")
        return {}, f"Store sales couldn't be read ({type(e).__name__})."
    out: dict[str, dict] = {}
    for camp in built.get("campaigns") or []:
        for group in camp.get("groups") or []:
            for ad in group.get("ads") or []:
                if ad.get("ad_id"):
                    s = out.setdefault(str(ad["ad_id"]), {"sales": 0, "revenue": 0.0})
                    s["sales"] += int(ad.get("store_sales") or 0)
                    s["revenue"] += float(ad.get("store_revenue") or 0)
    return out, ""


def _sales_since() -> Optional[str]:
    """The day the tracker's own record of sales starts: spend reaches back further than sales do."""
    first = (db.query("SELECT MIN(received_at) AS t FROM orders") or [{}])[0].get("t")
    return dt.datetime.fromtimestamp(first, config.store_tz()).date().isoformat() if first else None


def snapshot() -> dict:
    """The last good set of numbers: {"ads", "at", "read_at", "sales_since", "error"}. From memory or the
    database; never asks Meta or Shopify. Empty ("at": 0) until the first scan has run."""
    if _cache["data"] is None:
        try:
            saved = json.loads(db.kv_get(SNAPSHOT_KEY) or "null")
        except ValueError:
            saved = None
        _cache["data"] = saved if isinstance(saved, dict) and isinstance(saved.get("ads"), dict) else {
            "ads": {}, "at": 0.0, "read_at": 0.0, "sales_since": None, "error": ""}
    return _cache["data"]


async def refresh() -> dict:
    """Read Meta (lifetime, kept 6 hours) and the tracker's own sales, save the result as the snapshot.
    Only the scan calls this. A failed read leaves the last snapshot as it was and says why."""
    rows, err = await meta_ads.lifetime_ads(config.MAIN_AD_ACCOUNT_ID)
    if not rows:
        return {**snapshot(), "error": err or "Meta returned no ads.", "failed": True}
    sales, serr = await _sales(rows)
    since = _sales_since()
    ads: dict[str, dict] = {}
    for r in rows:
        spend = round(float(r["spend"] or 0), 2)
        impr, v3, thru = int(r["impressions"] or 0), float(r["video_3s"] or 0), float(r["thruplays"] or 0)
        s = sales.get(r["ad_id"]) if not serr else None
        seen = (s["sales"] if s else 0) if not serr else None
        revenue = (round(s["revenue"], 2) if s else 0.0) if not serr else None
        # An ad that began before the tracker's own record has sales we can't know: dashes, not zeros.
        old = bool(since and r["created"] and r["created"] < since)
        known = revenue is not None and not old
        n = seen if known else None
        ads[r["ad_id"]] = {
            "ad_id": r["ad_id"], "ad_name": r["ad_name"], "adset_name": r["adset_name"],
            "campaign_name": r["campaign_name"], "spend": spend, "impressions": impr,
            "link_clicks": int(r["link_clicks"] or 0), "ctr": _pct(r["link_clicks"], impr),
            "sales": n, "sales_seen": seen, "revenue": revenue if known else None,
            "roas": round(revenue / spend, 2) if known and spend else None,
            "cpa": round(spend / n, 2) if n else None,
            # A static has no video views: both stay blank. Meta leaves ThruPlays out when there are none.
            "hook_rate": _pct(v3, impr) if v3 else None,
            "hold_rate": _pct(thru, v3) if v3 else None,
            "live_since": r["created"] or None,
        }
    data = {"ads": ads, "error": " ".join(e for e in (err, serr) if e), "at": time.time(),
            "read_at": meta_ads.saved_lifetime(config.MAIN_AD_ACCOUNT_ID)[1], "sales_since": since}
    if not data["error"]:
        _cache["data"] = data
        db.kv_set(SNAPSHOT_KEY, json.dumps(data))
    return data


def reset() -> None:
    """Forget the kept numbers (tests)."""
    global _scanning
    _cache["data"] = None
    _scanning = False


# --- pictures and links --------------------------------------------------------------------

async def refresh_creatives(ad_ids: Optional[list] = None) -> int:
    """The thumbnail and preview link of the flagged ads, stored on their rows (Meta's picture links
    expire). Read-only. Only rows with no picture yet, unless a day has passed since every row was looked at
    (or `ad_ids` names them). Returns how many rows changed."""
    now = time.time()
    rows = db.creative_rows()
    all_due = now - float(db.kv_get(CREATIVES_KEY) or 0) >= CREATIVES_EVERY
    ids = [str(a) for a in ad_ids] if ad_ids is not None else [r["ad_id"] for r in rows if all_due or not r["thumbnail"]]
    changed = 0
    for i in range(0, len(ids), CREATIVES_PER_CALL):
        try:
            found, _err = await meta_ads.ad_creatives(ids[i:i + CREATIVES_PER_CALL])
        except Exception:
            log.warning("creative db: creatives unavailable", exc_info=True)
            continue
        for ad_id, c in found.items():
            row = db.creative_row(ad_id)
            if not row:
                continue
            thumb = c.get("thumbnail_url") or c.get("image_url") or ""
            link = c.get("preview_url") or ""
            patch = {k: v for k, v in (("thumbnail", thumb), ("link", link)) if v and v != row.get(k)}
            if patch and db.creative_update(ad_id, patch, touch=False):
                changed += 1
    if ad_ids is None and all_due and ids:
        db.kv_set(CREATIVES_KEY, str(now))
    return changed


# --- the scan ------------------------------------------------------------------------------

async def scan() -> dict:
    """Flag every ad that crossed a rule. A new one is saved with its reasons and pinged once;
    one already saved only gains reasons it didn't have, with no ping. The first scan (the
    backfill) saves every ad that ever crossed a rule and pings for none."""
    global _scanning
    if _scanning:
        return {"ok": True, "skipped": "A scan is already running.", "new": 0, "backfilled": 0, "pinged": 0}
    slow = meta_ads.slowed_until(config.MAIN_AD_ACCOUNT_ID)
    if slow:                                     # Meta has the account slowed down: no read of any kind until then
        return {"ok": False, "skipped": "slowed", "slowed_until": slow, "new": 0, "backfilled": 0, "pinged": 0,
                "error": f"Meta asked Core HQ to slow down; the Creative DB reads again after {meta_ads._clock(slow)}."}
    _scanning = True
    try:
        data = await refresh()
        ads = data.get("ads") or {}
        if not ads:
            return {"ok": False, "error": data.get("error") or "No ads to check.", "new": 0, "backfilled": 0,
                    "pinged": 0}
        backfill = db.kv_get(BACKFILL_KEY) is None
        now, day = time.time(), _day()
        new_rows, added = [], 0
        for ad_id, m in ads.items():
            hits = fired(m)
            if not hits:
                continue
            row = db.creative_row(ad_id)
            if row is None:
                why = [{**h, "date": day} for h in hits]
                made = db.creative_add({"ad_id": ad_id, "ad_name": m["ad_name"], "adset_name": m["adset_name"],
                                        "campaign_name": m["campaign_name"], "why": why, "flagged_at": now,
                                        "backfilled": backfill})
                if made:
                    new_rows.append({"ad_id": ad_id, "ad_name": m["ad_name"], "why": why})
                continue
            known = {w.get("key") for w in row["why"]}
            extra = [{**h, "date": day} for h in hits if h["key"] not in known]
            patch = {k: m[k] for k in ("ad_name", "adset_name", "campaign_name") if m.get(k) and m[k] != row.get(k)}
            if extra:
                patch["why"] = row["why"] + extra
                added += len(extra)
            if patch:
                db.creative_update(ad_id, patch, touch=False)
        if backfill and not data.get("error"):
            db.kv_set(BACKFILL_KEY, str(now))     # a partial read leaves the backfill open: no later ping storm
        await refresh_creatives()
        pinged = 0
        if not backfill:
            for r in new_rows:
                await worker.alert(f"Creative DB: {r['ad_name'] or 'Ad ' + r['ad_id']} needs a breakdown "
                                   f"({why_text(r['why'])})", key=f"creative_db:{r['ad_id']}")
                pinged += 1
        return {"ok": True, "checked": len(ads), "new": len(new_rows), "backfilled": len(new_rows) if backfill else 0,
                "pinged": pinged, "reasons_added": added, "error": data.get("error") or "",
                "flagged_total": len(db.creative_rows())}
    finally:
        _scanning = False


# --- the table the hub shows and agents read -------------------------------------------------

def _numbers_of(ad_id: str, ads: dict) -> Optional[dict]:
    m = ads.get(str(ad_id or ""))
    if not m:
        return None
    keep = ("spend", "sales", "revenue", "roas", "cpa", "ctr", "impressions", "hook_rate", "hold_rate", "live_since")
    return {k: m.get(k) for k in keep}


async def table() -> dict:
    """Every row with its last saved numbers, breakdown, reasons, status and iterations (a child ad's numbers
    beside each iteration once it is live). Never reads Meta: the numbers are the scan's, "as of" their time.
    Sorted by status ("to break down" first), then the most store sales, then spend."""
    data = snapshot()
    ads = data.get("ads") or {}
    iterations: dict[str, list] = {}
    for it in db.creative_iterations():
        child = it.get("child_ad_id")
        iterations.setdefault(it["parent_ad_id"], []).append({
            **it, "child_name": (ads.get(child) or {}).get("ad_name") or "", "child": _numbers_of(child, ads)})
    out = []
    for r in db.creative_rows():
        m = ads.get(r["ad_id"]) or {}
        out.append({
            "ad_id": r["ad_id"], "ad_name": r["ad_name"], "adset_name": r["adset_name"],
            "campaign_name": r["campaign_name"], "thumbnail": r["thumbnail"], "link": r["link"],
            "why": r["why"], "flagged_at": r["flagged_at"], "backfilled": r["backfilled"],
            **{k: r[k] for k in db.CREATIVE_FIELDS}, "updated_at": r["updated_at"],
            "numbers": _numbers_of(r["ad_id"], ads), "iterations": iterations.get(r["ad_id"], []),
            "_sort": (STATUS_ORDER.get(r["status"], len(STATUSES)), -(m.get("sales_seen") or 0),
                      -(m.get("spend") or 0.0))})
    out.sort(key=lambda r: r["_sort"])
    for r in out:
        del r["_sort"]
    at = data.get("read_at") or 0.0
    slow = meta_ads.slowed_until(config.MAIN_AD_ACCOUNT_ID)
    return {"rows": out, "needs": sum(1 for r in out if r["status"] == NEEDS),
            "error": data.get("error") or "", "numbers_at": data.get("at") or 0.0, "meta_read_at": at,
            "slowed_until": slow or None,
            # When Meta is asked next: not before its 6 hours are up and not while it has the account slowed
            # down. The scan does it (every few hours), so the real read is the first scan after this moment.
            "next_read_at": max(slow, (at + NUMBERS_TTL) if at else 0.0),
            "sales_since": data.get("sales_since"),
            "lists": {"angle": ANGLES, "avatar": AVATARS, "format": FORMATS, "opening": OPENINGS,
                      "status": STATUSES, "iteration_type": ITERATION_TYPES},
            "rules": {"spend_over": SPEND_OVER, "sales_at_least": SALES_AT_LEAST, "ctr_over": CTR_OVER,
                      "ctr_min_impressions": CTR_MIN_IMPRESSIONS}}


def needs_count() -> int:
    return sum(1 for r in db.creative_rows() if r["status"] == NEEDS)


def flagged_since(since: float) -> dict:
    """Ads flagged after `since` (unix seconds), the backfill batch left out: the local alarm's feed."""
    rows = db.creative_flagged_since(since)
    return {"ads": [{"ad_id": r["ad_id"], "ad_name": r["ad_name"], "why": why_text(r["why"]),
                     "flagged_at": r["flagged_at"]} for r in rows],
            "needs": needs_count(), "now": time.time()}
