import logging

from jaiden import scheduler
from jaiden.data import cache, nfl

HEADER = "player_id,player_name,player_display_name,position,team,opponent_team,season,week,game_id,passing_yards,rushing_yards,receiving_yards,rushing_tds,receiving_tds,headshot_url"


def _fake(monkeypatch, rows):
    calls = []

    def get_csv(url, ttl=0, usecols=None, **kw):
        import io

        import pandas as pd
        calls.append(url)
        text = HEADER + "\n" + "\n".join(rows)
        return pd.read_csv(io.StringIO(text), usecols=usecols)

    monkeypatch.setattr(cache, "get_csv", get_csv)
    nfl.clear_memory()
    return calls


def test_weekly_stats_expire_and_skip_unused_columns(monkeypatch):
    row = "1,J.Doe,John Doe,QB,KC,DEN,2026,1,g1,250,10,0,0,0,http://x"
    rows = [row]
    calls = _fake(monkeypatch, rows)
    df = nfl.player_weekly(2026)
    assert "headshot_url" not in df and df["rush_rec_yds"].iloc[0] == 10 and df["tackles"].iloc[0] == 0
    rows.append(row.replace(",2026,1,g1,", ",2026,2,g2,"))
    assert len(nfl.player_weekly(2026)) == 1 and len(calls) == 1          # still fresh
    monkeypatch.setattr(nfl, "MEM_TTL", 0)
    assert len(nfl.player_weekly(2026)) == 2                              # new week picked up
    monkeypatch.setattr(nfl, "MEM_TTL", 3600)
    nfl.player_weekly(2025), nfl.player_weekly(2024)
    assert len(nfl._weekly_mem) == 2
    nfl.clear_memory()


def test_job_memory_is_logged(caplog):
    from apscheduler.events import EVENT_JOB_SUBMITTED

    class Event:
        code, job_id = EVENT_JOB_SUBMITTED, "track_grade"

    with caplog.at_level(logging.INFO, logger="jaiden.scheduler"):
        scheduler._log_memory(Event())
    assert "job track_grade starting, memory" in caplog.text
