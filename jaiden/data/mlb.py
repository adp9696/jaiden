"""MLB data from the official MLB Stats API (statsapi.mlb.com, free, no key)."""
from __future__ import annotations

from datetime import date, datetime, timezone
from typing import Any

from jaiden.data import cache, teams

BASE = "https://statsapi.mlb.com/api/v1"

HITTING = {"hits": "hits", "home_runs": "homeRuns", "hr": "homeRuns", "total_bases": "totalBases", "tb": "totalBases",
           "rbis": "rbi", "rbi": "rbi", "runs": "runs", "walks": "baseOnBalls", "batter_strikeouts": "strikeOuts",
           "stolen_bases": "stolenBases", "doubles": "doubles", "singles": "singles",
           "hits_runs_rbis": ("hits", "runs", "rbi")}
PITCHING = {"strikeouts": "strikeOuts", "k": "strikeOuts", "pitcher_strikeouts": "strikeOuts", "outs": "outs",
            "pitcher_outs": "outs", "earned_runs": "earnedRuns", "hits_allowed": "hits", "walks_allowed": "baseOnBalls",
            "pitches": "numberOfPitches"}


def current_season(today: date | None = None) -> int:
    d = today or datetime.now(timezone.utc).date()
    return d.year if d.month >= 3 else d.year - 1


def find_player(name: str) -> dict[str, Any]:
    data = cache.get_json(f"{BASE}/people/search", params={"names": name, "sportIds": 1}, ttl=cache.TTL_DAY)
    people = data.get("people") or []
    if not people:
        raise ValueError(f"no MLB player matching {name!r}")
    active = [p for p in people if p.get("active")]
    p = (active or people)[0]
    return {"id": p["id"], "name": p.get("fullName"), "position": (p.get("primaryPosition") or {}).get("abbreviation")}


def player_log(name: str, stat: str, seasons: list[int] | None = None) -> dict[str, Any]:
    key = stat.lower().replace(" ", "_")
    if key in PITCHING:
        group, field = "pitching", PITCHING[key]
    elif key in HITTING:
        group, field = "hitting", HITTING[key]
    else:
        raise ValueError(f"unknown MLB stat {stat!r}; options: {sorted(set(HITTING) | set(PITCHING))}")
    p = find_player(name)
    seasons = seasons or [current_season() - 1, current_season()]
    games = []
    for s in sorted(set(seasons)):
        ttl = cache.TTL_GAMELOG if s == current_season() else cache.TTL_FOREVER
        data = cache.get_json(f"{BASE}/people/{p['id']}/stats",
                              params={"stats": "gameLog", "group": group, "season": s, "gameType": "R"}, ttl=ttl)
        for sp in (data.get("stats") or [{}])[0].get("splits", []):
            st = sp.get("stat", {})
            if isinstance(field, tuple):
                val = sum(float(st.get(f) or 0) for f in field)
            elif field == "singles":
                val = float(st.get("hits", 0)) - sum(float(st.get(f, 0)) for f in ("doubles", "triples", "homeRuns"))
            else:
                val = float(st.get(field) or 0)
            opp = (sp.get("opponent") or {}).get("name", "")
            games.append({"date": sp.get("date"), "opp": teams.resolve("mlb", opp) or opp, "home": sp.get("isHome"),
                          "value": val, "pa": st.get("plateAppearances"), "ip": st.get("inningsPitched")})
    games.sort(key=lambda g: g["date"] or "")
    return {"player": p["name"], "position": p["position"], "stat": field if isinstance(field, str) else "+".join(field),
            "group": group, "games": games}


def schedule(day: date | str | None = None) -> list[dict[str, Any]]:
    d = day or datetime.now(timezone.utc).date().isoformat()
    data = cache.get_json(f"{BASE}/schedule",
                          params={"sportId": 1, "date": str(d), "hydrate": "probablePitcher,team,venue,weather,linescore"},
                          ttl=cache.TTL_LIVE)
    out = []
    for dt in data.get("dates", []):
        for g in dt.get("games", []):
            h, a = g["teams"]["home"], g["teams"]["away"]
            out.append({
                "game_pk": g["gamePk"], "start": g.get("gameDate"), "status": (g.get("status") or {}).get("detailedState"),
                "home": teams.resolve("mlb", h["team"].get("abbreviation") or h["team"]["name"]),
                "away": teams.resolve("mlb", a["team"].get("abbreviation") or a["team"]["name"]),
                "home_probable": (h.get("probablePitcher") or {}).get("fullName"),
                "home_probable_id": (h.get("probablePitcher") or {}).get("id"),
                "away_probable": (a.get("probablePitcher") or {}).get("fullName"),
                "away_probable_id": (a.get("probablePitcher") or {}).get("id"),
                "venue": (g.get("venue") or {}).get("name"),
                "weather": g.get("weather") or None,  # e.g. {"condition": "Sunny", "temp": "78", "wind": "9 mph, Out To CF"}
            })
    return out


def pitcher_profile(pid: int, season: int | None = None) -> dict[str, Any]:
    season = season or current_season()
    data = cache.get_json(f"{BASE}/people/{pid}/stats",
                          params={"stats": "season,lastXGames", "group": "pitching", "season": season, "limit": 3},
                          ttl=cache.TTL_GAMELOG)
    out: dict[str, Any] = {"season": season}
    for blk in data.get("stats", []):
        kind = (blk.get("type") or {}).get("displayName")
        sp = (blk.get("splits") or [{}])[0].get("stat", {})
        if sp:
            out[kind] = {k: sp.get(k) for k in ("era", "whip", "inningsPitched", "strikeOuts", "baseOnBalls",
                                                "strikeoutsPer9Inn", "walksPer9Inn", "homeRunsPer9", "gamesStarted",
                                                "avg", "ops") if k in sp}
    return out
