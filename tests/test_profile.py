"""Profile preferences: one spelling for books, leagues, focus and teams, however they arrive."""
from fastapi.testclient import TestClient

from jaiden import books, config
from jaiden.store import db
from jaiden.web import app as web


def test_book_names_map_to_odds_api_keys():
    assert books.normalize("Caesars") == "williamhill_us" and books.normalize("Hard Rock") == "hardrockbet"
    assert books.normalize("draft kings") == "draftkings" and books.normalize("ESPN Bet") == "espnbet"
    assert books.normalize("not a book") is None
    assert books.normalize_list(["DK", "draftkings", "fd", "nope"]) == ["draftkings", "fanduel"]


def test_profile_is_cleaned_on_save_and_read():
    p = db.update_profile({"books": ["Caesars", "bogus", "Hard Rock"], "sports": ["NHL", "cricket"],
                           "focus": ["Props", "lottery"], "favorite_teams": ["bos", "Chiefs", "zzz"]}, "u1")
    assert p["books"] == ["williamhill_us", "hardrockbet"] and p["sports"] == ["nhl"]
    assert p["focus"] == ["props"] and p["favorite_teams"] == ["BOS", "KC"]
    assert db.get_profile("u1")["books"] == ["williamhill_us", "hardrockbet"]


def test_old_profile_with_typed_names_is_migrated_on_read():
    import json
    with db.connect() as c:
        c.execute("INSERT INTO profile(user_id, data, updated_at) VALUES(?,?,?)",
                  ("old", json.dumps({"books": ["draftkings", "caesars"], "favorite_teams": ["kc"]}), db.now_iso()))
    prof = db.get_profile("old")
    assert prof["books"] == ["draftkings", "williamhill_us"] and prof["favorite_teams"] == ["KC"]
    assert "williamhill_us" in db.DEFAULT_PROFILE["books"]


def test_options_endpoint_lists_every_choice(monkeypatch):
    monkeypatch.setattr(config, "SAAS", False)
    o = TestClient(web.app).get("/api/options").json()
    keys = {b["key"] for b in o["books"]}
    assert {"draftkings", "williamhill_us", "hardrockbet", "pinnacle"} <= keys
    assert all({"name", "color", "initials", "pick"} <= set(b) for b in o["books"])
    assert o["sports"] == list(config.SPORTS) and "props" in o["focus"]
    assert {"code": "BOS", "name": "Boston Celtics"} in o["teams"]["nba"]


def test_bankroll_follows_usual_bet_until_it_is_set():
    assert db.update_profile({"unit_size": 25}, "b1")["bankroll"] == 2500      # never set: 100 usual bets
    assert db.update_profile({"bankroll": 800}, "b1")["bankroll"] == 800       # told Jaiden in chat
    assert db.update_profile({"unit_size": 40}, "b1")["bankroll"] == 800       # theirs is left alone
    assert db.update_profile({"unit_size": 5, "bankroll": 300}, "b2")["bankroll"] == 300


def test_saving_the_short_form_keeps_everything_else():
    db.update_profile({"bankroll": 900, "sports": ["nhl"], "state": "NJ", "notes": "no parlays", "min_edge_pct": 3}, "b3")
    p = db.update_profile({"name": "Al", "unit_size": 20, "books": ["draftkings"], "favorite_teams": ["BOS"]}, "b3")
    assert (p["bankroll"], p["sports"], p["state"], p["notes"], p["min_edge_pct"]) == (900, ["nhl"], "NJ", "no parlays", 3)
