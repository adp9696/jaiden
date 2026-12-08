"""Jaiden's Managed Agents definition: model, system prompt, built-in and custom tools."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from jaiden import config
from jaiden import tools as tool_pkg

PROMPT_PATH = Path(__file__).with_name("prompt.md")


def system_prompt() -> str:
    return PROMPT_PATH.read_text()


def environment_config() -> dict[str, Any]:
    return {
        "type": "cloud",
        "networking": {
            "type": "limited",
            # pip/npm so Jaiden can install pandas etc. for ad-hoc analysis in its sandbox
            "allow_package_managers": True,
            # also governs web_search / web_fetch reach
            "allowed_hosts": config.WEB_HOSTS,
        },
    }


def fingerprint(definition: dict[str, Any]) -> str:
    """Short hash of what an agent version pins (model, prompt, tools); the display name is left out."""
    body = {k: v for k, v in definition.items() if k != "name"}
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()[:12]


def definitions() -> dict[str, dict[str, Any]]:
    """The agent per model key ("sonnet", "opus") as provision.py publishes them."""
    return {key: agent_definition(model, name=f"Jaiden ({key})") for key, model in config.MODELS.items()}


def agent_definition(model: str | None = None, name: str = "Jaiden") -> dict[str, Any]:
    return {
        "name": name,
        "description": "Sports betting research agent for NFL, NBA, MLB and NHL",
        "model": {"id": model or config.MODEL, "effort": "high"},
        "system": system_prompt(),
        "tools": [
            {
                "type": "agent_toolset_20260401",
                "default_config": {"enabled": True, "permission_policy": {"type": "auto"}},
                "configs": [
                    {"name": "web_search", "enabled": True, "allowed_domains": config.WEB_DOMAINS,
                     "user_location": {"type": "approximate", "country": "US"}},
                    {"name": "web_fetch", "enabled": True, "allowed_domains": config.WEB_DOMAINS,
                     "max_content_tokens": 30000},
                ],
            },
            *tool_pkg.definitions(),
        ],
    }
