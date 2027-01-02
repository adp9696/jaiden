"""Model builder: ratings that can't see the future, honest past results, and saving."""
import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient

from jaiden import config, plans, scheduler
from jaiden.data import cache, espn, nfl
from jaiden.models import engine, ratings
from jaiden.store import db
from jaiden.web import app as web

TEAMS = ["BUF", "KC", "DAL", "NYG", "SEA", "GB"]
STRENGTH = dict(zip(TEAMS, (8, 6, 2, -2, -5, -9)))


@pytest.fixture(autouse=True)
def files(tmp_path, monkeypatch):
    monkeypatch.setattr(cache, "FILE_CACHE_DIR", tmp_path / "files")
    ratings._mem.clear()


def league(seasons=6, weeks=40, first=2021):
    """Passing wins games here: a team's passing number is its strength plus noise, and so is the score."""
    rng = np.random.default_rng(3)
    rows, box = [], {}
    for s in range(first, first + seasons):
        for w in range(weeks):
            order = rng.permutation(TEAMS)
            for h, a in zip(order[:3], order[3:]):
                gid = f"{s}_{w}_{a}_{h}"
                m = round(float(STRENGTH[h] - STRENGTH[a] + 2 + rng.normal(0, 6))) or 1
                rows.append({"game_id": gid, "sport": "nfl", "season": s, "date": pd.Timestamp(f"{s}-08-01") + pd.Timedelta(days=5 * w),
                             "home": h, "away": a, "home_score": 24.0 + m, "away_score": 24.0, "home_rest": 7, "away_rest": 7,
                             "home_spread": float(rng.choice([-3, 3])), "home_ml": -110, "away_ml": -110, "neutral": False})
                for t in (h, a):
                    box[gid, t] = {"pass_n": 35, "pass_epa": STRENGTH[t] + rng.normal(0, 3), "run_n": 25,
                                   "run_epa": rng.normal(0, 3), "lost": 1}
    return pd.DataFrame(rows).sort_values("date").reset_index(drop=True), box


@pytest.fixture
def built(monkeypatch):
    g, box = league()
    monkeypatch.setattr(ratings, "_inputs", lambda sport: (g, lambda r, side: box.get((r.game_id, r.home if side == "h" else r.away), {})))
    ratings.build("nfl")
    return g, box


W = {"passing": 10, "running": 0, "defense": 0, "turnovers": 0, "form": 0, "rest": 0}


@pytest.fixture(autouse=True)
def _models_on(monkeypatch):
    monkeypatch.setattr(config, "MODELS_ENABLED", True)            # off by default


# ------------------------------------------------------------------ no peeking
def test_a_rating_never_uses_its_own_or_later_games():
    g, box = league(seasons=2)
    side = lambda b: lambda r, s: b.get((r.game_id, r.home if s == "h" else r.away), {})  # noqa: E731
    before = ratings.rate_games("nfl", g, side(box))
    day = g["date"].unique()[50]
    later = g["date"] >= day
    changed = g.copy()
    changed.loc[later, ["home_score", "away_score"]] = [99.0, 0.0]
    box2 = {k: ({**v, "pass_epa": 500.0} if k[0] in set(g.loc[later, "game_id"]) else v) for k, v in box.items()}
    after = ratings.rate_games("nfl", changed, side(box2))
    same = (g["date"] <= day).to_numpy()
    assert np.array_equal(before[same], after[same])            # that whole day is rated before its results are learned
    assert not np.allclose(before[~same], after[~same])


def test_points_are_learned_from_earlier_seasons_only(built):
    data = ratings.load("nfl")
    p = engine.predict("nfl", W, data)["margin"]
    last = data["season"] == 2025
    data2 = {**data, "margin": np.where(last, -data["margin"], data["margin"])}
    assert np.array_equal(p[last], engine.predict("nfl", W, data2)["margin"][last])
    assert np.isnan(p[data["season"] == 2021]).all()             # the first season is only learned from


# ------------------------------------------------------------------ the arithmetic
def fake(sport, **kw):
    n = len(kw["margin"])
    base = {"z": np.zeros((n, 6)), "season": np.full(n, 2026), "day": np.zeros(n, int), "home": np.array(["H"] * n),
            "away": np.array(["A"] * n), "game_id": np.array([str(i) for i in range(n)]), "neutral": np.zeros(n, bool),
            "spread": np.full(n, np.nan), "home_ml": np.full(n, np.nan), "away_ml": np.full(n, np.nan), "covered": np.ones(n, bool)}
    return {**base, **{k: np.array(v, dtype=float) for k, v in kw.items()}}


def test_spread_bets_and_units_by_hand():
    #        home by 7 v -3    away side       pushes     gap too small
    d = fake("nfl", margin=[10, 10, 3, 1], spread=[-3, 1, -3, -3])
    p = {"margin": np.array([7.0, -6.0, 8.0, 4.0]), "home_prob": np.zeros(4)}
    bets = engine.choose("nfl", p, d, np.ones(4, bool))
    got = dict(zip(bets["idx"].tolist(), zip(bets["side"].tolist(), engine.grade("nfl", bets, d).round(3).tolist())))
    assert got == {0: (1, 0.909), 1: (-1, -1.0), 2: (1, 0.0)}


def test_moneyline_bets_pay_the_stored_price_and_skip_long_shots():
    d = fake("mlb", margin=[2, -1, -4], home_ml=[150, -120, -900], away_ml=[-170, 100, 600])
    p = {"margin": np.zeros(3), "home_prob": np.array([0.5, 0.4, 0.5])}
    bets = engine.choose("mlb", p, d, np.ones(3, bool))
    assert dict(zip(bets["idx"].tolist(), engine.grade("mlb", bets, d).tolist())) == {0: 1.5, 1: 1.0}   # +600 is out of range


def test_only_the_five_biggest_gaps_a_day():
    n = 8
    d = fake("nba", margin=[1] * n, spread=[0] * n)
    p = {"margin": np.arange(3.0, 3.0 + n), "home_prob": np.zeros(n)}
    assert sorted(engine.choose("nba", p, d, np.ones(n, bool))["idx"].tolist()) == [3, 4, 5, 6, 7]


def test_the_nfl_makes_three_bets_a_week_thursday_to_wednesday():
    day = lambda s: (pd.Timestamp(s) - pd.Timestamp("1970-01-01")).days  # noqa: E731
    days = [day(x) for x in ("2026-12-24", "2026-12-27", "2026-12-27", "2026-12-28", "2026-12-31")]   # Thu Sun Sun Mon, next Thu
    d = {**fake("nfl", margin=[1] * 5, spread=[0] * 5), "day": np.array(days)}
    p = {"margin": np.array([6.0, 3.0, 9.0, 5.0, 2.5]), "home_prob": np.zeros(5)}
    assert engine.choose("nfl", p, d, np.ones(5, bool))["idx"].tolist() == [0, 2, 3, 4]              # in date order


def test_seasons_before_2022_are_learned_from_but_never_shown(built, monkeypatch):
    before = engine.predict("nfl", W, ratings.load("nfl"))["margin"]
    monkeypatch.setattr(engine, "SHOW_FROM", 2024)
    r = engine.backtest("nfl", W)
    assert [s["season"] for s in r["seasons"]] == [2026, 2025, 2024] and r["curve"][0]["day"] >= "2024"
    assert min(s for s, n in engine.coverage("nfl")["by_season"].items() if n) == 2024
    assert np.array_equal(before, engine.predict("nfl", W, ratings.load("nfl"))["margin"], equal_nan=True)


def test_a_slider_that_matters_finds_the_better_team(built):
    r = engine.backtest("nfl", W)
    assert r["units"] > 0 and r["verdict"]["key"] == "strong"            # lines are random here, so skill shows
    assert r["wins"] + r["losses"] + r["pushes"] == r["bets"] == sum(s["bets"] for s in r["seasons"])
    assert r["curve"][-1]["units"] == r["units"] and r["curve"][-1]["bets"] == r["bets"]
    assert engine.backtest("nfl", {**W, "passing": 0, "running": 10})["units"] < r["units"]


def test_random_lines_and_no_skill_lose_about_the_vig(built):
    g, box = built
    data = ratings.load("nfl")
    rng = np.random.default_rng(0)
    noise = {**data, "margin": rng.normal(0, 13, len(data["margin"])).round() + 0.5}
    p = {"margin": rng.normal(0, 6, len(noise["margin"])), "home_prob": None}
    big = [engine.grade("nfl", b, noise).mean() for b in [engine.choose("nfl", p, noise, np.ones(len(noise["margin"]), bool))]]
    assert -0.25 < big[0] < 0.15


@pytest.mark.parametrize("weights", [{}, {"passing": 0}, {"passing": 11}, {"passing": -1}, {"passing": "x"}])
def test_bad_sliders_are_refused(weights):
    with pytest.raises(ValueError):
        engine.clean_weights("nfl", weights)


# ------------------------------------------------------------------ data
def test_three_way_hockey_prices_are_not_moneylines():
    assert espn.two_way(-135, 114) and espn.two_way(-105, -115) and espn.two_way(700, -1100)
    assert not espn.two_way(240, -109) and not espn.two_way(114, 185) and not espn.two_way(None, 110)
    rows = [{"espn_id": "1", "completed": True, "home": "BOS", "away": "NYR", "date": "2023-01-01"}]
    db.cache_set("espnline:nhl:1", {"home_ml": 240.0, "away_ml": -109.0, "total_line": 6.0}, 99)
    espn.attach_lines(rows, "nhl", inline=0)
    assert rows[0]["home_ml"] is None and rows[0]["total_line"] == 6.0


def event(gid, final=True, **stats):
    c = lambda side: {"homeAway": side, "statistics": [{"name": k, "displayValue": v} for k, v in stats.items()] if final else [],  # noqa: E731
                      "probables": [{"athlete": {"displayName": f"{side} arm"}}]}
    return {"id": gid, "competitions": [{"status": {"type": {"completed": final}}, "competitors": [c("home"), c("away")]}]}


def test_team_stats_parse_store_and_only_fetch_new_days(monkeypatch):
    assert espn.parse_team_stats(event("9", hits="8"), "mlb") == {"id": "9", "h": {"h": 8.0, "sp": "home arm"}, "a": {"h": 8.0, "sp": "away arm"}}
    assert espn.parse_team_stats(event("9", final=False), "mlb")["h"] == {"sp": "home arm"}
    asked = []

    def get(url, params=None, ttl=0):
        asked.append(params["dates"])
        if params["dates"].endswith("05"):
            raise cache.SourceError("down")
        return {"events": [event(params["dates"], saves="30")]}
    monkeypatch.setattr(cache, "get_json", get)
    n = espn.backfill_team_stats("nhl", 2024)
    assert n == len(espn.team_stats("nhl", 2024)) and n < len(asked)
    failed = len(asked) - n
    asked.clear()
    espn.backfill_team_stats("nhl", 2024)
    assert len(asked) == failed                                   # only the days that failed are asked for again


def test_nfl_team_week(monkeypatch):
    df = pd.DataFrame([{"season": 2026, "game_id": "g", "team": "OAK", "attempts": 30, "sacks_suffered": 2, "passing_epa": 4.0,
                        "carries": 20, "rushing_epa": 1.0, "passing_interceptions": 1, "sack_fumbles_lost": 1,
                        "rushing_fumbles_lost": 0, "receiving_fumbles_lost": np.nan}])
    monkeypatch.setattr(cache, "get_csv", lambda *a, **k: df)
    r = nfl.team_weekly(2026).iloc[0]
    assert (r.team, r.pass_n, r.lost) == ("LV", 32, 2)


@pytest.mark.parametrize("sport", ["nba", "mlb", "nhl"])
def test_every_league_rates_and_tests(sport, monkeypatch):
    rng = np.random.default_rng(5)
    codes = list(__import__("jaiden.data.teams", fromlist=["TEAMS"]).TEAMS[sport])[:8]
    rows, box = [], {}
    for i in range(1600):
        h, a = rng.choice(codes, 2, replace=False)
        rows.append({"game_id": f"espn_{i}", "season": 2023 + i // 400, "date": pd.Timestamp("2022-10-01") + pd.Timedelta(hours=8 * i),
                     "home": h, "away": a, "home_score": float(rng.integers(3, 9)), "away_score": float(rng.integers(0, 8)) + .5,
                     "home_rest": 2, "away_rest": 1, "home_spread": -8.0, "home_ml": -120, "away_ml": 100})
        box[f"espn_{i}"] = {"fgm": 40, "fga": 85, "tpm": 12, "fta": 20, "reb": 44, "sv": 28, "h": 8, "sp": "Ace"}
    g = pd.DataFrame(rows)
    monkeypatch.setattr(ratings, "_inputs", lambda s: (g, lambda r, side: box[r.game_id]))
    assert ratings.build(sport)["games"] == 1600
    assert np.isfinite(ratings.load(sport)["z"]).all()
    r = engine.backtest(sport, {f.key: 5 for f in ratings.FACTORS[sport]})
    assert r["bets"] > 0 and 5 <= len(ratings.FACTORS[sport]) <= 6


def test_one_bad_league_does_not_stop_the_others(monkeypatch):
    def refresh(sport):
        if sport == "nfl":
            raise RuntimeError("down")
        return {"games": 1}
    monkeypatch.setattr(ratings, "refresh", refresh)
    out = scheduler.build_ratings(("nfl", "nba"))
    assert "down" in out["nfl"]["error"] and out["nba"] == {"games": 1}


# ------------------------------------------------------------------ switched off
def test_switched_off_models_disappear_for_everyone(built, monkeypatch):
    monkeypatch.setattr(config, "MODELS_ENABLED", False)
    c = TestClient(web.app)                                        # the local user is an admin
    assert c.get("/api/models").status_code == 404 and not c.get("/api/me").json().get("models")
    monkeypatch.setattr(config, "SAAS", True)
    monkeypatch.setattr(config, "SNAPSHOTS_ENABLED", False)
    for on in (False, True):
        monkeypatch.setattr(config, "MODELS_ENABLED", on)
        sched = scheduler.start()
        try:
            assert any(j.id.startswith("ratings") for j in sched.get_jobs()) is on
        finally:
            sched.shutdown(wait=False)


def test_the_app_is_just_chat_and_profile():
    page = TestClient(web.app).get("/").text
    assert 'data-view="chat"' in page and 'data-view="profile"' in page
    assert 'data-view="bets"' not in page and "My Bets" not in page
    assert 'id="modelsTab" hidden' in page


# ------------------------------------------------------------------ saving
@pytest.fixture
def api(built, monkeypatch):
    monkeypatch.setattr(engine, "MIN_SEASONS", 0.1)
    return TestClient(web.app)


def test_save_rename_change_delete(api):
    page = api.get("/api/models").json()
    assert [x["open"] for x in page["leagues"]] == [True, False, False, False] and page["models"] == []
    assert api.post("/api/models/test", json={"sport": "nfl", "weights": W}).json()["bets"] > 0
    m = api.post("/api/models", json={"sport": "nfl", "name": "  Air   Raid ", "weights": W}).json()
    assert (m["name"], m["version"], m["weights"]) == ("Air Raid", 1, W)
    renamed = api.put(f"/api/models/{m['id']}", json={"sport": "nfl", "name": "Ground Game", "weights": W}).json()
    assert renamed["id"] == m["id"]                                # a new name keeps the record
    v2 = api.put(f"/api/models/{m['id']}", json={"sport": "nfl", "name": "Ground Game", "weights": {**W, "running": 9}}).json()
    assert v2["version"] == 2 and v2["id"] != m["id"]              # new sliders start a new one
    assert db.get_model(m["id"])["status"] == "replaced" and db.get_model(m["id"])["weights"] == W
    assert api.put(f"/api/models/{m['id']}", json={"sport": "nfl", "name": "Old one", "weights": W}).status_code == 409
    assert api.delete(f"/api/models/{v2['id']}").json() == {"ok": True}
    assert api.get("/api/models").json()["models"] == [] and db.get_model(v2["id"])["status"] == "retired"


@pytest.mark.parametrize("body,code", [({"name": "ab"}, 400), ({"name": "x" * 31}, 400), ({"name": "Bad\u0007name"}, 400),
                                       ({"weights": {}}, 400), ({"sport": "nba"}, 400), ({"sport": "golf"}, 400)])
def test_bad_saves(api, body, code):
    assert api.post("/api/models", json={"sport": "nfl", "name": "Fine", "weights": W, **body}).status_code == code


def test_limits_ownership_and_admin_only(built, monkeypatch):
    monkeypatch.setattr(engine, "MIN_SEASONS", 0.1)
    monkeypatch.setattr(config, "SAAS", True)
    assert plans.model_limit({"plan": "free"}) == 1
    assert plans.model_limit({"plan": "pro", "subscription_status": "active"}) == 10
    who = {"id": "u1", "plan": "free", "is_admin": 0}
    web.app.dependency_overrides[web.current_user] = lambda: who
    try:
        c = TestClient(web.app, headers={"Origin": "http://testserver"})
        body = {"sport": "nfl", "name": "Mine", "weights": W}
        assert c.get("/api/models").status_code == 404 and c.post("/api/models", json=body).status_code == 404
        monkeypatch.setattr(config, "MODELS_OPEN", True)
        m = c.post("/api/models", json=body).json()
        assert c.post("/api/models", json=body).status_code == 402
        who["id"] = "u2"
        assert c.get("/api/models").json()["models"] == []
        assert c.delete(f"/api/models/{m['id']}").status_code == 404 and c.put(f"/api/models/{m['id']}", json=body).status_code == 404
        assert c.get("/api/admin/models").status_code == 403
    finally:
        web.app.dependency_overrides.clear()


def test_nhl_opens_early_and_says_its_test_is_thin(monkeypatch):
    def games(n):
        d = fake("nhl", margin=[1] * n, home_ml=[-120] * n)
        return {**d, "season": np.where(np.arange(n) == 0, 2025, 2026)}
    monkeypatch.setattr(ratings, "load", lambda s: games(1600))
    assert engine.coverage("nhl")["open"] and engine.coverage("nhl")["thin"]
    assert not engine.coverage("mlb")["open"]                      # other leagues still need two seasons
    monkeypatch.setattr(ratings, "load", lambda s: games(500))
    assert not engine.coverage("nhl")["open"]
    monkeypatch.setattr(ratings, "load", lambda s: games(3000))
    assert not engine.coverage("nhl")["thin"]


def test_the_page_says_setting_up_failed_or_short_on_history(api, monkeypatch):
    state = lambda s: next(x for x in api.get("/api/models").json()["leagues"] if x["sport"] == s)  # noqa: E731
    assert state("nba")["state"] == "setup" and state("nfl")["state"] == "ready"
    real = ratings.refresh

    def broken(sport):
        raise cache.SourceError("host down")
    monkeypatch.setattr(ratings, "refresh", broken)
    scheduler.build_ratings(("nba",))
    assert state("nba")["state"] == "failed" and "host down" in state("nba")["error"]
    web.app.dependency_overrides[web.current_user] = lambda: {"id": "u", "plan": "free", "is_admin": 0}
    monkeypatch.setattr(config, "MODELS_OPEN", True)
    try:
        assert state("nba")["state"] == "failed" and state("nba")["error"] is None      # details are for admins
    finally:
        web.app.dependency_overrides.clear()
    monkeypatch.setattr(ratings, "refresh", lambda s: {"games": 1})
    scheduler.build_ratings(("nba",))
    assert scheduler.ratings_error("nba") is None
    monkeypatch.setattr(ratings, "refresh", real)
    monkeypatch.setattr(engine, "MIN_SEASONS", 99)
    assert (state("nfl")["state"], state("nfl")["open"], state("nfl")["needs"]) == ("ready", False, 99)


def test_after_a_deploy_only_missing_leagues_are_built(built, monkeypatch):
    done = []
    monkeypatch.setattr(ratings, "refresh", lambda s: done.append(s) or {})
    scheduler._build_missing_ratings(("nfl",))
    scheduler._build_missing_ratings(("nba", "mlb"))
    assert done == ["nba", "mlb"]


def test_every_slider_is_explained_in_one_short_line():
    for factors in ratings.FACTORS.values():
        assert 5 <= len(factors) <= 6
        for f in factors:
            assert f.about.endswith("?") and len(f.about) <= 45 and len(f.label) <= 16, f


def test_history_not_ready(api):
    assert api.post("/api/models/test", json={"sport": "nba", "weights": {"shooting": 5}}).status_code == 503
