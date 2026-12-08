"""Which resorts to check this run, kept inside the Apify budget (called by run.py every hour).

What this is for: a picture of what each resort is running, when, and with what message - sale pushes, pass
launches, price deadlines. Meta (Facebook/Instagram) carries the creative and the messaging, and it only shows ads
that are live right now, so a missed Meta check loses those ads for good. Google search ads are mostly plain text
and Google keeps their history, so Google is kept to a cheap overview.

Meta: days between checks, by group (roster.py), normal / sale season (SEASONS below):
  prospect   4 / 3      your top 25
  benchmark  7 / 3      Vail, Ikon, Epic and the other trend-setters
  mid        7 / 5
  low        14 / 7
  A resort that has shown no Meta ads for QUIET_DAYS (after 2+ checks) is checked half as often, at most every
  28 days, so the money goes to resorts that are actually advertising. A meta_every value in priority.csv
  overrides all of this for that resort (e.g. Aspen Snowmass, Sun Valley: 14).
Google: each resort every 2 / 4 / 6 / 12 weeks by group (8+ weeks where the atlas found no Google ads). The list
of a resort's Google ads and their first / last shown dates comes free (gfree.py); Apify is paid only for the text
of a few new ads per check (GOOGLE_NEW), newest first, and Google's share of the month is capped (GOOGLE_BUDGET).
If the free listing fails, a small paid search (same cap) runs instead.

Each run takes every due Meta check first (prospects, then the other groups; within a group, resorts never checked
on Meta come first), then Google, up to MAX_JOBS Apify jobs; the next hourly run carries on.

Budget: enough for every Meta check still due before the Apify period resets is kept back (meta_reserve());
Google only spends above that, and never more than GOOGLE_BUDGET a period. Meta may use the reserve. So when
credit runs low, Google pauses first and Meta keeps going until the period resets. Apify's own limit (the $19
plan) always caps it. data/collect_state.json records what the last run could and couldn't do (health.py reads it).
A job that fails is skipped for the rest of the day (data/collect_fails.json) so it can't eat the budget.
"""
import csv
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta

import requests

import collect
import gfree
import library
import roster

BUDGET = float(os.environ.get("APIFY_MONTHLY_BUDGET") or 18.8)  # just under the $19 plan's limit
MAX_JOBS = int(os.environ.get("MAX_JOBS_PER_RUN") or 60)
GROUPS = ("prospect", "benchmark", "mid", "low")  # most important first
META_DAYS = {"prospect": (4, 3), "benchmark": (7, 3), "mid": (7, 5), "low": (14, 7)}  # (normal, sale season)
GOOGLE_DAYS = {"prospect": 14, "benchmark": 28, "mid": 42, "low": 84}
GOOGLE_NEW = {"prospect": 15, "benchmark": 10, "mid": 6, "low": 4}  # most new Google ads paid for per check
GOOGLE_BUDGET = float(os.environ.get("GOOGLE_MONTHLY_BUDGET") or 4.0)  # most Google may cost per Apify period
BILL = 1.37  # Apify bills about this much more than runs.csv logs (Nov 12 - Dec 8 2026: $18.70 billed, $13.70 logged)
# Sale seasons (month-day, inclusive): Meta is checked more often. Edit freely.
SEASONS = [("02-20", "05-31", "spring: pass launches, early-bird deadlines, spring sales"),
           ("08-15", "12-15", "fall: pass price deadlines, Black Friday / Cyber Monday, holiday trips")]
QUIET_DAYS, QUIET_MAX = 45, 28
NO_GOOGLE_EVERY = 56
META_RESERVE = float(os.environ.get("APIFY_META_RESERVE") or 1.5)  # the least kept back for Meta, whatever meta_reserve() says
META_TYPICAL = 0.008  # a Meta check's usual billed cost (Nov-Dec 2026: $0.0047 logged, ~$0.0065 billed), with room to spare
FIRST_DAYS, META_CAP = 120, 150
PASS_META_CAP = 500  # Ikon / Epic run ~300 live Meta ads
# A job's likely worst cost, for the budget check. Apify bills about 40% more than runs.csv logs
# (Nov 2026: Google ~$0.0022 per ad billed), so these are set from the bill, not the log.
EST = {"meta": 0.03, "meta_pass": 0.5, "google_ad": 0.0025, "google_run": 0.005}
ALERTS = os.path.join(library.DATA, "alerts.json")  # when the 'Meta is broken' email last went out
FAILS = os.path.join(library.DATA, "collect_fails.json")
EMPTY = os.path.join(library.DATA, "meta_empty.json")  # {meta:slug: [days its Meta check came back empty]}
SUSPECT = os.path.join(library.DATA, "meta_suspect.json")  # resorts with recent Meta ads whose checks now come back empty
STATE = os.path.join(library.DATA, "collect_state.json")  # what the last collection could and couldn't do


def season(day):
    """The sale season a date falls in (its description), or ''."""
    md = day.strftime("%m-%d")
    for a, b, what in SEASONS:
        if (a <= md <= b) if a <= b else (md >= a or md <= b):
            return what
    return ""


_ACT = {}


def meta_activity():
    """{slug: (date of the latest Meta check that found ads or None, number of Meta checks)} - one pass over the raw
    files, cached for the run (a check saved later in the run only matters from the next run on)."""
    if _ACT:
        return _ACT
    act = _ACT
    for d, slug, path in library.raw_files("meta"):
        last, n = act.get(slug, (None, 0))
        if any(isinstance(a, dict) and not a.get("checked_empty") for a in library.read_raw(path)):
            last = d
        act[slug] = (last, n + 1)
    return act


def meta_days(r, day, act):
    """Days between this resort's Meta checks on that day."""
    if r.get("meta_every"):
        return int(r["meta_every"])
    normal, busy = META_DAYS.get(r.get("group"), META_DAYS["low"])
    days = busy if season(day) else normal
    last, n = act.get(r["slug"], (None, 0))
    if n >= 2 and (not last or (day - date.fromisoformat(last)).days > QUIET_DAYS):
        days = min(QUIET_MAX, days * 2)  # quiet: no Meta ads for a while
    return days


def google_days(r):
    days = GOOGLE_DAYS.get(r.get("group"), GOOGLE_DAYS["low"])
    return max(days, NO_GOOGLE_EVERY) if r.get("google_known") == "no" else days


def google_new(r):
    return GOOGLE_NEW.get(r.get("group"), GOOGLE_NEW["low"])


def google_spend(since):
    """Google's billed cost (est.) since the start of the Apify period."""
    tot = 0.0
    try:
        with open(os.path.join(library.DATA, "runs.csv"), newline="", encoding="utf-8") as f:
            for r in csv.DictReader(f):
                if r["label"].startswith("google:") and (r.get("started") or "")[:10] >= since and r.get("status") != "REUSED":
                    tot += float(r.get("cost_usd") or 0)
    except (FileNotFoundError, ValueError):
        pass
    return tot * BILL


def month_spend(today):
    m, tot = today.strftime("%Y-%m"), 0.0
    try:
        with open(os.path.join(library.DATA, "runs.csv"), newline="", encoding="utf-8") as f:
            for r in csv.DictReader(f):
                if (r.get("started") or "")[:7] == m and r.get("status") != "REUSED":
                    tot += float(r.get("cost_usd") or 0)
    except (FileNotFoundError, ValueError):
        pass
    return tot


def apify_limits(token):
    """(monthly limit, used this billing cycle, cycle start date, cycle end date) from the Apify account; None for
    anything it couldn't read."""
    try:
        d = requests.get(f"{collect.API}/users/me/limits", params={"token": token}, timeout=30).json()["data"]
        start = end = None
        try:
            start = date.fromisoformat(d["monthlyUsageCycle"]["startAt"][:10])
            end = date.fromisoformat(d["monthlyUsageCycle"]["endAt"][:10])
        except Exception:
            pass
        return float(d["limits"]["maxMonthlyUsageUsd"]), float(d["current"]["monthlyUsageUsd"]), start, end
    except Exception as e:
        print("  Apify limits not read:", str(e)[:120])
        return None, None, None, None


def meta_reserve(today, period_end, act=None):
    """Dollars to keep back for the Meta checks still due before the Apify period resets (sale seasons included)."""
    act = act if act is not None else meta_activity()
    days_left = max(1, ((period_end - today).days + 1) if period_end else 15)
    n = 0.0
    for r in roster.load():
        if not r.get("meta_page_id"):
            continue
        pages = str(r["meta_page_id"]).count(";") + 1
        n += pages * sum(1 / meta_days(r, today + timedelta(days=i), act) for i in range(days_left))
    return max(META_RESERVE, round(n * META_TYPICAL, 2))


def last_checks():
    last = {}
    for p in ("meta", "google"):
        for d, slug, _ in library.raw_files(p):
            if d > last.get((p, slug), ""):
                last[(p, slug)] = d
    return last


def due(now, platforms=("meta", "google"), force=False, act=None):
    """[(priority, platform, resort, last check date or None)] due now, most important first."""
    today, last, jobs = now.date(), last_checks(), []
    act = act if act is not None else meta_activity()
    for r in roster.load():
        weekly = r.get("tier") == "weekly"
        rank = roster.num(r.get("priority_rank")) or roster.num(r.get("atlas_rank")) or 999
        g = GROUPS.index(r.get("group") if r.get("group") in GROUPS else "low")
        for p in platforms:
            if not (r.get("meta_page_id") if p == "meta" else r.get("domain")):
                continue
            d = last.get((p, r["slug"]))
            age = (today - date.fromisoformat(d)).days if d else 999
            days = meta_days(r, today, act) if p == "meta" else google_days(r)
            # checks land at any hour, so long gaps get a day's slack; short ones (3-5 days) don't, or they'd shrink
            ok = (force and weekly and p == "meta" and age >= 1) or age >= (days - 1 if days >= 7 else days)
            if ok:
                if p == "meta":  # every Meta check before any Google check (see the top of this file)
                    order = 0 if weekly else 1 + g
                    fresh = 0 if not d else 1  # never checked on Meta: no data at all yet, so first in its group
                else:
                    order = 10 + g
                    fresh = 0 if d else 1
                jobs.append(((order, fresh, -age if d else rank), p, r, d))
    jobs.sort(key=lambda j: j[0])
    return jobs


def mark(st, now, platforms, fails, paused=()):
    """The Monday report waits (st meta_last / google_last) until no top-25 resort's check is overdue (past its
    interval, not just due: with 3-4 day Meta checks something is nearly always due).
    paused: platforms out of budget this period - the report goes out without waiting for them."""
    if now.weekday() == 0 and now.hour < 12:
        return
    act = meta_activity()

    def overdue(j):
        _, p, r, d = j
        if not d:
            return True
        days = meta_days(r, now.date(), act) if p == "meta" else google_days(r)
        return (now.date() - date.fromisoformat(d)).days > days

    left = [j for j in due(now, platforms) if j[2].get("tier") == "weekly" and f"{j[1]}:{j[2]['slug']}" not in fails
            and overdue(j)]
    for p in platforms:
        if p in paused or not any(j[1] == p for j in left):
            st[f"{p}_last"] = now.date().isoformat()


def last_meta_ads(slug):
    """(date, number of ads) of this resort's latest Meta check that found ads, or (None, 0)."""
    best = (None, 0)
    for d, sl, path in library.raw_files("meta"):
        if sl == slug:
            n = sum(1 for a in library.read_raw(path) if isinstance(a, dict) and not a.get("checked_empty"))
            if n:
                best = (d, n)
    return best


def ad_library_link(r):
    pid = str(r.get("meta_page_id") or "").split(";")[0].strip()
    return (f"https://www.facebook.com/ads/library/?active_status=active&ad_type=all&country={r.get('country') or 'US'}"
            f"&view_all_page_id={pid}")


def flag_suspect(suspects, r, today, empty):
    """Keeps data/meta_suspect.json: resorts whose Meta check came back empty although they had Meta ads in the
    last 35 days. Sometimes they really stopped; sometimes the scraper missed live ads (Telluride, Dec 2026).
    The weekly report lists them with an Ad Library link so you can look."""
    slug = r["slug"]
    if not empty:
        suspects.pop(slug, None)
        return
    d, n = last_meta_ads(slug)
    if d and (date.fromisoformat(today) - date.fromisoformat(d)).days <= 35:
        e = suspects.setdefault(slug, {"name": r.get("resort") or slug, "empty_since": today})
        e.update({"last_ads": d, "ads_then": n, "last_empty": today, "link": ad_library_link(r)})


_KNOWN, _LOCK = {}, __import__("threading").Lock()


def known_google(slug):
    """Creative ids this resort's earlier Google checks already bought full details for (not free listing rows)."""
    with _LOCK:
        if not _KNOWN:
            _load_known()
        return _KNOWN.setdefault(slug, set())


def _load_known():
    if not _KNOWN:
        for d, sl, path in library.raw_files("google"):
            ids = _KNOWN.setdefault(sl, set())
            for a in library.read_raw(path):
                if a.get("creativeId") and not a.get("_listing"):
                    ids.add(str(a["creativeId"]))
        _KNOWN["_loaded"] = set()


def google_free(r, d, since, token, label, now):
    """A Google check that only pays for new ads: free listing, then Apify for creatives we don't have yet.
    Returns (items, run info) like collect.run_actor; items mix paid detail rows and free listing rows."""
    country = r.get("country") or "US"
    listed = gfree.list_creatives(r["domain"], country)
    recent = [x for x in listed if (x.get("lastShown") or "")[:10] >= since.isoformat()]
    known = known_google(r["slug"])
    new = sorted((x for x in recent if x["creativeId"] not in known), key=lambda x: x.get("firstShown") or "", reverse=True)
    cap = google_new(r)  # a few new ads' text per check is enough for the overview
    buy = new[:cap]
    stamp = now.strftime("%Y-%m-%dT%H:%M:%S.000Z")
    info = {"label": label, "actor": "gfree (free listing)", "run_id": "", "status": "SUCCEEDED", "items": 0,
            "cost_usd": 0, "started": stamp, "finished": stamp}
    items = []
    if buy:
        try:
            got, info = collect.run_actor(collect.GOOGLE_ACTOR, gfree.details_input(buy, country), token, label)
        except Exception as e:
            raise gfree.ListingFailed(f"details for new ads failed: {str(e)[:120]}")
        if info["status"] != "SUCCEEDED":
            collect.append_runs([info])  # log what that attempt cost before the paid domain search runs
            raise gfree.ListingFailed(f"details for new ads came back {info['status']}")
        items = [x for x in got if isinstance(x, dict) and x.get("creativeId")]
        if not items:
            print(f"::warning::{label}: Apify returned no details for {len(buy)} new ads - they will be retried next check")
    have = {str(x.get("creativeId")) for x in items}
    # listing rows only for ads already in the library (to move their last-shown date); new ads that weren't
    # bought this time (over the cap, or Apify failed) wait for the next check instead of showing up blank
    items += [x for x in recent if x["creativeId"] in known and x["creativeId"] not in have]
    with _LOCK:
        known |= have
    info["items"] = len(items)
    print(f"  {label}: {len(listed)} ads listed free, {len(recent)} shown since {since}, {len(new)} new, "
          f"paid details for {len(have)}" + (f" ({len(new) - len(buy)} more next check)" if len(new) > len(buy) else "")
          + f", ${info['cost_usd']}")
    return items, info


def meta_alert(infos, today):
    """Emails you once a day while Meta collection has looked broken for 2+ days, and once when it works again."""
    try:
        metas = [i for i in infos if i["label"].startswith("meta:")]
        if not metas:
            return
        good = [i for i in metas if i["status"] == "SUCCEEDED" and i["items"]]
        errors = [i for i in metas if i["status"] != "SUCCEEDED"]
        passes = [i for i in metas if i["label"] in ("meta:ikon-pass", "meta:epic-pass") and i["status"] == "SUCCEEDED" and not i["items"]]
        broken = (len(metas) >= 5 and not good) or len(errors) >= max(3, len(metas) // 2) or bool(passes)
        st = library.load_json(ALERTS, {})
        mail = __import__("mailer").send_email
        if broken:
            st["meta_down_since"] = st.get("meta_down_since") or today
        # a day or two of blocking usually clears by itself: email once it has lasted 2+ days
        long_down = broken and (date.fromisoformat(today) - date.fromisoformat(st["meta_down_since"])).days >= 2
        if long_down and st.get("meta_sent") != today:
            why = (f"{len(errors)} of {len(metas)} Meta checks failed outright" if errors else
                   f"{len(metas) - len(good)} of {len(metas)} Meta checks came back with no ads, which usually means Facebook is blocking the scraper")
            if passes and not errors:
                why += " (even Ikon / Epic, which always have ads running)"
            lines = [f"Meta collection looks broken ({today}): {why}.", "",
                     f"Scraper in use: {collect.META_ACTOR} (META_ACTOR in collect.py)", "", "Checks this run:"]
            lines += [f"  {i['label']}: {i['status']}, {i['items']} ads" + (f", https://console.apify.com/view/runs/{i['run_id']}" if i.get("run_id") else "") for i in metas[:12]]
            lines += ["", "What to check:",
                      "  1. Open one of the Apify runs above and read the end of its log (blocked? login wall? out of credit?).",
                      "  2. Apify > Billing: is this month's usage limit or credit used up?",
                      "  3. Try the scraper by hand on one resort in the Apify console. If Facebook blocks it, switch to another Ad Library scraper and change META_ACTOR in collect.py.",
                      "", "Meanwhile Google collection, the site and the Monday report keep going. Meta ads still running when it's fixed are picked up then; ads that start and stop while it's down are missed.",
                      "You get one of these a day while it stays broken, and one email when it works again."]
            if mail("Ad tracker: Meta collection isn't working", "\n".join(lines)):
                st["meta_sent"] = today
            st["meta_down_since"] = st.get("meta_down_since") or today
        elif good and not broken and st.get("meta_down_since"):
            if st.get("meta_sent"):  # only if you were told it was broken
                mail("Ad tracker: Meta collection is working again",
                     f"Meta is back as of {today}: {len(good)} of {len(metas)} checks returned ads. It was down since {st['meta_down_since']}.")
            st.pop("meta_down_since", None)
            st.pop("meta_sent", None)
        library.save_json(ALERTS, st, indent=1)
    except Exception as e:
        print(" Meta alert check failed:", str(e)[:150])


def run(st, now, platforms=("meta", "google"), force=False):
    """Collect whatever is due, within budget. force: re-check the weekly resorts now (manual runs)."""
    today = now.date().isoformat()
    fails = {k: v for k, v in library.load_json(FAILS, {}).items() if v == today}
    zeros = library.load_json(EMPTY, {})
    suspects = library.load_json(SUSPECT, {})
    jobs = [j for j in due(now, platforms, force) if f"{j[1]}:{j[2]['slug']}" not in fails]
    if not jobs:
        print("No collection due")
        library.save_json(STATE, {**library.load_json(STATE, {}), "checked": now.isoformat(timespec="minutes"),
                                  "paused": {}, "jobs_due": 0, "jobs_run": 0}, indent=1)
        return mark(st, now, platforms, fails)
    token = os.environ.get("APIFY_TOKEN")
    if not token:
        print("APIFY_TOKEN is not set - no collection")
        return
    cap, used, period_start, period_end = apify_limits(token)
    budget = min(BUDGET, cap) if cap else BUDGET
    spent = used if used is not None else month_spend(now.date())  # Apify's own figure for this billing period
    reserve = meta_reserve(now.date(), period_end)
    g_left = GOOGLE_BUDGET - google_spend((period_start or now.date().replace(day=1)).isoformat())
    left, picked, starved = budget - spent, [], {}
    for _, p, r, d in jobs:
        if p == "meta":
            est = EST["meta_pass" if r.get("state") == "PASS" else "meta"] * max(1, str(r.get("meta_page_id") or "").count(";") + 1)
            room = left  # Meta may use the reserve
        else:
            est = EST["google_run"] + EST["google_ad"] * google_new(r)
            room = min(left - reserve, g_left)  # Google: only above the Meta reserve, and within its own cap
        if len(picked) < MAX_JOBS and est <= room:
            left -= est
            if p == "google":
                g_left -= est
            picked.append((p, r, d))
        elif est > room:
            starved[p] = ("Google's monthly cap reached" if p == "google" and g_left < est <= left - reserve
                          else "Apify credit low")
    wait = len(jobs) - len(picked)
    print(f"Collection: {len(jobs)} jobs due ({sum(j[2].get('tier') == 'weekly' for j in jobs)} weekly), running {len(picked)}; "
          f"Apify ${spent:.2f} used of ${budget:.2f} this period"
          + (f" (resets after {period_end})" if period_end else "") + f", ${reserve:.2f} kept for Meta, "
          f"${max(0, g_left):.2f} left of Google's ${GOOGLE_BUDGET:.2f}" + (f"; sale season ({season(now.date())})" if season(now.date()) else "")
          + (f"; {wait} wait for the next run / period" if wait else "")
          + "".join(f"; {p} paused: {why}" for p, why in starved.items()))
    library.save_json(STATE, {"checked": now.isoformat(timespec="minutes"), "spent": round(spent, 2), "budget": budget,
                              "period_end": period_end.isoformat() if period_end else None,
                              "meta_reserve": reserve, "google_left": round(max(0, g_left), 2),
                              "paused": starved, "jobs_due": len(jobs), "jobs_run": len(picked)}, indent=1)
    # a platform the budget has run out for doesn't hold up the Monday report
    paused = tuple(p for p in starved if not any(x[0] == p for x in picked))
    if not picked:
        return mark(st, now, platforms, fails, paused)

    gfree_failed = []

    def work(job):
        p, r, d = job
        label = f"{p}:{r['slug']}"
        if p == "meta":
            actor, payload = collect.META_ACTOR, collect.meta_input(r, PASS_META_CAP if r.get("state") == "PASS" else META_CAP)
        else:
            since = (date.fromisoformat(d) - timedelta(days=3)) if d else (now.date() - timedelta(days=FIRST_DAYS))
            actor, payload = collect.GOOGLE_ACTOR, collect.google_input(r, google_new(r), since.isoformat())
        try:
            if p == "google":
                try:  # free listing first; Apify only for ads the library hasn't got (gfree.py)
                    items, info = google_free(r, d, since, token, label, now)
                except gfree.ListingFailed as e:
                    gfree_failed.append(label)
                    print(f"  {label}: free listing failed ({e}) - small paid search instead ({google_new(r)} ads)")
                    items, info = collect.run_actor(actor, payload, token, label)
            else:
                items, info = collect.run_actor(actor, payload, token, label)
        except Exception as e:
            print(f"  {label} failed: {str(e)[:200]}")
            fails[label] = today
            return {"label": label, "actor": actor, "status": "ERROR", "items": 0, "cost_usd": 0,
                    "run_id": "", "started": "", "finished": ""}
        if info["status"] == "SUCCEEDED" and p == "meta":
            with _LOCK:
                flag_suspect(suspects, r, today, not items)
        if info["status"] == "SUCCEEDED" and p == "meta" and not items:
            seen = zeros.setdefault(label, [])
            if today not in seen:
                seen.append(today)
            if len(seen) < 3:  # usually Facebook blocking the scraper, not a resort without ads: retry tomorrow
                print(f"  {label}: no Meta ads returned - treated as blocked, retry tomorrow")
                fails[label] = today
                return info
            items = [{"checked_empty": True}]  # empty on 3 different days: really no Meta ads now
        elif p == "meta" and items:
            zeros.pop(label, None)
        if info["status"] == "SUCCEEDED":
            collect.save_raw(p, r["slug"], items, today)
        else:  # half-finished: don't save it (it would end ads that are still running); retry tomorrow
            fails[label] = today
        return info

    with ThreadPoolExecutor(max_workers=3) as ex:
        infos = list(ex.map(work, picked))
    collect.append_runs(infos)
    library.save_json(FAILS, fails, indent=1)
    library.save_json(EMPTY, zeros, indent=1)
    library.save_json(SUSPECT, suspects, indent=1)
    library.save_json(STATE, {**library.load_json(STATE, {}), "gfree_failed": len(gfree_failed),
                              "google_checks": sum(1 for p, _, _ in picked if p == "google")}, indent=1)
    meta_alert(infos, today)  # emails you when Meta collection breaks, and when it's back
    metas = [i for i in infos if i["label"].startswith("meta:") and i["status"] == "SUCCEEDED"]
    if len(metas) >= 3 and not any(i["items"] for i in metas):
        print("::warning::Meta returned no ads for any resort this run - Facebook is probably blocking the scraper")
    cost = sum(float(i["cost_usd"] or 0) for i in infos)
    print(f"Collected {sum(i['items'] for i in infos)} ads in {len(infos)} jobs, Apify ${cost:.2f}, "
          f"{sum(i['status'] != 'SUCCEEDED' for i in infos)} failed")
    mark(st, now, platforms, fails, paused)
