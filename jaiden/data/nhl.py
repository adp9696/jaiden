"""NHL data from the league's public API (api-web.nhle.com, search.d3.nhle.com; free, no key).

Player game logs for props (skaters and goalies), standings for team form, and each game's goalie
comparison. Confirmed starting goalies are not in the API: they come from news (e.g. Daily Faceoff).
"""
from __future__ import annotations

from datetime import date, datetime, timezone
from typing import Any

from jaiden.data import cache, teams

BASE = "https://api-web.nhle.com/v1"
SEARCH = "https://search.d3.nhle.com/api/v1/search/player"

# stat name -> game-log field(s); a tuple is summed
SKATER = {"points": "points", "goals": "goals", "assists": "assists", "shots_on_goal": "shots", "shots": "shots",
          "sog": "shots", "power_play_points": "powerPlayPoints", "pp_points": "powerPlayPoints",
          "power_play_goals": "powerPlayGoals", "pim": "pim", "plus_minus": "plusMinus",
          "anytime_goal": "goals", "goal_scorer": "goals"}
GOALIE = {"saves": "saves", "goalie_saves": "saves", "goals_against": "goalsAgainst", "shots_against": "shotsAgainst"}


def current_season(today: date | None = None) -> int:
    """Ending year of the current NHL season (2027 for 2026-27)."""
    d = today or datetime.now(timezone.utc).date()
    return d.year + 1 if d.month >= 8 else d.year


def season_id(end_year: int) -> str:
    return f"{end_year - 1}{end_year}"


def _minutes(toi: str | None) -> float | None:
    if not toi or ":" not in toi:
        return None
    m, s = toi.split(":")[:2]
    try:
        return round(int(m) + int(s) / 60, 2)
    except ValueError:
        return None


def find_player(name: str) -> dict[str, Any]:
    data = cache.get_json(SEARCH, params={"culture": "en-us", "limit": 10, "q": name, "active": "true"}, ttl=cache.TTL_DAY)
    if not data:
        data = cache.get_json(SEARCH, params={"culture": "en-us", "limit": 10, "q": name}, ttl=cache.TTL_DAY)
    if not data:
        raise ValueError(f"no NHL player matching {name!r}")
    exact = [p for p in data if (p.get("name") or "").lower() == name.strip().lower()]
    p = (exact or data)[0]
    return {"id": str(p["playerId"]), "name": p.get("name"), "position": p.get("positionCode"),
            "team": teams.resolve("nhl", p.get("teamAbbrev")) or p.get("teamAbbrev")}


def parse_game_log(data: dict[str, Any], field: str, goalie: bool) -> list[dict[str, Any]]:
    games = []
    for g in data.get("gameLog") or []:
        if goalie:
            sa, ga = g.get("shotsAgainst"), g.get("goalsAgainst")
            if field == "saves":
                val = (sa or 0) - (ga or 0) if sa is not None else None
            else:
                val = g.get(field)
        else:
            val = g.get(field)
        if val is None:
            continue
        row = {"date": g.get("gameDate"), "opp": teams.resolve("nhl", g.get("opponentAbbrev")) or g.get("opponentAbbrev"),
               "home": g.get("homeRoadFlag") == "H", "value": float(val), "minutes": _minutes(g.get("toi"))}
        if goalie:
            row.update({"started": bool(g.get("gamesStarted")), "shots_against": sa, "decision": g.get("decision")})
        else:
            row.update({"shots": g.get("shots"), "pp_points": g.get("powerPlayPoints")})
        games.append(row)
    return games


def player_log(name: str, stat: str, seasons: list[int] | None = None) -> dict[str, Any]:
    key = stat.lower().replace(" ", "_").replace("player_", "")
    p = find_player(name)
    goalie = p["position"] == "G"
    table = GOALIE if goalie else SKATER
    if key not in table:
        who = "goalie" if goalie else "skater"
        raise ValueError(f"{p['name']} is a {who}; {who} stats: {sorted(table)}")
    field = table[key]
    cur = current_season()
    seasons = seasons or [cur - 1, cur]
    games: list[dict[str, Any]] = []
    for s in sorted(set(seasons)):
        ttl = cache.TTL_GAMELOG if s == cur else cache.TTL_FOREVER
        try:
            data = cache.get_json(f"{BASE}/player/{p['id']}/game-log/{season_id(s)}/2", ttl=ttl)
        except cache.SourceError:
            if s == cur:
                raise
            continue
        games.extend(parse_game_log(data, field, goalie))
    if goalie:
        games = [g for g in games if g.get("started")]  # saves props are only for starts
    games.sort(key=lambda g: g["date"] or "")
    return {"player": p["name"], "position": p["position"], "team": p["team"], "stat": key, "games": games}


def standings() -> dict[str, dict[str, Any]]:
    data = cache.get_json(f"{BASE}/standings/now", ttl=cache.TTL_GAMELOG)
    out = {}
    for r in data.get("standings") or []:
        code = teams.resolve("nhl", (r.get("teamAbbrev") or {}).get("default"))
        if not code:
            continue
        gp = r.get("gamesPlayed") or 0
        out[code] = {
            "record": f"{r.get('wins')}-{r.get('losses')}-{r.get('otLosses')}", "points": r.get("points"),
            "point_pct": r.get("pointPctg") and round(r["pointPctg"], 3),
            "goals_for_pg": round(r["goalFor"] / gp, 2) if gp else None,
            "goals_against_pg": round(r["goalAgainst"] / gp, 2) if gp else None,
            "home": f"{r.get('homeWins')}-{r.get('homeLosses')}-{r.get('homeOtLosses')}",
            "road": f"{r.get('roadWins')}-{r.get('roadLosses')}-{r.get('roadOtLosses')}",
            "last_10": f"{r.get('l10Wins')}-{r.get('l10Losses')}-{r.get('l10OtLosses')}",
            "last_10_goals_for": r.get("l10GoalsFor"), "last_10_goals_against": r.get("l10GoalsAgainst"),
            "streak": f"{r.get('streakCode') or ''}{r.get('streakCount') or ''}",
        }
    return out


def find_game_id(home: str, away: str, day: str | None = None) -> str | None:
    data = cache.get_json(f"{BASE}/schedule/{day}" if day else f"{BASE}/schedule/now", ttl=cache.TTL_LIVE)
    for wk in data.get("gameWeek") or []:
        for g in wk.get("games") or []:
            h = teams.resolve("nhl", (g.get("homeTeam") or {}).get("abbrev"))
            a = teams.resolve("nhl", (g.get("awayTeam") or {}).get("abbrev"))
            if h == home and a == away:
                return str(g["id"])
    return None


def goalie_matchup(home: str, away: str, day: str | None = None) -> dict[str, Any] | None:
    """Each side's goalies this season (record, GAA, save %) from the game's NHL.com landing page."""
    gid = find_game_id(home, away, day)
    if not gid:
        return None
    data = cache.get_json(f"{BASE}/gamecenter/{gid}/landing", ttl=cache.TTL_LIVE)
    gc = (data.get("matchup") or {}).get("goalieComparison") or {}

    def side(s: dict[str, Any]) -> dict[str, Any]:
        tot = s.get("teamTotals") or {}
        return {"team_save_pct": tot.get("savePctg") and round(tot["savePctg"], 3),
                "team_gaa": tot.get("gaa") and round(tot["gaa"], 2),
                "goalies": [{"name": f"{(g.get('firstName') or {}).get('default', '')} {(g.get('lastName') or {}).get('default', '')}".strip(),
                             "games": g.get("gamesPlayed"), "record": g.get("record"), "gaa": g.get("gaa"),
                             "save_pct": g.get("savePctg"), "shutouts": g.get("shutouts")}
                            for g in s.get("leaders") or []]}
    return {"nhl_game_id": gid, home: side(gc.get("homeTeam") or {}), away: side(gc.get("awayTeam") or {}),
            "note": "Starters are not confirmed here; check team reports or dailyfaceoff.com close to puck drop."}
