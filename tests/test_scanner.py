import pandas as pd

from jaiden.analytics import scanner, trends
from tests.conftest import make_games


def test_scan_finds_planted_edge():
    g = make_games(n_seasons=10)
    last = g["date"].max()
    up = pd.DataFrame([{**g.iloc[0].to_dict(), "game_id": "up1", "season": 2024, "date": last + pd.Timedelta(days=7),
                        "home_score": None, "away_score": None, "home_spread": -3.0}])
    t = trends.team_rows(pd.concat([g, up], ignore_index=True))
    upcoming = t[~t["played"]]
    res = scanner.scan(t, upcoming, "nfl", min_n=40)
    assert res["tested"] > 20
    picks = [a for a in res["angles"] + res["exploratory_leans"] if a["bet"] == "ATS"]
    assert picks, res
    best = picks[0]
    assert best["win_pct"] > 52.4 and best["n"] >= 40
    assert all("q_value" in a for a in res["angles"])
