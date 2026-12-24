from jaiden import config
from jaiden.agent import runner


def test_broken_ids_value_is_explained_without_echoing_it(monkeypatch):
    one = '{"environment_id":"env_abc","agents":{}}'
    monkeypatch.setattr(config, "IDS_JSON", one + one)
    status = runner.agent_status()
    assert status["stale"] and "JAIDEN_IDS_JSON" in status["reason"] and "env_abc" not in status["reason"]
    events = list(runner.run_turn("c1", "hi", "u1"))
    assert events[-1]["type"] == "error" and "JAIDEN_IDS_JSON" in events[-1]["message"]
