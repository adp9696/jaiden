"""Tool registry: each tool is a Python function plus the JSON schema Jaiden sees."""
from __future__ import annotations

import json
import logging
import math
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Callable

import numpy as np
import pandas as pd

from jaiden.data.cache import SourceError

log = logging.getLogger("jaiden.tools")


@dataclass
class Tool:
    name: str
    description: str
    input_schema: dict[str, Any]
    fn: Callable[..., Any]

    def definition(self) -> dict[str, Any]:
        return {"type": "custom", "name": self.name, "description": self.description, "input_schema": self.input_schema}


TOOLS: dict[str, Tool] = {}


def tool(name: str, description: str, properties: dict[str, Any], required: list[str] | None = None):
    schema = {"type": "object", "properties": properties, "required": required or [], "additionalProperties": False}

    def deco(fn: Callable[..., Any]) -> Callable[..., Any]:
        TOOLS[name] = Tool(name, description, schema, fn)
        return fn

    return deco


def _clean(o: Any) -> Any:
    if isinstance(o, dict):
        return {str(k): _clean(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [_clean(v) for v in o]
    if isinstance(o, (np.integer,)):
        return int(o)
    if isinstance(o, (np.floating, float)):
        f = float(o)
        return None if math.isnan(f) or math.isinf(f) else round(f, 4)
    if isinstance(o, (np.bool_,)):
        return bool(o)
    if isinstance(o, (pd.Timestamp, datetime, date)):
        return o.isoformat()
    if o is pd.NaT:
        return None
    return o


def validate(t: Tool, args: Any) -> dict[str, Any]:
    if not isinstance(args, dict):
        raise ValueError("tool input must be a JSON object")
    props = t.input_schema["properties"]
    unknown = set(args) - set(props)
    if unknown:
        raise ValueError(f"unknown argument(s): {sorted(unknown)}")
    missing = [r for r in t.input_schema["required"] if r not in args]
    if missing:
        raise ValueError(f"missing required argument(s): {missing}")
    for k, v in args.items():
        enum = props[k].get("enum")
        if enum and v not in enum:
            raise ValueError(f"{k} must be one of {enum}")
    return args


def run(name: str, args: Any, user_id: str = "default") -> tuple[str, bool]:
    """Execute a tool; returns (json_text, is_error)."""
    t = TOOLS.get(name)
    if not t:
        return json.dumps({"error": f"unknown tool {name}"}), True
    try:
        kwargs = validate(t, args or {})
        result = t.fn(user_id=user_id, **kwargs)
        result = _clean(result)
        if isinstance(result, dict):
            result.setdefault("as_of", datetime.now().astimezone().isoformat(timespec="seconds"))
        text = json.dumps(result, default=str)
        if len(text) > 20_000:
            text = text[:20_000] + '..."(truncated)"'
        return text, False
    except (SourceError, ValueError) as e:
        log.warning("tool %s failed (args=%s): %s", name, args, e)
        return json.dumps({"error": str(e), "tool": name}), True
    except Exception as e:  # unexpected bug (KeyError included): log the traceback, keep the session alive
        log.exception("tool %s crashed (args=%s)", name, args)
        return json.dumps({"error": f"{type(e).__name__}: {e}", "tool": name}), True


def definitions() -> list[dict[str, Any]]:
    return [t.definition() for t in TOOLS.values()]
