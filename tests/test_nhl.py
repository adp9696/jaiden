"""NHL support: teams, ESPN line parsing, NHL API game logs, props incl. Yes-only anytime-goal markets."""
import json

from jaiden import config, tools
from jaiden.analytics import trends
from jaiden.data import espn, history, nhl, odds_api, teams
from jaiden.store import db
from jaiden.tools import sports

SKATER_LOG = {"seasonId": 20262027, "gameTypeId": 2, "gameLog": [
    {"gameId": 2, "teamAbbrev": "EDM", "homeRoadFlag": "R", "gameDate": "2026-12-03", "goals": 1, "assists": 2,
     "points": 3, "shots": 5, "powerPlayPoints": 1, "toi": "21:30", "opponentAbbrev": "LAK"},
    {"gameId": 1, "teamAbbrev": "EDM", "homeRoadFlag": "H", "gameDate": "2026-12-01", "goals": 0, "assists": 1,
     "points": 1, "shots": 2, "powerPlayPoints": 0, "toi": "18:16", "opponentAbbrev": "VEG"},
]}
GOALIE_LOG = {"gameLog": [
    {"gameDate": "2026-12-02", "homeRoadFlag": "H", "gamesStarted": 1, "shotsAgainst": 31, "goalsAgainst": 2,
     "toi": "60:00", "opponentAbbrev": "TBL", "decision": "W"},
    {"gameDate": "2026-12-05", "homeRoadFlag": "R", "gamesStarted": 0, "shotsAgainst": 8, "goalsAgainst": 1,
     "toi": "22:10", "opponentAbbrev": "NJD"},
]}


def test_nhl_is_a_supported_moneyline_sport():
    assert "nhl" in config.SPORTS and "nhl" in config.ML_SPORTS
    assert odds_api.SPORT_KEYS["nhl"] == "icehockey_nhl"
    assert odds_api.PROP_MARKETS["nhl"]["anytime_goal"] == "player_goal_scorer_anytime"
    assert odds_api.PROP_MARKETS["nhl"]["saves"] == "player_total_saves"
    assert "dailyfaceoff.com" in config.WEB_DOMAINS
    assert len(teams.NHL) == 32


def test_team_resolution_and_aliases():
    for name, code in [("LAK", "LA"), ("Vegas Golden Knights", "VGK"), ("VEG", "VGK"), ("Utah Hockey Club", "UTAH"),
                       ("Utah Mammoth", "UTAH"), ("Maple Leafs", "TOR"), ("NJD", "NJ"), ("Montréal Canadiens", "MTL"),
                       ("TBL", "TB"), ("Islanders", "NYI")]:
        assert teams.resolve("nhl", name) == code, name


def test_espn_moneyline_details_are_not_spreads():
    # hockey: details is the favourite's moneyline; "spread" is the home puck line
    line = espn.parse_line({"details": "MTL -125", "overUnder": 6.5, "spread": 1.5,
                            "homeTeamOdds": {"moneyLine": 105}}, "nhl", "NYI", "MTL")
    assert line["home_spread"] == 1.5 and line["total_line"] == 6.5
    assert line["home_ml"] == 105 and line["away_ml"] == -125
    # no spread field: never turn -150 into a spread
    assert espn.parse_line({"details": "TOR -150"}, "nhl", "TOR", "BOS")["home_spread"] is None
    assert espn.parse_line({"details": "TOR -150"}, "nhl", "TOR", "BOS")["home_ml"] == -150
    assert espn.parse_line({"details": "NYY -160", "spread": -1.5}, "mlb", "NYY", "BOS")["home_spread"] == -1.5
    # basketball keeps reading details as a spread
    assert espn.parse_line({"details": "ORL -5.5", "overUnder": 227.5}, "nba", "ORL", "BOS")["home_spread"] == -5.5
    assert espn.parse_line({"details": "ORL -5.5"}, "nba", "BOS", "ORL")["home_spread"] == 5.5


def test_parse_schedule_event_with_dict_scores_and_goalies():
    ev = {"id": "9", "date": "2026-12-01T00:00Z", "season": {"year": 2027}, "seasonType": {"type": 2},
          "competitions": [{"status": {"type": {"completed": True, "description": "Final"}},
                            "venue": {"fullName": "Rogers Place"},
                            "broadcasts": [{"media": {"shortName": "ESPN"}}],
                            "competitors": [
                                {"homeAway": "home", "team": {"abbreviation": "EDM", "displayName": "Edmonton Oilers"},
                                 "score": {"value": 4.0}, "probables": [{"athlete": {"displayName": "Stuart Skinner"}}]},
                                {"homeAway": "away", "team": {"abbreviation": "UTAH", "displayName": "Utah Mammoth"},
                                 "score": {"value": 2.0}}]}]}
    e = espn.parse_event(ev, "nhl")
    assert (e["home"], e["away"], e["home_score"], e["away_score"]) == ("EDM", "UTAH", 4.0, 2.0)
    assert e["season_type"] == 2 and e["national_tv"] and e["probables"][0]["goalie"] == "Stuart Skinner"


def test_history_lines_come_from_stored_pickcenter(monkeypatch):
    rows = [{"espn_id": "1", "home": "MTL", "away": "VGK", "completed": True, "date": "2026-12-01",
             "home_spread": None, "total_line": None, "home_ml": None, "away_ml": None}]
    calls = []

    def fake_get(url, params=None, ttl=0, **kw):
        calls.append(params["event"])
        return {"pickcenter": [{"details": "VGK -125", "overUnder": 6.5, "spread": 1.5,
                                "homeTeamOdds": {"moneyLine": 105}, "awayTeamOdds": {"moneyLine": -125}}]}
    monkeypatch.setattr(espn.cache, "get_json", fake_get)
    espn.attach_lines(rows, "nhl")
    assert rows[0]["home_spread"] == 1.5 and rows[0]["home_ml"] == 105 and rows[0]["total_line"] == 6.5
    espn.attach_lines(rows, "nhl")  # stored forever: no second fetch
    assert calls == ["1"]


def test_season_games_from_daily_scoreboards_store_slim_rows(monkeypatch):
    """Raw ESPN responses are never cached; only parsed rows, one key per league-season."""
    links = [{"href": "https://www.espn.com/x" * 20, "rel": ["summary"]}] * 40

    def event(i, home, away):
        return {"id": str(i), "date": "2026-11-01T00:00Z", "season": {"year": 2025, "type": 2},
                "links": links, "competitions": [{"status": {"type": {"completed": True}}, "competitors": [
                    {"homeAway": "home", "team": {"abbreviation": home}, "score": "3"},
                    {"homeAway": "away", "team": {"abbreviation": away}, "score": "2"}]}]}
    calls = []

    def fake_get(url, params=None, ttl=0, **kw):
        calls.append(ttl)
        d = params["dates"]
        return {"events": [event(d + "1", "BOS", "TOR"), event(d + "2", "EDM", "UTAH")] if d.endswith("01") else []}
    monkeypatch.setattr(espn.cache, "get_json", fake_get)
    rows = espn.season_games("nhl", 2025)
    assert len(rows) == 2 * 9 and set(calls) == {0}  # the 1st of each month Oct-Jun; raw days fetched uncached
    with db.connect() as c:
        keys = [(r["key"], len(r["value"])) for r in c.execute("SELECT key, value FROM http_cache")]
    assert keys and all(k == "espnseason:nhl:2025" for k, _ in keys) and keys[0][1] < 20_000
    assert "links" not in rows[0] and rows[0]["home_score"] == 3.0
    n = len(calls)
    espn.season_games("nhl", 2025)
    assert len(calls) == n  # served from the stored season


def test_failed_day_is_not_stored_forever(monkeypatch):
    def fake_get(url, params=None, ttl=0, **kw):
        if params["dates"] == "20241015":
            raise espn.cache.SourceError("boom")
        return {"events": []} if params["dates"] != "20241016" else {"events": [
            {"id": "5", "date": "2024-10-16T23:00Z", "season": {"year": 2025, "type": 2},
             "competitions": [{"status": {"type": {"completed": True}}, "competitors": [
                 {"homeAway": "home", "team": {"abbreviation": "BOS"}, "score": "3"},
                 {"homeAway": "away", "team": {"abbreviation": "TOR"}, "score": "1"}]}]}]}
    monkeypatch.setattr(espn.cache, "get_json", fake_get)
    espn.season_games("nhl", 2025)
    with db.connect() as c:
        exp = c.execute("SELECT expires_at FROM http_cache WHERE key='espnseason:nhl:2025'").fetchone()[0]
    import time
    assert exp - time.time() <= espn.cache.TTL_GAMELOG + 5


def test_prune_cache_drops_raw_schedules_and_expired_rows_but_keeps_lines(tmp_path):
    db.cache_set("json:https://site.api.espn.com/x/teams/1/schedule?{}", {"events": ["x" * 1000]}, 10_000)
    db.cache_set("json:old", {"a": 1}, -1)
    db.cache_set("espnline:nhl:1", {"total_line": 6.5}, 10_000)
    db.cache_set("espnseason:nhl:2025", [{"game_id": "espn_1"}], 10_000)
    db.cache_set("json:big", {"x": "y" * 1_500_000}, 10_000)
    out = db.prune_cache(batch=2)
    assert out["rows_removed"] == 3 and out.get("vacuumed") and "errors" not in out
    assert db.cache_get("json:big") is None
    assert db.cache_get("espnline:nhl:1") == {"total_line": 6.5}
    assert db.cache_get("espnseason:nhl:2025")
    # backups keep game lines but not the rest of the cache
    target = tmp_path / "b.db"
    db.backup_to(target)
    import sqlite3
    keys = [r[0] for r in sqlite3.connect(target).execute("SELECT key FROM http_cache")]
    assert keys == ["espnline:nhl:1"]


def test_parse_skater_and_goalie_logs():
    g = nhl.parse_game_log(SKATER_LOG, "points", goalie=False)
    assert [x["value"] for x in g] == [3.0, 1.0]
    assert g[0]["opp"] == "LA" and g[0]["home"] is False and g[1]["opp"] == "VGK" and g[1]["minutes"] == 18.27
    sv = nhl.parse_game_log(GOALIE_LOG, "saves", goalie=True)
    assert sv[0]["value"] == 29.0 and sv[0]["started"] and not sv[1]["started"] and sv[0]["opp"] == "TB"


def test_player_log_rejects_skater_stat_for_goalie(monkeypatch):
    monkeypatch.setattr(nhl, "find_player", lambda n: {"id": "1", "name": "Igor Shesterkin", "position": "G", "team": "NYR"})
    monkeypatch.setattr(nhl.cache, "get_json", lambda url, **kw: GOALIE_LOG)
    out = nhl.player_log("Shesterkin", "saves")
    assert [g["value"] for g in out["games"]] == [29.0, 29.0]  # starts only, two seasons of the same fixture
    try:
        nhl.player_log("Shesterkin", "points")
        raise AssertionError("expected ValueError")
    except ValueError as e:
        assert "goalie" in str(e)


def _fake_skater(monkeypatch, values):
    games = [{"date": f"2026-11-{i + 1:02d}", "opp": "BOS", "home": i % 2 == 0, "value": float(v), "minutes": 20.0}
             for i, v in enumerate(values)]
    monkeypatch.setattr(nhl, "player_log", lambda name, stat: {"player": "Auston Matthews", "stat": stat, "games": games})


def test_anytime_goal_yes_only_market_is_judged_as_over_half(monkeypatch):
    _fake_skater(monkeypatch, [1, 0, 0, 2, 0, 1, 0, 0, 1, 0] * 3)
    monkeypatch.setattr(config, "ODDS_API_KEY", "x")
    monkeypatch.setattr(odds_api, "events", lambda sport: [{"id": "e1", "home": "TOR", "away": "BOS", "commence_time": "2099-01-01T00:00:00Z"}])
    event = {"id": "e1", "home": "TOR", "away": "BOS", "commence_time": "2099-01-01T00:00:00Z", "books": {
        "draftkings": {"player_goal_scorer_anytime": [{"name": "Yes", "description": "Auston Matthews", "price": 120}]},
        "fanduel": {"player_goal_scorer_anytime": [{"name": "Yes", "description": "Auston Matthews", "price": 135}]}}}
    monkeypatch.setattr(odds_api, "event_odds", lambda *a, **k: event)
    monkeypatch.setattr(odds_api, "snapshot_rows", lambda e: [])
    res = sports.player_prop_analysis("nhl", "Auston Matthews", "anytime_goal", team="TOR")
    assert res["line"] == 0.5
    assert res["live_market"]["line"] == 0.5
    assert res["market"]["over_odds"] == 135 and "ev_over_pct" in res["market"]  # best Yes price
    assert any("NHL.com" in s for s in res["sources"])


def test_nhl_prop_tool_runs_without_market(monkeypatch):
    _fake_skater(monkeypatch, [3, 1, 2, 0, 1, 2, 4, 1, 1, 2, 0, 3])
    text, err = tools.run("player_prop_analysis", {"sport": "nhl", "player": "Matthews", "stat": "points", "line": 1.5})
    assert not err, text
    d = json.loads(text)
    assert d["games"] == 12 and "minutes" in d


def test_ats_becomes_moneyline_for_nhl(monkeypatch):
    from tests.conftest import make_games
    g = make_games(sport="nhl")
    code = dict(zip(["AAA", "BBB", "CCC", "DDD", "EEE", "FFF"], ["TOR", "BOS", "MTL", "VGK", "EDM", "NYR"]))
    g["home"], g["away"] = g["home"].map(code), g["away"].map(code)
    monkeypatch.setattr(history, "games", lambda sport, seasons_back=None, max_age=0: g)
    d = sports.team_trends("nhl", "Leafs", "ats")
    assert d["team"] == "TOR" and d["result"]["bet"] == "ml"
    assert trends.BLOWOUT["nhl"] == 3


def test_old_default_profile_sports_gain_nhl():
    db.update_profile({"sports": ["nfl", "nba", "mlb"]})
    assert "nhl" in db.get_profile()["sports"]
    db.update_profile({"sports": ["nba"]})
    assert db.get_profile()["sports"] == ["nba"]


def test_prune_frees_files_first_even_when_row_deletes_fail(monkeypatch, tmp_path):
    """On a full disk SQLite can't log a delete; the big backup must still be removed and nothing raises."""
    from jaiden import config
    big = config.DB_PATH.with_name(config.DB_PATH.stem + ".backup.db")
    big.write_bytes(b"0" * (db.BIG_BACKUP_BYTES + 1))
    leftover = config.DB_PATH.with_name(config.DB_PATH.stem + ".backup.tmp")
    leftover.write_bytes(b"0")
    db.cache_set("json:https://site.api.espn.com/x/teams/1/schedule?{}", {"a": 1}, 10_000)
    real = db.connect
    calls = {"n": 0}

    from contextlib import contextmanager

    @contextmanager
    def flaky():
        with real() as c:
            class C:
                def execute(self, sql, *a):
                    if sql.startswith("DELETE"):
                        calls["n"] += 1
                        raise db.sqlite3.OperationalError("database or disk is full")
                    return c.execute(sql, *a)
            yield C()
    monkeypatch.setattr(db, "connect", flaky)
    out = db.prune_cache()
    assert not big.exists() and not leftover.exists()
    assert out["rows_removed"] == 0 and calls["n"] == 1 and "disk is full" in out["errors"][0]


def test_cache_set_skips_huge_values_and_survives_full_disk(monkeypatch):
    db.cache_set("json:huge", {"x": "y" * (db.MAX_CACHE_VALUE + 10)}, 100)
    assert db.cache_get("json:huge") is None

    def full():
        raise db.sqlite3.OperationalError("database or disk is full")
    from contextlib import contextmanager
    monkeypatch.setattr(db, "connect", contextmanager(lambda: (yield full())))
    db.cache_set("json:small", {"a": 1}, 100)  # logged, not raised
