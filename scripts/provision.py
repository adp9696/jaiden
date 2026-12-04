"""Create or update Jaiden's Managed Agents resources (idempotent).

    python scripts/provision.py            # create or update environment, agent and memory store
    python scripts/provision.py --print    # show the agent definition without calling the API

IDs are stored in .jaiden_ids.json and reused on later runs; re-run after changing the
system prompt or tools to publish a new agent version.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from jaiden import config  # noqa: E402
from jaiden.agent.definition import agent_definition, environment_config  # noqa: E402


def load_ids() -> dict:
    return json.loads(config.IDS_PATH.read_text()) if config.IDS_PATH.exists() else {}


def save_ids(ids: dict) -> None:
    config.IDS_PATH.write_text(json.dumps(ids, indent=2))


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--print", action="store_true", help="print the definition and exit")
    args = ap.parse_args()

    definition = agent_definition()
    if args.print:
        print(json.dumps({"environment": environment_config(), "agent": definition}, indent=2))
        return

    import anthropic

    client = anthropic.Anthropic()
    ids = load_ids()

    # Environment
    env_cfg = environment_config()
    if ids.get("environment_id"):
        client.beta.environments.update(ids["environment_id"], config=env_cfg)
        print(f"environment updated: {ids['environment_id']}")
    else:
        env = client.beta.environments.create(name="jaiden-env", config=env_cfg)
        ids["environment_id"] = env.id
        print(f"environment created: {env.id}")

    # Agent
    if ids.get("agent_id"):
        agent = client.beta.agents.update(ids["agent_id"], **definition)
        print(f"agent updated: {agent.id} (version {agent.version})")
    else:
        agent = client.beta.agents.create(**definition)
        print(f"agent created: {agent.id} (version {agent.version})")
    ids["agent_id"], ids["agent_version"] = agent.id, agent.version

    # Memory store for the default user (more are created on demand by the runner)
    stores = ids.setdefault("memory_stores", {})
    if "default" not in stores:
        store = client.beta.memory_stores.create(
            name="jaiden-memory-default",
            description="What Jaiden has learned about this bettor across conversations: betting style, preferences, "
                        "teams/markets they like or avoid, lessons from past bets, how they like answers formatted.",
        )
        stores["default"] = store.id
        print(f"memory store created: {store.id}")
    save_ids(ids)
    print(f"saved IDs to {config.IDS_PATH}")


if __name__ == "__main__":
    main()
