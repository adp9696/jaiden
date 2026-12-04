from jaiden.analytics import market


def event():
    def bk(home_sp, home_price, away_price, ml_h, ml_a):
        return {"spreads": [{"name": "KC", "price": home_price, "point": home_sp, "description": None},
                            {"name": "BUF", "price": away_price, "point": -home_sp, "description": None}],
                "h2h": [{"name": "KC", "price": ml_h, "point": None, "description": None},
                        {"name": "BUF", "price": ml_a, "point": None, "description": None}]}
    return {"id": "e1", "home": "KC", "away": "BUF", "commence_time": "2026-12-07T01:20:00Z",
            "books": {"pinnacle": bk(-3.0, -105, -105, -150, 140),
                      "draftkings": bk(-3.0, -110, -110, -160, 135),
                      "fanduel": bk(-3.0, -120, +108, -155, 150)}}


def test_board_uses_sharp_fair_line():
    b = market.board(event(), "spreads")
    assert b[0]["books"] == 3
    side = next(s for s in b[0]["sides"] if s["selection"] == "BUF")
    assert side["fair_source"] == "pinnacle"
    assert abs(side["fair_prob"] - 0.5) < 1e-6


def test_edges_found_at_outlier_book():
    e = market.edges(event(), "spreads", None, min_ev=1.0)
    assert any(x["book"] == "fanduel" and x["selection"] == "BUF" for x in e)
    assert all(x["book"] != "pinnacle" for x in e)
    e2 = market.edges(event(), "h2h", ["draftkings"], min_ev=0.0)
    assert all(x["book"] == "draftkings" for x in e2)


def test_summarize_best_prices():
    s = market.summarize(event(), "spreads", ["draftkings"])
    buf = next(x for x in s["lines"][0]["sides"] if x["selection"] == "BUF")
    assert buf["best_price"]["book"] == "fanduel"
    assert buf["best_in_my_books"]["book"] == "draftkings"
