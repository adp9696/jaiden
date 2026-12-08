"""NBA game logs fall back to ESPN when stats.nba.com is blocked (as it is from most cloud hosts)."""
from jaiden.data import cache, nba

GAMELOG = {
    "labels": ["MIN", "FG", "FG%", "3PT", "3P%", "FT", "FT%", "REB", "AST", "BLK", "STL", "PF", "TO", "PTS"],
    "events": {
        "401": {"gameDate": "2025-11-02T23:30:00.000+00:00", "atVs": "vs", "opponent": {"abbreviation": "BOS"}, "gameResult": "W"},
        "402": {"gameDate": "2025-11-05T00:00:00.000+00:00", "atVs": "@", "opponent": {"abbreviation": "MIA"}, "gameResult": "L"},
        "399": {"gameDate": "2025-10-10T00:00:00.000+00:00", "atVs": "@", "opponent": {"abbreviation": "PHI"}, "gameResult": "W"},
    },
    "seasonTypes": [
        {"displayName": "2025-26 Regular Season", "categories": [
            {"type": "event", "events": [
                {"eventId": "402", "stats": ["36", "10-21", "47.6", "3-8", "37.5", "6-6", "100", "4", "7", "0", "1", "2", "3", "29"]},
                {"eventId": "401", "stats": ["34", "9-18", "50.0", "2-6", "33.3", "4-5", "80", "3", "9", "1", "0", "1", "2", "24"]}]},
            {"type": "total", "events": []}]},
        {"displayName": "2025-26 Preseason", "categories": [{"type": "event", "events": [
            {"eventId": "399", "stats": ["20", "3-9", "33", "1-4", "25", "0-0", "0", "2", "2", "0", "0", "0", "1", "7"]}]}]},
    ],
}


def test_parse_espn_gamelog():
    games = nba.parse_espn_gamelog(GAMELOG, ["PTS", "REB", "AST"])
    assert [g["value"] for g in games] == [36.0, 40.0]           # oldest first, preseason skipped
    assert games[0]["home"] and not games[1]["home"] and games[0]["opp"] == "BOS"
    assert games[0]["minutes"] == 34.0 and games[1]["result"] == "L"
    assert [g["value"] for g in nba.parse_espn_gamelog(GAMELOG, ["FG3M"])] == [2.0, 3.0]
    assert [g["value"] for g in nba.parse_espn_gamelog(GAMELOG, ["FGA"])] == [18.0, 21.0]


def test_player_log_falls_back_to_espn_and_skips_stats_nba_for_a_while(monkeypatch):
    calls = {"stats": 0}

    def blocked(*a, **k):
        calls["stats"] += 1
        raise cache.SourceError("stats.nba.com unavailable: ReadTimeout")

    monkeypatch.setattr(nba, "_nba_stats_down_until", 0.0)
    monkeypatch.setattr(nba, "_player_log_stats_nba", blocked)
    monkeypatch.setattr(nba, "_espn_find_player", lambda name: {"id": "3934672", "name": "Jalen Brunson", "team": "NY"})
    monkeypatch.setattr(cache, "get_json", lambda url, params=None, ttl=0, **k: GAMELOG)
    out = nba.player_log("Jalen Brunson", "points")
    assert out["source"] == "espn" and out["player"] == "Jalen Brunson"
    assert [g["value"] for g in out["games"]][-2:] == [24.0, 29.0]
    nba.player_log("Jalen Brunson", "points")
    assert calls["stats"] == 1  # second call went straight to ESPN


def test_espn_player_lookup(monkeypatch):
    monkeypatch.setattr(nba, "_espn_roster_index", lambda: {
        "jalen brunson": {"id": "1", "name": "Jalen Brunson", "team": "NY"},
        "jalen williams": {"id": "2", "name": "Jalen Williams", "team": "OKC"},
        "p.j. washington": {"id": "3", "name": "P.J. Washington", "team": "DAL"},
    })
    assert nba._espn_find_player("Jalen Brunson")["id"] == "1"
    assert nba._espn_find_player("brunson")["id"] == "1"
    assert nba._espn_find_player("PJ Washington")["id"] == "3"
