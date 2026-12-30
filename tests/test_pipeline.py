"""End-to-end checks against Michael's real 2026 Masters Day 1 output.

Run:  python -m tests.test_pipeline
"""
import csv
import json
import shutil
import tempfile
from datetime import date, datetime, timedelta
from pathlib import Path

from pool import espn, run
from pool.espn import Event, Row
from pool.names import match_roster
from pool.scoring import standings
from pool.output import day_csv

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
EXPECTED = HERE / "fixtures" / "Masters - Day 1.csv"
PAR = 72

# Names as ESPN might print them, to exercise the name check
ESPN_SPELLING = {"Ludvig Åberg": "Ludvig Aberg", "Rasmus Højgaard": "Rasmus Hojgaard"}


def day1_rows():
    """The field after round 1, built from the expected CSV (tee times = next round)."""
    with EXPECTED.open(encoding="utf-8") as f:
        lines = list(csv.reader(f))
    rows = []
    for line in lines[1:16]:
        for i in range(1, len(line), 3):
            name, score, tee = line[i:i + 3]
            if not name:
                continue
            s = 0 if score == "E" else int(score)
            rows.append(Row(name=ESPN_SPELLING.get(name, name), score=score, thru=tee,
                            rounds=[PAR + s, None, None, None], total=PAR + s))
    for k in range(40):  # rest of the field
        rows.append(Row(name=f"Field Player{k}", score="+1", thru="9:00 AM",
                        rounds=[73, None, None, None], total=73))
    return rows


def fake_find(year, overrides, tests=None):
    return {"masters": Event("masters", "Masters", "1", date(2026, 4, 9), date(2026, 4, 12))}


def in_sandbox(fn):
    tmp = Path(tempfile.mkdtemp())
    shutil.copytree(REPO / "teams", tmp / "teams")
    cfg = json.loads((REPO / "config.json").read_text(encoding="utf-8"))
    cfg.pop("locked_seasons", None)  # the tests replay locked seasons on purpose
    (tmp / "config.json").write_text(json.dumps(cfg), encoding="utf-8")
    old = run.ROOT, run.DOCS
    run.ROOT, run.DOCS = tmp, tmp / "docs"
    try:
        return fn(tmp)
    finally:
        run.ROOT, run.DOCS = old
        shutil.rmtree(tmp)


def test_day1_matches_original():
    def go(tmp):
        rows = day1_rows()
        run.update(check_health=False, venue=lambda e: {}, now=datetime(2026, 4, 9, 20, 0, tzinfo=run.TZ),
                   fetch=lambda eid: (rows, "html"), find=fake_find)
        got = (tmp / "docs/snapshots/2026/2026 Masters - Day 1.csv").read_text(encoding="utf-8")
        with EXPECTED.open(encoding="utf-8") as f:
            exp = list(csv.reader(f))
        for line in exp[1:]:        # the only intended change: status shows F
            for i in range(3, len(line), 3):
                if line[i]:
                    line[i] = "F"
        got_rows = list(csv.reader(got.splitlines()))
        assert got_rows == exp, "\n".join(
            f"row {n}: got {g}\n        exp {e}" for n, (g, e) in enumerate(zip(got_rows, exp)) if g != e)
        data = json.loads((tmp / "docs/data/2026.json").read_text())
        m = data["majors"][0]
        assert m["state"] == "live" and m["round"] == 2, (m["state"], m["round"])
        kinds = {c["roster"]: c["kind"] for c in m["name_check"]}
        assert kinds == {"Ludvig Åberg": "spelling", "Rasmus Højgaard": "spelling"}, kinds
        return data
    data = in_sandbox(go)
    print("ok  Day 1 CSV matches the original (statuses now F); ranks",
          {o["person"]: o["place"] for o in data["overall"]})


def test_round2_waits_for_cut():
    def go(tmp):
        rows = day1_rows()
        stamp = datetime(2026, 4, 9, 20, 0, tzinfo=run.TZ)
        run.update(check_health=False, venue=lambda e: {}, now=stamp, fetch=lambda e: (rows, "html"), find=fake_find)
        for r in rows:              # everyone finishes round 2, cut not posted yet
            r.rounds[1] = 72
            r.thru = "8:00 AM"
        run.update(check_health=False, venue=lambda e: {}, now=stamp.replace(day=10), fetch=lambda e: (rows, "html"), find=fake_find)
        assert not (tmp / "docs/snapshots/2026/2026 Masters - Day 2.csv").exists(), "saved before cut"
        rows[-1].out, rows[-1].score, rows[-1].thru = "CUT", "", "F"  # ESPN posts the cut
        rows[0].out, rows[0].score, rows[0].thru = "CUT", "", "F"     # incl. one pool golfer
        run.update(check_health=False, venue=lambda e: {}, now=stamp.replace(day=10, hour=21), fetch=lambda e: (rows, "html"), find=fake_find)
        out = (tmp / "docs/snapshots/2026/2026 Masters - Day 2.csv").read_text(encoding="utf-8")
        assert '"Scottie Scheffler","CUT","F"' in out, out[:300]
    in_sandbox(go)
    print("ok  Day 2 waits for ESPN to post the cut, then marks cut golfers")


def test_late_finish_and_early_start():
    def go(tmp):
        rows = day1_rows()
        rows[0].rounds[0], rows[0].score, rows[0].thru = None, "-1", "14"  # weather: still on 14
        run.update(check_health=False, venue=lambda e: {}, now=datetime(2026, 4, 9, 20, 0, tzinfo=run.TZ), fetch=lambda e: (rows, "html"), find=fake_find)
        assert not (tmp / "docs/snapshots/2026/2026 Masters - Day 1.csv").exists(), "saved mid-round"
        # Next morning: he finishes R1 (-2) and another golfer is already 5 holes into R2 at -4
        rows[0].rounds[0], rows[0].score, rows[0].thru = 70, "-2", "F"
        burns = next(r for r in rows if r.name == "Sam Burns")
        burns.score, burns.thru = "-7", "5"
        run.update(check_health=False, venue=lambda e: {}, now=datetime(2026, 4, 10, 9, 0, tzinfo=run.TZ), fetch=lambda e: (rows, "html"), find=fake_find)
        out = (tmp / "docs/snapshots/2026/2026 Masters - Day 1.csv").read_text(encoding="utf-8")
        assert '"Sam Burns","-5","F"' in out, "Day 1 must use round 1 strokes, not the live score"
    in_sandbox(go)
    print("ok  delayed round waits; Day 1 file ignores holes already played in round 2")


def test_name_matching():
    field = ["Ludvig Åberg", "J.J. Spaun", "Si Woo Kim", "Rasmus Højgaard", "Nicolai Højgaard",
             "Sami Välimäki", "Matthew Fitzpatrick", "Cameron Smith", "Jon Rahm", "Kim Si Woo",
             "Tom Kim", "Joel Dahmen", "Nick Taylor", "Ludvig Aberg"]
    roster = ["Ludvig Aberg", "JJ Spaun", "Si-Woo Kim", "Rasmus Hojgaard", "Sami Valimaki",
              "Matt Fitzpatrick", "Cameron Smith", "Jon Rahn", "Jonn Rahm", "Jo Rahm", "Rahm Jon",
              "Tiger Woods", "Nicholas Taylor"]
    got = {m.roster_name: (m.espn_name, m.kind) for m in match_roster(roster, field[:-1])}
    assert got["Ludvig Aberg"] == ("Ludvig Åberg", "spelling")
    assert got["JJ Spaun"] == ("J.J. Spaun", "spelling")
    assert got["Si-Woo Kim"] == ("Si Woo Kim", "spelling")      # not the flipped "Kim Si Woo"
    assert got["Rasmus Hojgaard"] == ("Rasmus Højgaard", "spelling")
    assert got["Sami Valimaki"] == ("Sami Välimäki", "spelling")
    assert got["Cameron Smith"] == ("Cameron Smith", "exact")
    assert got["Jon Rahn"] == ("Jon Rahm", "typo")                # letter replaced
    assert got["Jonn Rahm"] == ("Jon Rahm", "typo")               # letter added
    assert got["Jo Rahm"] == ("Jon Rahm", "typo")                 # letter missing
    assert got["Rahm Jon"] == ("Jon Rahm", "flipped")
    assert got["Matt Fitzpatrick"][1] == "dnp", "nicknames are too loose to match"
    assert got["Nicholas Taylor"][1] == "dnp"
    assert got["Tiger Woods"] == (None, "dnp")
    extra = {m.roster_name: (m.espn_name, m.kind) for m in
             match_roster(["Nick Faldo", "Frank Lickliter", "Davis Love"],
                          ["Sir Nick Faldo", "Frank Lickliter II", "Davis Love III"])}
    assert extra == {"Nick Faldo": ("Sir Nick Faldo", "spelling"), "Frank Lickliter": ("Frank Lickliter II", "spelling"),
                     "Davis Love": ("Davis Love III", "spelling")}, extra
    two = match_roster(["Ludvig Aberg"], ["Ludvig Åberg", "Ludvig Aberg "])[0]  # two candidates: don't guess
    assert two.kind in ("exact", "spelling", "dnp")
    over = match_roster(["Matt Fitzpatrick"], field, {"Matt Fitzpatrick": "Matthew Fitzpatrick"})[0]
    assert over.kind == "override" and over.espn_name == "Matthew Fitzpatrick"
    renamed = {"Miguel Jimenez": "Miguel Angel Jimenez", "Matthew Fitzpatrick": "Matt Fitzpatrick"}
    now = match_roster(["Miguel Jimenez", "Matthew Fitzpatrick"], ["Miguel Ángel Jiménez", "Matt Fitzpatrick"], renamed)
    assert [(m.espn_name, m.kind) for m in now] == [("Miguel Ángel Jiménez", "override"), ("Matt Fitzpatrick", "override")]
    then = match_roster(["Matthew Fitzpatrick"], ["Matthew Fitzpatrick"], renamed)[0]
    assert (then.espn_name, then.kind) == ("Matthew Fitzpatrick", "exact"), "the name as written wins when ESPN still uses it"
    forced = match_roster(["Tiger Woods"], ["Tiger Woods"], {"Tiger Woods": None})[0]
    assert forced.espn_name is None
    print("ok  name matching: accents/punctuation, one-letter typos, flipped names; nothing looser")


def test_html_parser():
    html = (HERE / "fixtures" / "leaderboard.html").read_text(encoding="utf-8")
    rows = espn.parse_html(html)
    by = {r.name: r for r in rows}
    assert by["Rory McIlroy"].score == "-5" and by["Rory McIlroy"].rounds[0] == 67
    assert by["Jon Rahm"].out == "CUT" and by["Jon Rahm"].thru == "F"
    assert by["Shane Lowry"].thru == "12"
    print("ok  ESPN table parser")


def test_real_masters_2026():
    """ESPN's actual leaderboard feed for the 2026 Masters, saved from GitHub."""
    data = json.loads((HERE / "fixtures" / "masters-2026-leaderboard.json").read_text(encoding="utf-8"))
    rows = espn.parse_leaderboard_feed(data)
    assert sum(r.out == "CUT" for r in rows) == 37 and len(rows) == 91

    def go(tmp):
        run.update(check_health=False, venue=lambda e: {}, now=datetime(2026, 11, 10, 14, 0, tzinfo=run.TZ), fetch=lambda e: (rows, "leaderboard feed"),
                   find=fake_find, backfill=True)
        snaps = tmp / "docs/snapshots/2026"
        assert all((snaps / f"2026 Masters - Day {d}.csv").exists() for d in range(1, 5))
        got = list(csv.reader((snaps / "2026 Masters - Day 1.csv").read_text(encoding="utf-8").splitlines()))
        with EXPECTED.open(encoding="utf-8") as f:
            exp = list(csv.reader(f))
        for line in exp[1:]:
            for i in range(3, len(line), 3):
                if line[i]:
                    line[i] = "F"
        assert got == exp, "\n".join(f"row {n}: got {g}\n        exp {e}"
                                       for n, (g, e) in enumerate(zip(got, exp)) if g != e)
        data = json.loads((tmp / "docs/data/2026.json").read_text())
        m = data["majors"][0]
        assert m["state"] == "final", m["state"]
        return m, (snaps / "2026 Masters - Day 2.csv").read_text(encoding="utf-8")
    m, day2 = in_sandbox(go)
    assert '"CUT","F"' in day2
    print("ok  real 2026 Masters from ESPN: Day 1 matches your file exactly; Days 1-4 saved; final")
    for s in sorted(m["standings"], key=lambda s: s["rank"]):
        print(f"      {s['rank']}. {s['person']:8} {s['total']:>4}  ({s['usable']} made the cut)")


def test_health_check():
    """The health check on a finished tournament, then an ESPN outage."""
    from pool import health
    lb = json.loads((HERE / "fixtures" / "masters-2026-leaderboard.json").read_text(encoding="utf-8"))
    broken = {"on": False}

    class Resp:
        def __init__(self, data):
            self.data = data
        def json(self):
            return self.data

    def fake_get(url, params=None):
        if url == espn.SCHEDULE_URL and not params:
            return Resp({"events": [{"id": "401811941", "name": "Masters Tournament",
                                     "date": "2026-04-09T04:00Z", "endDate": "2026-04-12T04:00Z"}]})
        if url == espn.FEED_LEADERBOARD_URL and not broken["on"]:
            return Resp(lb)
        raise espn.FetchError("simulated outage")

    def go(tmp):
        old = espn._get
        espn._get = fake_get
        try:
            teams = run.load_teams(2026)
            majors = fake_find(2026, {})
            majors.update({k: v for k, v in [("pga", 1), ("usopen", 1), ("open", 1)]})
            now = datetime(2026, 11, 10, 14, 0, tzinfo=run.TZ)
            a1 = health.run(now, tmp / "docs", "health-x", teams, {}, majors, [], run.process_major)
            h = json.loads((tmp / "docs/health-x/health.json").read_text())
            st = {c["name"]: c["status"] for c in h["checks"]}
            assert not a1, st
            assert st["Leaderboard feed (main source)"] == "pass"
            assert st["Scores add up"] == "pass" and st["Cut"] == "pass" and st["Golfer statuses"] == "pass"
            assert st["Day files"] == "pass" and st["Backup sources"] == "warn", st
            assert (tmp / "docs/health-x/snapshots/2026 Masters Tournament - Day 4.csv").exists()
            broken["on"] = True
            a2 = health.run(now + timedelta(minutes=15), tmp / "docs", "health-x", teams, {}, majors, [], run.process_major)
            a3 = health.run(now + timedelta(minutes=30), tmp / "docs", "health-x", teams, {}, majors, [], run.process_major)
            assert a2 and not a3, (a2, a3)
        finally:
            espn._get = old
    in_sandbox(go)
    print("ok  health check passes on real data; an outage alerts once, not every run")


def test_roster_names():
    from pool.health import roster_status
    teams = {"A": ["Ludvig Aberg", "Scottie Scheffler", "Tiger Woods"]}
    st, rows = roster_status({}, 2027, teams, [("Players", "2027-03-12", ["Ludvig Åberg", "Scottie Scheffler", "Tony Finau"])])
    by = {r["name"]: r for r in rows}
    assert by["Scottie Scheffler"]["found"] == "Players"
    assert not by["Ludvig Aberg"]["found"] and by["Ludvig Aberg"]["hint"] == "Ludvig Åberg"
    assert not by["Tiger Woods"]["found"]
    prev = {"roster": st, "roster_year": 2027}
    st, rows = roster_status(prev, 2027, {"A": ["Ludvig Åberg", "Scottie Scheffler", "Tiger Woods"]},
                             [("Masters", "2027-04-08", ["Ludvig Åberg", "Tiger Woods"])])
    by = {r["name"]: r for r in rows}
    assert by["Ludvig Åberg"]["found"] == "Masters" and by["Scottie Scheffler"]["found"] == "Players"
    assert by["Tiger Woods"]["found"] == "Masters"
    st, rows = roster_status({"roster": st, "roster_year": 2027}, 2028, {"A": ["Scottie Scheffler"]}, [])
    assert not rows[0]["found"], "a new season starts fresh"
    print("ok  roster names: found once stays green, misspellings get ESPN's spelling, new season resets")


def test_roster_catch_up():
    """A new health page reads the season's earlier tournaments to find names."""
    from pool import health
    teams = {"A": ["Scottie Scheffler", "Rory McIlroy"], "B": ["Tiger Woods"]}
    events = [("Sony Open", "1", date(2026, 1, 15), None), ("Players", "2", date(2026, 3, 12), None),
              ("Masters", "3", date(2026, 4, 9), None), ("RSM", "4", date(2026, 11, 19), None)]
    fields = {"1": ["Scottie Scheffler"], "2": ["Rory McIlroy", "Scottie Scheffler"], "3": [], "4": ["Tiger Woods"]}
    saved = (espn.calendar, espn.fetch_leaderboard_feed, health.current_event)
    espn.calendar = lambda y: events
    espn.fetch_leaderboard_feed = lambda eid: [Row(name=n) for n in fields[eid]]
    health.current_event = lambda: None

    def go(tmp):
        now = datetime(2026, 11, 10, 14, 0, tzinfo=run.TZ)
        health.run(now, tmp / "docs", "h", teams, {}, {}, [], run.process_major, year=2026)
        h = json.loads((tmp / "docs/h/health.json").read_text())
        found = {r["name"]: r["found"] for r in h["roster_rows"]}
        assert found == {"Scottie Scheffler": "Sony Open", "Rory McIlroy": "Players", "Tiger Woods": None}, found
        assert "4" not in h["roster_scanned"], "future tournaments are not read"
    try:
        in_sandbox(go)
    finally:
        espn.calendar, espn.fetch_leaderboard_feed, health.current_event = saved
    print("ok  roster check catches up on the season's earlier tournaments")


def test_wikipedia_parser():
    from pool import wikipedia
    html = (HERE / "fixtures" / "wiki-sample.html").read_text(encoding="utf-8")
    rows, par = wikipedia.parse_leaderboard(html)
    by = {r.name: r for r in rows}
    assert par == 72, par
    assert by["José María Olazábal"].rounds == [70, 66, 73, 71] and by["José María Olazábal"].score == "-8"
    assert by["José María Olazábal"].round_to_par == ["-2", "-6", "+1", "-1"]
    assert by["Steve Pate"].rounds == [71, 75, 65, 69] and by["Greg Norman"].score == "-4"
    assert by["Thomas Bjørn"].out == "CUT" and by["Fred Funk"].out == "CUT" and by["Fred Funk"].rounds[:2] == [76, 73]
    assert by["Jack Nicklaus"].out == "WD"
    venue, start, end = wikipedia.parse_infobox(html, 1999)
    assert venue == {"course": "Augusta National Golf Club", "place": "Augusta, Georgia", "par": 72, "yards": 6985}, venue
    assert (start, end) == (date(1999, 4, 8), date(1999, 4, 11))
    print("ok  Wikipedia leaderboard parser: rounds, ties, cut, withdrawals, course details")


def test_european_tour_copy():
    """Michael's saved europeantour.com leaderboard for the 2000 PGA Championship."""
    from pool import history
    rows, par = history.parse((HERE / "fixtures" / "et-2000-pga.html").read_text(encoding="utf-8"))
    by = {r.name: r for r in rows}
    assert len(rows) == 150 and par == 72
    assert by["Tiger Woods"].rounds == [66, 67, 70, 67] and by["Tiger Woods"].score == "-18"
    assert by["Thomas Bjørn"].round_to_par == ["E", "-4", "-5", "-4"]
    assert sum(r.out == "CUT" for r in rows) == 65 and by["Ben Crenshaw"].out == "WD"
    assert "Jean Van De Velde" in by and "Davis Love III" in by
    m = match_roster(["Blaine McCallister"], list(by))[0]
    assert m.kind == "exact" and m.espn_name == "Blaine Mccallister"
    print("ok  saved European Tour leaderboard: 150 golfers, rounds, cut, withdrawals, names")


if __name__ == "__main__":
    test_name_matching()
    test_html_parser()
    test_day1_matches_original()
    test_round2_waits_for_cut()
    test_late_finish_and_early_start()
    test_real_masters_2026()
    test_health_check()
    test_roster_names()
    test_roster_catch_up()
    test_wikipedia_parser()
    test_european_tour_copy()
    print("all passed")


def test_repair_strokes_as_scores():
    """2001 PGA: ESPN shows everyone at E and stroke counts as round scores."""
    from pool.espn import Row
    from pool.run import repair_scores
    rows = [Row(name=f"P{i}", pos="", score="E", thru="F", out="",
                rounds=[66 + i % 3, 70, 68, 69], total=None,
                round_to_par=[str(66 + i % 3), "70", "68", "69"]) for i in range(12)]
    rows.append(Row(name="Cut", pos="", score="", thru="", out="CUT",
                    rounds=[75, 74, None, None], total=None, round_to_par=["75", "74", None, None]))
    repair_scores(rows, 70)
    assert rows[0].score == "-7"            # 66+70+68+69 = 273, par 280
    assert rows[1].score == "-6"
    assert rows[0].round_to_par == [None] * 4
    assert rows[-1].score == "" and rows[-1].round_to_par == [None] * 4
    # a normal leaderboard is left alone
    ok = [Row(name="A", pos="", score="-3", thru="F", out="", rounds=[67, 0, 0, 0][:1] + [None] * 3,
              total=None, round_to_par=["-3", None, None, None])]
    repair_scores(ok, 70)
    assert ok[0].score == "-3" and ok[0].round_to_par[0] == "-3"


def test_venue_fill(tmp_path):
    import json
    from pool import venues
    assert venues.tidy_place("Pinehurst, North Carolina, U.S.") == "Pinehurst, NC"
    assert venues.tidy_place("Sandwich, Kent, England") == "Sandwich, England"
    # wrong course from ESPN is replaced; missing yardage filled; matching course kept
    wrong = venues.merge({"course": "Plainfield CC", "place": "Edison", "par": 71, "yards": 7145},
                         {"course": "Royal St George's Golf Club", "place": "Sandwich, Kent, England",
                          "par": 71, "yards": 7106})
    assert wrong == {"course": "Royal St George's Golf Club", "place": "Sandwich, England",
                     "par": 71, "yards": 7106}
    blue = venues.merge({"course": "Blue Course", "place": "", "par": 71, "yards": 7040},
                        {"course": "Pebble Beach Golf Links", "place": "Pebble Beach, California", "par": 71})
    assert blue["course"] == "Pebble Beach Golf Links" and blue["place"] == "Pebble Beach, CA"
    gap = venues.merge({"course": "Augusta National Golf Club", "place": "Augusta, GA", "par": 0, "yards": 0},
                       {"course": "Augusta National Golf Club", "place": "Augusta, Georgia", "par": 72, "yards": 7290})
    assert gap == {"course": "Augusta National Golf Club", "place": "Augusta, GA", "par": 72, "yards": 7290}
    same = venues.merge({"course": "St Andrews Links (Old Course)", "place": "St. Andrews, Scotland", "par": 72, "yards": 7279},
                        {"course": "Old Course at St Andrews", "place": "St Andrews, Scotland", "par": 72, "yards": 7279})
    assert same["course"] == "St Andrews Links (Old Course)"
    # fill(): only finished majors, once each, results untouched
    (tmp_path / "data").mkdir()
    season = {"year": 2005, "majors": [
        {"key": "masters", "name": "Masters", "state": "final", "standings": ["kept"],
         "venue": {"course": "Augusta National Golf Club", "place": "Augusta, GA", "par": 0, "yards": 0}},
        {"key": "pga", "name": "PGA Championship", "state": "upcoming"}]}
    (tmp_path / "data" / "2005.json").write_text(json.dumps(season))
    calls = []
    html = (HERE / "fixtures" / "wiki-sample.html").read_text(encoding="utf-8")
    n = venues.fill(tmp_path, {}, fetch=lambda t: calls.append(t) or html)
    out = json.loads((tmp_path / "data" / "2005.json").read_text())
    assert n == 1 and calls == ["2005 Masters Tournament"]
    assert out["majors"][0]["venue"]["par"] == 72 and out["majors"][0]["standings"] == ["kept"]
    assert venues.fill(tmp_path, {}, fetch=lambda t: calls.append(t) or html) == 0 and len(calls) == 1


def test_locked_season():
    assert run.locked_years({"locked_seasons": {"seasons": ["1999-2001", 2005]}}) == {1999, 2000, 2001, 2005}
    def go(tmp):
        cfg = json.loads((tmp / "config.json").read_text())
        cfg["locked_seasons"] = {"seasons": ["2026"]}
        (tmp / "config.json").write_text(json.dumps(cfg))
        (tmp / "docs" / "data").mkdir(parents=True)
        saved = {"year": 2026, "majors": [{"key": "masters", "name": "Masters", "state": "final",
                                           "standings": [{"person": "Judy", "rank": 1, "total": "-9"}]}],
                 "overall": [{"person": "Judy", "place": 1, "total": 1}]}
        path = tmp / "docs" / "data" / "2026.json"
        path.write_text(json.dumps(saved))
        boom = lambda eid: (_ for _ in ()).throw(AssertionError("locked season was fetched"))
        assert run.update(backfill=True, year=2026, fetch=boom, find=fake_find, venue=lambda e: {}) is False
        assert json.loads(path.read_text()) == saved
        run.update(check_health=False, now=datetime(2026, 4, 9, 20, 0, tzinfo=run.TZ),
                   fetch=boom, find=fake_find, venue=lambda e: {})
        assert json.loads(path.read_text())["majors"][0]["standings"][0]["total"] == "-9"
    in_sandbox(go)


def test_backup_rule():
    from pool.scoring import Golfer
    def team(extra_out=False):
        gs = [Golfer(f"G{i}", f"G{i}", i - 6, "F", False) for i in range(12)]
        gs[0] = Golfer("Hal Sutton", "Hal Sutton", None, "WD", True)
        return gs + [Golfer("Backup Guy", "Backup Guy", -9, "F", False)]
    used = run.apply_backups({"David": team(), "Alan": team()}, {"David": "Hal Sutton"})
    assert used["David"][0].status == "Replaced" and not used["David"][12].out
    assert used["Alan"][12].status == "Backup" and used["Alan"][12].out
    st = {s.person: s for s in standings({"David": [], "Alan": []}, used)}
    assert any(g.roster_name == "Backup Guy" for g in st["David"].top5)
    assert all(g.roster_name != "Backup Guy" for g in st["Alan"].top5)
    teams = run.load_teams(2002)
    assert all(len(v) == 13 for v in teams.values()) and teams["David"][12] == "Shigeki Maruyama"
    assert "Backup" in day_csv(list(st.values()))


def test_place_format_and_audit(tmp_path):
    from pool import venues
    assert venues.tidy_place("Hoylake, Merseyside, England") == "Hoylake, England"
    assert venues.tidy_place("Pinehurst, North Carolina, U.S.") == "Pinehurst, NC"
    fixed = venues.merge({"course": "Royal Liverpool GC", "place": "Hoylake", "par": 72, "yards": 7258},
                         {"course": "Royal Liverpool Golf Club", "place": "Hoylake, Merseyside, England"}, "open")
    assert fixed["place"] == "Hoylake, England" and fixed["course"] == "Royal Liverpool GC"
    good = {"key": "masters", "name": "Masters", "state": "final", "start": "2010-04-08", "end": "2010-04-11",
            "venue": {"course": "Augusta National Golf Club", "place": "Augusta, GA", "par": 72, "yards": 7435}}
    bad = {"key": "open", "name": "British Open", "state": "final", "start": "2006-07-20", "end": "2006-07-23",
           "venue": {"course": "Royal Liverpool GC", "place": "Hoylake", "par": 72, "yards": 0}}
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "2006.json").write_text(json.dumps({"year": 2006, "majors": [good, bad]}))
    assert venues.audit(tmp_path) == ["2006 British Open: place (Hoylake), yards"]


def test_dns_shown_as_dnp():
    assert espn._out_status({}, "DNS") == "DNP"
    assert espn._out_status({"description": "Did not start"}, "") == "DNP"


def test_place_with_coordinates_and_generic_course():
    from pool import venues
    assert venues.tidy_place("Brookline, Massachusetts 42°19′N 71°9′W \ufeff / \ufeff 42.317°N") == "Brookline, MA"
    kept = venues.merge({"course": "The Country Club", "place": "Brookline, MA", "par": 70, "yards": 7254},
                        {"course": "The Country Club", "place": "Brookline, Massachusetts 42°19′N", "par": 70}, "usopen")
    assert kept["place"] == "Brookline, MA"
