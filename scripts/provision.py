"""Create or update Jaiden's Managed Agents resources (idempotent).

    python scripts/provision.py            # create or update the environment and both agents
    python scripts/provision.py --print    # show the agent definition without calling the API

IDs are stored in .jaiden_ids.json and reused on later runs; re-run after changing the
system prompt or tools to publish new agent versions.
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

    definitions = {key: agent_definition(model, name=f"Jaiden ({key})") for key, model in config.MODELS.items()}
    if args.print:
        print(json.dumps({"environment": environment_config(), "agents": definitions}, indent=2))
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

    # One agent per model: Sonnet for Free and Pro, Opus for Sharp (and local mode by default).
    agents = ids.setdefault("agents", {})
    if ids.get("agent_id") and "opus" not in agents:  # upgrade an older single-agent IDs file
        agents["opus"] = {"id": ids["agent_id"], "version": ids.get("agent_version")}
    for key, definition in definitions.items():
        if agents.get(key, {}).get("id"):
            agent = client.beta.agents.update(agents[key]["id"], **definition)
            print(f"{key} agent updated: {agent.id} (version {agent.version})")
        else:
            agent = client.beta.agents.create(**definition)
            print(f"{key} agent created: {agent.id} (version {agent.version})")
        agents[key] = {"id": agent.id, "version": agent.version}
    ids.pop("agent_id", None)
    ids.pop("agent_version", None)
    save_ids(ids)
    print(f"saved IDs to {config.IDS_PATH}")
    # Memory stores are created per user on their first chat and stored in the database.
    hosted = {k: v for k, v in ids.items() if k != "memory_stores"}
    print("\nFor a hosted server, set this as the JAIDEN_IDS_JSON environment variable:")
    print(json.dumps(hosted, separators=(",", ":")))


if __name__ == "__main__":
    main()
