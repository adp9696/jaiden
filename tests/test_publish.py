"""The admin page's Update Jaiden button and the shared publishing code. No network."""
import json
import sys
from types import SimpleNamespace as NS

import pytest
from fastapi.testclient import TestClient

from jaiden import config
from jaiden.agent import publish, runner
from jaiden.store import db
from jaiden.web import app as web
from tests.test_saas import fake_turns, saas, signup  # noqa: F401

IDS = {"environment_id": "env_1", "agents": {"sonnet": {"id": "ag_s", "version": 3}, "opus": {"id": "ag_o", "version": 5}}}


class Fake:
    """Managed Agents stand-in: an update returns the next version; `fail` names an agent ID that errors."""

    def __init__(self, fail=None):
        self.calls, self.fail, self.versions = [], fail, {"ag_s": 3, "ag_o": 5}
        self.beta = NS(environments=NS(update=lambda i, **k: self.calls.append(("env", i)), create=self._env_create),
                       agents=NS(update=self._update, create=self._create))

    def _env_create(self, **k):
        self.calls.append(("env_create", ""))
        return NS(id="env_new")

    def _update(self, agent_id, **k):
        if agent_id == self.fail:
            raise RuntimeError("secret sk-ant-123")
        self.calls.append(("update", agent_id))
        self.versions[agent_id] += 1
        return NS(id=agent_id, version=self.versions[agent_id])

    def _create(self, **k):
        self.calls.append(("create", k["name"]))
        return NS(id=f"new{len(self.calls)}", version=1)


@pytest.fixture
def fake(monkeypatch):
    f = Fake()
    monkeypatch.setattr(runner, "_client", lambda: f)
    monkeypatch.setattr(config, "IDS_JSON", json.dumps(IDS))
    return f


def version(key):
    return runner._agent_ref(runner._ids(), key)[1]["version"]


def test_only_admins_can_update(fake):
    assert TestClient(web.app, headers={"Origin": "http://testserver"}).post("/api/admin/agents/update").status_code == 401
    assert signup("fan@example.com").post("/api/admin/agents/update").status_code == 403
    assert fake.calls == []


def test_update_publishes_both_agents_and_new_chats_use_them(fake):
    boss = signup("boss@example.com")
    assert boss.get("/api/admin/summary").json()["agents"]["stale"] is True
    r = boss.post("/api/admin/agents/update")
    assert r.status_code == 200 and r.json()["stale"] is False
    assert (version("sonnet"), version("opus")) == (4, 6)
    db._initialized.clear()                                   # as after a restart
    assert version("sonnet") == 4
    assert boss.get("/api/admin/summary").json()["agents"]["stale"] is False
    assert not any(c[0].endswith("create") for c in fake.calls)


def test_newer_render_value_wins_and_other_agents_are_ignored(fake, monkeypatch):
    publish.update_from_server()
    newer = {"environment_id": "env_1", "agents": {"sonnet": {"id": "ag_s", "version": 9}, "opus": {"id": "other", "version": 1}}}
    monkeypatch.setattr(config, "IDS_JSON", json.dumps(newer))
    assert version("sonnet") == 9
    assert runner._agent_ref(runner._ids(), "opus")[1] == {"type": "agent", "id": "other", "version": 1}


def test_missing_ids_create_nothing(fake, monkeypatch):
    for bad in ({"environment_id": "env_1", "agents": {}}, {"agents": IDS["agents"]}):
        monkeypatch.setattr(config, "IDS_JSON", json.dumps(bad))
        with pytest.raises(publish.PublishError, match="nothing was changed"):
            publish.update_from_server()
    assert fake.calls == []


def test_failure_halfway_keeps_what_worked_and_hides_details(monkeypatch):
    keys = list(config.MODELS)
    monkeypatch.setattr(config, "IDS_JSON", json.dumps(IDS))
    f = Fake(fail=IDS["agents"][keys[1]]["id"])
    monkeypatch.setattr(runner, "_client", lambda: f)
    r = signup("boss@example.com").post("/api/admin/agents/update")
    assert r.status_code == 502 and "sk-ant" not in r.text and "still works" in r.json()["detail"]
    assert version(keys[0]) == IDS["agents"][keys[0]]["version"] + 1
    assert version(keys[1]) == IDS["agents"][keys[1]]["version"]
    f.fail = None
    assert publish.update_from_server()["stale"] is False      # trying again finishes the job


def test_one_update_at_a_time(fake):
    with publish._lock:
        with pytest.raises(publish.PublishError, match="already running"):
            publish.update_from_server()


def test_old_single_agent_ids(fake, monkeypatch):
    monkeypatch.setattr(config, "IDS_JSON", json.dumps({"environment_id": "env_1", "agent_id": "ag_o", "agent_version": 5}))
    publish.update_from_server()
    assert version("opus") == 6


def test_script_still_creates_then_updates(monkeypatch, tmp_path, capsys):
    import anthropic

    from scripts import provision

    f = Fake()
    monkeypatch.setattr(anthropic, "Anthropic", lambda: f)
    monkeypatch.setattr(config, "IDS_PATH", tmp_path / "ids.json")
    monkeypatch.setattr(sys, "argv", ["provision.py"])
    provision.main()
    made = json.loads((tmp_path / "ids.json").read_text())
    assert made["environment_id"] == "env_new" and set(made["agents"]) == set(config.MODELS)
    assert json.loads(capsys.readouterr().out.strip().splitlines()[-1]) == made
    f.versions.update({a["id"]: 1 for a in made["agents"].values()})
    provision.main()
    again = json.loads((tmp_path / "ids.json").read_text())
    assert all(a["version"] == 2 and a["id"] == made["agents"][k]["id"] for k, a in again["agents"].items())
