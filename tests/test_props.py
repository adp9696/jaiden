import numpy as np

from jaiden.analytics import props


def test_hit_rates_and_model():
    rng = np.random.default_rng(1)
    vals = list(rng.normal(28, 5, 40).round())
    r = props.analyze_prop(vals, 24.5, over_odds=-115, under_odds=-105)
    assert r["hit_rates_over"]["season_or_all"]["hit_pct"] > 70
    assert r["model"]["p_over"] > 0.7
    assert r["market"]["ev_over_pct"] > 0
    assert r["fair_odds"]["over"] < -150


def test_count_stat_uses_discrete_model():
    vals = [0, 1, 2, 1, 0, 3, 1, 2, 1, 0, 2, 1]
    m = props.model_prob(vals, 1.5)
    assert "poisson" in m["method"] or "binomial" in m["method"]
    assert 0 < m["p_over"] < 1


def test_integer_line_has_push():
    vals = [20, 22, 25, 25, 30, 18, 25, 27, 24, 26]
    m = props.model_prob(vals, 25)
    assert m["p_push"] > 0
    assert abs(m["p_over"] + m["p_under"] + m["p_push"] - 1) < 1e-3
