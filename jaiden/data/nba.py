"""NBA player and team data: stats.nba.com via `nba_api`, with ESPN as the fallback for game logs.

stats.nba.com often blocks requests from cloud/datacenter IPs (it works from home connections),
so player game logs fall back to ESPN's athlete game log. After a stats.nba.com failure we skip
it for a while instead of waiting on its timeout for every request.
"""
from __future__ import annotations

import logging
import threading
import time
from datetime import date, datetime
from typing import Any

from jaiden import config
from jaiden.data import cache, teams

log = logging.getLogger("jaiden.data.nba")
ESPN_SITE = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba"
ESPN_GAMELOG = "https://site.web.api.espn.com/apis/common/v3/sports/basketball/nba/athletes/{id}/gamelog"
NBA_STATS_SKIP_SECONDS = 1800
_nba_stats_down_until = 0.0
_down_lock = threading.Lock()
# our stat column -> (ESPN label, which half of a "made-attempted" value; None for a plain number)
ESPN_COLS = {"PTS": ("PTS", None), "REB": ("REB", None), "AST": ("AST", None), "STL": ("STL", None),
             "BLK": ("BLK", None), "TOV": ("TO", None), "MIN": ("MIN", None), "FG3M": ("3PT", 0),
             "FG3A": ("3PT", 1), "FGA": ("FG", 1), "FTM": ("FT", 0)}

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


def _stats_nba_available() -> bool:
    return time.time() >= _nba_stats_down_until


def _mark_stats_nba_down(err: Exception) -> None:
    global _nba_stats_down_until
    with _down_lock:
        _nba_stats_down_until = time.time() + NBA_STATS_SKIP_SECONDS
    log.warning("stats.nba.com failed (%s: %s); using ESPN for %d minutes", type(err).__name__, err,
                NBA_STATS_SKIP_SECONDS // 60)


def _cols_for(stat: str) -> list[str]:
    cols = STAT_COLS.get(stat.lower().replace(" ", "_").replace("+", "_"))
    if not cols:
        raise ValueError(f"unknown NBA stat {stat!r}; options: {sorted(STAT_COLS)}")
    return cols


def player_log(name: str, stat: str, seasons: list[str] | None = None) -> dict[str, Any]:
    """Game log for one player and stat. Tries stats.nba.com, then ESPN."""
    cols = _cols_for(stat)
    if _stats_nba_available():
        try:
            return _player_log_stats_nba(name, cols, seasons)
        except cache.SourceError as e:
            _mark_stats_nba_down(e.__cause__ or e)
    try:
        return _player_log_espn(name, cols, seasons)
    except cache.SourceError as e:
        log.warning("ESPN game log failed for %r: %s", name, e)
        raise cache.SourceError(f"NBA game logs unavailable (stats.nba.com and ESPN both failed): {e}") from e


def _player_log_stats_nba(name: str, cols: list[str], seasons: list[str] | None) -> dict[str, Any]:
    from nba_api.stats.endpoints import playergamelog

    p = find_player(name)
    cur = season_str()
    seasons = seasons or [cur]
    timeout = 8 if config.SAAS else 20

    def fetch(season: str) -> list[dict[str, Any]]:
        try:
            df = playergamelog.PlayerGameLog(player_id=p["id"], season=season, timeout=timeout).get_data_frames()[0]
        except Exception as e:  # nba_api raises plain requests errors
            raise cache.SourceError(f"stats.nba.com unavailable: {type(e).__name__}") from e
        return df.to_dict("records")

    games: list[dict[str, Any]] = []
    for s in seasons:
        ttl = cache.TTL_GAMELOG if s == cur else cache.TTL_FOREVER
        games.extend(cache.memo(f"nba_log:{p['id']}:{s}", ttl, lambda s=s: fetch(s)))
    if len(games) < 10 and seasons == [cur]:
        prev = _prev_season(cur)
        games.extend(cache.memo(f"nba_log:{p['id']}:{prev}", cache.TTL_FOREVER, lambda: fetch(prev)))
    games.sort(key=lambda g: datetime.strptime(g["GAME_DATE"].title(), "%b %d, %Y"))
    out = []
    for g in games:
        m = g["MATCHUP"]  # "BOS vs. NYK" or "BOS @ NYK"
        opp = m.split()[-1]
        out.append({
            "date": g["GAME_DATE"], "opp": teams.resolve("nba", opp) or opp, "home": " vs. " in m,
            "value": float(sum(g.get(c) or 0 for c in cols)), "minutes": float(g.get("MIN") or 0),
            "result": g.get("WL"),
        })
    return {"player": p["full_name"], "stat": "+".join(cols), "games": out, "source": "stats.nba.com"}


def _prev_season(season: str) -> str:
    y = int(season[:4]) - 1
    return f"{y}-{str(y + 1)[-2:]}"


# ------------------------------------------------------------------ ESPN fallback
def _espn_roster_index() -> dict[str, dict[str, Any]]:
    """Lower-cased player name -> {id, name, team} across all 30 NBA rosters (cached a day)."""
    def build() -> dict[str, dict[str, Any]]:
        data = cache.get_json(f"{ESPN_SITE}/teams", ttl=cache.TTL_HISTORY)
        team_list = [t.get("team") or t for lg in data.get("sports", [{}])[0].get("leagues", [{}])
                     for t in lg.get("teams", [])]
        index: dict[str, dict[str, Any]] = {}
        for t in team_list:
            try:
                roster = cache.get_json(f"{ESPN_SITE}/teams/{t['id']}/roster", ttl=cache.TTL_DAY)
            except cache.SourceError as e:
                log.warning("ESPN roster for %s failed: %s", t.get("abbreviation"), e)
                continue
            athletes = roster.get("athletes") or []
            if athletes and isinstance(athletes[0], dict) and "items" in athletes[0]:  # grouped by position
                athletes = [a for grp in athletes for a in grp.get("items", [])]
            for a in athletes:
                nm = a.get("displayName") or a.get("fullName")
                if nm and a.get("id"):
                    index[nm.lower()] = {"id": str(a["id"]), "name": nm, "team": t.get("abbreviation")}
        if not index:
            raise cache.SourceError("ESPN returned no NBA rosters")
        return index

    return cache.memo("espn_nba_roster_index", cache.TTL_DAY, build)


def _espn_find_player(name: str) -> dict[str, Any]:
    index = _espn_roster_index()
    suffixes = {"jr", "sr", "ii", "iii", "iv", "v"}

    def norm(n: str) -> list[str]:
        parts = " ".join(n.lower().replace(".", "").replace("'", "").split()).split()
        while len(parts) > 1 and parts[-1] in suffixes:
            parts.pop()                       # "Derrick Jones Jr." and "Derrick Jones" are the same player
        return parts

    want = norm(name)
    plain = {" ".join(norm(k)): v for k, v in index.items()}
    if " ".join(want) in plain:
        return plain[" ".join(want)]
    # same last name and a first name that starts the same way; never a different first name
    hits = [v for k, v in plain.items()
            if k.split()[-1] == want[-1] and (len(want) == 1 or k.split()[0].startswith(want[0]) or want[0].startswith(k.split()[0]))]
    if len(hits) != 1:
        raise ValueError(f"no single NBA player matching {name!r}" if hits else f"no NBA player matching {name!r}")
    return hits[0]


def _espn_season_year(season: str) -> int:
    """'2025-26' -> 2026 (ESPN names a season by the year it ends)."""
    return int(season[:4]) + 1


def _espn_value(stats: list[str], labels: list[str], col: str) -> float:
    label, half = ESPN_COLS[col]
    if label not in labels:
        return 0.0
    raw = str(stats[labels.index(label)] if labels.index(label) < len(stats) else "0")
    if half is not None:
        parts = raw.split("-")
        raw = parts[half] if len(parts) > half else "0"
    try:
        return float(raw)
    except ValueError:
        return 0.0


def parse_espn_gamelog(data: dict[str, Any], cols: list[str]) -> list[dict[str, Any]]:
    """Regular-season and playoff games from an ESPN athlete game log response."""
    labels = data.get("labels") or []
    meta = data.get("events") or {}
    out = []
    for st in data.get("seasonTypes") or []:
        if "preseason" in (st.get("displayName") or "").lower():
            continue
        for cat in st.get("categories") or []:
            if cat.get("type") not in (None, "event"):
                continue
            for row in cat.get("events") or []:
                ev = meta.get(str(row.get("eventId"))) or {}
                stats = row.get("stats") or []
                if not ev or not stats:
                    continue
                opp = (ev.get("opponent") or {}).get("abbreviation") or ""
                when = ev.get("gameDate") or ""
                try:
                    d = datetime.fromisoformat(when.replace("Z", "+00:00"))
                    shown = d.strftime("%b %d, %Y").upper()
                except ValueError:
                    d, shown = datetime.min, when[:10]
                out.append({
                    "_sort": d.replace(tzinfo=None), "date": shown,
                    "opp": teams.resolve("nba", opp) or opp, "home": (ev.get("atVs") or "").strip() != "@",
                    "value": float(sum(_espn_value(stats, labels, c) for c in cols)),
                    "minutes": _espn_value(stats, labels, "MIN"), "result": ev.get("gameResult"),
                })
    seen, unique = set(), []
    for g in sorted(out, key=lambda g: g["_sort"]):
        k = (g["date"], g["opp"])
        if k not in seen:
            seen.add(k)
            g.pop("_sort")
            unique.append(g)
    return unique


def _player_log_espn(name: str, cols: list[str], seasons: list[str] | None) -> dict[str, Any]:
    p = _espn_find_player(name)
    cur = season_str()
    seasons = seasons or [cur]
    games: list[dict[str, Any]] = []

    def fetch(season: str) -> list[dict[str, Any]]:
        ttl = cache.TTL_GAMELOG if season == cur else cache.TTL_FOREVER
        data = cache.get_json(ESPN_GAMELOG.format(id=p["id"]), params={"season": _espn_season_year(season)}, ttl=ttl)
        return parse_espn_gamelog(data, cols)

    for s in seasons:
        games.extend(fetch(s))
    if len(games) < 10 and seasons == [cur]:
        games = fetch(_prev_season(cur)) + games
    return {"player": p["name"], "stat": "+".join(cols), "games": games, "source": "espn"}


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
