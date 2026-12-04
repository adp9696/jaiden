import pytest

from jaiden.analytics import odds_math as om


def test_conversions():
    assert om.american_to_decimal(-110) == pytest.approx(1.9090909)
    assert om.american_to_decimal(150) == 2.5
    assert om.decimal_to_american(2.5) == 150
    assert om.decimal_to_american(1.5) == -200
    assert om.implied_prob(-110) == pytest.approx(0.5238095)
    assert om.prob_to_american(0.5) == 100


def test_devig_symmetric_and_power():
    assert om.devig([-110, -110], "multiplicative") == pytest.approx([0.5, 0.5])
    p = om.devig([-200, 170])
    assert sum(p) == pytest.approx(1.0)
    assert p[0] > 0.6
    assert om.hold([-110, -110]) == pytest.approx(0.047619, rel=1e-4)


def test_ev_and_kelly():
    assert om.ev_pct(0.5, 100) == pytest.approx(0.0)
    assert om.ev_pct(0.55, 100) == pytest.approx(10.0)
    assert om.kelly_fraction(0.55, 100) == pytest.approx(0.10)
    assert om.kelly_fraction(0.40, 100) == 0.0
    k = om.kelly_stake(0.55, 100, 1000, fraction=0.25)
    assert k["stake"] == 25.0 and not k["capped"]
    assert om.kelly_stake(0.9, 100, 1000, fraction=1.0)["capped"]


def test_profit_clv_parlay():
    assert om.profit(-110, 110, "win") == 100.0
    assert om.profit(150, 100, "loss") == -100
    assert om.profit(150, 100, "push") == 0
    assert om.clv_pct(-105, -120) > 0          # got a better price than the close
    assert om.clv_pct(-130, -110) < 0
    assert om.parlay_odds([100, 100]) == 300
