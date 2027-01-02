"""Runs one chat turn against Jaiden's Managed Agents session and yields UI events.

Flow per turn (stream-first): open the session's SSE stream with live message previews,
send the user message, then relay events. `agent.custom_tool_use` calls are executed
locally (tools/*) in a small thread pool and answered with `user.custom_tool_result`.
The turn ends when the session goes idle for any reason other than `requires_action`.

The SSE stream has no replay and can close while a slow tool runs. When it ends early, Jaiden reopens
it, reads the turn's events so far from the history endpoint, skips the ones already handled (by
event id) and carries on, so a long research step never loses the answer.
"""
from __future__ import annotations

import json
import logging
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from typing import Any, Iterator

from jaiden import config
from jaiden import tools as tool_pkg
from jaiden.store import db

READ_ONLY_BUILTINS = {"web_search", "web_fetch", "read", "glob", "grep"}
TOOL_LABELS = {
    "get_odds": "Pulling live odds", "line_movement": "Checking line movement", "find_edges": "Looking for +EV prices",
    "team_trends": "Checking past results", "scan_slate": "Looking for trends in the games",
    "player_prop_analysis": "Checking the player's past games", "matchup_report": "Comparing the two teams",
    "injuries": "Checking injuries", "weather": "Checking weather", "schedule": "Loading the schedule",
    "get_profile": "Reading your profile", "update_profile": "Saving your preferences",
    "bankroll_calc": "Sizing the bet", "log_bet": "Logging bet", "settle_bet": "Settling bet",
    "my_performance": "Reviewing your results", "odds_api_credits": "Checking API credits",
    "web_search": "Searching the web", "web_fetch": "Reading a page", "bash": "Running analysis",
}

_pool = ThreadPoolExecutor(max_workers=6)
log = logging.getLogger("jaiden.agent")
TURN_TIMEOUT = 15 * 60  # seconds a single question may take in total
MAX_RECONNECTS = 8


class NotProvisioned(RuntimeError):
    pass


def _ids() -> dict[str, Any]:
    if config.IDS_JSON:
        where, text = "the JAIDEN_IDS_JSON environment variable", config.IDS_JSON
    elif config.IDS_PATH.exists():
        where, text = str(config.IDS_PATH), config.IDS_PATH.read_text()
    else:
        raise NotProvisioned("Jaiden isn't provisioned yet: run `python scripts/provision.py` first.")
    try:
        return _with_updates(json.loads(text))
    except ValueError:  # the value itself stays out of the message
        raise NotProvisioned(f"Jaiden's setup is broken: {where} is not valid JSON. Replace the whole value with the "
                             "one line `scripts/provision.py` prints, with nothing before or after it.") from None


def _with_updates(ids: dict[str, Any]) -> dict[str, Any]:
    """Use the versions the admin page's Update button saved, where they are newer versions of the same agents."""
    saved = db.get_setting("agents") or {}
    agents = ids.get("agents") or ({"opus": {"id": ids["agent_id"], "version": ids.get("agent_version")}}
                                   if ids.get("agent_id") and saved else {})
    for key, new in saved.items():
        cur = agents.get(key) or {}
        if cur.get("id") == new["id"] and new["version"] > (cur.get("version") or 0):
            agents[key] = new
    return {**ids, "agents": agents} if agents else ids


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
            "reason": "Jaiden's instructions or tools changed and the live agents still use the old ones. Press Update "
                      "Jaiden on the admin page (or run `scripts/provision.py`)." if stale else None}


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
    extra: dict[str, Any] = {}
    cap = config.SESSION_BUDGET.get(key, 0)
    if cap > 0:  # the platform stops new work once a single chat has spent this much
        extra["budget"] = {"type": "limit", "max_list_cost": {"amount": str(int(cap * 100)), "currency": "USD"}}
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
        **extra,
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


def _turn_cost(client, session_id: str, chat_id: str) -> int | None:
    """Cents this turn cost: the session's cumulative list cost now, minus what we last recorded. None if unknown."""
    try:
        s = client.beta.sessions.retrieve(session_id)
        total = int(s.usage.list_cost.amount)
    except Exception as e:
        log.warning("could not read cost for session %s: %s", session_id, e)
        return None
    before = db.chat_cost_cents(chat_id)
    db.set_chat_cost_cents(chat_id, total)
    return max(0, total - before)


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
    seen: set[str] = set()
    state = {"done": False, "errored": False, "budget": False}

    def handle(ev: Any) -> list[dict[str, Any]]:
        """Translate one session event into UI events (and act on tool calls). Idempotent by event id."""
        t = ev.type
        eid = getattr(ev, "id", None)
        if t in ("session.status_idle", "session.status_terminated"):
            if t == "session.status_terminated":
                state["done"] = True
                if eid in seen:
                    return []
                seen.add(eid)
                return [{"type": "error", "message": "The session ended. Start a new chat."}]
            if ev.stop_reason.type != "requires_action":
                state["done"] = True
                if ev.stop_reason.type == "budget_reached":
                    state["budget"] = True
            return []
        if eid is not None and t not in ("event_start", "event_delta"):
            if eid in seen:
                return []
            seen.add(eid)
        if t == "event_start" and getattr(ev.event, "type", "") == "agent.message":
            return [{"type": "message_start", "id": ev.event.id}]
        if t == "event_delta":
            c = getattr(ev.delta, "content", None)
            if c is not None and getattr(c, "type", "") == "text":
                return [{"type": "delta", "id": ev.event_id, "text": c.text}]
            return []
        if t == "agent.message":
            body = "".join(b.text for b in ev.content if getattr(b, "type", "") == "text")
            final_texts.append(body)
            return [{"type": "message", "id": ev.id, "text": body}]
        if t == "agent.thinking":
            return [{"type": "thinking"}]
        if t == "agent.custom_tool_use":
            _pool.submit(_answer_tool, session_id, ev.id, ev.name, dict(ev.input), user_id)
            return [{"type": "tool_start", "id": ev.id, "name": ev.name,
                     "label": TOOL_LABELS.get(ev.name, ev.name), "detail": _summarize_input(ev.name, ev.input)}]
        if t == "user.custom_tool_result":
            return [{"type": "tool_end", "id": ev.custom_tool_use_id, "error": bool(getattr(ev, "is_error", False))}]
        if t in ("agent.tool_use", "agent.mcp_tool_use"):
            if getattr(ev, "evaluated_permission", None) == "ask":
                allow = ev.name in READ_ONLY_BUILTINS
                client.beta.sessions.events.send(session_id=session_id, events=[{
                    "type": "user.tool_confirmation", "tool_use_id": ev.id, "result": "allow" if allow else "deny",
                }])
            return [{"type": "tool_start", "id": ev.id, "name": ev.name,
                     "label": TOOL_LABELS.get(ev.name, ev.name), "detail": _summarize_input(ev.name, ev.input or {})}]
        if t in ("agent.tool_result", "agent.mcp_tool_result"):
            return [{"type": "tool_end", "id": ev.tool_use_id, "error": bool(getattr(ev, "is_error", False))}]
        if t == "session.error":
            err = getattr(ev, "error", None)
            state["errored"] = True
            return [{"type": "error", "message": getattr(err, "message", None) or str(err)}]
        return []

    turn_start = datetime.now(timezone.utc) - timedelta(seconds=5)
    deadline = time.monotonic() + TURN_TIMEOUT
    sent, reconnects = False, 0
    while not state["done"]:
        try:
            with client.beta.sessions.events.stream(session_id=session_id, event_deltas=["agent.message"]) as stream:
                if not sent:
                    client.beta.sessions.events.send(
                        session_id=session_id,
                        events=[{"type": "user.message", "content": [{"type": "text", "text": message}]}],
                    )
                    sent = True
                else:  # catch up on anything that happened while the stream was closed
                    for ev in client.beta.sessions.events.list(session_id=session_id, created_at_gte=turn_start,
                                                               order="asc"):
                        yield from handle(ev)
                        if state["done"]:
                            break
                if not state["done"]:
                    for ev in stream:
                        yield from handle(ev)
                        if state["done"]:
                            break
        except Exception as e:
            if not sent:
                yield {"type": "error", "message": f"Could not reach Jaiden: {type(e).__name__}: {e}"}
                break
            log.warning("session %s stream failed (%s: %s); reconnecting", session_id, type(e).__name__, e)
        if state["done"]:
            break
        reconnects += 1
        if reconnects > MAX_RECONNECTS or time.monotonic() > deadline:
            yield {"type": "error", "message": "Jaiden lost its connection before finishing. Ask again: the research "
                                               "it already did is cached, so it will be quicker."}
            break
        log.info("session %s stream closed mid-turn; reconnecting (%d)", session_id, reconnects)
        time.sleep(min(2 * reconnects, 10))
    cost = _turn_cost(client, session_id, chat_id)
    if cost is not None:
        yield {"type": "cost", "cents": cost}
    if state["budget"]:
        yield {"type": "error", "message": "This chat has used up its research allowance. Start a new chat to keep going."}
    elif not final_texts and state["done"] and not state["errored"]:
        yield {"type": "error", "message": "Jaiden finished without writing an answer. Try asking again."}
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


def delete_session(session_id: str) -> bool:
    """Delete the agent's own copy of a conversation."""
    try:
        _client().beta.sessions.delete(session_id)
        return True
    except Exception as e:
        log.warning("could not delete session %s: %s", session_id, e)
        return False


def interrupt(chat_id: str) -> bool:
    chat = db.get_chat(chat_id)
    if not chat or not chat.get("session_id"):
        return False
    _client().beta.sessions.events.send(session_id=chat["session_id"], events=[{"type": "user.interrupt"}])
    return True
