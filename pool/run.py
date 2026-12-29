"""One update of the pool. GitHub Actions runs this every 15 minutes.

    python -m pool.run                 # normal run
    python -m pool.run --probe 401811947   # show what each ESPN source returns

It reads teams/<year> Teams.csv, finds the four majors on ESPN, and for any
major happening now (from the Monday before to the Tuesday after) it updates
docs/data/<year>.json, which the web page reads. When a round is finished for
every golfer in the pool, it saves that day's CSV to docs/snapshots/<year>/.
Outside major weeks it changes nothing and finishes in a few seconds.
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import sys
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from . import espn, health
from .names import match_roster
from .output import day_csv
from .scoring import (Standing, build_golfers, estimate_par, fmt_score, overall, parse_score,
                      round_complete, standings)

ROOT = Path(__file__).resolve().parent.parent
DOCS = ROOT / "docs"
TZ = ZoneInfo("America/New_York")
ORDER = ["masters", "pga", "usopen", "open"]
WINDOW_BEFORE = timedelta(days=3)   # field and name check from Monday
WINDOW_AFTER = timedelta(days=2)    # covers Monday finishes


# --------------------------------------------------------------------------
def load_config() -> dict:
    p = ROOT / "config.json"
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}


def locked_years(config: dict) -> set[int]:
    """Seasons confirmed against the trophies (config.json "locked_seasons").
    Their results are never rebuilt or re-read; only course details may fill in."""
    years = set()
    for item in (config.get("locked_seasons") or {}).get("seasons", []):
        a, _, b = str(item).partition("-")
        years.update(range(int(a), int(b or a) + 1))
    return years


def load_teams(year: int) -> dict[str, list[str]] | None:
    p = ROOT / "teams" / f"{year} Teams.csv"
    if not p.exists():
        return None
    raw = p.read_bytes()
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("cp1252")  # saved from Excel as plain "CSV" rather than "CSV UTF-8"
    rows = [r for r in csv.reader(text.splitlines()) if any(c.strip() for c in r)]
    if len(rows) < 2:
        print(f"{p.name} is empty, so {year} is skipped. Re-upload it with the golfers in it.")
        return None
    people = [h.strip() for h in rows[0]]
    return {p: [r[i].strip() for r in rows[1:] if i < len(r) and r[i].strip()]
            for i, p in enumerate(people)}


def pick_year(now: datetime) -> int | None:
    years = sorted(int(p.name[:4]) for p in (ROOT / "teams").glob("* Teams.csv")
                   if p.name[:4].isdigit() and p.stat().st_size > 0)
    usable = [y for y in years if y <= now.year]
    return usable[-1] if usable else None


# --------------------------------------------------------------------------
def standing_json(s: Standing) -> dict:
    def g(x):
        return {"name": x.roster_name, "espn": x.espn_name,
                "score": None if x.out else fmt_score(x.score),
                "status": x.status, "out": x.out, "counts": x.counts}
    return {"person": s.person, "rank": s.rank, "total": fmt_score(s.total),
            "usable": s.usable, "counting": len(s.top5), "golfers": [g(x) for x in s.golfers]}


def repair_scores(rows: list, par: int | None) -> None:
    """Some of ESPN's oldest leaderboards (the 2001 PGA, for one) hold stroke
    counts where the scores to par belong, and show everyone at E. With the
    course par known, work the scores out from the strokes instead."""
    if not par:
        return
    played = [r for r in rows if not r.out and any(r.rounds)]
    all_even = len(played) >= 10 and all(parse_score(r.score) in (0, None) for r in played)
    for r in rows:
        # a round "to par" of 30 or more is really a stroke count
        r.round_to_par = [None if v is not None and abs(parse_score(v) or 0) >= 30 else v
                          for v in r.round_to_par]
        done = [x for x in r.rounds if x]
        if all_even and not r.out and done:
            r.score = fmt_score(sum(done) - par * len(done))


def apply_backups(golfers_by_person: dict, uses: dict) -> dict:
    """The 2002 backup rule: each person drafted a 13th golfer, used only in
    place of a golfer who withdrew before play started through injury or
    illness. `uses` names, per person, the golfer the backup replaced in this
    major (config.json "backups"). Otherwise the backup is listed but doesn't count."""
    for person, golfers in golfers_by_person.items():
        if len(golfers) < 13:
            continue
        backup = golfers[12]
        replaced = next((g for g in golfers[:12] if g.roster_name == uses.get(person)), None)
        if replaced:
            replaced.out, replaced.score, replaced.status = True, None, "Replaced"
        else:
            backup.out, backup.score, backup.status = True, None, "Backup"
    return golfers_by_person


def process_major(entry: dict, rows: list, source: str, teams: dict, config: dict,
                  now: datetime, snap_dir: Path) -> None:
    """Score one major from a fresh leaderboard and update its entry in place."""
    field = [r.name for r in rows]
    rows_by_name = {r.name: r for r in rows}
    overrides = config.get("name_overrides", {})

    matches = {p: match_roster(roster, field, overrides) for p, roster in teams.items()}
    par = (entry.get("venue") or {}).get("par") or estimate_par(rows)
    repair_scores(rows, par)

    season = (entry.get("start") or "")[:4] or str(now.year)
    backup_rule = str(season) in config.get("backups", {})
    uses = config.get("backups", {}).get(str(season), {}).get(entry["key"], {})

    def team_golfers(**kw):
        g = {p: build_golfers(teams[p], matches[p], rows_by_name, **kw) for p in teams}
        return apply_backups(g, uses) if backup_rule else g

    live = standings(teams, team_golfers())

    # End-of-day snapshots, in order, for every round now complete
    pool_rows = [rows_by_name.get(m.espn_name) if m.espn_name else None
                 for ms in matches.values() for m in ms]
    saved = {s["day"] for s in entry.get("snapshots", [])}
    for day in range(1, 5):
        if day in saved:
            continue
        if not round_complete(day, pool_rows, rows, par):
            break
        day_st = standings(teams, team_golfers(day=day, par=par))
        fname = f"{season} {entry['name']} - Day {day}.csv"
        snap_dir.mkdir(parents=True, exist_ok=True)
        (snap_dir / fname).write_text(day_csv(day_st), encoding="utf-8")
        entry.setdefault("snapshots", []).append({
            "day": day, "file": f"snapshots/{snap_dir.name}/{fname}",
            "saved": now.isoformat(timespec="minutes"),
            "ranks": {s.person: s.rank for s in day_st},
            "totals": {s.person: fmt_score(s.total) for s in day_st},
        })
        saved.add(day)
        print(f"[{entry['name']}] saved Day {day}")

    rounds_done = max(saved) if saved else 0
    playing = any(r.thru.isdigit() for r in rows if not r.out)
    started = playing or any(any(r.rounds) for r in rows)
    if 4 in saved:
        state = "final"
    elif started:
        state = "live"
    else:
        state = "pre"

    entry.update({
        "state": state,
        "round": min(rounds_done + 1, 4) if state != "final" else 4,
        "source": source,
        "standings": [standing_json(s) for s in live],
        "name_check": [
            {"person": p, "roster": m.roster_name, "espn": m.espn_name,
             "kind": m.kind, "suggestion": m.suggestion}
            for p, ms in matches.items() for m in ms if m.kind != "exact"
        ],
        "field_size": len(rows),
        "error": None,
        "updated": now.isoformat(timespec="minutes"),
    })


SLUGS = {"masters": "masters", "pga": "pga-championship", "usopen": "us-open",
         "open": "british-open", "overall": "overall"}


def _write_if_changed(path: Path, text: str) -> None:
    if not path.exists() or path.read_text(encoding="utf-8") != text:
        path.write_text(text, encoding="utf-8")


def write_pages(config: dict) -> None:
    """One small file per season and tab, so addresses like /2026-masters work
    when typed in, bookmarked or refreshed. Each is a copy of index.html; the
    page works out which season and tab to show from the address."""
    template = DOCS / "index.html"
    if not template.exists():
        return
    page = template.read_text(encoding="utf-8")
    years = sorted(int(p.stem) for p in (DOCS / "data").glob("[0-9][0-9][0-9][0-9].json"))
    wanted = {}
    for y in years:
        for key, slug in SLUGS.items():
            label = espn.MAJORS[key][0] if key in espn.MAJORS else "Overall"
            # the browser tab reads "Page Family Golf Pool | 2026 Masters" from the start
            wanted[f"{y}-{slug}.html"] = page.replace(
                "<title>Page Family Golf Pool</title>",
                f"<title>Page Family Golf Pool | {y} {label}</title>", 1)
    for name, text in wanted.items():
        _write_if_changed(DOCS / name, text)
    for old in list(DOCS.glob("[0-9][0-9][0-9][0-9]-*.html")) + list(DOCS.glob("[0-9][0-9][0-9][0-9].html")):
        if old.name not in wanted:
            old.unlink()
    _write_if_changed(DOCS / "404.html", page)  # any other address shows the landing page
    health = DOCS / config.get("health_page", "health")
    if (health / "index.html").exists():
        hp = (health / "index.html").read_text(encoding="utf-8")
        for name in ("roster.html", "run.html"):
            _write_if_changed(health / name, hp)


def write_index() -> None:
    """data/index.json: the list of seasons, and each season's overall winner
    for the landing page's Past seasons list."""
    seasons = {}
    for p in sorted((DOCS / "data").glob("[0-9][0-9][0-9][0-9].json"), reverse=True):
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        majors = d.get("majors", [])
        complete = bool(majors) and all(m.get("state") in ("final", "notplayed") for m in majors)
        winners = [o["person"] for o in d.get("overall", []) if o.get("place") == 1]
        seasons[p.stem] = {"complete": complete, "winners": winners if complete else []}
    years = [int(y) for y in seasons]
    _write_if_changed(DOCS / "data" / "index.json", json.dumps({"years": years, "seasons": seasons}))


def in_window(entry: dict, today, force: bool = False) -> bool:
    if entry.get("state") in ("final", "notplayed"):
        return False
    if force:
        return True
    start, end = entry.get("start"), entry.get("end")
    if not start or not end:
        return True  # dates unknown (manual event id): keep checking until final
    from datetime import date
    s, e = date.fromisoformat(start), date.fromisoformat(end)
    return s - WINDOW_BEFORE <= today <= e + WINDOW_AFTER


def update(now: datetime | None = None, fetch=espn.fetch_leaderboard, find=espn.find_majors,
           backfill: bool = False, check_health: bool = True, year: int | None = None,
           venue=espn.fetch_venue) -> bool:
    """Run one update. Returns True if anything on the site changed.

    backfill=True reads every major for the year regardless of dates, to
    fill in a season already played (day files then come from final scores)."""
    now = now or datetime.now(TZ)
    config = load_config()
    year = year or pick_year(now)
    if year is None:
        print("No teams file found in teams/. Nothing to do.")
        return False
    teams = load_teams(year)
    if not teams:
        return False

    data_path = DOCS / "data" / f"{year}.json"
    data = json.loads(data_path.read_text(encoding="utf-8")) if data_path.exists() else {}
    locked = year in locked_years(config)
    if locked and backfill:
        print(f"[{year}] this season is locked (locked_seasons in config.json), so it won't be rebuilt. "
              "Remove the year there first if it really needs redoing.")
        return False
    if locked:
        print(f"[{year}] season locked: results are left as they are.")
    if backfill:
        # Rebuild the season from scratch: forget saved results and day files
        data = {}
        snap_dir = DOCS / "snapshots" / str(year)
        if snap_dir.exists():
            for f in snap_dir.glob("*.csv"):
                f.unlink()
    before = json.dumps(data, sort_keys=True)
    data.setdefault("year", year)
    data["people"] = list(teams)
    majors = {m["key"]: m for m in data.get("majors", [])}

    events = find(year, config.get("event_ids", {}).get(str(year), {}))
    missing = [k for k in ORDER if k not in events]
    if missing and backfill:
        print(f"[{year}] not found on ESPN's schedule: {', '.join(espn.MAJORS[k][0] for k in missing)}")
        try:
            names = [e[0] for e in espn.calendar(year) if e[2] and e[2].year == year]
            hints = [n for n in names if re.search(r"open|masters|pga|championship", n, re.I)]
            print(f"[{year}] ESPN's tournaments with similar names: " + ("; ".join(hints) or "none"))
            if not names:
                print(f"[{year}] ESPN's schedule for this year is empty.")
        except Exception as exc:
            print(f"[{year}] couldn't list ESPN's schedule: {exc}")
    for key in list(majors):
        if key not in ORDER:
            del majors[key]  # leftovers from the old test-tournament setup
    for key in ORDER:
        entry = majors.setdefault(key, {"key": key, "name": espn.MAJORS[key][0], "state": "upcoming"})
        ev = events.get(key)
        if ev:
            entry["event_id"] = ev.event_id
            entry["start"] = ev.start.isoformat() if ev.start else entry.get("start")
            entry["end"] = ev.end.isoformat() if ev.end else entry.get("end")

    # Calendar order (Masters, PGA, US Open, Open) when dates are known
    ordered = sorted(majors.values(), key=lambda m: (m.get("start") or "9999", ORDER.index(m["key"])))

    fields = []  # every field read this run, for the roster name check
    for entry in ([] if locked else ordered):
        if backfill and not entry.get("event_id"):
            # ESPN has no record of this major (1999-2000): use a leaderboard
            # saved in history/ if there is one, otherwise try Wikipedia
            from . import history, wikipedia
            wikipedia.DEBUG_DIR = DOCS / "debug" / "wikipedia"
            try:
                saved = history.load(ROOT, year, entry["key"], entry["name"])
                if saved:
                    rows, venue_info, start, end = saved
                    title, src = f"{year} {entry['name']} (saved leaderboard)", "saved European Tour leaderboard"
                    try:  # the saved list can be short of missed-cut golfers; fill from Wikipedia
                        extra = wikipedia.fetch_major(year, entry["key"])[0]
                        added = history.add_missing(rows, extra)
                        if added:
                            print(f"[{entry['name']}] added {added} missed-cut or withdrawn golfers from Wikipedia")
                    except Exception as exc:
                        print(f"[{entry['name']}] couldn't check Wikipedia for missing golfers: {exc}")
                else:
                    rows, venue_info, start, end, title = wikipedia.fetch_major(year, entry["key"])
                    src = "Wikipedia"
                ok, why = espn.looks_valid(rows)
                if not ok:
                    raise espn.FetchError(why)
                entry.update({"event_id": f"wiki:{title}", "venue": venue_info or None,
                              "start": start.isoformat() if start else f"{year}-01-01",
                              "end": end.isoformat() if end else None})
                process_major(entry, rows, src, teams, config, now, DOCS / "snapshots" / str(year))
                print(f"[{entry['name']}] read from {src}: {len(rows)} golfers, par {venue_info.get('par')}")
            except Exception as exc:
                print(f"[{entry['name']}] couldn't fill this major: {exc}")
            continue
        if str(entry.get("event_id", "")).startswith("wiki:"):
            continue  # filled from Wikipedia by a backfill; nothing live to read
        fix = config.get("venue_overrides", {}).get(str(year), {}).get(entry["key"])
        if fix:  # course details ESPN lacks or has wrong (see config.json)
            entry["venue"] = {**(entry.get("venue") or {}), **fix}
        if entry.get("event_id") and not entry.get("venue"):
            try:  # course, location and par, once per major
                entry["venue"] = venue(entry["event_id"]) or None
            except Exception as exc:
                print(f"[{entry['name']}] couldn't read the course details yet: {exc}")
        if not entry.get("event_id") or not in_window(entry, now.date(), backfill):
            continue
        try:
            rows, source = fetch(entry["event_id"])
        except Exception as exc:
            print(f"[{entry['name']}] fetch failed: {exc}")
            if backfill:
                entry["state"] = "notplayed"  # e.g. the 2020 Open, cancelled
                entry.pop("error", None)
                continue
            entry["error"] = f"Couldn't read ESPN at {now:%-I:%M %p} ET. Showing the last good update."
            entry["error_detail"] = str(exc)[:500]
            continue
        process_major(entry, rows, source, teams, config, now, DOCS / "snapshots" / str(year))
        fields.append((entry["name"], now.date().isoformat(), [r.name for r in rows]))
        entry.pop("error_detail", None)

    # Overall pool: final positions, plus the live position for a major under way
    ranks = {}
    for entry in ordered:
        if entry.get("state") in ("live", "final") and entry.get("standings"):
            ranks[entry["key"]] = {s["person"]: s["rank"] for s in entry["standings"]}
    data["overall"] = overall(list(teams), ranks)
    ordered = sorted(ordered, key=lambda m: (m.get("start") or "9999", ORDER.index(m["key"])))
    data["majors"] = ordered

    changed = not locked and json.dumps(data, sort_keys=True) != before
    if changed:
        data["updated"] = now.isoformat(timespec="minutes")
        data_path.parent.mkdir(parents=True, exist_ok=True)
        data_path.write_text(json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8")
        print(f"Updated {data_path.relative_to(ROOT)}")
    else:
        print("No changes.")

    # Course details for past majors (before the health check, which reports on them)
    if (DOCS / "data").exists():
        try:
            from . import venues
            venues.fill(DOCS, config)
        except Exception as exc:
            print(f"[venues] skipped this run: {exc!r}")

    # Health check on this week's tournament (unlisted page)
    if check_health and not backfill and config.get("health_page"):
        try:
            alert = health.run(now, DOCS, config["health_page"], teams, config, events, ordered, process_major,
                               fields=fields, year=year)
        except Exception as exc:
            print(f"[health] the health check itself crashed: {exc!r}")
            alert = True
        if alert:
            (ROOT / ".alert").write_text("A health check newly failed. See the health page.\n")

    if (DOCS / "data").exists():
        write_index()
    write_pages(config)

    # Weekly heartbeat so GitHub doesn't pause the schedule in the off-season
    week = now.strftime("%G-W%V")
    hb = DOCS / "data" / "heartbeat.txt"
    if not hb.exists() or hb.read_text().strip() != week:
        hb.write_text(week + "\n")
    return changed


# --------------------------------------------------------------------------
def probe(event_id: str) -> None:
    """Print what each ESPN source returns for an event, and save ESPN's raw
    responses to docs/debug/<event_id>/ so they can be inspected."""
    out = DOCS / "debug" / str(event_id)
    out.mkdir(parents=True, exist_ok=True)
    raw = [
        ("page.html", espn.HTML_URL.format(event_id=event_id), None),
        ("feed.json", espn.FEED_EVENT_URL.format(event_id=event_id), None),
        ("feed-alt.json", espn.FEED_LEADERBOARD_URL, {"league": "pga", "event": event_id}),
    ]
    for fname, url, params in raw:
        try:
            r = espn.requests.get(url, params=params, headers=espn.HEADERS, timeout=espn.TIMEOUT)
            (out / fname).write_text(r.text, encoding="utf-8")
            print(f"saved {fname}: HTTP {r.status_code}, {len(r.text):,} characters")
        except Exception as exc:
            (out / (fname + ".error.txt")).write_text(repr(exc), encoding="utf-8")
            print(f"{fname}: FAILED {exc!r}")

    for name, fn in (("leaderboard feed", espn.fetch_leaderboard_feed), ("leaderboard page", espn.fetch_html),
                     ("scoreboard feed", espn.fetch_feed)):
        print(f"\n=== {name} ===")
        try:
            rows = fn(event_id)
            ok, why = espn.looks_valid(rows)
            print(f"{len(rows)} golfers; valid={ok} {why}")
            for r in rows[:12]:
                print(f"  {r.pos:>4}  {r.name:<26} score={r.score or '-':>4}  thru={r.thru or '-':<9}"
                      f" out={r.out or '-':<4} rounds={r.rounds} tot={r.total}")
            outs = [r for r in rows if r.out]
            print(f"  ... {len(outs)} marked out: " + ", ".join(f"{r.name} ({r.out})" for r in outs[:8]))
        except Exception as exc:
            print(f"FAILED: {type(exc).__name__}: {exc}")


def name_report(year: int) -> None:
    """After a backfill: any rostered name that wasn't matched exactly in a
    single major that season, with ESPN's near match if there was one."""
    p = DOCS / "data" / f"{year}.json"
    if not p.exists():
        return
    data = json.loads(p.read_text(encoding="utf-8"))
    played = [m for m in data.get("majors", []) if m.get("standings")]
    if not played:
        print(f"[{year}] names: no majors could be read, so no name check.")
        return
    exact = {g["name"] for m in played for s in m["standings"] for g in s["golfers"]
             if g["espn"] and g["espn"].casefold() == g["name"].casefold()}
    notes = {}
    for m in played:
        for c in m.get("name_check", []):
            if c["roster"] in exact:
                continue
            if c["espn"]:
                if "matched" not in notes.get(c["roster"], ""):
                    notes[c["roster"]] = f"matched to {c['espn']} ({c['kind']}) in {m['name']}"
            else:
                notes.setdefault(c["roster"], "not in any major field" + (f"; closest: {c['suggestion']}" if c["suggestion"] else ""))
    if not notes:
        print(f"[{year}] names: all matched ESPN exactly.")
        return
    print(f"[{year}] names to look at ({len(notes)}):")
    for name, note in notes.items():
        print(f"    {name}: {note}")


def save_fields(years: list[int]) -> None:
    """Save every golfer's results for each major in these seasons to
    docs/debug/fields/, for checking a teams file against the whole field
    (a pick recorded under the wrong name). Changes nothing else."""
    from . import history
    out_dir = DOCS / "debug" / "fields"
    out_dir.mkdir(parents=True, exist_ok=True)
    for year in years:
        path = DOCS / "data" / f"{year}.json"
        if not path.exists():
            print(f"[{year}] no season file")
            continue
        for entry in json.loads(path.read_text(encoding="utf-8")).get("majors", []):
            eid = str(entry.get("event_id") or "")
            try:
                if eid.startswith("wiki:"):
                    saved = history.load(ROOT, year, entry["key"], entry["name"])
                    if not saved:
                        raise LookupError("no saved leaderboard")
                    rows, source = saved[0], "saved leaderboard"
                elif eid:
                    rows, source = espn.fetch_leaderboard(eid)
                else:
                    continue
                par = (entry.get("venue") or {}).get("par") or estimate_par(rows)
                repair_scores(rows, par)
            except Exception as exc:
                print(f"[{year} {entry['name']}] couldn't read the field: {exc}")
                continue
            golfers = [{"name": r.name, "score": parse_score(r.score) if not r.out else None,
                        "out": r.out or None, "rounds": r.rounds} for r in rows]
            (out_dir / f"{year}-{entry['key']}.json").write_text(
                json.dumps({"year": year, "major": entry["name"], "source": source, "par": par,
                            "golfers": golfers}, indent=1, ensure_ascii=False), encoding="utf-8")
            print(f"[{year} {entry['name']}] saved {len(golfers)} golfers from {source}")


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--probe", metavar="EVENT_ID")
    ap.add_argument("--schedule", metavar="YEAR", type=int)
    ap.add_argument("--backfill", nargs="?", const="current", metavar="YEAR",
                    help="rebuild a season from ESPN: a year, 'all', or nothing for the current one")
    ap.add_argument("--save-fields", metavar="YEARS",
                    help="save full leaderboards for checking teams files, e.g. 1999-2003")
    args = ap.parse_args(argv)
    if args.save_fields:
        a, _, b = args.save_fields.partition("-")
        save_fields(list(range(int(a), int(b or a) + 1)))
        return
    if args.probe:
        probe(args.probe)
        return
    if args.schedule:
        for k, ev in espn.find_majors(args.schedule).items():
            print(f"{k:8} {ev.name:18} id={ev.event_id} {ev.start} to {ev.end}")
        today = datetime.now(TZ).date()
        print("\nEverything ESPN lists from last week through the next two months:")
        for label, eid, start, end in sorted(espn.calendar(args.schedule), key=lambda e: e[2] or today):
            if start and today - timedelta(days=7) <= start <= today + timedelta(days=60):
                print(f"  {start}  id={eid}  {label}")
        return
    if args.backfill:
        if args.backfill == "all":
            years = sorted(int(p.name[:4]) for p in (ROOT / "teams").glob("* Teams.csv") if p.name[:4].isdigit())
        elif args.backfill == "current":
            years = [None]
        else:
            years = [int(args.backfill)]
        for y in years:
            print(f"\n=== Backfilling {y or 'current season'} ===")
            update(backfill=True, year=y)
            name_report(y or pick_year(datetime.now(TZ)))
        return
    update()


if __name__ == "__main__":
    sys.exit(main())
