"""Course details (course, place, par, yards) for past majors.

ESPN's older records often lack them, show par and yardage as 0, or name the
wrong course (the 2003 Open as "Plainfield CC"). Each finished major is checked
once against its Wikipedia page: missing details are filled in, and when ESPN
names a different course altogether, Wikipedia's course, place and yardage are
used. Results are never touched, only the course line under each heading.
config.json's "venue_overrides" have the final word.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from . import wikipedia

PER_RUN = 120  # Wikipedia pages read per run: enough to check every past major in one run
STOP = {"golf", "club", "course", "links", "country", "cc", "gc", "the", "resort", "no",
        "national", "at", "and", "of", "state", "park", "championship"}
STATES = {
    "alabama": "AL", "alaska": "AK", "arizona": "AZ", "arkansas": "AR", "california": "CA",
    "colorado": "CO", "connecticut": "CT", "delaware": "DE", "florida": "FL", "georgia": "GA",
    "hawaii": "HI", "idaho": "ID", "illinois": "IL", "indiana": "IN", "iowa": "IA", "kansas": "KS",
    "kentucky": "KY", "louisiana": "LA", "maine": "ME", "maryland": "MD", "massachusetts": "MA",
    "michigan": "MI", "minnesota": "MN", "mississippi": "MS", "missouri": "MO", "montana": "MT",
    "nebraska": "NE", "nevada": "NV", "new hampshire": "NH", "new jersey": "NJ", "new mexico": "NM",
    "new york": "NY", "north carolina": "NC", "north dakota": "ND", "ohio": "OH", "oklahoma": "OK",
    "oregon": "OR", "pennsylvania": "PA", "rhode island": "RI", "south carolina": "SC",
    "south dakota": "SD", "tennessee": "TN", "texas": "TX", "utah": "UT", "vermont": "VT",
    "virginia": "VA", "washington": "WA", "west virginia": "WV", "wisconsin": "WI", "wyoming": "WY",
}


def _words(name: str) -> set:
    return {w for w in re.findall(r"[a-z]+", (name or "").lower()) if w not in STOP and len(w) > 1}


COUNTRIES = ("Scotland", "England", "Northern Ireland", "Wales")
US_PLACE = re.compile(r"^[^,]+, [A-Z]{2}$")
UK_PLACE = re.compile(r"^[^,]+, (%s)$" % "|".join(COUNTRIES))


def tidy_place(place: str) -> str:
    """'Pinehurst, North Carolina, U.S.' -> 'Pinehurst, NC' (the style ESPN uses);
    'Hoylake, Merseyside, England' -> 'Hoylake, England'."""
    place = re.split(r"\d+°", (place or "").replace("\ufeff", ""))[0]  # drop map coordinates
    parts = [p.strip(" /") for p in place.split(",") if p.strip(" /")]
    parts = [p for p in parts if p.lower().rstrip(".") not in ("u.s", "us", "usa", "united states", "uk",
                                                               "united kingdom")]
    if len(parts) >= 2 and parts[-1].lower() in STATES:
        parts = [parts[0], STATES[parts[-1].lower()]]
    elif len(parts) >= 2 and parts[-1] in COUNTRIES:
        parts = [parts[0], parts[-1]]
    return ", ".join(parts)


def place_ok(key: str, place: str) -> bool:
    """City, ST for the three U.S. majors; City, Country for the Open."""
    return bool((UK_PLACE if key == "open" else US_PLACE).match(place or ""))


def problems(entry: dict) -> list[str]:
    """What's missing or malformed in a finished major's details."""
    v = entry.get("venue") or {}
    out = []
    if not v.get("course"):
        out.append("course")
    if not place_ok(entry.get("key"), v.get("place")):
        out.append(f"place ({v.get('place') or 'blank'})")
    if not v.get("par"):
        out.append("par")
    if not v.get("yards"):
        out.append("yards")
    if not (entry.get("start") and entry.get("end")) or entry["start"] > entry["end"]:
        out.append("dates")
    return out


def audit(docs: Path) -> list[str]:
    """One line per finished major with missing or malformed details."""
    lines = []
    for path in sorted((docs / "data").glob("[0-9][0-9][0-9][0-9].json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        for entry in data.get("majors", []):
            if entry.get("state") == "final" and problems(entry):
                lines.append(f"{data.get('year')} {entry.get('name')}: {', '.join(problems(entry))}")
    return lines


def merge(espn: dict | None, wiki: dict, key: str | None = None) -> dict:
    v = dict(espn or {})
    mine, theirs = _words(v.get("course")), _words(wiki.get("course"))
    if wiki.get("course") and (not v.get("course") or (mine and theirs and not mine & theirs)):
        # ESPN has no course, or a different course altogether: use Wikipedia's
        for k in ("course", "place", "yards", "par"):
            if wiki.get(k):
                v[k] = tidy_place(wiki[k]) if k == "place" else wiki[k]
    for k in ("course", "place", "par", "yards"):
        if not v.get(k) and wiki.get(k):
            v[k] = tidy_place(wiki[k]) if k == "place" else wiki[k]
    if key and not place_ok(key, v.get("place")):
        # ESPN's place lacks the state or country ("Hoylake"): tidy it, or use Wikipedia's
        tidied = tidy_place(v.get("place"))
        if place_ok(key, tidied):
            v["place"] = tidied
        elif place_ok(key, tidy_place(wiki.get("place"))):
            v["place"] = tidy_place(wiki["place"])
    return v


def fill(docs: Path, config: dict, fetch=wikipedia.fetch_html, limit: int = PER_RUN) -> int:
    """Check up to `limit` finished majors not yet checked. Returns how many changed."""
    overrides = config.get("venue_overrides", {})
    left, changed = limit, 0
    for path in sorted((docs / "data").glob("[0-9][0-9][0-9][0-9].json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        year, dirty = data.get("year"), False
        for entry in data.get("majors", []):
            fix = overrides.get(str(year), {}).get(entry.get("key"))
            if fix and any((entry.get("venue") or {}).get(k) != v for k, v in fix.items()):
                entry["venue"] = {**(entry.get("venue") or {}), **fix}
                dirty = True
            if entry.get("state") != "final" or entry.get("venue_checked") or left <= 0:
                continue
            left -= 1
            try:
                wiki, _, _ = wikipedia.parse_infobox(fetch(wikipedia.TITLES[entry["key"]].format(y=year)), year)
            except LookupError:
                wiki = {}  # no page: nothing to add, don't ask again
            except Exception as exc:
                print(f"[venues] {year} {entry.get('name')}: couldn't read Wikipedia ({exc}); will retry")
                continue
            new = merge(entry.get("venue"), wiki, entry.get("key"))
            if fix:
                new.update(fix)
            if new != (entry.get("venue") or {}):
                print(f"[venues] {year} {entry.get('name')}: {entry.get('venue')} -> {new}")
                entry["venue"] = new
                changed += 1
            entry["venue_checked"] = True
            dirty = True
        if dirty:
            path.write_text(json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8")
    return changed
