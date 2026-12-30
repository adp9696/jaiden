"""The bet-of-the-day post: right pick, true facts, and nothing posted that the facts don't support."""
from datetime import date, datetime, timedelta, timezone

import pandas as pd
import pytest

from jaiden import config, social, tracker, writeup
from jaiden.data import nfl
from jaiden.store import db
from jaiden.store.db import PICK_FIXED

NOW = datetime(2026, 12, 29, 17, 30, tzinfo=timezone.utc)      # 12:30 pm ET
START = "2026-12-30T00:10:00+00:00"                            # 7:10 pm ET the same day
GOOD = ("We love this spot for Seider. He's put at least 2 shots on net in all five of his last games against the Rangers, "
        "and New York has been giving up almost 30 shots a game lately. He's hit this in 15 of 20 games this season, and "
        "the rest of the market has it around -127. Hard Rock is still sitting at -110, and we'll take that all day!")


def pick(**kw):
    row = {k: None for k in PICK_FIXED}
    row.update(pick_key="k", sport="nhl", kind="prop", event_id="e", event="DET @ NYR", home="NYR", away="DET",
               commence_time=START, market="player_shots_on_goal", player="Moritz Seider", stat="shots_on_goal",
               selection="Over", point=1.5, book="hardrockbet", price=-110, fair_prob=.56, fair_odds=-127, ev_pct=6.9,
               model_ev_pct=5.0, created_at=NOW.isoformat(timespec="seconds"))
    return {**row, **kw}


def games(values, opps=None):
    """One game every other day ending Dec 28."""
    n = len(values)
    return [{"date": (date(2026, 12, 28) - timedelta(days=2 * (n - 1 - i))).isoformat(), "opp": (opps or {}).get(i, "BOS"),
             "home": True, "value": float(v), "minutes": 25.0} for i, v in enumerate(values)]


@pytest.fixture
def seider(monkeypatch):
    log = {"team": "DET", "position": "D", "games": games([0, 0, 0, 0, 0] + [3] * 15, {i: "NYR" for i in (8, 9, 10, 11, 12)})}
    # a game after the start must never leak into the post
    log["games"].append({"date": "2026-12-29", "opp": "NYR", "home": False, "value": 9.0, "minutes": 25.0})
    monkeypatch.setattr(tracker, "_player_log", lambda *a: log)
    monkeypatch.setattr(writeup, "_nhl_shots", lambda *a, **k: 29.5)
    return log


def test_prop_facts_are_true_and_from_before_the_game(seider):
    f = writeup.facts(pick())
    said = dict(f["helps"])
    assert said["season"] == "Seider has had 2 or more shots on goal in 15 of 20 games this season."
    assert "5 of the last 5 games against the Rangers" in said["versus"]
    assert said["opponent"].startswith("The Rangers have allowed 29.5 shots") and f["caution"] is None
    assert f["pairs"] == {(5, 5), (15, 20), (10, 10)}
    assert writeup.bet_line(pick()) == "Moritz Seider (DET/NYR) Over 1.5 shots on goal"


def test_stats_against_the_bet_are_not_sold_and_a_cold_run_is_disclosed(seider):
    seider["games"] = games([3] * 10 + [0] * 10)
    f = writeup.facts(pick())
    assert "season" not in dict(f["helps"])                        # 10 of 20 does not beat the 52.4% needed at -110
    assert f["caution"] == "Seider hasn't had 2 or more shots on goal in any of the last 5 games."
    assert any("caution" in p for p in writeup.problems(GOOD, f))
    under = writeup.facts(pick(selection="Under"))
    assert "opponent" not in dict(under["helps"])                  # a busy opponent doesn't help an under
    assert "1 or fewer" in dict(under["helps"])["recent"]


def test_goal_wording():
    assert [writeup._goal(*a) for a in ((1.5, True), (2.5, False), (2.0, True), (2.0, False), (0.5, False))] == \
        ["2 or more", "2 or fewer", "3 or more", "1 or fewer", "0"]


def test_team_unknown_means_no_opponent_claims(seider):
    seider["team"] = "BOS"
    assert not {"versus", "opponent"} & set(dict(writeup.facts(pick())["helps"]))


def test_nfl_uses_only_earlier_weeks_and_the_same_position(monkeypatch):
    p = pick(sport="nfl", player="A Back", stat="receptions", point=2.5, home="KC", away="DEN")
    log = {"team": "DEN", "position": "RB", "games": [
        {"season": 2026, "week": w, "opp": "LV", "home": True, "value": 4.0 if w < 16 else 0.0} for w in range(1, 17)]}
    monkeypatch.setattr(tracker, "_player_log", lambda *a: log)
    monkeypatch.setattr(tracker, "_nfl_week", lambda p: (2026, 16))
    rows = [{"opponent_team": o, "week": w, "position": pos, "receptions": v if w < 16 else 50}
            for w in range(8, 17) for o, pos, v in (("KC", "RB", 8), ("KC", "WR", 1), ("LV", "RB", 2))]
    monkeypatch.setattr(nfl, "player_weekly", lambda s: pd.DataFrame(rows))
    said = dict(writeup.facts(p)["helps"])
    assert "15 of 15 games this season" in said["season"]
    assert said["opponent"] == "The Chiefs have allowed 8.0 catches a game to running backs over their last 5 (about 8)."


def test_game_line_facts(monkeypatch):
    from jaiden.data import history
    g = pd.DataFrame([{"home": "NYR", "away": "BOS", "home_score": 1 if i < 7 else 4, "away_score": 3, "season": 2027,
                       "date": pd.Timestamp("2026-12-01") + pd.Timedelta(days=i)} for i in range(10)]
                     + [{"home": "NYR", "away": "DET", "home_score": 9, "away_score": 0, "season": 2027,
                         "date": pd.Timestamp("2026-12-29")}])
    monkeypatch.setattr(history, "games", lambda s: g)
    f = writeup.facts(pick(kind="game", market="h2h", selection="DET", player=None, stat=None, point=None))
    assert f["helps"] == [("form", "The Rangers have lost 7 of their last 10 games.")]
    assert f["bet"] == "Red Wings (DET/NYR) to win"


def test_a_good_paragraph_passes_and_wrong_ones_do_not(seider):
    f = writeup.facts(pick())
    assert writeup.problems(GOOD, f) == []
    for old, new in (("15 of 20", "15 of 15"), ("almost 30", "almost 33"), ("-127", "-140"), ("all five", "all six"),
                     ("we'll take that all day!", "it's a lock!"), ("lately.", "lately!"), ("-110", "+110"),
                     ("lately", "with injuries")):
        assert writeup.problems(GOOD.replace(old, new), f), new
    assert writeup.problems("Too short.", f)
    seider["games"] = games([0, 0, 0, 0, 0] + [3] * 9 + [0] + [3] * 5)
    assert any("every" in p for p in writeup.problems(GOOD.replace("in all five of", "every game in"), writeup.facts(pick())))


def test_one_retry_then_the_template(seider, monkeypatch):
    drafts = [GOOD.replace("15 of 20", "19 of 20"), GOOD]
    asked = []
    monkeypatch.setattr(writeup, "_ask", lambda m: asked.append(m) or drafts[len(asked) - 1])
    w = writeup.write(pick())
    assert w["by"] == "claude" and w["text"] == GOOD and "19 is not in the facts" in asked[1][0]["content"]
    monkeypatch.setattr(writeup, "_ask", lambda m: GOOD.replace("-110", "-105"))
    w = writeup.write(pick())
    assert w["by"] == "template" and len(w["rejected"]) == 2 and writeup.problems(w["text"], writeup.facts(pick())) == []

    def down(m):
        raise RuntimeError("no key")
    monkeypatch.setattr(writeup, "_ask", down)
    assert writeup.write(pick())["by"] == "template"


def test_no_stats_still_gives_an_honest_post(monkeypatch):
    def down(*a):
        raise RuntimeError("source down")
    monkeypatch.setattr(tracker, "_player_log", down)
    w = writeup.write(pick())
    assert w["by"] == "template" and "-127" in w["text"] and "-110" in w["text"]


def test_daily_post_is_the_top_pick_once(seider, monkeypatch):
    db.add_pick(pick(pick_key="a", ev_pct=3.0, player="Lower Pick"))
    db.add_pick(pick(pick_key="b"))
    asked, sent = [], []
    monkeypatch.setattr(config, "X_STYLE", "writeup")
    monkeypatch.setattr(config, "X_POST_MODE", "live")
    for k in ("X_CLIENT_ID", "X_ACCESS_TOKEN", "X_REFRESH_TOKEN"):
        monkeypatch.setattr(config, k, "x")
    monkeypatch.setattr(writeup, "_ask", lambda m: asked.append(1) or GOOD)
    monkeypatch.setattr(social, "send_post", lambda t, reply_to=None: sent.append(t) or "id1")
    preview = social.draft(NOW)
    assert not preview["sample"] and preview["written_by"] == "claude"
    assert social.post_daily(NOW)["posted"] == 1
    assert "skipped" in social.post_daily(NOW)
    assert sent == preview["posts"] and len(asked) == 1             # posted exactly what was previewed
    assert sent[0].startswith("\U0001F525 Jaiden's bet of the day | Dec 29, Day 1\n\nMoritz Seider (DET/NYR) Over 1.5 shots "
                              "on goal\n-110 @ Hard Rock\n\nWe love") and sent[0].endswith("\U0001F3D2")


def test_sample_before_todays_picks(seider, monkeypatch):
    monkeypatch.setattr(writeup, "_ask", lambda m: GOOD)
    assert social.draft(NOW) == {"picks": 0, "posts": []}
    db.add_pick(pick())
    r = social.draft(NOW + timedelta(days=1))
    assert r["sample"] and "Moritz Seider" in r["posts"][0]
