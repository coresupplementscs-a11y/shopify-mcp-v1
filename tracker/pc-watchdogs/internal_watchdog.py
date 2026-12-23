"""Internal systems watchdog. Sibling of tracker-alarm. Read-only, stdlib only, no Claude usage.

One run: checks this PC, the local tools, the scheduled jobs, the money files, the P&L and the connections,
writes one line to watchdog.log, sends the result to Core HQ and pops one Windows notification for new "fail"s.
Every check looks for a real marker or a second source. What can't be verified is "skip", never "ok".

Flags: --dry (no POST, no toast, print a table)   --test (one test toast)
       --break <check id | group | all> (proof: bends the check's INPUTS only; always behaves like --dry)
       --only <group>   groups: pc tools jobs claude money pnl connections credits
Thresholds, paths, ports and expected jobs: config.json next to this file.
"""
import csv
import ctypes
import datetime as dt
import glob
import io
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
CONFIG = HERE / "config.json"
STATE = HERE / "state.json"
LOG = HERE / "watchdog.log"
NOWINDOW = 0x08000000
UA = "internal-watchdog/1.0"
APPID = "{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\\WindowsPowerShell\\v1.0\\powershell.exe"
RANK = {"ok": 0, "warn": 1, "fail": 2}
GROUPS = {"pc": "PC", "tools": "Local tools", "jobs": "Scheduled jobs", "claude": "Claude tasks",
          "money": "Money", "pnl": "P&L", "connections": "Connections", "credits": "Credits"}

C = {}          # config
S = {}          # state.json as read at start
BREAK = None    # --break target
NOW = time.time()
_token = None


# ---------------------------------------------------------------- small helpers

def check(cid, group, name, status, detail):
    return {"id": cid, "group": GROUPS[group], "name": name, "status": status, "detail": detail}


def broken(cid, group):
    return BREAK is not None and BREAK.lower() in ("all", cid.lower(), group, GROUPS[group].lower())


def worst(statuses):
    return max((s for s in statuses if s in RANK), key=RANK.get, default="ok")


def read_text(path):
    return Path(path).read_text(encoding="utf-8-sig", errors="replace")


def read_json(path):
    return json.loads(read_text(path))


def tmp_file(name, text):
    """A bent copy for --break, only ever in our own temp folder."""
    folder = Path(C["tmp_dir"])
    folder.mkdir(parents=True, exist_ok=True)
    p = folder / name
    p.write_text(text, encoding="utf-8")
    return str(p)


def span(seconds):
    m = max(0, int(seconds // 60))
    if m < 90:
        return f"{m} min"
    if m < 48 * 60:
        return f"{m / 60:.1f} h"
    return f"{m / 1440:.0f} days"


def clock(ts):
    d = dt.datetime.fromtimestamp(ts)
    days = (dt.date.fromtimestamp(NOW) - d.date()).days
    if days == 0:
        return f"{d:%H:%M} today"
    if days == 1:
        return f"{d:%H:%M} yesterday"
    if days == -1:
        return f"{d:%H:%M} tomorrow"
    return f"{d:%d %b %H:%M}"


def local_ts(text, fmt):
    return dt.datetime.strptime(text, fmt).timestamp()


def iso_ts(text):
    """ISO time; with Z or an offset it is converted, without one it is this PC's local time."""
    return dt.datetime.fromisoformat(str(text).replace("Z", "+00:00")).timestamp()


def newest(pattern):
    files = [f for f in glob.glob(pattern) if os.path.isfile(f)]
    return max(files, key=os.path.getmtime) if files else None


def token():
    """Admin token, read at run time. Never printed, logged or posted."""
    global _token
    if _token is None:
        line = read_text(C["secrets_path"]).splitlines()[C["secrets_line_index"]].strip()
        m = re.match(r"^[A-Za-z_][A-Za-z0-9_ ]*\s*=\s*([^=\s].*)$", line)
        _token = (m.group(1) if m else line).strip()
    return _token


def scrub(text, limit=600):
    text = str(text)
    if _token:
        text = text.replace(_token, "[hidden]")
    text = re.sub(r"[\w.+-]+@[\w-]+\.[\w.-]+", "[email]", text)
    text = re.sub(r"https?://\S+", "[link]", text)
    text = re.sub(r"\b(?=[A-Za-z+/=]*\d)(?=[0-9+/=]*[A-Za-z])[A-Za-z0-9+/=]{32,}\b", "[hidden]", text)
    return text if len(text) <= limit else text[: limit - 3] + "..."


def why(e):
    """Plain reason for a failed request. Never the message itself (it can hold a URL)."""
    if isinstance(e, urllib.error.HTTPError):
        return f"it answered error {e.code}"
    reason = getattr(e, "reason", e)
    if isinstance(reason, ConnectionRefusedError):
        return "nothing is listening"
    if isinstance(reason, TimeoutError) or "timed out" in str(reason):
        return "no answer in time"
    if isinstance(e, (ValueError, KeyError)):
        return "the answer wasn't what was expected"
    return type(reason).__name__


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


def http(url, headers=None, data=None, follow=True):
    req = urllib.request.Request(url, data=data, headers={"User-Agent": UA, **(headers or {})})
    opener = urllib.request.build_opener() if follow else urllib.request.build_opener(NoRedirect)
    with opener.open(req, timeout=C["http_timeout_s"]) as r:
        return r.status, r.read()


def get_json(url, headers=None, retry=False):
    for attempt in (1, 2):
        try:
            return json.loads(http(url, headers)[1])
        except Exception:
            if not retry or attempt == 2:
                raise
            time.sleep(C["local_retry_wait_s"])


# ---------------------------------------------------------------- PC

def streak(key, low):
    """How many runs in a row this reading has been bad, this one included."""
    old = S.get("streaks", {}).get(key) or {}
    fresh = NOW - old.get("at", 0) < C["streak_reset_h"] * 3600
    n = (old.get("n", 0) if fresh else 0) + 1 if low else 0
    STREAKS[key] = {"n": n, "at": NOW}
    return n


STREAKS = {}


class MEMSTAT(ctypes.Structure):
    _fields_ = [("len", ctypes.c_ulong), ("load", ctypes.c_ulong)] + [(n, ctypes.c_ulonglong) for n in
                ("total", "avail", "tpf", "apf", "tv", "av", "aev")]


def top_programs():
    out = subprocess.run(["tasklist", "/fo", "csv", "/nh"], capture_output=True, text=True, errors="replace",
                         creationflags=NOWINDOW, timeout=15).stdout
    total = {}
    for row in csv.reader(io.StringIO(out)):
        if len(row) >= 5:
            kb = int(re.sub(r"\D", "", row[4]) or 0)
            total[row[0]] = total.get(row[0], 0) + kb
    return ", ".join(f"{n} {kb / 1048576:.1f} GB" for n, kb in sorted(total.items(), key=lambda x: -x[1])[:3])


def check_memory():
    cid, p = "pc:memory", C["pc"]
    m = MEMSTAT()
    m.len = ctypes.sizeof(m)
    ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m))
    free, total = m.avail / 2**30, m.total / 2**30
    warn, fail = p["mem_warn_gb"], p["mem_fail_gb"]
    b = broken(cid, "pc")
    if b:
        warn = fail = 1e6
    n = streak("mem", free < fail)
    if b:
        n = 2
    status = "fail" if free < fail and n >= 2 else "warn" if free < warn else "ok"
    detail = f"{free:.1f} GB free of {total:.0f} GB."
    if status != "ok":
        if free < fail and n < 2:
            detail += " Very low; if it is still this low next run it turns red."
        try:
            detail += " Biggest: " + top_programs() + "."
        except Exception:
            detail += " The list of biggest programs didn't come back in time."
    return [check(cid, "pc", "Free memory", status, detail)]


def cpu_sample():
    def times():
        idle, kern, user = ctypes.c_ulonglong(), ctypes.c_ulonglong(), ctypes.c_ulonglong()
        ctypes.windll.kernel32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kern), ctypes.byref(user))
        return idle.value, kern.value + user.value
    i1, t1 = times()
    time.sleep(C["pc"]["cpu_sample_s"])
    i2, t2 = times()
    return 100.0 * (1 - (i2 - i1) / max(1, t2 - t1))


def check_cpu(pct):
    cid, p = "pc:cpu", C["pc"]
    warn, fail = p["cpu_warn_pct"], p["cpu_fail_pct"]
    b = broken(cid, "pc")
    if b:
        warn = fail = 0
    # (Dec 23 2026) A busy processor is normal here on render days: it is red only after cpu_fail_runs
    # checks in a row (4 = about 45 minutes flat out). Low memory is what freezes the PC; that has its own check.
    runs = int(p.get("cpu_fail_runs", 2))
    n = streak("cpu", pct >= fail)
    if b:
        n = runs
    status = "fail" if pct >= fail and n >= runs else "warn" if pct >= warn else "ok"
    return [check(cid, "pc", "Processor load", status,
                  f"{pct:.0f}% busy over {p['cpu_sample_s']} seconds" + (f", {n} checks in a row." if status == "fail" else "."))]


def check_disks():
    out = []
    for d in C["pc"]["disks"]:
        letter = d["letter"]
        cid = f"pc:disk-{letter.lower()}"
        warn, fail = d["warn_gb"], d["fail_gb"]
        if broken(cid, "pc"):
            warn = fail = 1e9
        try:
            u = shutil.disk_usage(letter + ":\\")
            free = u.free / 2**30
            status = "fail" if free < fail else "warn" if free < warn else "ok"
            out.append(check(cid, "pc", f"Space on {letter}:", status,
                             f"{free:.1f} GB free of {u.total / 2**30:.0f} GB (warns under {d['warn_gb']} GB)."))
        except OSError:
            out.append(check(cid, "pc", f"Space on {letter}:", "fail", f"Drive {letter}: can't be read."))
    return out


# ---------------------------------------------------------------- local tools

def local_url(port, path, cid):
    return f"http://127.0.0.1:{1 if broken(cid, 'tools') else port}{path}"


def tool(cid, name, port, path, judge):
    for attempt in (1, 2):
        try:
            good, detail = judge(get_json(local_url(port, path, cid)))
        except Exception as e:
            good, detail = False, f"Not answering right now: {why(e)} (tried twice)."
        if good or attempt == 2:
            break
        time.sleep(C["local_retry_wait_s"])
    return [check(cid, "tools", name, "ok" if good else "fail", detail)]


def check_agents():
    return tool("tool:agents-dashboard", "Agents dashboard", C["tools"]["agents_port"], "/api/me",
                lambda j: ("role" in j, "Answers and knows who is signed in." if "role" in j else "Answers, but not like the dashboard."))


def check_public():
    result = public_once()
    if result[0]["status"] == "fail":
        time.sleep(C["local_retry_wait_s"])
        result = public_once()
    return result


def public_once():
    cid, name = "tool:agents-public", "Agents dashboard public link"
    url = "http://127.0.0.1:1/" if broken(cid, "tools") else C["tools"]["agents_public_url"]
    try:
        try:
            code, body = http(url, follow=False)
            headers = {}
        except urllib.error.HTTPError as e:
            code, headers, body = e.code, e.headers, e.read(4000)
        page = body[:4000].lower()
        if (b"cloudflare" in page and (b"error code" in page or b"cf-error" in page)) or code >= 500:
            return [check(cid, "tools", name, "fail", f"The public address shows an error page (code {code}).")]
        if code == 200:
            return [check(cid, "tools", name, "ok", "The public address opens.")]
        if code in (301, 302, 303, 307) and "/login" in str(headers.get("Location", "")):
            return [check(cid, "tools", name, "ok", "The public address sends you to the sign-in page.")]
        return [check(cid, "tools", name, "warn", f"The public address answered {code}, which is unexpected.")]
    except Exception as e:
        return [check(cid, "tools", name, "fail", f"The public address can't be opened: {why(e)}.")]


def check_corehub():
    def judge(j):
        # this body holds a share link with a key: only these booleans are ever read out of it
        b = j.get("bin") or {}
        missing = [n for n in ("ytdlp", "ffmpeg", "whisper") if b.get(n) is not True]
        if j.get("ok") is not True:
            return False, "Answers, but says it is not ok."
        return (not missing), ("Downloader, video tool and transcriber are all there." if not missing
                               else "Missing: " + ", ".join(missing) + ".")
    return tool("tool:core-hub", "Core Hub", C["tools"]["corehub_port"], "/api/status", judge)


def check_cloud():
    cid, name, cc = "tool:cloud-transcription", "Cloud transcription", C["cloud_transcription"]
    model = cc["cloud_model_name"]
    try:
        if broken(cid, "tools"):
            jobs = [{"status": "done", "createdAt": (NOW - i * 60) * 1000, "input": {"model": model},
                     "result": {"model": "accurate", "duration": 300, "words": 12}} for i in range(3)]
        else:
            jobs = get_json(local_url(C["tools"]["corehub_port"], f"/api/jobs?limit={cc['jobs_limit']}", cid), retry=True)["jobs"]
    except Exception as e:
        return [check(cid, "tools", name, "skip", f"Core Hub's job list can't be read: {why(e)}.")]
    jobs = sorted(jobs, key=lambda j: j.get("createdAt") or j.get("created") or 0, reverse=True)
    asked = [j for j in jobs if (j.get("input") or {}).get("model") == model]
    done = [j for j in asked if j.get("status") == "done" and isinstance(j.get("result"), dict)]
    if not done:
        if asked and asked[0].get("status") == "error":
            return [check(cid, "tools", name, "warn", "The latest cloud transcription ended in an error.")]
        return [check(cid, "tools", name, "skip", f"No cloud job in the last {len(jobs)} jobs.")]
    fell = [j["result"].get("model") != model for j in done]
    res = done[0]["result"]
    when = clock((done[0].get("createdAt") or done[0].get("created") or 0) / 1000)
    need = cc["fail_after_fallbacks"]
    notes, status = [], "ok"
    if len(fell) >= need and all(fell[:need]):
        status = "fail"
        notes.append(f"The last {need} cloud jobs all fell back to the PC's own transcriber.")
    elif fell[0]:
        status = "warn"
        notes.append(f"The latest cloud job ({when}) fell back to the PC's own transcriber.")
    dur, words = res.get("duration"), res.get("words")
    if isinstance(dur, (int, float)) and isinstance(words, int) and dur >= cc["thin_min_duration_s"] \
            and words / (dur / 60) < cc["thin_words_per_min"]:
        status = worst([status, "warn"])
        notes.append(f"The latest one ({when}) gave only {words} words for {dur / 60:.1f} minutes of audio. Check that transcript.")
    errors = sum(1 for j in asked[:5] if j.get("status") == "error")
    if errors:
        status = worst([status, "warn"])
        notes.append(f"{errors} of the last 5 cloud jobs ended in an error.")
    if not notes:
        notes.append(f"Latest cloud job ({when}) stayed on cloud" +
                     (f": {words} words for {dur / 60:.1f} minutes." if isinstance(dur, (int, float)) and words is not None else "."))
    return [check(cid, "tools", name, status, " ".join(notes))]


def check_groq():
    cid, name, g = "tool:groq-limit", "Groq daily limit", C["groq"]
    try:
        path = g["file"]
        today = dt.date.fromtimestamp(NOW).isoformat()
        if broken(cid, "tools"):
            path = tmp_file("groq-usage.json", json.dumps({today: g["cap_s"]}))
        data = read_json(path)
        last = max(data) if data else ""
        if not last or (dt.date.fromisoformat(today) - dt.date.fromisoformat(last)).days > 3:
            return [check(cid, "tools", name, "skip", f"The usage file has nothing newer than {last or 'ever'}.")]
        used = float(data.get(today, 0))
    except Exception as e:
        return [check(cid, "tools", name, "skip", f"The usage file can't be read ({type(e).__name__}).")]
    pct = 100 * used / g["cap_s"]
    status = "fail" if pct >= g["fail_pct"] else "warn" if pct >= g["warn_pct"] else "ok"
    return [check(cid, "tools", name, status,
                  f"{used / 60:.0f} of {g['cap_s'] / 60:.0f} audio minutes used today ({pct:.0f}%), counting the research tool's use only.")]


def check_estrogen():
    return tool("tool:estrogen-scanner", "Estrogen Scanner", C["tools"]["estrogen_port"], "/api/health",
                lambda j: (j.get("ok") is True, "Healthy." if j.get("ok") is True else "Answers, but says it is not ok."))


def check_whop():
    return tool("tool:whop", "Whop Downloader", C["tools"]["whop_port"], "/api/state",
                lambda j: (j.get("toolsReady") is True, "Its download tools are ready." if j.get("toolsReady") is True
                           else "Running, but its download tools are not ready."))


def check_office():
    def judge(j):
        good = j.get("ok") is True and j.get("mode") == "live"
        return good, "Running in live mode." if good else f"Not right: ok={j.get('ok') is True}, mode={str(j.get('mode'))[:20]}."
    return tool("tool:office", "Office", C["tools"]["office_port"], "/health", judge)


# ---------------------------------------------------------------- Windows scheduled jobs

# The Task Scheduler's own COM object: same data as Get-ScheduledTask + Get-ScheduledTaskInfo, but it took
# 0.2 s here where the cmdlets ran past 18 s with the PC busy.
PS_TASKS = (
    "$ErrorActionPreference='Stop';[Console]::OutputEncoding=[Text.Encoding]::UTF8;"
    "$s=New-Object -ComObject Schedule.Service;$s.Connect();$r=New-Object System.Collections.ArrayList;"
    "function Get-Walk($f){if($f.Path -eq '\\Microsoft'){return};"
    "foreach($t in $f.GetTasks(1)){$l=$t.LastRunTime;$n=$t.NextRunTime;"
    "[void]$r.Add([pscustomobject]@{name=$t.Name;state=$t.State;result=$t.LastTaskResult;"
    "last=$(if($l.Year -gt 1990){$l.ToString('s')});next=$(if($n.Year -gt 1990){$n.ToString('s')})})};"
    "foreach($c in $f.GetFolders(0)){Get-Walk $c}};"
    "Get-Walk ($s.GetFolder('\\'));ConvertTo-Json -Compress -InputObject @($r)"
)
TASK_STATES = {0: "Unknown", 1: "Disabled", 2: "Queued", 3: "Ready", 4: "Running"}


def task_list():
    """(tasks, fetched_at, error). One PowerShell call, at most once an hour; cached in state.json."""
    cache = S.get("tasks") or {}
    if cache.get("list") and NOW - cache.get("at", 0) < C["jobs"]["cache_min"] * 60:
        return cache["list"], cache["at"], None
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", PS_TASKS], capture_output=True,
                           creationflags=NOWINDOW, timeout=C["jobs"]["powershell_timeout_s"])
        rows = json.loads(r.stdout.decode("utf-8-sig", errors="replace"))
        if r.returncode != 0 or not rows:
            raise RuntimeError("empty")
        for t in rows:
            t["state"] = TASK_STATES.get(t["state"], "Unknown")
            t["result"] &= 0xFFFFFFFF
        CACHE["tasks"] = {"at": time.time(), "list": rows}
        return rows, CACHE["tasks"]["at"], None
    except Exception as e:
        if cache.get("list") and NOW - cache.get("at", 0) < 3 * 3600:
            return cache["list"], cache["at"], type(e).__name__
        return None, 0, type(e).__name__


CACHE = {}


def proof_result(p, b):
    """(status, sentence) for a job's proof file. b = bend the limits for --break."""
    limit = -1 if b else p["max_age_min"] * 60
    kind = p["type"]
    path = newest(p["path"]) if kind == "newest" else p["path"]
    if not path or not os.path.isfile(path):
        return "fail", "Its proof file is missing."
    fname = os.path.basename(path)

    def aged(ts, what):
        age = NOW - ts
        if age > limit:
            return "fail", f"{what} last changed {span(age)} ago (allowed {span(p['max_age_min'] * 60)})."
        return "ok", f"{what} updated {span(age)} ago."

    try:
        if kind in ("file", "newest"):
            return aged(os.path.getmtime(path), fname)
        if kind == "json_time":
            return aged(local_ts(read_json(path)[p["field"]], "%Y-%m-%d %H:%M"), f"{p['field']} in {fname}")
        if kind == "brief":
            j = read_json(path)
            status, note = aged(os.path.getmtime(path), "The brief")
            today = dt.date.fromtimestamp(NOW)
            due = dt.datetime.fromtimestamp(NOW).strftime("%H:%M") >= p["due_after"]
            want = {today.isoformat()} if due else {today.isoformat(), (today - dt.timedelta(days=1)).isoformat()}
            if j.get("date") not in want:
                return "fail", f"The newest brief is dated {j.get('date')}, not {today.isoformat()}."
            if j.get("status") != p["ok_status"]:
                return "fail", f"Today's brief ended with status '{str(j.get('status'))[:40]}'."
            return status, f"Brief dated {j.get('date')}, status ok. {note}"
        if kind == "backup_log":
            return backup_log(p, path, limit)
    except Exception as e:
        return "fail", f"Its proof file {fname} can't be read ({type(e).__name__})."
    return "fail", "Unknown proof type in config."


def backup_log(p, path, limit):
    with open(path, "rb") as f:
        f.seek(max(0, os.path.getsize(path) - 20000))
        text = f.read().decode("utf-8", errors="replace")
    rows = []
    for line in text.splitlines():
        m = re.match(r"^(\d{4}-\d\d-\d\d \d\d:\d\d)\s+(.*)$", line.strip())
        if m:
            rows.append((local_ts(m.group(1), "%Y-%m-%d %H:%M"), m.group(2)))
    if not rows:
        return "fail", "The backup log has no readable lines."
    ends = [i for i, (_, t) in enumerate(rows) if t.startswith("done")]
    last_ts = rows[-1][0]
    if not ends or ends[-1] != len(rows) - 1:
        if NOW - last_ts < p["running_grace_min"] * 60 and limit >= 0:
            return "ok", "A backup is running right now."
        return "fail", f"The last backup ({clock(last_ts)}) never wrote 'done'. Last line: {rows[-1][1][:200]}"
    run = [t for _, t in rows[(ends[-2] + 1 if len(ends) > 1 else 0): ends[-1] + 1]]
    bad = [t for t in run if "FAILED" in t]
    if "WITH FAILURES" in run[-1]:
        return "fail", f"Last backup ({clock(last_ts)}) finished with failures: {(bad or run)[0][:200]}"
    if not any(p["must_contain"] in t for t in run):
        return "fail", f"Last backup ({clock(last_ts)}) did not push the vault to GitHub."
    if NOW - last_ts > limit:
        return "fail", f"The last finished backup was {span(NOW - last_ts)} ago."
    soft = [t for t in run if any(w in t for w in p.get("warn_patterns", []))]
    if soft:
        return "warn", f"Backup of {clock(last_ts)} is done and on GitHub, but: {soft[0][:220]}"
    return "ok", f"Backup of {clock(last_ts)} finished and reached GitHub."


def judge_job(e, t, fetched, b):
    """One expected job: did it run, did it end well, did it do anything."""
    problems, notes, status = [], [], "ok"

    def mark(s, text):
        nonlocal status
        status = worst([status, s])
        (notes if s == "ok" else problems).append(text)

    last = iso_ts(t["last"]) if t.get("last") else 0
    nxt = iso_ts(t["next"]) if t.get("next") else 0
    code = t.get("result")
    never = code == 267011
    if e.get("must_be_running"):
        if b:
            t = {**t, "state": "Ready"}             # a bent copy: pretend it stopped
        if t.get("state") == "Running":
            mark("ok", f"Running since {clock(last)}.")
        else:
            mark("fail", f"It should be running all the time but is '{t.get('state')}'.")
        if code not in (0, 267009):
            mark("fail", f"Its last run ended with error code {code}.")
    elif never:
        if nxt > NOW and not b:
            mark("ok", f"Has not run yet; first run {clock(nxt)}.")
        else:
            mark("fail", "It has never run and no future run is planned.")
    else:
        if code not in (0, 267009):
            mark("fail", f"Its last run ({clock(last)}) ended with error code {code}.")
        else:
            mark("ok", f"Last run {clock(last)}{' is still going' if code == 267009 else ' ended fine'}.")
        limit = -1 if b else e["max_age_min"] * 60
        if fetched - last > limit:
            mark("fail", f"It has not run for {span(fetched - last)} (allowed {span(e['max_age_min'] * 60)}).")
    # a job that has not had its first run is judged on its proof only if the proof already exists
    if e.get("proof"):
        mark(*proof_result(e["proof"], b))
    return status, " ".join(x if x.endswith(".") else x + "." for x in problems + notes)


def clean_task_name(n):
    n = re.sub(r"-S-1-5-21-[\d-]+", "", n)
    return re.sub(r"-?\{[0-9a-fA-F-]{36}\}", "", n)


def check_jobs():
    expected = C["jobs"]["expected"]
    rows, fetched, err = task_list()
    list_bad = broken("job:list", "jobs")
    if list_bad and BREAK.lower() == "job:list":
        rows, err = None, "simulated"
    out = []
    if rows is None:
        out.append(check("job:list", "jobs", "Windows task list", "fail",
                         f"The Windows task list couldn't be read ({err}), so no scheduled job was checked."))
        return out + [check("job:" + e["slug"], "jobs", "Job: " + e["name"], "skip", "Task list not readable.") for e in expected]
    age = span(NOW - fetched)
    out.append(check("job:list", "jobs", "Windows task list", "warn" if (err or list_bad) else "ok",
                     f"Read {len(rows)} tasks, {age} ago." + (" The newest read failed, using the older copy." if (err or list_bad) else "")))
    by_name = {t["name"]: t for t in rows}
    for e in expected:
        cid = "job:" + e["slug"]
        b = broken(cid, "jobs")
        t = by_name.get(e["name"])
        if t is None:
            out.append(check(cid, "jobs", "Job: " + e["name"], "fail", "This job is missing from Windows Task Scheduler."))
        elif t.get("state") == "Disabled":
            out.append(check(cid, "jobs", "Job: " + e["name"], "skip", "Turned off in Task Scheduler, so not judged."))
        else:
            out.append(check(cid, "jobs", "Job: " + e["name"], *judge_job(e, t, fetched, b)))
    names = {e["name"] for e in expected}
    ignored = tuple(C["jobs"].get("ignore_task_prefixes", ["OneDrive"]))
    others = [t for t in rows if t["name"] not in names and not t["name"].startswith(ignored)]
    if broken("job:other", "jobs"):
        others = others + [{"name": "Pretend broken task", "state": "Ready", "result": 1}]
    bad = [t for t in others if t.get("state") != "Disabled" and t.get("result") not in (0, 267009, 267011)]
    watched = sum(t.get("state") != "Disabled" for t in others)
    out.append(check("job:other", "jobs", "Other scheduled jobs", "warn" if bad else "ok",
                     "Last run failed: " + "; ".join(f"{clean_task_name(t['name'])} (code {t['result']})" for t in bad) + "."
                     if bad else f"No failures. Other active jobs watched: {watched} (the OneDrive updaters are not counted)."))
    off = sorted({clean_task_name(t["name"]) for t in rows if t.get("state") == "Disabled"})
    if off:
        out.append(check("job:disabled", "jobs", "Turned-off jobs", "skip", "Disabled: " + ", ".join(off) + "."))
    return out


# ---------------------------------------------------------------- Claude scheduled tasks

def cron_field(text, lo, hi):
    out = set()
    for part in text.split(","):
        rng, _, step = part.partition("/")
        if rng == "*":
            a, z = lo, hi
        elif "-" in rng:
            a, z = map(int, rng.split("-"))
        else:
            a = int(rng)
            z = hi if step else a
        out.update(range(a, z + 1, int(step) if step else 1))
    return out


def last_slot(expr, before):
    """Latest scheduled time (local) at or before `before`, or None."""
    mi, ho, dom, mon, dow = expr.split()
    mins, hours = cron_field(mi, 0, 59), cron_field(ho, 0, 23)
    days, months = cron_field(dom, 1, 31), cron_field(mon, 1, 12)
    wdays = {d % 7 for d in cron_field(dow, 0, 7)}
    start = dt.datetime.fromtimestamp(before)
    for back in range(400):
        d = start.date() - dt.timedelta(days=back)
        if d.month not in months:
            continue
        in_dom, in_dow = d.day in days, (d.isoweekday() % 7) in wdays
        match = (in_dom or in_dow) if (dom != "*" and dow != "*") else (in_dom and in_dow)
        if not match:
            continue
        for h in sorted(hours, reverse=True):
            for m in sorted(mins, reverse=True):
                ts = dt.datetime(d.year, d.month, d.day, h, m).timestamp()
                if ts <= before:
                    return ts
    return None


def registry():
    """(path, tasks, tried). Newest registry file that actually holds tasks."""
    tried = C["claude_tasks"]["registry_globs"]
    files = sorted({f for g in tried for f in glob.glob(g)}, key=os.path.getmtime, reverse=True)
    for f in files:
        try:
            tasks = read_json(f).get("scheduledTasks")
        except (OSError, ValueError, AttributeError):
            continue
        if tasks:
            return f, tasks, tried
    return None, None, tried


def proof_age(p, b):
    """(too_old, sentence) for a Claude task's proof file."""
    path = newest(p["path"]) if "*" in p["path"] else p["path"]
    if not path or not os.path.isfile(path):
        return True, "Its output file is missing."
    age = NOW - os.path.getmtime(path)
    old = age > (-1 if b else p["max_age_h"] * 3600)
    return old, f"{os.path.basename(path)} last changed {span(age)} ago" + (f" (allowed {p['max_age_h']} h)." if old else ".")


def judge_claude(t, cc, b):
    cid_raw = t["id"]
    status, problems, notes = "ok", [], []
    grace = cc["missed_grace_h"] * 3600
    created = 0 if b else (t.get("createdAt") or 0) / 1000
    last = 0 if b or not t.get("lastRunAt") else iso_ts(t["lastRunAt"])
    slot = last_slot(t["cronExpression"], NOW - grace)
    due = slot is not None and slot >= created
    if not last:
        if due:
            status = "warn"
            problems.append(f"Never ran, although its {clock(slot)} slot has passed.")
        else:
            status = "skip"
            problems.append("Created recently; its first run is not due yet, so nothing to verify.")
    else:
        if due and last < slot - 60:
            status = "warn"
            problems.append(f"Missed its {clock(slot)} run; it last ran {clock(last)}.")
        else:
            notes.append(f"Last ran {clock(last)}.")
    limit_h = cc.get("max_age_h", {}).get(cid_raw)
    if limit_h and last and NOW - last > limit_h * 3600:
        status = "fail"
        problems.append(f"No run for {span(NOW - last)} (allowed {limit_h} h).")
    proof = cc["proofs"].get(cid_raw) or cc["expected"].get(cid_raw)
    if proof and status != "skip":
        old, text = proof_age(proof, b)
        if old:
            status = "fail"
            problems.append("Its output is stale: " + text)
        else:
            notes.append(text)
    return status, " ".join(problems + notes)


def check_claude():
    cc = C["claude_tasks"]
    path, tasks, tried = registry()
    if not tasks:
        return [check("claude:registry", "claude", "Claude task list", "skip", "No task list found. Looked in: " + " | ".join(tried))]
    age = NOW - os.path.getmtime(path)
    stale = age > (-1 if broken("claude:registry", "claude") else cc["registry_stale_h"] * 3600)
    out = [check("claude:registry", "claude", "Claude task list", "warn" if stale else "ok",
                 f"{len(tasks)} tasks listed; the list last changed {span(age)} ago." +
                 (" That is old, so the run times below may be out of date." if stale else ""))]
    active = {t["id"]: t for t in tasks if t.get("enabled") and t.get("cronExpression")}
    for tid, t in active.items():
        cid = ("claude:" + tid)[:60]
        name = cc.get("name_overrides", {}).get(tid) or cc["expected"].get(tid, {}).get("name") or t.get("displayName") or tid
        try:
            status, detail = judge_claude(t, cc, broken(cid, "claude"))
        except Exception as e:
            status, detail = "warn", f"Its schedule couldn't be worked out ({type(e).__name__}), so it was not verified."
        out.append(check(cid, "claude", ("Claude: " + name)[:80], status, detail))
    for tid, p in cc["expected"].items():
        if tid in active:
            continue
        cid = ("claude:" + tid)[:60]
        dated = sorted(m.group(0) for f in glob.glob(p["path"]) for m in [re.search(r"\d{4}-\d\d-\d\d", os.path.basename(f))] if m)
        _, proof_text = proof_age(p, broken(cid, "claude"))
        if dated:
            days = (dt.date.fromtimestamp(NOW) - dt.date.fromisoformat(dated[-1])).days
            proof_text = f"The newest report is dated {dated[-1]}, {days} days ago."
        present = any(t.get("id") == tid for t in tasks)
        out.append(check(cid, "claude", ("Claude: " + p.get("name", tid))[:80], "fail",
                         ("It is switched off" if present else "It is not in the task list at all") +
                         f" (id {tid}), so it is not running. {proof_text}"))
    return out


# ---------------------------------------------------------------- money

def ledger_rows(path):
    """date, note, amount. Same column positions and video= tags as modules/generator/src/ledgerlog.mjs."""
    rows = []
    with open(path, encoding="utf-8-sig", errors="replace", newline="") as f:
        for n, row in enumerate(csv.reader(io.StringIO(f.read()))):
            if n == 0 or len(row) < 6:
                continue
            try:
                amount = float(row[5].strip() or 0)
            except ValueError:
                continue
            note = row[6] if len(row) > 6 else ""
            video = [x[6:] for x in re.split(r"[\s;]+", note) if x.startswith("video=")]
            rows.append({"date": row[0].strip(), "videos": video, "amount": amount})
    return rows


def totals(rows):
    today = dt.date.fromtimestamp(NOW)
    monday = (today - dt.timedelta(days=today.weekday())).isoformat()
    t = today.isoformat()
    return (round(sum(r["amount"] for r in rows if r["date"] == t), 6),
            round(sum(r["amount"] for r in rows if monday <= r["date"] <= t), 6),
            round(sum(r["amount"] for r in rows), 6))


def check_spend():
    cid, name, m = "money:video-spend", "Video spend within approved limits", C["money"]
    try:
        rows = ledger_rows(m["ledger"])
        caps = read_json(m["caps"])
        soft, hard = float(caps["softUsd"]), float(caps["hardUsd"])
    except Exception as e:
        return [check(cid, "money", name, "warn", f"The ledger or the caps file can't be read ({type(e).__name__}).")]
    try:
        approvals = read_json(m["approvals"])
        note = ""
    except Exception:
        approvals, note = {}, " The approvals file can't be read, so every video counts as $0 approved."
    if broken(cid, "money"):
        approvals = {}
    since = (dt.date.fromtimestamp(NOW) - dt.timedelta(days=m["window_days"] - 1)).isoformat()
    recent = sorted({v for r in rows if r["date"] >= since and r["amount"] > 0 for v in r["videos"]})
    over, soft_over = [], []
    for v in recent:
        total = round(sum(r["amount"] for r in rows if v in r["videos"]), 6)
        try:
            ok_usd = float(approvals.get(v, 0))
        except (TypeError, ValueError):
            ok_usd = 0.0
        if v not in approvals:
            over.append(f"{v} ${total:.2f} with no approval")
        elif total > ok_usd + 1e-9:
            over.append(f"{v} ${total:.2f} of ${ok_usd:.2f} approved")
        elif total > hard:
            over.append(f"{v} ${total:.2f} above the ${hard:.0f} hard cap")
        elif total > soft:
            soft_over.append(f"{v} ${total:.2f} above the ${soft:.0f} soft cap")
    today, week, _ = totals(rows)
    loose = round(sum(r["amount"] for r in rows if r["date"] >= since and not r["videos"] and r["amount"] > 0), 2)
    status = "fail" if over else "warn" if (soft_over or note or (loose > 0 and m["warn_on_spend_without_video_tag"])) else "ok"
    parts = [f"Today ${today:.2f}, this week ${week:.2f}. {len(recent)} videos had spend in the last {m['window_days']} days."]
    if over:
        parts.append("Not approved: " + "; ".join(over) + ".")
    if soft_over:
        parts.append("; ".join(soft_over) + ".")
    if loose > 0:
        parts.append(f"${loose:.2f} of the last {m['window_days']} days is not tagged to any video, so no limit covers it.")
    if status == "ok":
        parts.append("All inside what was approved.")
    return [check(cid, "money", name, status, " ".join(parts) + note)]


def office_split(line):
    """splitCsvLine of core-operations-office/modules/ledger/src/ledger.ts. None = the office can't read it."""
    fields, cur, i, n = [], "", 0, len(line)
    while True:
        if i < n and line[i] == '"':
            i, closed = i + 1, False
            while i < n:
                if line[i] == '"':
                    if line[i + 1:i + 2] == '"':
                        cur, i = cur + '"', i + 2
                        continue
                    closed, i = True, i + 1
                    break
                cur, i = cur + line[i], i + 1
            if not closed or (i < n and line[i] != ","):
                return None
        else:
            while i < n and line[i] != ",":
                cur, i = cur + line[i], i + 1
        fields.append(cur)
        cur = ""
        if i >= n:
            return fields
        i += 1
        if i >= n:
            return fields + [""]


def office_view(path):
    """The ledger the way the office reads it (parseLedger in ledger.ts): (rows counted, minus lines left out,
    unreadable lines left out). The last two are lists of amounts, None where no amount can be made out."""
    counted, minus, unread = [], [], []
    seen = False
    with open(path, encoding="utf-8-sig", errors="replace", newline="") as f:
        lines = re.split(r"\r\n|\n|\r", f.read())
    for raw in lines:
        s = raw.strip()
        if not s or s.startswith("#"):
            continue
        if not seen:
            seen = True
            if re.match(r"^date\s*,", s, re.I):
                continue
        f7 = [x.strip() for x in (office_split(raw) or [])]
        amount = re.sub(r"^\$\s*", "", f7[5]) if len(f7) > 5 else ""
        try:
            value = float(amount.replace(",", ""))
        except ValueError:
            value = None
        ok = len(f7) == 7 and f7[3] != ""
        if ok:
            try:
                ok = dt.date.fromisoformat(f7[0]).isoformat() == f7[0]
            except ValueError:
                ok = False
        if ok and re.match(r"^(\d{1,3}(,\d{3})+(\.\d+)?|\d+(\.\d+)?)$", amount) and value <= 1_000_000:
            counted.append({"date": f7[0], "amount": value})
        elif ok and amount.startswith("-"):
            minus.append(value)
        else:
            unread.append(value)
    return counted, minus, unread


def money(x):
    return f"-${-x:.2f}" if x < 0 else f"${x:.2f}"


def left_out(minus, unread):
    """One sentence: what the office does not count."""
    if not minus and not unread:
        return ""
    a, b = (sum(v for v in group if v is not None) for group in (minus, unread))
    return (f" The office leaves out {len(minus)} refund lines ({money(a)}) and {len(unread)} lines it can't read, "
            f"mostly a comma without quotes ({money(b)}).")


def check_ledger():
    """Judges the office's arithmetic, not which lines it chooses to read."""
    cid, name, m = "money:ledger", "Ledger adds up", C["money"]
    try:
        office = get_json(f"http://127.0.0.1:{C['tools']['office_port']}/api/ledger/summary", retry=True)
        theirs = [float(office["todayUsd"]), float(office["weekUsd"]), float(office["lifetimeUsd"])]
    except Exception as e:
        return [check(cid, "money", name, "skip", f"The office's totals can't be read: {why(e)}.")]
    try:
        path = m["ledger"]
        if broken(cid, "money"):
            path = tmp_file("ledger.csv", read_text(path).rstrip("\n") +
                            f"\n{dt.date.fromtimestamp(NOW).isoformat()},00:00:00,test,kie,pretend row,100.00,bent copy\n")
        rows, minus, unread = office_view(path)
    except Exception as e:
        return [check(cid, "money", name, "warn", f"The ledger file can't be read ({type(e).__name__}).")]
    mine = totals(rows)
    tol = m["ledger_tolerance_usd"] + 1e-9
    diff = [f"{label} office ${a:.2f}, file ${b:.2f}" for label, a, b in
            zip(("today", "this week", "all time"), theirs, mine) if abs(a - b) > tol]
    if not diff:
        return [check(cid, "money", name, "ok", f"The office's totals add up: today ${mine[0]:.2f}, week ${mine[1]:.2f}, "
                      f"all time ${mine[2]:.2f}." + left_out(minus, unread))]
    return [check(cid, "money", name, "warn", "The office's totals don't match its own ledger rules: " + "; ".join(diff) + "."
                  + left_out(minus, unread))]


# ---------------------------------------------------------------- P&L

def audit_reason(audit):
    """Whatever the health answer itself says about why the audit failed; "" when it says nothing."""
    for key in ("reason", "message", "error", "summary", "findings", "errors"):
        v = audit.get(key)
        if isinstance(v, list):
            v = "; ".join(str(x.get("title") or x.get("message") or "") if isinstance(x, dict) else str(x) for x in v[:5])
        elif isinstance(v, int) and not isinstance(v, bool):
            v = f"{v} error(s)" if v else ""
        if isinstance(v, str) and v.strip():
            return scrub(v.strip().rstrip("."), 200)
    return ""


def check_pnl():
    cid, name, p = "pnl:server", "P&L server", C["pnl"]
    try:
        if broken(cid, "pnl"):
            old = "2026-01-01 00:00:00"
            h = {"ok": False, "last_sync": {"shopify": {"ran_at": old, "status": "error"}, "meta": {"ran_at": old, "status": "ok"}},
                 "audit": {"status": "fail", "reason": "pretend: ad spend is missing for two days"},
                 "meta_rate_limited_until": "2099-01-01T00:00:00Z"}
        else:
            h = get_json(p["health_url"])
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            return [check(cid, "pnl", name, "skip", f"Its health page now asks for a sign-in (error {e.code}).")]
        return [check(cid, "pnl", name, "fail", f"Not working: it answered error {e.code}.")]
    except Exception as e:
        return [check(cid, "pnl", name, "fail", f"Not working: {why(e)}.")]
    status, problems, notes = "ok", [], []

    def bad(s, text):
        nonlocal status
        status = worst([status, s])
        problems.append(text)

    if h.get("ok") is not True:
        bad("fail", "It says it is not ok.")
    for src, label in (("shopify", "Shopify"), ("meta", "Meta")):
        s = (h.get("last_sync") or {}).get(src)
        try:
            ran = dt.datetime.strptime(s["ran_at"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=dt.timezone.utc).timestamp()
        except Exception:
            bad("warn", f"No {label} sync time to check.")
            continue
        age = NOW - ran
        if age > p["sync_fail_h"] * 3600:
            bad("fail", f"{label} last synced {span(age)} ago.")
        elif age > p["sync_warn_h"] * 3600:
            bad("warn", f"{label} last synced {span(age)} ago.")
        else:
            notes.append(f"{label} synced {span(age)} ago.")
        if s.get("status") != "ok":
            bad("warn", f"The last {label} sync ended with '{str(s.get('status'))[:30]}'.")
    audit = h.get("audit") or {}
    a = audit.get("status")
    if a == p["audit_fail_status"]:
        reason = audit_reason(audit)
        bad("fail", "Its own money audit says FAIL" +
            (f": {reason}." if reason else " (open the P&L's audit to see what is off)."))
    elif a not in ("ok", "pass"):
        bad("warn", f"Its own money audit says '{str(a)[:20]}'.")
    else:
        notes.append("Its own audit passes.")
    until = h.get("meta_rate_limited_until")
    try:
        if until and iso_ts(until) > NOW:
            bad("warn", f"Meta is rate-limiting it until {clock(iso_ts(until))}.")
    except ValueError:
        bad("warn", "Its Meta rate-limit time can't be read.")
    return [check(cid, "pnl", name, status, " ".join(problems + notes))]


def ad_spend_answer():
    """The tracker's comparison, asked at most once an hour. Returns (dict or None, reason, asked_at)."""
    a = C["ad_spend"]
    cache = S.get("ad_spend") or {}
    if cache and NOW - cache.get("at", 0) < a["cache_min"] * 60:
        return cache.get("data"), cache.get("reason"), cache["at"]
    today = dt.date.fromtimestamp(NOW)
    try:
        from zoneinfo import ZoneInfo
        today = dt.datetime.fromtimestamp(NOW, ZoneInfo("America/Toronto")).date()
    except Exception:
        pass                                    # no time-zone data on this Python: the PC itself runs on Toronto time
    data, reason = None, None
    try:
        url = f"{a['url']}?from={today.replace(day=1).isoformat()}&to={today.isoformat()}"
        data = get_json(url, {"Authorization": "Bearer " + token(), "X-Hub-Request": "1"})
        if not isinstance(data, dict) or "meta" not in data or "pnl" not in data:
            data, reason = None, "The answer wasn't what was expected."
    except urllib.error.HTTPError as e:
        reason = "Not available yet (the tracker doesn't have this page)." if e.code == 404 else f"The tracker answered error {e.code}."
    except Exception as e:
        reason = f"The tracker couldn't be asked: {why(e)}."
    CACHE["ad_spend"] = {"at": NOW, "data": data, "reason": reason}
    return data, reason, NOW


def in_currency(amount, cur):
    sign = {"USD": "$", "CAD": "CA$"}.get(cur)
    return f"{sign}{amount:,.2f}" if sign else f"{amount:,.2f} {cur}"


def check_ad_spend():
    cid, name, a = "pnl:ad-spend", "P&L ad spend vs Meta", C["ad_spend"]
    if broken(cid, "pnl"):
        # a fake answer: the P&L's total is short by exactly the second account
        data = {"meta": {"accounts": [{"name": "Account A", "currency": "USD", "spend": 3000},
                                      {"name": "Account B", "currency": "CAD", "spend": 1000},
                                      {"name": "Account C", "currency": "USD", "spend": 100}], "error": None},
                "pnl": {"spend": 3100, "currency": "USD", "error": None}}
        reason, at = None, NOW
    else:
        data, reason, at = ad_spend_answer()
    if data is None:
        return [check(cid, "pnl", name, "skip", reason or "No answer.")]
    meta, pnl = data.get("meta") or {}, data.get("pnl") or {}
    for side, block in (("Meta", meta), ("The P&L", pnl)):
        if block.get("error"):
            return [check(cid, "pnl", name, "skip", f"{side} side reported an error: {str(block['error'])[:200]}")]
    accounts = meta.get("accounts") or []
    if not accounts or pnl.get("spend") is None:
        return [check(cid, "pnl", name, "skip", "The answer holds no accounts or no P&L spend.")]
    fx = a["fx_to_usd"]
    pnl_cur = str(pnl.get("currency")).upper()
    unknown = sorted({str(x.get("currency")).upper() for x in accounts} | {pnl_cur} - set(fx))
    unknown = [c for c in unknown if c not in fx]
    if unknown:
        return [check(cid, "pnl", name, "skip", f"No exchange rate set for {', '.join(unknown)}, so the accounts can't be added up.")]
    rows = [(str(x.get("name") or x.get("id")).strip(), float(x.get("spend") or 0), str(x.get("currency")).upper()) for x in accounts]
    total = sum(spend * fx[cur] for _, spend, cur in rows)
    shown = float(pnl["spend"]) * fx[pnl_cur]
    gap = 100 * abs(shown - total) / total if total else (0 if shown == 0 else 100)
    status = "fail" if gap > a["fail_gap_pct"] else "warn" if gap > a["warn_gap_pct"] else "ok"
    listing = ", ".join(f"{who} {in_currency(spend, cur)}" for who, spend, cur in rows)
    note = f" CAD converted at the P&L's own rate, {fx['CAD']}." if any(cur == "CAD" for _, _, cur in rows) else ""
    return [check(cid, "pnl", name, status, f"This month the P&L shows ${shown:,.2f}; Meta's {len(rows)} accounts add to "
                  f"${total:,.2f} ({listing}). Gap {gap:.1f}%.{note} Asked {span(NOW - at)} ago.")]


# ---------------------------------------------------------------- connections and credits

def check_corehq():
    cid, name = "conn:office-corehq", "Office to Core HQ"
    try:
        j = get_json(f"http://127.0.0.1:{C['tools']['office_port']}/api/corehq/status", retry=True)
    except Exception as e:
        return [check(cid, "connections", name, "fail", f"The office can't say: {why(e)}.")]
    if broken(cid, "connections"):
        j = {"enabled": True, "failures": 5, "lastOkAt": (NOW - 7200) * 1000}
    ok_at, fails = j.get("lastOkAt"), j.get("failures")
    if j.get("enabled") is False:
        return [check(cid, "connections", name, "warn", "The link to Core HQ is switched off in the office.")]
    if not ok_at or NOW - ok_at / 1000 > C["connections"]["corehq_max_age_min"] * 60:
        ago = span(NOW - ok_at / 1000) + " ago" if ok_at else "never"
        return [check(cid, "connections", name, "fail", f"Last good contact with Core HQ: {ago} ({fails} failures in a row).")]
    status = "ok" if fails == 0 else "warn"
    return [check(cid, "connections", name, status, f"Last good contact {span(NOW - ok_at / 1000)} ago, {fails} failures in a row.")]


def aged_status(age, warn_h, fail_h):
    return "fail" if age > fail_h * 3600 else "warn" if age > warn_h * 3600 else "ok"


def check_meta_reads():
    cid, name, c = "conn:meta-reads", "Meta reads", C["connections"]
    b = broken(cid, "connections")
    warn_h, fail_h = (-1, -1) if b else (c["meta_warn_h"], c["meta_fail_h"])
    try:
        j = read_json(c["meta_file"])
        at, failed = float(j["at"]), float(j.get("failed_at") or 0)
    except Exception as e:
        return [check(cid, "connections", name, "skip", f"No record of a successful Meta read ({type(e).__name__}).")]
    age = NOW - at
    status = aged_status(age, warn_h, fail_h)
    detail = f"Last full read of the ad list: {clock(at)} ({span(age)} ago). It reads about once a day."
    if failed > at:
        status = worst([status, "warn"])
        detail += f" A newer try failed at {clock(failed)}."
    try:
        with open(c["meta_log"], "rb") as f:
            f.seek(max(0, os.path.getsize(c["meta_log"]) - 60000))
            lines = f.read().decode("utf-8", errors="replace").splitlines()
        missed = 0
        for line in lines:
            m = re.match(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) account \d+: ", line)
            if m and 0 <= at - local_ts(m.group(1), "%Y-%m-%d %H:%M:%S") < 45 * 60:
                missed += 1
        if missed:
            status = worst([status, "warn"])
            detail += f" In that read {missed} ad account(s) could not be read."
    except OSError:
        pass
    return [check(cid, "connections", name, status, detail)]


def check_shopify_reads():
    cid, name, c = "conn:shopify-reads", "Shopify reads", C["connections"]
    b = broken(cid, "connections")
    warn_h, fail_h = (-1, -1) if b else (c["shopify_warn_h"], c["shopify_fail_h"])
    try:
        at = iso_ts(read_json(c["shopify_file"])["updated"])
    except Exception as e:
        return [check(cid, "connections", name, "skip", f"No record of a successful order read ({type(e).__name__}).")]
    age = NOW - at
    return [check(cid, "connections", name, aged_status(age, warn_h, fail_h),
                  f"Last time store orders were read through the tracker: {clock(at)} ({span(age)} ago).")]


def check_flow():
    cid, name, c = "conn:google-flow", "Google Flow blocks", C["connections"]
    try:
        path = c["runner_state"]
        data = read_json(path)
        if broken(cid, "connections"):
            data["videos"]["pretend"] = {"finished": "BLOCKED: Google Flow says unusual activity"}
            data = read_json(tmp_file("runner_state.json", json.dumps(data)))
        videos = data["videos"]
        ends = {k: str(v.get("finished") or "") for k, v in videos.items() if isinstance(v, dict)}
    except Exception as e:
        return [check(cid, "connections", name, "skip", f"The video runner's record can't be read ({type(e).__name__}).")]
    blocked = {k: v for k, v in ends.items() if v.upper().startswith("BLOCKED")}
    hit = [k for k, v in blocked.items() if c["flow_block_phrase"] in v.lower()]
    if hit:
        return [check(cid, "connections", name, "warn", f"{len(hit)} video(s) are blocked for Google's 'unusual activity': {', '.join(hit)}.")]
    if not any(ends.values()):
        return [check(cid, "connections", name, "skip", "The runner's record holds no end reasons right now.")]
    return [check(cid, "connections", name, "ok", f"No video is blocked for 'unusual activity' ({len(blocked)} blocked for other reasons). "
                  "This reads the runner's record; it does not try Flow itself.")]


def check_no_reading():
    return [check("conn:kie", "connections", "kie connection", "skip", "No free reading; the script never calls them."),
            check("conn:revana", "connections", "Revana connection", "skip", "No free reading; the script never calls them.")]


def check_trendtrack():
    cid, name, c = "credits:trendtrack", "TrendTrack credits", C["credits"]
    warn = 10**9 if broken(cid, "credits") else c["trendtrack_warn_below"]
    for f in sorted(glob.glob(c["trendtrack_glob"]), key=lambda x: os.path.basename(os.path.dirname(x)), reverse=True):
        try:
            j = read_json(f)
            left = j.get("credits_remaining_after")
        except Exception:
            continue
        if isinstance(left, (int, float)):
            day = os.path.basename(os.path.dirname(f))
            return [check(cid, "credits", name, "warn" if left < warn else "ok",
                          f"{left:.0f} credits left at the pull of {day} ({span(NOW - os.path.getmtime(f))} ago); warns under {c['trendtrack_warn_below']}.")]
    return [check(cid, "credits", name, "skip", "No pull has recorded a balance.")]


def check_claude_usage():
    return [check("credits:claude", "credits", "Claude usage", "skip", "No reading a script can trust.")]


# ---------------------------------------------------------------- running, reporting

def log(msg):
    try:
        if LOG.exists() and LOG.stat().st_size > C.get("log_max_bytes", 524288):
            os.replace(LOG, str(LOG) + ".1")
        with LOG.open("a", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + msg + "\n")
    except OSError:
        pass


def notify(title, text):
    """Windows toast. Title and text travel in environment variables: an apostrophe inside a quoted
    PowerShell string (straight or curly) would break the command and no toast would show."""
    ps = (
        "$ErrorActionPreference='Stop';"
        "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] > $null;"
        "$t = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent([Windows.UI.Notifications.ToastTemplateType]::ToastText02);"
        "$t.GetElementsByTagName('text').Item(0).AppendChild($t.CreateTextNode($env:WD_TITLE)) > $null;"
        "$t.GetElementsByTagName('text').Item(1).AppendChild($t.CreateTextNode($env:WD_TEXT)) > $null;"
        "$n = [Windows.UI.Notifications.ToastNotification]::new($t);"
        f"$m = [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('{APPID}');"
        "$m.Show($n); Write-Output ([string]$m.Setting)"
    )
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps], capture_output=True, text=True,
                           env={**os.environ, "WD_TITLE": title, "WD_TEXT": text}, creationflags=NOWINDOW, timeout=40)   # PowerShell needs over 12 s to start when the PC is flat out
    except Exception as e:
        log(f"toast not sent ({type(e).__name__})")
        return False
    setting = (r.stdout or "").strip()
    if r.returncode != 0:
        log("toast not sent (Windows refused it)")
        return False
    if setting and setting != "Enabled":
        log(f"toast sent but Windows notifications are {setting}")
        return False
    return True


def runners(cpu):
    """(group, ids used if it times out, function)"""
    return [
        ("pc", ["pc:memory"], check_memory), ("pc", ["pc:cpu"], lambda: check_cpu(cpu)),
        ("pc", ["pc:disk-c"], check_disks),
        ("tools", ["tool:agents-dashboard"], check_agents), ("tools", ["tool:agents-public"], check_public),
        ("tools", ["tool:core-hub"], check_corehub), ("tools", ["tool:cloud-transcription"], check_cloud),
        ("tools", ["tool:groq-limit"], check_groq), ("tools", ["tool:estrogen-scanner"], check_estrogen),
        ("tools", ["tool:whop"], check_whop), ("tools", ["tool:office"], check_office),
        ("jobs", ["job:list"], check_jobs), ("claude", ["claude:registry"], check_claude),
        ("money", ["money:video-spend"], check_spend), ("money", ["money:ledger"], check_ledger),
        ("pnl", ["pnl:server"], check_pnl), ("pnl", ["pnl:ad-spend"], check_ad_spend),
        ("connections", ["conn:office-corehq"], check_corehq), ("connections", ["conn:meta-reads"], check_meta_reads),
        ("connections", ["conn:shopify-reads"], check_shopify_reads), ("connections", ["conn:google-flow"], check_flow),
        ("connections", ["conn:kie"], check_no_reading),
        ("credits", ["credits:trendtrack"], check_trendtrack), ("credits", ["credits:claude"], check_claude_usage),
    ]


def second_opinion(c):
    """Tools only turn red on the second bad run in a row: this PC is often at 100% and one slow answer
    must not raise a toast. A check that was skipped leaves its count alone."""
    if c["status"] == "skip":
        return
    n = streak(c["id"], c["status"] == "fail")
    if broken(c["id"], "tools"):
        n = 2                                   # --break shows what the second bad run looks like
    if c["status"] == "fail" and n < 2:
        c["status"] = "warn"
        c["detail"] += " Will turn red if the next check agrees."


def collect(only):
    cpu = cpu_sample() if only in (None, "pc") else 0      # first, before our own work adds load
    jobs = [r for r in runners(cpu) if only in (None, r[0])]
    results = [None] * len(jobs)

    def work(i, group, ids, fn):
        try:
            results[i] = fn()
        except Exception as e:
            results[i] = [check(ids[0], group, ids[0], "warn", f"This check crashed ({type(e).__name__}), so it verified nothing.")]

    threads = [threading.Thread(target=work, args=(i, *j), daemon=True) for i, j in enumerate(jobs)]
    for t in threads:
        t.start()
    end = time.time() + C["checks_deadline_s"]
    for t in threads:
        t.join(max(0, end - time.time()))
    out = []
    for i, (group, ids, _) in enumerate(jobs):
        if results[i] is None:
            out.append(check(ids[0], group, ids[0], "warn", "This check took too long, so it verified nothing this time."))
        else:
            out += results[i]
            if group == "tools":
                for c in results[i]:
                    second_opinion(c)
    for c in out:
        c["id"], c["group"], c["name"], c["detail"] = c["id"][:60], c["group"][:40], c["name"][:80], scrub(c["detail"])
    return out[:100]


def post(checks, state):
    body = json.dumps({"at": int(NOW), "host": os.environ.get("COMPUTERNAME", ""), "version": 1, "checks": checks}).encode()
    try:
        http(C["hub_url"], {"Authorization": "Bearer " + token(), "X-Hub-Request": "1", "Content-Type": "application/json"}, data=body)
        state["hub_fails"], state["hub_toasted"] = 0, False
    except Exception as e:
        log(f"hub not reached ({e.code if isinstance(e, urllib.error.HTTPError) else type(e).__name__})")
        state["hub_fails"] = state.get("hub_fails", 0) + 1
        if state["hub_fails"] >= C["hub_fail_toast_after"] and not state.get("hub_toasted"):
            state["hub_toasted"] = notify("Internal watchdog", "Internal watchdog can't report to Core HQ")


def alert(checks, state):
    told = state.get("fail_toasts", {})
    for c in checks:
        if c["status"] in ("ok", "warn"):
            told.pop(c["id"], None)
    due = [c for c in checks if c["status"] == "fail" and NOW - told.get(c["id"], 0) >= C["toast_repeat_h"] * 3600]
    if due:
        text = f"{len(due)} problem{'s' if len(due) > 1 else ''}: " + "; ".join(f"{c['name']}: {c['detail']}" for c in due)
        if notify("Internal systems alert", text[:240]):
            for c in due:
                told[c["id"]] = NOW
            log(f"toast shown for {len(due)} failing check(s)")
    state["fail_toasts"] = told


def save_state(state):
    tmp = str(STATE) + ".new"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f)
    os.replace(tmp, STATE)


class PMC(ctypes.Structure):
    _fields_ = [("cb", ctypes.c_ulong), ("faults", ctypes.c_ulong)] + [(n, ctypes.c_size_t) for n in
                ("peak_ws", "ws", "qpp", "qp", "qnp", "qn", "pf", "peak_pf")]


def peak_mb():
    try:
        k, p = ctypes.windll.kernel32, PMC()
        p.cb = ctypes.sizeof(p)
        k.GetCurrentProcess.restype = ctypes.c_void_p
        k.K32GetProcessMemoryInfo.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong]
        k.K32GetProcessMemoryInfo(k.GetCurrentProcess(), ctypes.byref(p), p.cb)
        return p.peak_ws / 1048576
    except Exception:
        return 0


def main():
    global BREAK, NOW
    started = time.time()
    args = sys.argv[1:]

    def value(flag):
        if flag not in args:
            return None
        i = args.index(flag)
        if i + 1 >= len(args):
            raise SystemExit(f"{flag} needs a value")
        return args[i + 1]

    C.update(read_json(CONFIG))
    if "--test" in args:
        sent = notify("Internal watchdog: test", "This is what an alert looks like. Nothing is wrong.")
        log("test notification " + ("sent" if sent else "NOT sent"))
        if sys.stdout:
            print("test toast " + ("sent" if sent else "NOT sent (see watchdog.log)"))
        return 0 if sent else 1
    BREAK = value("--break")
    dry = "--dry" in args or BREAK is not None          # a bent run must never reach the hub or toast
    only = value("--only")
    if only:
        only = next((k for k, v in GROUPS.items() if only.lower() in (k, v.lower())), None)
        if only is None:
            raise SystemExit("--only takes one of: " + " ".join(GROUPS))
    NOW = time.time()
    try:
        S.update(read_json(STATE))
    except (OSError, ValueError):
        pass
    checks = collect(only)
    if BREAK and BREAK.lower() != "all":
        hit = [c for c in checks if broken(c["id"], next(k for k, v in GROUPS.items() if v == c["group"]))]
        if not hit and sys.stdout:
            print(f"--break {BREAK}: no check or group by that name")
    overall = worst(c["status"] for c in checks)
    bad = [c for c in checks if c["status"] in ("warn", "fail")]
    took = time.time() - started
    tag = f"(dry{' break=' + BREAK if BREAK else ''}) " if dry else ""
    log(f"{tag}overall={overall} checks={len(checks)} took={took:.1f}s peak={peak_mb():.0f}MB"
        + "".join(f" | {c['status']} {c['id']}: {c['detail'][:160]}" for c in bad))
    state = dict(S)
    state.update(CACHE)             # only ever real readings, so kept on every run: that is what holds "once an hour"
    if not dry:
        state["streaks"] = {**state.get("streaks", {}), **STREAKS}
        if only is None:
            post(checks, state)
        alert(checks, state)
        if only is None:
            state["last_real_run"] = int(time.time())   # tracker_alarm.py watches this: who watches the watchdog
    if CACHE or not dry:
        save_state(state)
    if dry and sys.stdout:
        sys.stdout.reconfigure(errors="replace")
        print("check id | status | detail")
        print("-" * 100)
        for c in checks:
            print(f"{c['id']} | {c['status']} | {c['detail']}")
        count = {s: sum(c["status"] == s for c in checks) for s in ("ok", "warn", "fail", "skip")}
        print("-" * 100)
        print(f"overall={overall} " + " ".join(f"{k}={v}" for k, v in count.items())
              + f" | run time {time.time() - started:.1f}s | peak memory {peak_mb():.0f} MB")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except Exception as e:                              # pythonw shows nothing: at least leave a line
        log(f"run crashed ({type(e).__name__}: {str(e)[:120]})")
        raise
