"""The bet-of-the-day post: right pick, true facts, and nothing posted that the facts don't support."""
import re
from datetime import date, datetime, timedelta, timezone

import pandas as pd
import pytest

from jaiden import config, social, tracker, writeup
from jaiden.data import nfl
from jaiden.store import db
from jaiden.store.db import PICK_FIXED

NOW = datetime(2026, 12, 29, 17, 30, tzinfo=timezone.utc)      # 12:30 pm ET
START = "2026-12-30T00:10:00+00:00"                            # 7:10 pm ET the same day
GOOD = ("Hard Rock is paying -110 on Seider tonight, and our fair price is -127. A $100 bet there wins $91, when we think $79 "
        "would be fair for the risk. That extra $12 is why we're betting it. Seider has also had at least 2 shots in 5 of the "
        "last 5 games against the Rangers. We'll take that price all day!")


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
    log = {"team": "DET", "position": "D", "games": games([0, 0, 0] + [3] * 11 + [0, 3, 3, 0, 3, 3], {i: "NYR" for i in (8, 9, 10, 11, 12)})}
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
    assert f["pairs"] == {(5, 5), (15, 20), (8, 10)}
    assert writeup.bet_line(pick()) == "Moritz Seider (DET/NYR) Over 1.5 shots on goal"


def test_stats_against_the_bet_are_not_sold_and_a_cold_run_is_disclosed(seider):
    seider["games"] = games([3] * 10 + [0] * 10)
    f = writeup.facts(pick())
    assert "season" not in dict(f["helps"])                        # 10 of 20 does not beat the 52.4% needed at -110
    assert f["caution"] == "Seider hasn't had 2 or more shots on goal in any of the last 5 games."
    assert any("cold run" in p for p in writeup.problems(GOOD, f))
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
    assert writeup.problems(writeup.template(f), f) == []
    assert f["bet"] == "Red Wings (DET/NYR) to win"


def test_a_good_paragraph_passes_and_wrong_ones_do_not(seider):
    f = writeup.facts(pick())
    assert writeup.problems(GOOD, f) == []
    for old, new in (("5 of the last 5", "4 of the last 5"), ("2 shots", "3 shots"), ("-127", "-140"), ("extra $12", "extra $15"),
                     ("We'll take that price all day!", "It's a lock!"), ("Rangers.", "Rangers!"), ("-110", "+110"),
                     ("tonight", "with injuries")):
        assert old in GOOD
        assert writeup.problems(GOOD.replace(old, new), f), new
    assert writeup.problems("Too short.", f)
    seider["games"] = games([0, 0, 0, 0, 0] + [3] * 9 + [0] + [3] * 5)
    assert any("every" in p for p in writeup.problems(GOOD.replace("in 5 of the last 5 games against the Rangers", "in every game this season"), writeup.facts(pick())))


def test_one_retry_then_the_template(seider, monkeypatch):
    drafts = [GOOD.replace("5 of the last 5", "19 of the last 20"), GOOD]
    asked = []
    monkeypatch.setattr(writeup, "_ask", lambda m: asked.append(m) or drafts[len(asked) - 1])
    w = writeup.write(pick())
    assert w["by"] == "claude" and w["text"] == GOOD and "19 is not in the facts" in asked[1][0]["content"]
    monkeypatch.setattr(writeup, "_ask", lambda m: GOOD.replace("-110", "-105"))
    w = writeup.write(pick())
    assert w["by"] == "template" and len(w["rejected"]) == 3 and writeup.problems(w["text"], writeup.facts(pick())) == []

    def down(m):
        raise RuntimeError("no key")
    monkeypatch.setattr(writeup, "_ask", down)
    assert writeup.write(pick())["by"] == "template"


def test_no_stats_still_gives_an_honest_post(monkeypatch):
    def down(*a):
        raise RuntimeError("source down")
    monkeypatch.setattr(tracker, "_player_log", down)
    for price, fair in ((-110, -127), (120, 108), (100, -108), (-140, -155)):
        p = pick(price=price, fair_odds=fair)
        w = writeup.write(p)
        assert w["by"] == "template" and w["facts"] == [] and writeup.problems(w["text"], writeup.facts(p)) == []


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
    assert sent[0].partition(" ")[2].startswith("Jaiden's bet of the day | Dec 29, Day 1\n\nMoritz Seider (DET/NYR) Over 1.5 shots "
                              "on goal\n-110 @ Hard Rock\n\nHard Rock is") and sent[0].endswith("\n\n21+") and sent[0].split()[-2] in ["\U0001F3D2", *social.END_EMOJI]


def test_sample_before_todays_picks(seider, monkeypatch):
    monkeypatch.setattr(writeup, "_ask", lambda m: GOOD)
    assert social.draft(NOW) == {"picks": 0, "posts": []}
    db.add_pick(pick())
    r = social.draft(NOW + timedelta(days=1))
    assert r["sample"] and "Moritz Seider" in r["posts"][0]


# ------------------------------------------------------------------ variety
def test_a_strong_hit_rate_is_always_mentioned_even_after_a_similar_post(seider, monkeypatch):
    seider["games"] = games([0, 0, 0] + [3] * 27, {i: "NYR" for i in (10, 11, 12)})
    f = writeup.facts(pick())
    assert f["helps"][0][0] == "season" and "27 of 30" in f["helps"][0][1]        # outranks 3 of 3 against the Rangers
    assert list(f["must"].values()) == [(27, 30)] and "27 of 30" in f["trend"]
    with_it = GOOD.replace("5 of the last 5 games against the Rangers", "27 of 30 games this season")
    without = re.sub(r" Seider has also .*? season\.", "", with_it)
    assert any("27 of 30" in p for p in writeup.problems(without, f))
    assert writeup.problems(with_it, f) == []
    drafts = [without, with_it]
    monkeypatch.setattr(writeup, "_ask", lambda m: drafts.pop(0))
    old = "He's hit this in 27 of 30 games this season. We love it."
    assert writeup.write(pick(), [old])["text"] == with_it
    assert "27 of 30" in writeup.template(f, [old] * 10)


def test_copied_openings_closings_and_phrases_are_rejected():
    old = "We love this spot for Chase. He has the kind of role that wins bets like this. We'll take that all day!"
    assert "opens" in writeup.repeats("We love this price. Something new entirely.", [old])[0]
    assert "ends" in writeup.repeats("A fresh start. And we'll take that all day!", [old])[0]
    assert "repeats" in writeup.repeats("New start. Brown has the kind of role that wins bets like this one. Done.", [old])[0]
    assert writeup.repeats("Fresh start. Brown sees plenty of work. Done here.", [old]) == []


def test_true_but_familiar_beats_the_template(seider, monkeypatch):
    monkeypatch.setattr(writeup, "_ask", lambda m: GOOD)
    w = writeup.write(pick(), [GOOD])
    assert w["by"] == "claude" and w["text"] == GOOD and len(w["rejected"]) == 3


def test_two_weeks_of_posts_vary_and_previews_leave_no_trace(seider, monkeypatch):
    monkeypatch.setattr(config, "X_STYLE", "writeup")
    monkeypatch.setattr(config, "X_POST_MODE", "live")
    for k in ("X_CLIENT_ID", "X_ACCESS_TOKEN", "X_REFRESH_TOKEN"):
        monkeypatch.setattr(config, k, "x")

    def down(m):
        raise RuntimeError("no key")
    monkeypatch.setattr(writeup, "_ask", down)
    monkeypatch.setattr(social, "send_post", lambda t, reply_to=None: "id")
    db.cache_set("x:last_draft", {"mode": "live", "posts": [
        f"\U0001F525 Jaiden's bet of the day | Dec 28, Day 1\n\nBet\n-110 @ X\n\n{GOOD} \U0001F3D2"]}, 999)
    assert social._history() == [{"pick_id": None, "paragraph": GOOD, "top": "\U0001F525", "end": "\U0001F3D2"}]
    seen = social._history()
    for d in range(14):
        now = NOW + timedelta(days=d)
        db.add_pick(pick(pick_key=f"d{d}", created_at=now.isoformat(timespec="seconds"),
                         commence_time=(now + timedelta(hours=6)).isoformat()))
        before = social._history()
        social.draft(now, fresh=True)
        assert social._history() == before
        assert social.post_daily(now)["posted"] == 1
        h = social._history()[-1]
        assert h["top"] not in [x["top"] for x in seen[-3:]] and h["end"] not in [x["end"] for x in seen[-3:]]
        assert writeup.repeats(h["paragraph"], [x["paragraph"] for x in seen[-7:]]) == []
        seen.append(h)
    assert len(social._history()) == social.HISTORY_POSTS
    print("\n".join(f"{x['top']} {x['paragraph']} {x['end']}" for x in seen))


# ------------------------------------------------------------------ the price leads, the trend only supports
def test_price_comes_first_and_the_fair_price_is_ours(seider):
    f = writeup.facts(pick())
    assert (f["wins"], f["fair_wins"]) == (91, 79)
    says = lambda text: " | ".join(writeup.problems(text, f))  # noqa: E731
    for claim in ("the market is at -127", "other books want -127", "most books are near -127", "everyone else has it at -127",
                  "the consensus is -127", "sharp books sit at -127"):
        bad = says(GOOD.replace("our fair price is -127", claim))
        assert "our fair price, not what anyone else offers" in bad and 'call -127 "our fair price"' in bad, claim
    flipped = GOOD.replace("Hard Rock is paying -110 on Seider tonight, and our fair price is -127.",
                           "Our fair price is -127 on Seider tonight, and Hard Rock is paying -110.")
    assert "sportsbook's price before our fair price" in says(flipped)
    assert "payout before" in says(GOOD.replace("$91", "$0").replace("$79", "$91").replace("$0", "$79"))
    assert "explain the gap" in says(GOOD.replace("A $100 bet there wins $91, when we think $79 would be fair for the risk. ", ""))


def test_one_trend_after_the_price_and_never_the_reason(seider):
    f = writeup.facts(pick())
    trend = "Seider has also had at least 2 shots in 5 of the last 5 games against the Rangers."
    says = lambda text: " | ".join(writeup.problems(text, f))  # noqa: E731
    assert "come before the trend" in says(f"{trend} {GOOD.replace(' ' + trend, '')}")
    assert "one sentence" in says(GOOD.replace(trend, trend + " He's been great lately."))
    for reason in ("We love it because Seider has had at least 2 shots in 5 of the last 5 games against the Rangers.",
                   trend + " That's why we're in.", trend + " So we're on it."):
        assert "isn't the reason" in says(GOOD.replace(trend, reason)), reason
    prompt = writeup._prompt(f, [])
    assert "Our fair price: -127" in prompt and "arket" not in prompt and prompt.count("Seider has had") == 1


def test_cold_run_shares_the_trend_sentence(seider):
    seider["games"] = games([3] * 20 + [3, 0, 0, 0, 0])
    f = writeup.facts(pick())
    text = writeup.template(f)
    assert f["caution"] and "though he's had 2 or more shots on goal in only 1 of the last 5 games" in text
    assert writeup.problems(text, f) == []


def test_every_ready_made_wording_follows_the_rules(seider):
    for price, fair in ((-110, -127), (120, 108), (100, -108), (-140, -155)):
        f = writeup.facts(pick(price=price, fair_odds=fair))
        recent = []
        for _ in range(16):
            recent.append(writeup.template(f, recent))
            assert writeup.problems(recent[-1], f) == [], recent[-1]
        assert len({t.split(". ")[0] for t in recent}) == len(writeup.OPENERS)


def test_the_examples_claude_sees_use_our_fair_price():
    examples = writeup.SYSTEM.split("don't copy their phrases:")[1]
    assert examples.count("our fair price is") == 2 and not writeup.MARKET_TALK.search(examples)
