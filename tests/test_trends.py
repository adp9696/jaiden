from jaiden.analytics import trends
from tests.conftest import make_games


def rows(n=6):
    return trends.team_rows(make_games(n))


def test_team_rows_shape_and_grades():
    t = rows()
    assert len(t) == 2 * len(make_games())
    assert set(t["ats"].dropna().unique()) <= {"W", "L", "P"}
    # team-perspective spread is mirrored
    g = t[t["game_id"] == "g0"]
    assert sorted(g["spread"].tolist()) == [-3.0, 3.0]
    assert (t.groupby("game_id")["ats"].apply(lambda s: set(s)) .apply(lambda s: s in ({"W", "L"}, {"P"}))).all()


def test_filters_and_evaluate_detects_edge():
    t = rows(12)
    favs = trends.apply_filters(t, {"location": "home", "role": "favorite"}, "nfl")
    assert (favs["is_home"]).all() and (favs["spread"] < 0).all()
    r = trends.evaluate(favs, "ats")
    assert r["n"] > 100
    assert r["win_pct"] > 55
    assert r["p_value"] < 0.05
    assert "signal" in r["verdict"] or "significant" in r["verdict"]


def test_prior_game_features():
    t = rows()
    after = trends.apply_filters(t, {"after": "su_loss"}, "nfl")
    assert (after["prev_su"] == "L").all()
    bye = trends.apply_filters(t, {"off_bye": True}, "nfl")
    assert (bye["rest"] >= 13).all()


def test_ou_dedupes_league_wide():
    t = rows()
    r = trends.evaluate(t, "ou", "over")
    assert r["n"] == len(make_games())


def test_small_sample_verdict():
    t = rows()
    r = trends.evaluate(t.head(10), "ats", min_n=30)
    assert "small sample" in r["verdict"]


def test_bh():
    q = trends.benjamini_hochberg([0.01, 0.04, 0.03, 0.5])
    assert q[0] <= q[2] <= q[1] <= q[3]
    assert all(0 <= x <= 1 for x in q)
