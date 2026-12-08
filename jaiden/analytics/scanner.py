"""Automatic trend discovery for an upcoming slate.

For every team in every upcoming game, Jaiden describes the situation it is in (home/away,
favourite/underdog and by how much, rest, previous result, streak, divisional, primetime,
total range), then tests every combination of 1-3 of those conditions against league history
for ATS, over and under, plus a smaller set against that team's own history.

Because hundreds of hypotheses are tested, results are corrected with Benjamini-Hochberg
(false discovery rate) and must also hold up in both chronological halves of the sample.
Only survivors are returned - this is what separates real angles from data-mined noise.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from itertools import combinations
from typing import Any, Callable

import numpy as np
import pandas as pd
from scipy.stats import binomtest

from jaiden.analytics.odds_math import BREAKEVEN_110
from jaiden.config import ML_SPORTS
from jaiden.analytics.trends import BLOWOUT, benjamini_hochberg, ml_bucket, spread_bucket


@dataclass(frozen=True)
class Cond:
    key: str
    label: str
    fn: Callable[[pd.DataFrame], np.ndarray]


def situation(row: pd.Series, sport: str, totals_q: tuple[float, float] | None) -> list[Cond]:
    """Conditions describing this team's spot in the upcoming game."""
    c: list[Cond] = []
    home = bool(row["is_home"])
    c.append(Cond("home" if home else "away", "at home" if home else "on the road",
                  (lambda t: t["is_home"].to_numpy()) if home else (lambda t: ~t["is_home"].to_numpy())))
    sp = row.get("spread")
    if sp is not None and not pd.isna(sp) and sport not in ML_SPORTS:
        if sp < 0:
            c.append(Cond("fav", "favorite", lambda t: (t["spread"] < 0).to_numpy()))
        elif sp > 0:
            c.append(Cond("dog", "underdog", lambda t: (t["spread"] > 0).to_numpy()))
        b = spread_bucket(sport, sp)
        if b and sp != 0:
            lo, hi, lab = b
            sign = -1 if sp < 0 else 1
            lo_s, hi_s = (min(sign * lo, sign * hi), max(sign * lo, sign * hi))
            c.append(Cond(f"spread_{lab}", f"{'laying' if sp < 0 else 'getting'} {lab} pts",
                          lambda t, lo_s=lo_s, hi_s=hi_s, s=sign: (
                              ((t["spread"] > lo_s) & (t["spread"] <= hi_s)) if s < 0 else
                              ((t["spread"] >= lo_s) & (t["spread"] < hi_s))).to_numpy()))
    ml = row.get("ml")
    if sport in ML_SPORTS and ml is not None and not pd.isna(ml):
        b = ml_bucket(ml)
        if b:
            lo, hi, lab = b
            c.append(Cond(f"ml_{lab}", lab, lambda t, lo=lo, hi=hi: ((t["ml"] >= lo) & (t["ml"] < hi)).to_numpy()))
    rest, orest = row.get("rest"), row.get("opp_rest")
    if rest is not None and not pd.isna(rest):
        if sport == "nfl":
            if rest >= 13:
                c.append(Cond("off_bye", "off a bye", lambda t: (t["rest"] >= 13).to_numpy()))
            elif rest <= 5:
                c.append(Cond("short_week", "on a short week", lambda t: (t["rest"] <= 5).to_numpy()))
        elif sport == "nba":
            if rest <= 1:
                c.append(Cond("b2b", "2nd night of a back-to-back", lambda t: (t["rest"] <= 1).to_numpy()))
            elif rest >= 3:
                c.append(Cond("rested", "3+ days rest", lambda t: (t["rest"] >= 3).to_numpy()))
        if orest is not None and not pd.isna(orest):
            if sport == "nba" and orest <= 1 and rest >= 2:
                c.append(Cond("opp_b2b", "opponent on a back-to-back", lambda t: ((t["opp_rest"] <= 1) & (t["rest"] >= 2)).to_numpy()))
            if sport == "nfl" and rest - orest >= 3:
                c.append(Cond("rest_adv", "3+ day rest advantage", lambda t: ((t["rest"] - t["opp_rest"]) >= 3).to_numpy()))
    prev = row.get("prev_su")
    if prev in ("W", "L"):
        c.append(Cond(f"after_su_{prev}", "after a win" if prev == "W" else "after a loss",
                      lambda t, p=prev: (t["prev_su"] == p).to_numpy()))
    pm = row.get("prev_margin")
    blow = BLOWOUT.get(sport, 14)
    if pm is not None and not pd.isna(pm) and abs(pm) >= blow:
        lab = "after a blowout win" if pm > 0 else "after a blowout loss"
        c.append(Cond("after_blowout", lab, lambda t, s=np.sign(pm): ((t["prev_margin"] * s) >= blow).to_numpy()))
    pats = row.get("prev_ats")
    if pats in ("W", "L") and sport not in ML_SPORTS:
        c.append(Cond(f"after_ats_{pats}", "after an ATS cover" if pats == "W" else "after an ATS loss",
                      lambda t, p=pats: (t["prev_ats"] == p).to_numpy()))
    if (row.get("win_streak") or 0) >= 3:
        c.append(Cond("win_streak3", "on a 3+ game win streak", lambda t: (t["win_streak"] >= 3).to_numpy()))
    if (row.get("loss_streak") or 0) >= 3:
        c.append(Cond("loss_streak3", "on a 3+ game losing streak", lambda t: (t["loss_streak"] >= 3).to_numpy()))
    if row.get("div_game") == 1:
        c.append(Cond("div", "divisional game", lambda t: (t["div_game"] == 1).to_numpy()))
    if bool(row.get("primetime")):
        c.append(Cond("prime", "primetime/national TV", lambda t: (t["primetime"] == True).to_numpy()))  # noqa: E712
    tl = row.get("total_line")
    if totals_q and tl is not None and not pd.isna(tl):
        lo_q, hi_q = totals_q
        if tl >= hi_q:
            c.append(Cond("high_total", f"high total ({hi_q}+)", lambda t, v=hi_q: (t["total_line"] >= v).to_numpy()))
        elif tl <= lo_q:
            c.append(Cond("low_total", f"low total ({lo_q} or less)", lambda t, v=lo_q: (t["total_line"] <= v).to_numpy()))
    return c


def _test(wins: int, losses: int) -> float:
    if wins + losses == 0:
        return 1.0
    return float(binomtest(wins, wins + losses, BREAKEVEN_110, alternative="greater").pvalue)


def scan(t: pd.DataFrame, upcoming: pd.DataFrame, sport: str, *, min_n: int = 40, team_min_n: int = 15,
         fdr: float = 0.20, max_conditions: int = 3, team_seasons: int = 5, top: int = 25) -> dict[str, Any]:
    hist = t[t["played"]].sort_values("date").reset_index(drop=True)
    if hist.empty or upcoming.empty:
        return {"angles": [], "tested": 0, "note": "no history or no upcoming games"}
    ats_w = (hist["ats"] == "W").to_numpy()
    ats_l = (hist["ats"] == "L").to_numpy()
    ov = (hist["ou"] == "O").to_numpy()
    un = (hist["ou"] == "U").to_numpy()
    gid = hist["game_id"].to_numpy()
    seasons = hist["season"].to_numpy()
    team_arr = hist["team"].to_numpy()
    n_rows = len(hist)
    mid_season = np.quantile(seasons, 0.5) if n_rows else 0
    last3 = seasons >= (seasons.max() - 2)
    totals_q = None
    if hist["total_line"].notna().sum() > 100:
        totals_q = (float(hist["total_line"].quantile(0.25)), float(hist["total_line"].quantile(0.75)))

    candidates: list[dict[str, Any]] = []
    for _, row in upcoming.iterrows():
        conds = situation(row, sport, totals_q)
        masks = {c.key: c.fn(hist) for c in conds}
        team_mask = team_arr == row["team"]
        recent_team = team_mask & (seasons >= seasons.max() - team_seasons + 1)
        for k in range(1, min(max_conditions, len(conds)) + 1):
            for combo in combinations(conds, k):
                m = np.logical_and.reduce([masks[c.key] for c in combo])
                labels = [c.label for c in combo]
                scopes = [("league", m, min_n)]
                if k <= 2:
                    scopes.append(("team", m & recent_team, team_min_n))
                for scope, mm, need in scopes:
                    # ATS (team side) - back or fade
                    if sport not in ML_SPORTS:
                        w, l_ = int((mm & ats_w).sum()), int((mm & ats_l).sum())
                        if w + l_ >= need:
                            for side, ww, ll in (("back", w, l_), ("fade", l_, w)):
                                candidates.append(_cand(row, scope, labels, "ATS", side, ww, ll, mm,
                                                        ats_w if side == "back" else ats_l,
                                                        ats_l if side == "back" else ats_w, seasons, mid_season, last3))
                    # totals - one row per game
                    if scope == "league":
                        sel = np.zeros(n_rows, dtype=bool)
                        _, first = np.unique(gid[mm], return_index=True)
                        sel[np.flatnonzero(mm)[first]] = True
                    else:
                        sel = mm
                    o, u = int((sel & ov).sum()), int((sel & un).sum())
                    if o + u >= need:
                        candidates.append(_cand(row, scope, labels, "OVER", "back", o, u, sel, ov, un, seasons, mid_season, last3))
                        candidates.append(_cand(row, scope, labels, "UNDER", "back", u, o, sel, un, ov, seasons, mid_season, last3))

    tested = len(candidates)
    qs = benjamini_hochberg([c["p_value"] for c in candidates])
    for c, q in zip(candidates, qs):
        c["q_value"] = round(q, 4)
    keep = [c for c in candidates if c["q_value"] <= fdr and c["stable"]]
    # de-duplicate: keep the strongest angle per (game, bet, side)
    keep.sort(key=lambda c: (c["p_value"], -c["n"]))
    seen: dict[tuple, int] = {}
    final = []
    for c in keep:
        key = (c["game"], c["bet"], c["pick"])
        seen[key] = seen.get(key, 0) + 1
        if seen[key] <= 2:
            final.append(c)
    for c in final:
        c["confidence"] = "survived multiple-testing correction"
    # Exploratory leans: individually significant and stable, but not FDR survivors.
    leans = [c for c in candidates if c["stable"] and c["p_value"] < 0.05 and c["q_value"] > fdr]
    leans.sort(key=lambda c: (c["p_value"], -c["n"]))
    lean_out, seen_l = [], set()
    for c in leans:
        key = (c["game"], c["bet"], c["pick"])
        if key in seen_l:
            continue
        seen_l.add(key)
        c["confidence"] = "exploratory - individually significant, does NOT survive multiple-testing correction"
        lean_out.append(c)
    for c in final + lean_out:
        c.pop("stable", None)
    return {"angles": final[:top], "exploratory_leans": lean_out[:12], "tested": tested, "survived_fdr": len(keep),
            "method": f"{tested} hypotheses tested; Benjamini-Hochberg FDR <= {fdr}; both halves of the sample must beat break-even (52.4%)."}


def _cand(row: pd.Series, scope: str, labels: list[str], bet: str, side: str, w: int, l_: int,
          mask: np.ndarray, win_arr: np.ndarray, loss_arr: np.ndarray, seasons: np.ndarray,
          mid_season: float, last3: np.ndarray) -> dict[str, Any]:
    early, late = mask & (seasons <= mid_season), mask & (seasons > mid_season)
    halves = []
    for h in (early, late):
        hw, hl = int((h & win_arr).sum()), int((h & loss_arr).sum())
        halves.append(round(hw / (hw + hl) * 100, 1) if hw + hl else None)
    stable = all(x is not None and x > BREAKEVEN_110 * 100 for x in halves)
    r3w, r3l = int((mask & last3 & win_arr).sum()), int((mask & last3 & loss_arr).sum())
    team, opp = row["team"], row["opp"]
    game = f"{row['opp']} @ {row['team']}" if row["is_home"] else f"{row['team']} @ {row['opp']}"
    if bet == "ATS":
        pick = f"{team} ATS" if side == "back" else f"{opp} ATS (fade {team})"
        line = row.get("spread") if side == "back" else (-row["spread"] if not pd.isna(row.get("spread")) else None)
    else:
        pick = f"{bet.title()} {row.get('total_line')}" if not pd.isna(row.get("total_line")) else bet.title()
        line = row.get("total_line")
    subject = (f"{team} " if scope == "team" else "Teams ") + ", ".join(labels)
    n = w + l_
    return {
        "game": game, "date": str(pd.Timestamp(row["date"]).date()), "scope": scope, "bet": bet, "pick": pick,
        "line": None if line is None or (isinstance(line, float) and math.isnan(line)) else float(line),
        "situation": subject, "record": f"{w}-{l_}", "n": n, "win_pct": round(w / n * 100, 1),
        "roi_pct_at_-110": round((w * (100 / 110) - l_) / n * 100, 1), "p_value": round(_test(w, l_), 5),
        "halves_win_pct": halves, "last_3_seasons": f"{r3w}-{r3l}", "stable": stable,
    }
