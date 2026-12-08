"""Runs one chat turn against Jaiden's Managed Agents session and yields UI events.

Flow per turn (stream-first): open the session's SSE stream with live message previews,
send the user message, then relay events. `agent.custom_tool_use` calls are executed
locally (tools/*) in a small thread pool and answered with `user.custom_tool_result`.
The turn ends when the session goes idle for any reason other than `requires_action`.
"""
from __future__ import annotations

import json
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Any, Iterator

from jaiden import config
from jaiden import tools as tool_pkg
from jaiden.store import db

READ_ONLY_BUILTINS = {"web_search", "web_fetch", "read", "glob", "grep"}
TOOL_LABELS = {
    "get_odds": "Pulling live odds", "line_movement": "Checking line movement", "find_edges": "Scanning for +EV prices",
    "team_trends": "Testing historical trends", "scan_slate": "Discovering slate angles",
    "player_prop_analysis": "Analyzing player game logs", "matchup_report": "Building matchup report",
    "injuries": "Checking injuries", "weather": "Checking weather", "schedule": "Loading schedule",
    "get_profile": "Reading your profile", "update_profile": "Saving your preferences",
    "bankroll_calc": "Sizing the bet", "log_bet": "Logging bet", "settle_bet": "Settling bet",
    "my_performance": "Reviewing your results", "odds_api_credits": "Checking API credits",
    "web_search": "Searching the web", "web_fetch": "Reading a page", "bash": "Running analysis",
}

_pool = ThreadPoolExecutor(max_workers=6)


class NotProvisioned(RuntimeError):
    pass


def _ids() -> dict[str, Any]:
    if config.IDS_JSON:
        return json.loads(config.IDS_JSON)
    if not config.IDS_PATH.exists():
        raise NotProvisioned("Jaiden isn't provisioned yet: run `python scripts/provision.py` first.")
    return json.loads(config.IDS_PATH.read_text())


def _agent_ref(ids: dict[str, Any], agent_key: str | None) -> tuple[str, dict[str, Any]]:
    """Pick the agent to start a session with. Supports the old single-agent IDs file too."""
    agents = ids.get("agents") or {}
    if agents:
        key = agent_key if agent_key in agents else (config.LOCAL_AGENT if config.LOCAL_AGENT in agents
                                                      else next(iter(agents)))
        a = agents[key]
        return key, {"type": "agent", "id": a["id"], "version": a["version"]}
    return agent_key or config.LOCAL_AGENT, {"type": "agent", "id": ids["agent_id"], "version": ids["agent_version"]}


def agent_status() -> dict[str, Any]:
    """Whether the provisioned agent versions match the prompt and tools in the running code."""
    from jaiden.agent.definition import definitions, fingerprint

    try:
        ids = _ids()
    except (NotProvisioned, ValueError) as e:
        return {"stale": True, "reason": str(e), "agents": {}}
    stored = ids.get("agents") or {}
    out: dict[str, Any] = {}
    for key, d in definitions().items():
        if key not in stored:
            continue
        want = fingerprint(d)
        have = stored[key].get("fingerprint")
        out[key] = {"version": stored[key].get("version"), "current": have == want}
    stale = not out or not all(a["current"] for a in out.values())
    return {"stale": stale, "agents": out,
            "reason": "The agent prompt or tools changed since the agents were provisioned: run "
                      "`py scripts/provision.py` and paste the new JAIDEN_IDS_JSON into Render." if stale else None}


def _client():
    import anthropic

    return anthropic.Anthropic()


def _memory_store(client, ids: dict[str, Any], user_id: str) -> str:
    """One memory store per user, kept in the database (older IDs files kept them in a map)."""
    found = db.get_memory_store(user_id) or (ids.get("memory_stores") or {}).get(user_id)
    if found:
        db.set_memory_store(user_id, found)
        return found
    s = client.beta.memory_stores.create(
        name=f"jaiden-memory-{user_id}",
        description="What Jaiden has learned about this bettor across conversations: betting style, preferences, "
                    "teams/markets they like or avoid, lessons from past bets, how they like answers formatted.",
    )
    db.set_memory_store(user_id, s.id)
    return s.id


def ensure_session(chat_id: str, user_id: str, title: str, agent_key: str | None = None) -> str:
    """Return the chat's session, creating it on the first turn. A chat keeps the agent it started with."""
    chat = db.get_chat(chat_id)
    if chat and chat.get("session_id"):
        return chat["session_id"]
    ids = _ids()
    client = _client()
    store_id = _memory_store(client, ids, user_id)
    key, agent = _agent_ref(ids, agent_key)
    session = client.beta.sessions.create(
        agent=agent,
        environment_id=ids["environment_id"],
        title=title[:80],
        resources=[{
            "type": "memory_store", "memory_store_id": store_id, "access": "read_write",
            "instructions": "This bettor's long-term preferences and lessons. Read /preferences.md and /lessons.md "
                            "(if present) at the start of a conversation; update them when you learn something durable.",
        }],
        metadata={"chat_id": chat_id, "user_id": user_id},
    )
    db.create_chat(chat_id, user_id, title, agent=key)
    db.set_chat_session(chat_id, session.id)
    return session.id


def _summarize_input(name: str, inp: dict[str, Any]) -> str:
    if name == "web_search":
        return str(inp.get("query", ""))
    if name == "web_fetch":
        return str(inp.get("url", ""))
    parts = [f"{k}={v}" for k, v in inp.items() if k not in ("filters",) and v not in (None, "", [])]
    if inp.get("filters"):
        parts.append("filters=" + json.dumps(inp["filters"]))
    return ", ".join(parts)[:160]


def run_turn(chat_id: str | None, text: str, user_id: str = "default",
             agent_key: str | None = None) -> Iterator[dict[str, Any]]:
    chat_id = chat_id or uuid.uuid4().hex[:12]
    yield {"type": "chat", "chat_id": chat_id}
    try:
        session_id = ensure_session(chat_id, user_id, text, agent_key)
    except NotProvisioned as e:
        yield {"type": "error", "message": str(e)}
        return
    except Exception as e:
        yield {"type": "error", "message": f"Could not start a Jaiden session: {type(e).__name__}: {e}"}
        return
    db.add_message(chat_id, "user", text)
    client = _client()
    stamp = datetime.now().astimezone().strftime("%A %Y-%m-%d %H:%M %Z")
    message = f"[Current local time: {stamp}]\n\n{text}"

    final_texts: list[str] = []
    try:
        with client.beta.sessions.events.stream(session_id=session_id, event_deltas=["agent.message"]) as stream:
            client.beta.sessions.events.send(
                session_id=session_id,
                events=[{"type": "user.message", "content": [{"type": "text", "text": message}]}],
            )
            for ev in stream:
                t = ev.type
                if t == "event_start" and getattr(ev.event, "type", "") == "agent.message":
                    yield {"type": "message_start", "id": ev.event.id}
                elif t == "event_delta":
                    c = getattr(ev.delta, "content", None)
                    if c is not None and getattr(c, "type", "") == "text":
                        yield {"type": "delta", "id": ev.event_id, "text": c.text}
                elif t == "agent.message":
                    body = "".join(b.text for b in ev.content if getattr(b, "type", "") == "text")
                    final_texts.append(body)
                    yield {"type": "message", "id": ev.id, "text": body}
                elif t == "agent.thinking":
                    yield {"type": "thinking"}
                elif t == "agent.custom_tool_use":
                    yield {"type": "tool_start", "id": ev.id, "name": ev.name,
                           "label": TOOL_LABELS.get(ev.name, ev.name), "detail": _summarize_input(ev.name, ev.input)}
                    _pool.submit(_answer_tool, session_id, ev.id, ev.name, dict(ev.input), user_id)
                elif t == "user.custom_tool_result":
                    yield {"type": "tool_end", "id": ev.custom_tool_use_id, "error": bool(getattr(ev, "is_error", False))}
                elif t in ("agent.tool_use", "agent.mcp_tool_use"):
                    yield {"type": "tool_start", "id": ev.id, "name": ev.name,
                           "label": TOOL_LABELS.get(ev.name, ev.name), "detail": _summarize_input(ev.name, ev.input or {})}
                    if getattr(ev, "evaluated_permission", None) == "ask":
                        allow = ev.name in READ_ONLY_BUILTINS
                        client.beta.sessions.events.send(session_id=session_id, events=[{
                            "type": "user.tool_confirmation", "tool_use_id": ev.id, "result": "allow" if allow else "deny",
                        }])
                elif t in ("agent.tool_result", "agent.mcp_tool_result"):
                    yield {"type": "tool_end", "id": ev.tool_use_id, "error": bool(getattr(ev, "is_error", False))}
                elif t == "session.error":
                    err = getattr(ev, "error", None)
                    yield {"type": "error", "message": getattr(err, "message", None) or str(err)}
                elif t == "session.status_idle":
                    if ev.stop_reason.type != "requires_action":
                        break
                elif t == "session.status_terminated":
                    yield {"type": "error", "message": "The session ended. Start a new chat."}
                    break
    except Exception as e:
        yield {"type": "error", "message": f"Stream error: {type(e).__name__}: {e}"}
    if final_texts:
        db.add_message(chat_id, "assistant", "\n\n".join(final_texts))
    yield {"type": "done"}


def _answer_tool(session_id: str, tool_use_id: str, name: str, args: dict[str, Any], user_id: str) -> None:
    text, is_error = tool_pkg.run(name, args, user_id)
    try:
        _client().beta.sessions.events.send(session_id=session_id, events=[{
            "type": "user.custom_tool_result", "custom_tool_use_id": tool_use_id,
            "content": [{"type": "text", "text": text}], "is_error": is_error,
        }])
    except Exception as e:  # pragma: no cover - surfaced in server logs
        print(f"[jaiden] failed to send tool result for {name}: {e}")


def interrupt(chat_id: str) -> bool:
    chat = db.get_chat(chat_id)
    if not chat or not chat.get("session_id"):
        return False
    _client().beta.sessions.events.send(session_id=chat["session_id"], events=[{"type": "user.interrupt"}])
    return True
