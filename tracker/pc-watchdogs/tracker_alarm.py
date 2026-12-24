"""Free tracker alarm (no Claude usage). Windows Task Scheduler runs it every 15 minutes.

Checks the Core HQ Meta tracker on Railway and pops a Windows notification only when something is wrong:
  1. /health does not answer 200 (tried twice, 60 s apart, so a deploy doesn't trip it)
  2. the tracker's own watchdog has a failing check (pixel, Shopify webhook, orders, landing pages, Meta sends...),
     the back-end checks included (a wrong value sent to Meta, the server, the database): "Back end: <check name>"
  3. the watchdog hasn't run for 30+ minutes (the tracker's background worker is stuck)
The same problem is shown at most once an hour. Read-only: nothing on the tracker is changed.
It also asks the tracker's Creative DB which ads were flagged since the last check (GET /hub/api/creative-db/new,
the moment of the last check is kept in state.json) and pops "Creative DB: N ad(s) need a breakdown: <names>".
Log: alarm.log next to this file.
"""
import json
import os
import re
import subprocess
import time
import urllib.request
from pathlib import Path

BASE = "https://tracker-production-c839.up.railway.app"
SECRETS = Path(r"C:\Users\pc\Desktop\Tracking Backup\00 Secrets\secrets.txt")
HERE = Path(__file__).resolve().parent
STATE = HERE / "state.json"
LOG = HERE / "alarm.log"
WATCHDOG_STATE = Path(r"C:\Users\pc\Documents\internal-watchdog\state.json")
REPEAT = 3600
CDB_KEY = "creative_db_since"          # in state.json: the moment of the last Creative DB check


def log(msg: str) -> None:
    with LOG.open("a", encoding="utf-8") as f:
        f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + msg + "\n")


def get(path: str, auth: bool = False, timeout: int = 30):
    headers = {"X-Hub-Request": "1"}
    if auth:
        token = SECRETS.read_text(encoding="utf-8", errors="replace").splitlines()[3].strip()
        headers["Authorization"] = "Bearer " + token
    req = urllib.request.Request(BASE + path, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status, r.read()


def healthy() -> bool:
    for attempt in range(2):
        try:
            if get("/health", timeout=20)[0] == 200:
                return True
        except Exception:
            pass
        if attempt == 0:
            time.sleep(60)
    return False


def internal_watchdog_late() -> list[str]:
    """Watches the internal watchdog (Documents/internal-watchdog). Silent until it has made a real run."""
    try:
        last = json.loads(WATCHDOG_STATE.read_text(encoding="utf-8")).get("last_real_run")
        age = (time.time() - float(last)) / 60 if last else 0
    except Exception:
        return []
    return [f"Internal watchdog hasn't run for {int(age)} min."] if age > 45 else []


def problems() -> list[str]:
    mine = internal_watchdog_late()                      # listed after the tracker's own, on every path
    if not healthy():
        return ["Tracker is DOWN: no answer for over a minute. Sales are not reaching Meta."] + mine
    out = []
    try:
        runs = json.loads(get("/hub/api/watchdog", auth=True, timeout=120)[1]).get("runs") or []
    except Exception as e:
        return [f"Tracker answers but its checks couldn't be read ({type(e).__name__})."] + mine
    if not runs:
        return out + mine
    last = runs[0]
    age = (time.time() - float(last.get("at") or 0)) / 60
    if age > 30:
        out.append(f"Tracker's self-check hasn't run for {int(age)} min (background worker stuck).")
    for c in last.get("checks") or []:
        if c.get("status") == "fail":
            part = "Back end: " if c.get("group") == "backend" else ""
            out.append(f"{part}{c.get('name') or c.get('id')}: {str(c.get('detail') or '')[:120]}")
    return out + mine


def creative_db_news(since):
    """(toast text or "", the moment to ask from next time). Read-only. When the tracker can't be asked, the moment
    stays where it was, so the next run asks again from there. A first run asks about the last day."""
    asked = since if since is not None else time.time() - 86400
    try:
        data = json.loads(get(f"/hub/api/creative-db/new?since={asked}", auth=True, timeout=60)[1])
        ads = data.get("ads") or []
        moved = float(data.get("now") or time.time())          # the tracker's own clock, so skew can't hide an ad
    except Exception as e:
        log(f"creative db: not asked ({type(e).__name__})")
        return "", since
    if not ads:
        return "", moved
    names = ", ".join(str(a.get("ad_name") or ("Ad " + str(a.get("ad_id")))) for a in ads)
    return f"Creative DB: {len(ads)} ad(s) need a breakdown: {names}", moved


def notify(title: str, text: str) -> None:
    # Title and text travel in environment variables: inside a quoted PowerShell string an apostrophe
    # (straight or curly) broke the command, and no toast showed.
    ps = (
        "$ErrorActionPreference='Stop';"
        "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] > $null;"
        "$t = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent([Windows.UI.Notifications.ToastTemplateType]::ToastText02);"
        "$t.GetElementsByTagName('text').Item(0).AppendChild($t.CreateTextNode($env:TA_TITLE)) > $null;"
        "$t.GetElementsByTagName('text').Item(1).AppendChild($t.CreateTextNode($env:TA_TEXT)) > $null;"
        "$n = [Windows.UI.Notifications.ToastNotification]::new($t);"
        "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier("
        "'{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\\WindowsPowerShell\\v1.0\\powershell.exe').Show($n)"
    )
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps], capture_output=True,
                           env={**os.environ, "TA_TITLE": title, "TA_TEXT": text}, creationflags=0x08000000, timeout=30)
        failed = "" if r.returncode == 0 else f"PowerShell exit {r.returncode}"
    except Exception as e:
        failed = type(e).__name__
    if failed:
        log(f"toast not sent ({failed})")


def main() -> None:
    import sys
    if "--test" in sys.argv:
        notify("Tracker alarm: test", "This is what an alert looks like. Nothing is wrong.")
        log("test notification sent")
        return
    found = problems()
    state = json.loads(STATE.read_text()) if STATE.exists() else {}
    now = time.time()
    since = state.pop(CDB_KEY, None)                            # not a problem: kept apart from the hourly repeats
    # (Dec 23 2026) Numbers are taken out of the key: "hasn't run for 46 min" and "... 61 min" are one
    # problem, shown once an hour, not a new one every 15 minutes.
    key = lambda p: re.sub(r"\d+", "#", p)[:60]
    fresh = [p for p in found if now - state.get(key(p), 0) > REPEAT]
    for p in fresh:
        state[key(p)] = now
    news, since = creative_db_news(since)
    kept = {k: v for k, v in state.items() if now - v < 86400}
    if since is not None:
        kept[CDB_KEY] = since
    STATE.write_text(json.dumps(kept))
    log("ok" if not found else "PROBLEM: " + " | ".join(found))
    if fresh:
        notify("Tracker alert", " ".join(fresh)[:240])
    if news:
        log(news)
        notify("Creative DB", news.removeprefix("Creative DB: ")[:240])


if __name__ == "__main__":
    main()
