"""Publish the prompt and tools in the running code to Jaiden's Managed Agents.

`scripts/provision.py` uses this for the first setup and from a computer. The admin page's Update button uses
`update_from_server`, which only ever updates agents that already exist.
"""
from __future__ import annotations

import logging
import threading
from typing import Any, Callable

from jaiden.agent import runner
from jaiden.agent.definition import definitions, environment_config, fingerprint
from jaiden.store import db

log = logging.getLogger("jaiden.agent")
_lock = threading.Lock()


class PublishError(RuntimeError):
    """A failed update, in words that are safe to show on the admin page."""


def publish(client: Any, ids: dict[str, Any], *, create: bool, on_agent: Callable[[dict[str, Any]], None],
            say: Callable[[str], None] = lambda _: None) -> dict[str, Any]:
    """Update the environment and each agent, filling in `ids`. `on_agent(ids)` runs after each step so that a
    failure later on loses nothing. With create=False, anything missing from `ids` is left out, never created."""
    env_cfg = environment_config()
    if ids.get("environment_id"):
        client.beta.environments.update(ids["environment_id"], config=env_cfg)
        say(f"environment updated: {ids['environment_id']}")
    elif create:
        ids["environment_id"] = client.beta.environments.create(name="jaiden-env", config=env_cfg).id
        say(f"environment created: {ids['environment_id']}")
        on_agent(ids)

    agents = ids.setdefault("agents", {})
    if ids.get("agent_id") and "opus" not in agents:  # upgrade an older single-agent IDs file
        agents["opus"] = {"id": ids["agent_id"], "version": ids.get("agent_version")}
    for key, definition in definitions().items():
        old = agents.get(key, {})
        if old.get("id"):
            agent = client.beta.agents.update(old["id"], **definition)
            say(f"{key} agent updated: {agent.id} (version {old.get('version')} -> {agent.version})")
        elif create:
            agent = client.beta.agents.create(**definition)
            say(f"{key} agent created: {agent.id} (version {agent.version})")
        else:
            continue
        agents[key] = {"id": agent.id, "version": agent.version, "fingerprint": fingerprint(definition)}
        on_agent(ids)
    return ids


def update_from_server() -> dict[str, Any]:
    """Update the existing agents and remember the new versions on this server. Returns runner.agent_status()."""
    if not _lock.acquire(blocking=False):
        raise PublishError("An update is already running. Give it a minute.")
    try:
        try:
            ids = runner._ids()
        except runner.NotProvisioned as e:
            raise PublishError(str(e)) from None
        known = ids.get("agents") or {}
        if not ids.get("environment_id") or not (ids.get("agent_id") or any(a.get("id") for a in known.values())):
            raise PublishError("Jaiden's agent IDs are missing from JAIDEN_IDS_JSON in Render, so nothing was changed.")
        try:
            publish(runner._client(), ids, create=False, on_agent=lambda i: db.set_setting("agents", i["agents"]))
        except Exception as e:
            log.exception("agent update failed")
            code = getattr(e, "status_code", None)
            raise PublishError("Anthropic didn't accept the update (" + type(e).__name__ + (f", {code}" if code else "")
                               + "). Jaiden still works. Try again in a minute.") from None
        return runner.agent_status()
    finally:
        _lock.release()
