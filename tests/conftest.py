import os
import tempfile

import pytest

_tmp = tempfile.mkdtemp()
os.environ["JAIDEN_DB"] = os.path.join(_tmp, "test.db")
os.environ["JAIDEN_SNAPSHOTS"] = "0"
os.environ["ODDS_API_KEY"] = ""


@pytest.fixture(autouse=True)
def fresh_db(tmp_path, monkeypatch):
    from jaiden import config
    from jaiden.store import db
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "jaiden.db")
    db._initialized.clear()
    yield


def make_games(n_seasons=6, sport="nfl"):
    """Deterministic synthetic games: home teams laying points cover 60% of the time."""
    import numpy as np
    import pandas as pd

    rng = np.random.default_rng(7)
    teams = ["AAA", "BBB", "CCC", "DDD", "EEE", "FFF"]
    rows = []
    gid = 0
    for s in range(2015, 2015 + n_seasons):
        day = pd.Timestamp(f"{s}-09-10")
        for wk in range(17):
            order = rng.permutation(teams)
            for i in range(0, 6, 2):
                h, a = order[i], order[i + 1]
                spread = -3.0 if wk % 2 == 0 else 4.0
                cover = rng.random() < (0.6 if spread < 0 else 0.5)
                margin = (-spread + 3) if cover else (-spread - 3)
                total = 44.0
                pts_total = total + (5 if rng.random() < 0.5 else -5)
                hs = (pts_total + margin) / 2
                as_ = pts_total - hs
                rows.append({"game_id": f"g{gid}", "sport": sport, "season": s, "date": day + pd.Timedelta(days=7 * wk),
                             "game_type": "REG", "home": h, "away": a, "home_score": hs, "away_score": as_,
                             "home_spread": spread, "total_line": total, "home_ml": -150 if spread < 0 else 160,
                             "away_ml": 130 if spread < 0 else -180, "home_rest": 7, "away_rest": 7 if wk else 14,
                             "div_game": int(wk % 3 == 0), "primetime": wk % 4 == 0, "roof": "outdoors", "temp": 60, "wind": 5})
                gid += 1
    return pd.DataFrame(rows)
