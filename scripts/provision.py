"""Create or update Jaiden's Managed Agents resources (idempotent).

    python scripts/provision.py            # create or update the environment and both agents
    python scripts/provision.py --print    # show the agent definition without calling the API

IDs are stored in .jaiden_ids.json and reused on later runs; re-run after changing the
system prompt or tools to publish new agent versions. On a hosted server, the Update Jaiden button
on the admin page does the same for agents that already exist.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from jaiden import config  # noqa: E402
from jaiden.agent.definition import definitions as agent_definitions, environment_config, fingerprint  # noqa: E402
from jaiden.agent.publish import publish  # noqa: E402


def load_ids() -> dict:
    return json.loads(config.IDS_PATH.read_text()) if config.IDS_PATH.exists() else {}


def save_ids(ids: dict) -> None:
    config.IDS_PATH.write_text(json.dumps(ids, indent=2))


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--print", action="store_true", help="print the definition and exit")
    args = ap.parse_args()

    definitions = agent_definitions()
    if args.print:
        print(json.dumps({"environment": environment_config(), "agents": definitions,
                          "fingerprints": {k: fingerprint(d) for k, d in definitions.items()}}, indent=2))
        return

    import anthropic

    client = anthropic.Anthropic()
    ids = load_ids()

    publish(client, ids, create=True, on_agent=save_ids, say=print)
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
