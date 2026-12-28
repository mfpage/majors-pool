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

PER_RUN = 8  # Wikipedia pages read per run, so the catch-up is gentle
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


def tidy_place(place: str) -> str:
    """'Pinehurst, North Carolina, U.S.' -> 'Pinehurst, NC' (the style ESPN uses)."""
    parts = [p.strip() for p in (place or "").split(",") if p.strip()]
    parts = [p for p in parts if p.lower().rstrip(".") not in ("u.s", "us", "usa", "united states")]
    if len(parts) >= 2 and parts[-1].lower() in STATES:
        parts = [parts[0], STATES[parts[-1].lower()]]
    return ", ".join(parts)


def merge(espn: dict | None, wiki: dict) -> dict:
    v = dict(espn or {})
    if wiki.get("course") and (not v.get("course") or not (_words(v["course"]) & _words(wiki["course"]))):
        # ESPN has no course, or a different course altogether: use Wikipedia's
        for k in ("course", "place", "yards", "par"):
            if wiki.get(k):
                v[k] = tidy_place(wiki[k]) if k == "place" else wiki[k]
    for k in ("course", "place", "par", "yards"):
        if not v.get(k) and wiki.get(k):
            v[k] = tidy_place(wiki[k]) if k == "place" else wiki[k]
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
            new = merge(entry.get("venue"), wiki)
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
