"""Emails you when something has been stuck for a few days (run by run.py at the end of every run).

A couple of days of stutter is normal (GitHub skipping runs, Gemini busy, a scraper hiccup) and sorts itself
out, so most problems only email once they've lasted ALERT_DAYS in a row. Running out of Apify credit and a
missing weekly report email straight away. One email lists everything that's stuck; while a problem lasts it's
repeated every REMIND_DAYS, and you get one more email when it clears.

Checks:
  meta_stale    no Meta check has returned ads for ALERT_DAYS (emails right away: the wait is built in)
  meta_behind   5+ resorts' Meta checks overdue (past their interval by more than a day) or never done
  google_behind 10+ resorts' Google checks more than 3 days overdue (not counting a pause for Google's own cap)
  google_free   the free Google listing (gfree.py) failing for most checks - each then costs a small paid search
  credit        Apify credit too low for Meta checks (until the period resets)
  ai_backlog    ads waiting for AI tags or video notes
  images        new Meta ads (last 7 days) without a saved picture - Facebook's links expire in ~5 days
  report        no weekly report by Thursday 14:00 UTC
  instagram     the Instagram tracker (Resort-Account-Tracking) hasn't finished a run in a day
The ad tracker itself stopping is caught from the other side: the Instagram tracker watches this repo.

State: data/health.json {"open": {key: {"since", "msg", "mailed"}}}
Run:  python health.py          (check and email if due)
      python health.py --dry    (print what it would say, no email)
"""
import os
import sys
from datetime import date, datetime, timedelta, timezone

import requests

import library

STATE = os.path.join(library.DATA, "health.json")
ALERT_DAYS, REMIND_DAYS = 3, 3
NOW_KEYS = {"credit", "report", "meta_stale"}  # email as soon as found (meta_stale already means 3 days without Meta ads)
TITLES = {"meta_stale": "Meta checks are returning ads", "meta_behind": "Meta checks are caught up",
          "google_behind": "Google checks are caught up", "google_free": "Google's free listing works",
          "credit": "Apify credit is back (Meta and Google running)", "ai_backlog": "AI tags are caught up",
          "images": "New Meta ads' pictures are being saved", "instagram": "The Instagram tracker is running"}
# the weekly report: no 'working again' email (a new week starting would look like a fix)
OTHER_REPO, OTHER_WORKFLOW = "deanisaac06/Resort-Account-Tracking", "track.yml"
SITE = "https://github.com/deanisaac06/Ski-Area-Ad-Tracking/actions"


def _runs():
    import csv
    try:
        with open(os.path.join(library.DATA, "runs.csv"), newline="", encoding="utf-8") as f:
            return list(csv.DictReader(f))
    except FileNotFoundError:
        return []


def other_tracker_last_success():
    """When the Instagram tracker last finished a run successfully (UTC datetime), or None if GitHub didn't say."""
    h = {"Accept": "application/vnd.github+json"}
    tok = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if tok:
        h["Authorization"] = f"Bearer {tok}"
    try:
        r = requests.get(f"https://api.github.com/repos/{OTHER_REPO}/actions/workflows/{OTHER_WORKFLOW}/runs",
                         params={"status": "success", "per_page": 1}, headers=h, timeout=30)
        runs = r.json().get("workflow_runs") or []
        return datetime.fromisoformat(runs[0]["updated_at"].replace("Z", "+00:00")) if runs else None
    except Exception as e:
        print(" Health: Instagram tracker status not read:", str(e)[:120])
        return None


def problems(now):
    """{key: message} for everything wrong right now."""
    import cadence
    import roster
    out, today = {}, now.date()
    runs = _runs()
    state = library.load_json(cadence.STATE, {})
    paused = state.get("paused") or {}

    # Meta returning ads at all
    good = [r["started"][:10] for r in runs if r["label"].startswith("meta:") and r.get("status") == "SUCCEEDED"
            and int(r.get("items") or 0) > 0 and r.get("started")]
    last = max(good) if good else None
    if not last or (today - date.fromisoformat(last)).days >= ALERT_DAYS:
        out["meta_stale"] = (f"No Meta check has returned any ads since {last or 'ever'}. Usually Facebook blocking "
                             f"the scraper ({cadence.collect.META_ACTOR}) or Apify credit running out.")

    # overdue checks
    last_checks, act = cadence.last_checks(), cadence.meta_activity()
    meta_late, google_late = [], []
    for r in roster.load():
        if r.get("meta_page_id"):
            d = last_checks.get(("meta", r["slug"]))
            if not d or (today - date.fromisoformat(d)).days > cadence.meta_days(r, today, act) + 1:
                meta_late.append(r.get("resort") or r["slug"])
        if r.get("domain"):
            d = last_checks.get(("google", r["slug"]))
            if d and (today - date.fromisoformat(d)).days > cadence.google_days(r) + 3:
                google_late.append(r.get("resort") or r["slug"])
    if len(meta_late) >= 5:
        out["meta_behind"] = (f"{len(meta_late)} resorts' Meta checks are overdue or have never run, e.g. "
                              + ", ".join(meta_late[:8]) + ". Meta ads that start and stop in the gap are lost.")
    if len(google_late) >= 10 and paused.get("google") != "Google's monthly cap reached":
        out["google_behind"] = f"{len(google_late)} resorts' Google checks are more than 3 days overdue, e.g. " + ", ".join(google_late[:8]) + "."
    if state.get("google_checks") and state.get("gfree_failed", 0) * 2 > state["google_checks"]:
        out["google_free"] = (f"Google's free ad listing failed for {state['gfree_failed']} of {state['google_checks']} "
                              "Google checks in the last run (gfree.py). Each one fell back to a small paid search, so "
                              "Google costs more and known ads' last-shown dates stop updating.")

    if paused.get("meta"):
        out["credit"] = (f"Apify credit is too low for Meta checks: ${float(state.get('spent') or 0):.2f} used of "
                         f"${float(state.get('budget') or 0):.2f}. "
                         f"Meta and Google are paused until the Apify period resets"
                         + (f" after {state['period_end']}" if state.get("period_end") else "")
                         + ". Raising the Apify limit (Apify > Billing > Limits) would restart them sooner.")

    b = library.load_json(os.path.join(library.DATA, "backlog.json"), {})
    if b.get("tags_left") or b.get("video_notes_left"):
        out["ai_backlog"] = (f"{b.get('tags_left', 0)} ads are waiting for AI tags and {b.get('video_notes_left', 0)} "
                             "videos for notes. Usually Gemini, Groq and Cloudflare all refusing (keys or limits).")

    try:
        ads, _ = library.build_ads()
        media = library.load_json(library.MEDIA, {})
        cut = (today - timedelta(days=7)).isoformat()
        recent = [k for k, a in ads.items() if a.get("p") == "meta" and (a.get("first_seen") or "") >= cut]
        missing = [k for k in recent if k not in media]
        if len(missing) >= 10 and len(missing) * 4 > len(recent):
            out["images"] = (f"{len(missing)} of {len(recent)} Meta ads found in the last week have no saved picture "
                             "(media.py). Facebook's picture links expire after about 5 days, so these will be lost.")
    except Exception as e:
        print(" Health: picture check skipped:", str(e)[:120])

    st = library.load_json(os.path.join(library.DATA, "status.json"), {})
    monday = today - timedelta(days=today.weekday())
    if st.get("report_week") != monday.isoformat() and now >= datetime.combine(
            monday + timedelta(days=3), datetime.min.time(), timezone.utc) + timedelta(hours=14):
        out["report"] = (f"The weekly report for the week of {monday:%b %-d} hasn't gone out (it should by Wednesday). "
                         "Check the latest run's log for 'Report'.")

    ig = other_tracker_last_success()
    if ig and (now - ig).total_seconds() > 86400:
        out["instagram"] = (f"The Instagram tracker hasn't finished a run since {ig:%b %-d %H:%M} UTC: "
                            f"https://github.com/{OTHER_REPO}/actions")
    return out


def run(now=None, dry=False):
    now = now or datetime.now(timezone.utc)
    try:
        found = problems(now)
    except Exception as e:
        print(" Health check failed:", str(e)[:200])
        return
    st = library.load_json(STATE, {})
    open_ = st.setdefault("open", {})
    resolved = [TITLES[k] for k in list(open_) if k not in found and open_[k].get("mailed") and k in TITLES]
    for k in list(open_):
        if k not in found:
            open_.pop(k)
    for k, msg in found.items():
        open_.setdefault(k, {"since": now.isoformat(timespec="minutes"), "mailed": None})["msg"] = msg

    def ripe(e, k):
        return k in NOW_KEYS or now - datetime.fromisoformat(e["since"]) >= timedelta(days=ALERT_DAYS)

    stuck = {k: e for k, e in open_.items() if ripe(e, k)}
    remind = any(not e["mailed"] or now - datetime.fromisoformat(e["mailed"]) >= timedelta(days=REMIND_DAYS)
                 for e in stuck.values())
    print(f"Health: {len(found)} problem(s) now" + (f" ({', '.join(found)})" if found else "")
          + (f"; {len(stuck)} stuck long enough to email" if stuck else ""))
    if (stuck and remind) or resolved:
        lines = []
        if stuck:
            lines += ["Stuck:"] + [f"- {e['msg']} (since {e['since'][:10]})" for e in stuck.values()] + [""]
        if resolved:
            lines += ["Working again:"] + [f"- {m}" for m in resolved] + [""]
        lines += [f"Runs and logs: {SITE}", "",
                  f"You get this when something has been stuck for {ALERT_DAYS}+ days (credit and the weekly report: "
                  f"straight away), a reminder every {REMIND_DAYS} days while it lasts, and one when it clears."]
        subject = ("Ad tracker: " + (f"{len(stuck)} thing(s) stuck" if stuck else "working again"))
        print("\n".join(lines) if dry else "")
        if not dry:
            sent = __import__("mailer").send_email(subject, "\n".join(lines), to=os.environ.get("ALERT_TO") or None)
            if sent:
                for e in stuck.values():
                    e["mailed"] = now.isoformat(timespec="minutes")
            elif resolved:  # keep them so the 'working again' email can go next time
                return
    if not dry:
        library.save_json(STATE, st, indent=1)


if __name__ == "__main__":
    run(dry="--dry" in sys.argv)
