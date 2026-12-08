"""Jaiden web app: chat (SSE), profile, bet tracker, and a direct-tool Trend Lab."""
from __future__ import annotations

import json
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from jaiden import config, scheduler
from jaiden import tools as tool_pkg
from jaiden.agent import runner
from jaiden.analytics import odds_math as om
from jaiden.data import odds_api
from jaiden.store import db

logging.basicConfig(level=logging.INFO)
STATIC = Path(__file__).with_name("static")
USER = "default"
# Tools the browser may call directly (no LLM) - read-only research plus the user's own data.
DIRECT_TOOLS = {"team_trends", "scan_slate", "player_prop_analysis", "get_odds", "find_edges", "line_movement",
                "matchup_report", "injuries", "weather", "schedule", "bankroll_calc", "my_performance",
                "odds_api_credits"}


@asynccontextmanager
async def lifespan(app: FastAPI):
    sched = scheduler.start()
    yield
    if sched:
        sched.shutdown(wait=False)


app = FastAPI(title="Jaiden", lifespan=lifespan)


@app.middleware("http")
async def revalidate_pages(request: Request, call_next):
    """Make browsers check for a newer page and newer static files on every load, so updates show up right away."""
    response = await call_next(request)
    if request.url.path == "/" or request.url.path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-cache"
    return response
app.mount("/static", StaticFiles(directory=STATIC), name="static")


class ChatIn(BaseModel):
    message: str
    chat_id: str | None = None


class BetIn(BaseModel):
    sport: str
    event: str
    market: str
    selection: str
    odds: int
    stake: float
    line: float | None = None
    book: str | None = None
    event_id: str | None = None
    commence_time: str | None = None
    notes: str | None = None


class SettleIn(BaseModel):
    result: str
    closing_odds: int | None = None
    closing_line: float | None = None


@app.get("/")
def index() -> FileResponse:
    return FileResponse(STATIC / "index.html")


@app.get("/api/status")
def status() -> dict[str, Any]:
    provisioned = config.IDS_PATH.exists()
    return {
        "provisioned": provisioned,
        "model": config.MODEL,
        "odds_api_key": bool(config.ODDS_API_KEY),
        "odds_credits": odds_api.credits(),
        "snapshots": bool(config.SNAPSHOTS_ENABLED and config.ODDS_API_KEY),
        "tools": sorted(tool_pkg.TOOLS),
    }


@app.post("/api/chat")
def chat(body: ChatIn) -> StreamingResponse:
    if not body.message.strip():
        raise HTTPException(400, "empty message")

    def gen():
        for ev in runner.run_turn(body.chat_id, body.message.strip(), USER):
            yield f"data: {json.dumps(ev)}\n\n"

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.post("/api/chats/{chat_id}/interrupt")
def interrupt(chat_id: str) -> dict[str, bool]:
    return {"ok": runner.interrupt(chat_id)}


@app.get("/api/chats")
def chats() -> list[dict[str, Any]]:
    return db.list_chats(USER)


@app.get("/api/chats/{chat_id}/messages")
def messages(chat_id: str) -> list[dict[str, Any]]:
    return db.get_messages(chat_id)


@app.get("/api/profile")
def get_profile() -> dict[str, Any]:
    return db.get_profile(USER)


@app.put("/api/profile")
def put_profile(changes: dict[str, Any]) -> dict[str, Any]:
    return db.update_profile(changes, USER)


@app.get("/api/bets")
def bets() -> list[dict[str, Any]]:
    return db.list_bets(USER)


@app.post("/api/bets")
def add_bet(bet: BetIn) -> dict[str, Any]:
    return {"id": db.add_bet(bet.model_dump(exclude_none=True), USER)}


@app.post("/api/bets/{bet_id}/settle")
def settle(bet_id: int, body: SettleIn) -> dict[str, Any]:
    text, err = tool_pkg.run("settle_bet", {"bet_id": bet_id, **body.model_dump(exclude_none=True)}, USER)
    if err:
        raise HTTPException(400, json.loads(text)["error"])
    return json.loads(text)


@app.delete("/api/bets/{bet_id}")
def delete_bet(bet_id: int) -> dict[str, bool]:
    return {"deleted": db.delete_bet(bet_id, USER)}


@app.get("/api/performance")
def performance() -> dict[str, Any]:
    text, _ = tool_pkg.run("my_performance", {}, USER)
    return json.loads(text)


@app.post("/api/tools/{name}")
def call_tool(name: str, args: dict[str, Any]) -> dict[str, Any]:
    if name not in DIRECT_TOOLS:
        raise HTTPException(404, "tool not available directly")
    text, err = tool_pkg.run(name, args, USER)
    data = json.loads(text)
    if err:
        raise HTTPException(400, data.get("error", "tool failed"))
    return data


@app.get("/api/odds/convert")
def convert(odds: int) -> dict[str, Any]:
    return {"decimal": om.american_to_decimal(odds), "implied_prob": om.implied_prob(odds)}
