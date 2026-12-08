"""Runner against a fake Managed Agents client (no network)."""
import json
import time
from types import SimpleNamespace as NS

from jaiden import config
from jaiden.agent import runner


class FakeStream:
    def __init__(self, events):
        self.events = events

    def __enter__(self):
        return iter(self.events)

    def __exit__(self, *a):
        return False


class FakeClient:
    def __init__(self, events):
        self.sent = []
        self.created = []
        outer = self

        class Events:
            def stream(self, session_id, event_deltas=None):
                assert event_deltas == ["agent.message"]
                return FakeStream(events)

            def send(self, session_id, events):
                outer.sent.append(events)

        class Sessions:
            events = Events()

            def create(self, **kw):
                outer.created.append(kw)
                return NS(id="sesn_1")

        class MemoryStores:
            def create(self, **kw):
                return NS(id="memstore_1")

        self.beta = NS(sessions=Sessions(), memory_stores=MemoryStores())


def test_run_turn_relays_and_answers_tools(monkeypatch, tmp_path):
    ids = tmp_path / "ids.json"
    ids.write_text(json.dumps({"environment_id": "env_1", "agent_id": "agent_1", "agent_version": 3}))
    monkeypatch.setattr(config, "IDS_PATH", ids)
    events = [
        NS(type="session.status_running"),
        NS(type="agent.custom_tool_use", id="sevt_t1", name="bankroll_calc", input={"odds": -110, "win_prob": 0.56}),
        NS(type="session.status_idle", stop_reason=NS(type="requires_action")),
        NS(type="user.custom_tool_result", custom_tool_use_id="sevt_t1", is_error=False),
        NS(type="event_start", event=NS(type="agent.message", id="sevt_m1")),
        NS(type="event_delta", event_id="sevt_m1", delta=NS(index=0, content=NS(type="text", text="**Bottom"))),
        NS(type="agent.message", id="sevt_m1", content=[NS(type="text", text="**Bottom line:** bet it.")]),
        NS(type="session.status_idle", stop_reason=NS(type="end_turn")),
        NS(type="agent.message", id="never", content=[NS(type="text", text="after idle")]),
    ]
    fake = FakeClient(events)
    monkeypatch.setattr(runner, "_client", lambda: fake)
    out = list(runner.run_turn(None, "Should I bet this?"))
    types_ = [e["type"] for e in out]
    assert types_[0] == "chat"
    assert "tool_start" in types_ and "tool_end" in types_ and "delta" in types_
    assert out[-1]["type"] == "done"
    assert not any(e.get("text") == "after idle" for e in out)
    # session created with pinned agent version and a memory store
    kw = fake.created[0]
    assert kw["agent"] == {"type": "agent", "id": "agent_1", "version": 3}
    assert kw["resources"][0]["type"] == "memory_store"
    # user message sent, then the tool result from the worker thread
    for _ in range(50):
        if len(fake.sent) >= 2:
            break
        time.sleep(0.05)
    assert fake.sent[0][0]["type"] == "user.message"
    res = fake.sent[1][0]
    assert res["type"] == "user.custom_tool_result" and res["custom_tool_use_id"] == "sevt_t1"
    assert res["is_error"] is False and "kelly" in res["content"][0]["text"]
    # assistant text persisted for chat history
    from jaiden.store import db
    msgs = db.get_messages(out[0]["chat_id"])
    assert [m["role"] for m in msgs] == ["user", "assistant"]


def test_not_provisioned(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "IDS_PATH", tmp_path / "missing.json")
    out = list(runner.run_turn(None, "hi"))
    assert out[-1]["type"] == "error" and "provision" in out[-1]["message"]


def test_permission_ask_allows_only_read_only(monkeypatch, tmp_path):
    ids = tmp_path / "ids.json"
    ids.write_text(json.dumps({"environment_id": "e", "agent_id": "a", "agent_version": 1, "memory_stores": {"default": "m"}}))
    monkeypatch.setattr(config, "IDS_PATH", ids)
    events = [
        NS(type="agent.tool_use", id="t1", name="web_search", input={"query": "x"}, evaluated_permission="ask"),
        NS(type="agent.tool_use", id="t2", name="write", input={"file_path": "/x"}, evaluated_permission="ask"),
        NS(type="session.status_idle", stop_reason=NS(type="end_turn")),
    ]
    fake = FakeClient(events)
    monkeypatch.setattr(runner, "_client", lambda: fake)
    list(runner.run_turn(None, "hi"))
    confirms = {e[0]["tool_use_id"]: e[0]["result"] for e in fake.sent if e[0]["type"] == "user.tool_confirmation"}
    assert confirms == {"t1": "allow", "t2": "deny"}


def test_agent_fingerprint_and_stale_detection(monkeypatch):
    from jaiden.agent import definition

    defs = definition.definitions()
    fp = {k: definition.fingerprint(d) for k, d in defs.items()}
    assert fp == {k: definition.fingerprint(d) for k, d in definition.definitions().items()}  # stable
    changed = dict(defs["sonnet"], system=defs["sonnet"]["system"] + "\nextra")
    assert definition.fingerprint(changed) != fp["sonnet"]

    current = {"environment_id": "env", "agents": {k: {"id": k, "version": 3, "fingerprint": v} for k, v in fp.items()}}
    monkeypatch.setattr(config, "IDS_JSON", json.dumps(current))
    assert runner.agent_status()["stale"] is False

    old = {"environment_id": "env", "agents": {k: {"id": k, "version": 2} for k in fp}}  # provisioned before fingerprints
    monkeypatch.setattr(config, "IDS_JSON", json.dumps(old))
    s = runner.agent_status()
    assert s["stale"] is True and "provision.py" in s["reason"]


def test_run_turn_reconnects_when_stream_closes_mid_turn(monkeypatch, tmp_path):
    ids = tmp_path / "ids.json"
    ids.write_text(json.dumps({"environment_id": "env_1", "agent_id": "agent_1", "agent_version": 3}))
    monkeypatch.setattr(config, "IDS_PATH", ids)
    monkeypatch.setattr(runner.time, "sleep", lambda s: None)
    tool = NS(type="agent.custom_tool_use", id="sevt_t1", name="bankroll_calc", input={"odds": -110, "win_prob": 0.56})
    answer = NS(type="agent.message", id="sevt_m1", content=[NS(type="text", text="Pass at this price.")])
    idle = NS(type="session.status_idle", id="sevt_i2", stop_reason=NS(type="end_turn"))
    first = [NS(type="session.status_running"), tool]  # stream closes while the tool runs
    history = [tool, NS(type="user.custom_tool_result", id="sevt_r1", custom_tool_use_id="sevt_t1", is_error=False),
               answer, idle]
    fake = FakeClient(first)
    streams = iter([first, []])
    fake.beta.sessions.events.stream = lambda session_id, event_deltas=None: FakeStream(next(streams))
    fake.beta.sessions.events.list = lambda session_id, **kw: iter(history)
    monkeypatch.setattr(runner, "_client", lambda: fake)
    out = list(runner.run_turn(None, "Should I bet this?"))
    assert [e for e in out if e["type"] == "message"][0]["text"] == "Pass at this price."
    assert sum(e["type"] == "tool_start" for e in out) == 1  # the replayed tool call is not run twice
    assert not any(e["type"] == "error" for e in out) and out[-1]["type"] == "done"
