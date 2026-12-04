"""NBA player and team data from stats.nba.com via `nba_api`.

Note: stats.nba.com often blocks requests from cloud/datacenter IPs. It works from home
connections; every call has a timeout and errors surface to the agent as SourceError.
"""
from __future__ import annotations

from datetime import date
from typing import Any

from jaiden.data import cache, teams

STAT_COLS = {
    "points": ["PTS"], "pts": ["PTS"], "rebounds": ["REB"], "reb": ["REB"], "assists": ["AST"], "ast": ["AST"],
    "threes": ["FG3M"], "3pm": ["FG3M"], "steals": ["STL"], "blocks": ["BLK"], "turnovers": ["TOV"],
    "pra": ["PTS", "REB", "AST"], "points_rebounds_assists": ["PTS", "REB", "AST"],
    "points_rebounds": ["PTS", "REB"], "pr": ["PTS", "REB"], "points_assists": ["PTS", "AST"], "pa": ["PTS", "AST"],
    "rebounds_assists": ["REB", "AST"], "ra": ["REB", "AST"], "stocks": ["STL", "BLK"], "fga": ["FGA"],
    "minutes": ["MIN"], "fg3a": ["FG3A"], "ftm": ["FTM"],
}


def season_str(today: date | None = None) -> str:
    d = today or date.today()
    y = d.year if d.month >= 8 else d.year - 1
    return f"{y}-{str(y + 1)[-2:]}"


def find_player(name: str) -> dict[str, Any]:
    from nba_api.stats.static import players

    hits = players.find_players_by_full_name(name)
    if not hits:
        last = name.split()[-1]
        hits = [p for p in players.find_players_by_last_name(last)
                if name.lower().split()[0][:3] in p["full_name"].lower()]
    if not hits:
        raise ValueError(f"no NBA player matching {name!r}")
    active = [p for p in hits if p.get("is_active")]
    return (active or hits)[0]


def player_log(name: str, stat: str, seasons: list[str] | None = None) -> dict[str, Any]:
    from nba_api.stats.endpoints import playergamelog

    cols = STAT_COLS.get(stat.lower().replace(" ", "_").replace("+", "_"))
    if not cols:
        raise ValueError(f"unknown NBA stat {stat!r}; options: {sorted(STAT_COLS)}")
    p = find_player(name)
    cur = season_str()
    seasons = seasons or [cur]

    def fetch(season: str) -> list[dict[str, Any]]:
        try:
            df = playergamelog.PlayerGameLog(player_id=p["id"], season=season, timeout=20).get_data_frames()[0]
        except Exception as e:  # nba_api raises plain requests errors
            raise cache.SourceError(f"stats.nba.com unavailable: {type(e).__name__}") from e
        return df.to_dict("records")

    games: list[dict[str, Any]] = []
    for s in seasons:
        ttl = cache.TTL_GAMELOG if s == cur else cache.TTL_FOREVER
        games.extend(cache.memo(f"nba_log:{p['id']}:{s}", ttl, lambda s=s: fetch(s)))
    if len(games) < 10 and seasons == [cur]:
        prev = f"{int(cur[:4]) - 1}-{cur[2:4]}"
        games.extend(cache.memo(f"nba_log:{p['id']}:{prev}", cache.TTL_FOREVER, lambda: fetch(prev)))
    from datetime import datetime as _dt
    games.sort(key=lambda g: _dt.strptime(g["GAME_DATE"].title(), "%b %d, %Y"))
    out = []
    for g in games:
        m = g["MATCHUP"]  # "BOS vs. NYK" or "BOS @ NYK"
        opp = m.split()[-1]
        out.append({
            "date": g["GAME_DATE"], "opp": teams.resolve("nba", opp) or opp, "home": " vs. " in m,
            "value": float(sum(g.get(c) or 0 for c in cols)), "minutes": float(g.get("MIN") or 0),
            "result": g.get("WL"),
        })
    return {"player": p["full_name"], "stat": "+".join(cols), "games": out}


def team_advanced(last_n_games: int = 0, season: str | None = None) -> dict[str, dict[str, float]]:
    from nba_api.stats.endpoints import leaguedashteamstats

    season = season or season_str()

    def fetch() -> dict[str, dict[str, float]]:
        try:
            df = leaguedashteamstats.LeagueDashTeamStats(
                season=season, measure_type_detailed_defense="Advanced", last_n_games=last_n_games, timeout=20,
            ).get_data_frames()[0]
        except Exception as e:
            raise cache.SourceError(f"stats.nba.com unavailable: {type(e).__name__}") from e
        out = {}
        for r in df.to_dict("records"):
            code = teams.resolve("nba", r["TEAM_NAME"])
            if code:
                out[code] = {k.lower(): round(float(r[k]), 1) for k in
                             ("PACE", "OFF_RATING", "DEF_RATING", "NET_RATING", "W_PCT") if k in r}
                out[code]["net_rank"] = int(r.get("NET_RATING_RANK", 0) or 0)
        return out

    return cache.memo(f"nba_adv:{season}:{last_n_games}", cache.TTL_GAMELOG, fetch)
