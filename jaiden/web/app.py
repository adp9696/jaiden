"""Jaiden web app: chat (SSE), profile, bet tracker; in saas mode also accounts, plans, billing and admin.

Local mode (the default) is the single-user app for your own PC: no sign-in, everything belongs to "default".
Saas mode (JAIDEN_MODE=saas) adds sign-up/login, per-plan question caps and Stripe subscriptions.
"""
from __future__ import annotations

import json
import logging
import queue
import threading
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from jaiden import auth, billing, config, plans, scheduler, social, tracker
from jaiden import tools as tool_pkg
from jaiden.agent import publish, runner
from jaiden.analytics import odds_math as om
from jaiden.data import odds_api
from jaiden.models import engine, ratings
from jaiden.store import db

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("jaiden.web")
STATIC = Path(__file__).with_name("static")
LOCAL_USER: dict[str, Any] = {"id": "default", "email": "", "is_admin": 1, "plan": "local"}
# Tools the browser may call directly (no LLM) - read-only research plus the user's own data.
DIRECT_TOOLS = {"team_trends", "scan_slate", "player_prop_analysis", "get_odds", "find_edges", "line_movement",
                "matchup_report", "injuries", "weather", "schedule", "bankroll_calc", "my_performance",
                "odds_api_credits"}
# With paying customers, direct calls stay cheap: no odds-credit or heavy research tools outside a counted question.
SAAS_DIRECT_TOOLS = {"schedule", "bankroll_calc", "my_performance"}
KEEPALIVE_SECONDS = 15
PUBLIC_PAGES = {"/track-record": "track-record.html", "/terms": "terms.html", "/privacy": "privacy.html", "/responsible-gambling": "responsible-gambling.html"}


@asynccontextmanager
async def lifespan(app: FastAPI):
    try:
        log.info("cache cleanup: %s", db.prune_cache())
    except Exception as e:  # never block startup on cleanup
        log.warning("cache cleanup failed: %s", e)
    sched = scheduler.start()
    try:
        status = runner.agent_status()
        if status["stale"]:
            log.warning("agents out of date: %s", status["reason"])
    except Exception as e:  # never block startup on this check
        log.warning("could not check agent versions: %s", e)
    yield
    if sched:
        sched.shutdown(wait=False)


app = FastAPI(title="Jaiden", lifespan=lifespan)


@app.middleware("http")
async def guard_and_revalidate(request: Request, call_next):
    """CSRF origin check for the API in saas mode, and no-cache on pages so updates show up right away."""
    path = request.url.path
    if config.SAAS and path.startswith("/api/") and path != "/api/stripe/webhook":
        try:
            auth.check_origin(request)
        except HTTPException as e:
            return JSONResponse({"detail": e.detail}, status_code=e.status_code)
    response = await call_next(request)
    if not path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-cache"
    return response
app.mount("/static", StaticFiles(directory=STATIC), name="static")


def current_user(request: Request) -> dict[str, Any]:
    if not config.SAAS:
        return LOCAL_USER
    user = auth.user_from_request(request)
    if not user:
        raise HTTPException(401, "Please log in.")
    return user


def admin_user(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    if not user.get("is_admin"):
        raise HTTPException(403, "Admins only.")
    return user


def _can_model(user: dict[str, Any]) -> bool:
    return config.MODELS_ENABLED and (config.MODELS_OPEN or bool(user.get("is_admin")))


def model_user(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    if not _can_model(user):
        raise HTTPException(404, "Not found")
    return user


def _own_chat(chat_id: str, user: dict[str, Any]) -> dict[str, Any]:
    chat = db.get_chat(chat_id)
    if not chat or chat["user_id"] != user["id"]:
        raise HTTPException(404, "Chat not found.")
    return chat


# ------------------------------------------------------------------ request bodies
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
    home: str | None = None
    away: str | None = None
    player: str | None = None
    stat: str | None = None


class SettleIn(BaseModel):
    result: str
    closing_odds: int | None = None
    closing_line: float | None = None


class SignupIn(BaseModel):
    email: str
    password: str
    age_ok: bool = False


class LoginIn(BaseModel):
    email: str
    password: str


class WaitlistIn(BaseModel):
    email: str
    website: str = ""   # honeypot: real visitors never fill this in


class ForgotIn(BaseModel):
    email: str


class ResetIn(BaseModel):
    token: str
    password: str


class ModelTestIn(BaseModel):
    sport: str
    weights: dict[str, int]


class ModelIn(ModelTestIn):
    name: str


class CheckoutIn(BaseModel):
    plan: str
    interval: str = "month"


# ------------------------------------------------------------------ pages
BETA_PILL = '<span class="beta-pill" title="Jaiden is in beta">Beta</span>'


def _page(name: str) -> Response:
    """Serve a static page; while in beta, pages with a <!--beta--> marker get the Beta pill."""
    if config.SAAS and name.endswith(".html"):
        html = (STATIC / name).read_text(encoding="utf-8")
        if "<!--beta-->" in html:
            return HTMLResponse(html.replace("<!--beta-->", BETA_PILL if config.BETA else ""))
    return FileResponse(STATIC / name)


@app.get("/")
def index() -> FileResponse:
    return _page("landing.html" if config.SAAS else "index.html")


@app.get("/app", response_model=None)
def app_page(request: Request) -> Response:
    if config.SAAS and not auth.user_from_request(request):
        return RedirectResponse("/login", status_code=303)
    return _page("index.html")


@app.get("/login", response_model=None)
def login_page() -> Response:
    if not config.SAAS:
        return RedirectResponse("/", status_code=303)
    return _page("login.html")


@app.get("/admin", response_model=None)
def admin_page(request: Request) -> Response:
    user = auth.user_from_request(request) if config.SAAS else LOCAL_USER
    if not user:
        return RedirectResponse("/login", status_code=303)
    if not user.get("is_admin"):
        raise HTTPException(404, "Not found")
    return _page("admin.html")


for _route, _file in PUBLIC_PAGES.items():
    app.add_api_route(_route, (lambda f=_file: _page(f)), methods=["GET"], include_in_schema=False)


# ------------------------------------------------------------------ accounts
def _me(user: dict[str, Any]) -> dict[str, Any]:
    if not config.SAAS:
        return {"mode": "local", "user": None, "usage": None, "plans": [], "billing": False, "models": config.MODELS_ENABLED}
    return {"mode": "saas", "user": auth.public_user(user), "usage": plans.usage(user), "plans": plans.public_plans(),
            "billing": bool(config.STRIPE_SECRET_KEY) and not config.BETA, "beta": config.BETA,
            "models": _can_model(user)}


@app.post("/api/auth/signup")
def signup(body: SignupIn, request: Request, response: Response) -> dict[str, Any]:
    _saas_only()
    return _me(auth.signup(request, response, body.email, body.password, body.age_ok))


@app.post("/api/auth/login")
def login(body: LoginIn, request: Request, response: Response) -> dict[str, Any]:
    _saas_only()
    return _me(auth.login(request, response, body.email, body.password))


@app.post("/api/auth/logout")
def logout(request: Request, response: Response) -> dict[str, bool]:
    auth.end_session(request, response)
    return {"ok": True}


@app.post("/api/auth/forgot")
def forgot(body: ForgotIn, request: Request) -> dict[str, bool]:
    _saas_only()
    auth.request_reset(request, body.email)
    return {"ok": True}


@app.post("/api/auth/reset")
def reset(body: ResetIn, response: Response) -> dict[str, Any]:
    _saas_only()
    return _me(auth.reset_password(response, body.token, body.password))


@app.get("/api/me")
def me(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    return _me(user)


@app.get("/api/options")
def options() -> dict[str, Any]:
    """The choices behind every dropdown in the profile and bet forms (public: the track record page uses the books)."""
    from jaiden import books
    from jaiden.data import teams
    return {"books": books.BOOKS, "sports": list(config.SPORTS), "focus": list(db.FOCUS_OPTIONS),
            "teams": {s: [{"code": c, "name": v[0]} for c, v in sorted(t.items(), key=lambda kv: kv[1][0])]
                      for s, t in teams.TEAMS.items()}}


@app.get("/api/plans")
def plan_list() -> list[dict[str, Any]]:
    return plans.public_plans()


def _saas_only() -> None:
    if not config.SAAS:
        raise HTTPException(404, "Accounts are only used when JAIDEN_MODE=saas.")


# ------------------------------------------------------------------ waitlist
@app.post("/api/waitlist")
def join_waitlist(body: WaitlistIn, request: Request) -> dict[str, bool]:
    """Voluntary email list for people who may buy a plan once paid plans open."""
    _saas_only()
    auth._limit(auth.waitlist_limiter, auth.client_ip(request))
    email = auth.normalize_email(body.email)
    if body.website:          # a bot filled the hidden field: pretend it worked
        return {"ok": True}
    if len(email) > 254 or not auth.EMAIL_RE.match(email):
        raise HTTPException(400, "Enter a valid email address.")
    if email.rsplit("@", 1)[-1] in auth.DISPOSABLE_DOMAINS:
        raise HTTPException(400, "Please use a permanent email address.")
    db.add_waitlist(email)    # a repeat signup is fine and looks the same
    return {"ok": True}


# ------------------------------------------------------------------ billing
@app.post("/api/billing/checkout")
def checkout(body: CheckoutIn, user: dict[str, Any] = Depends(current_user)) -> dict[str, str]:
    _saas_only()
    if config.BETA:
        raise HTTPException(403, "Jaiden is in beta and paid plans aren't open yet. Free accounts work now.")
    return {"url": billing.checkout_url(user, body.plan, body.interval)}


@app.post("/api/billing/portal")
def portal(user: dict[str, Any] = Depends(current_user)) -> dict[str, str]:
    _saas_only()
    return {"url": billing.portal_url(user)}


@app.post("/api/stripe/webhook")
async def stripe_webhook(request: Request) -> dict[str, Any]:
    return billing.handle_webhook(await request.body(), request.headers.get("stripe-signature"))


# ------------------------------------------------------------------ status
@app.get("/api/status")
def status(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    out: dict[str, Any] = {
        "provisioned": bool(config.IDS_JSON) or config.IDS_PATH.exists(),
        "odds_api_key": bool(config.ODDS_API_KEY),
        "snapshots": bool(config.SNAPSHOTS_ENABLED and config.ODDS_API_KEY),
    }
    if user.get("is_admin"):  # operator details stay out of customers' browsers
        out.update(odds_credits=odds_api.credits(), tools=sorted(tool_pkg.TOOLS))
    return out


# ------------------------------------------------------------------ chat
_turns: set[str] = set()
_turns_lock = threading.Lock()


def _claim_turn(user_id: str) -> bool:
    with _turns_lock:
        if user_id in _turns:
            return False
        _turns.add(user_id)
        return True


def _release_turn(user_id: str) -> None:
    with _turns_lock:
        _turns.discard(user_id)


@app.post("/api/chat", response_model=None)
def chat(body: ChatIn, user: dict[str, Any] = Depends(current_user)) -> Response:
    text = body.message.strip()
    if not text:
        raise HTTPException(400, "empty message")
    if len(text) > 4000:
        raise HTTPException(400, "That message is too long. Keep it under 4,000 characters.")
    chat_id = body.chat_id
    existing = db.get_chat(chat_id) if chat_id else None
    if existing and existing["user_id"] != user["id"]:
        raise HTTPException(404, "Chat not found.")
    plan_key, agent_key = "local", config.LOCAL_AGENT
    if config.SAAS:
        try:
            plan = plans.check_can_ask(user)
        except plans.LimitReached as e:
            return JSONResponse({"detail": str(e), "limit": True, "plan": e.plan}, status_code=402)
        plan_key = plan.key
        agent_key = (existing or {}).get("agent") or plan.agent  # a chat keeps the model it started on
        if agent_key == "opus" and plan.agent != "opus":
            raise HTTPException(409, "This chat started on a retired plan. Start a new chat to keep going.")
    if not _claim_turn(user["id"]):
        raise HTTPException(429, "Jaiden is still working on your last question.")

    events: queue.Queue = queue.Queue()

    def work():
        # Runs to the end even if the browser goes away, so the answer is still saved to the chat.
        current, counted, usage_id = chat_id, False, None
        try:
            for ev in runner.run_turn(chat_id, text, user["id"], agent_key):
                if ev["type"] == "chat":
                    current = ev["chat_id"]
                elif not counted and ev["type"] in ("message_start", "delta", "message", "tool_start", "thinking"):
                    # Count the question once the agent is actually working, so a failed start costs nothing.
                    usage_id = db.record_question(user["id"], current, plan_key, agent_key)
                    counted = True
                elif ev["type"] == "cost":
                    if usage_id is not None:
                        db.set_question_cost(usage_id, ev["cents"])
                    continue
                events.put(ev)
        except Exception as e:  # pragma: no cover - logged and shown
            log.exception("chat turn failed")
            events.put({"type": "error", "message": f"{type(e).__name__}: {e}"})
        finally:
            _release_turn(user["id"])
            events.put(None)

    threading.Thread(target=work, daemon=True).start()

    def gen():
        while True:
            try:
                ev = events.get(timeout=KEEPALIVE_SECONDS)
            except queue.Empty:
                yield ": keepalive\n\n"  # keeps proxies from closing a quiet connection during slow research
                continue
            if ev is None:
                return
            yield f"data: {json.dumps(ev)}\n\n"

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.post("/api/chats/{chat_id}/interrupt")
def interrupt(chat_id: str, user: dict[str, Any] = Depends(current_user)) -> dict[str, bool]:
    _own_chat(chat_id, user)
    return {"ok": runner.interrupt(chat_id)}


@app.get("/api/chats")
def chats(user: dict[str, Any] = Depends(current_user)) -> list[dict[str, Any]]:
    return [{k: c[k] for k in ("chat_id", "title", "created_at")} for c in db.list_chats(user["id"])]


@app.delete("/api/chats/{chat_id}")
def delete_chat(chat_id: str, user: dict[str, Any] = Depends(current_user)) -> dict[str, bool]:
    chat = _own_chat(chat_id, user)
    if not _claim_turn(user["id"]):      # an answer being written would be saved to a chat that is gone
        raise HTTPException(409, "Jaiden is still answering. Delete the chat when it's done.")
    try:
        db.delete_chat(chat_id)
    finally:
        _release_turn(user["id"])
    if chat.get("session_id"):
        threading.Thread(target=runner.delete_session, args=(chat["session_id"],), daemon=True).start()
    return {"deleted": True}


@app.get("/api/chats/{chat_id}/messages")
def messages(chat_id: str, user: dict[str, Any] = Depends(current_user)) -> list[dict[str, Any]]:
    _own_chat(chat_id, user)
    return db.get_messages(chat_id)


# ------------------------------------------------------------------ profile + bets
@app.get("/api/profile")
def get_profile(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    return db.get_profile(user["id"])


@app.put("/api/profile")
def put_profile(changes: dict[str, Any], user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    return db.update_profile(changes, user["id"])


@app.get("/api/bets")
def bets(user: dict[str, Any] = Depends(current_user)) -> list[dict[str, Any]]:
    return db.list_bets(user["id"])


def _check_bet(b: dict[str, Any]) -> None:
    """Reject bets that could never be graded. Older free-text bets (no game attached) are still accepted."""
    if b["stake"] <= 0 or b["stake"] > 1_000_000:
        raise HTTPException(400, "stake must be more than 0")
    if -100 < b["odds"] < 100:
        raise HTTPException(400, "odds must be American odds like -110 or +150")
    if not (b.get("home") and b.get("away")):
        return
    if b["sport"] not in config.SPORTS:
        raise HTTPException(400, "unknown league")
    m, sel = b["market"], b["selection"]
    if m not in ("h2h", "spreads", "totals", "prop"):
        raise HTTPException(400, "market must be moneyline, spread, total or prop")
    if m in ("h2h", "spreads") and sel not in (b["home"], b["away"]):
        raise HTTPException(400, "pick one of the two teams")
    if m in ("totals", "prop") and sel not in ("Over", "Under"):
        raise HTTPException(400, "pick Over or Under")
    if m != "h2h" and b.get("line") is None:
        raise HTTPException(400, "a line is required for this bet")
    if m == "prop" and not (b.get("player") and b.get("stat") in config.TRACKER_PROPS.get(b["sport"], [])):
        raise HTTPException(400, "choose a player and a stat for a prop")
    if not b.get("commence_time"):
        raise HTTPException(400, "pick the game from the list")


@app.get("/api/games")
def games(sport: str, user: dict[str, Any] = Depends(current_user)) -> list[dict[str, Any]]:
    """Games a user can bet on (today and tomorrow, Eastern), from ESPN's schedule."""
    if sport not in config.SPORTS:
        raise HTTPException(400, "unknown league")
    from jaiden.data import espn, cache
    today = datetime.now(tracker.ET).date()
    seen: dict[str, dict[str, Any]] = {}
    for d in (today, today + timedelta(days=1)):
        try:
            for g in espn.scoreboard(sport, d):
                if not g.get("completed") and g.get("espn_id") not in seen:
                    seen[g["espn_id"]] = g
        except cache.SourceError:
            continue
    out = [{"id": g["espn_id"], "home": g["home"], "away": g["away"], "home_name": g.get("home_name"),
            "away_name": g.get("away_name"), "start": g["date"]} for g in seen.values()]
    return sorted(out, key=lambda g: g["start"] or "")


@app.post("/api/bets")
def add_bet(bet: BetIn, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    data = bet.model_dump(exclude_none=True)
    _check_bet(data)
    if data.get("home") and not data.get("event_id"):
        eid = tracker.resolve_event_id(data["sport"], data["home"], data["away"], data.get("commence_time"))
        if eid:
            data["event_id"] = eid
    return {"id": db.add_bet(data, user["id"]), "auto": bool(data.get("home"))}


@app.post("/api/bets/{bet_id}/settle")
def settle(bet_id: int, body: SettleIn, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    text, err = tool_pkg.run("settle_bet", {"bet_id": bet_id, **body.model_dump(exclude_none=True)}, user["id"])
    if err:
        raise HTTPException(400, json.loads(text)["error"])
    return json.loads(text)


@app.delete("/api/bets/{bet_id}")
def delete_bet(bet_id: int, user: dict[str, Any] = Depends(current_user)) -> dict[str, bool]:
    return {"deleted": db.delete_bet(bet_id, user["id"])}


@app.get("/api/performance")
def performance(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    text, _ = tool_pkg.run("my_performance", {}, user["id"])
    return json.loads(text)


@app.post("/api/tools/{name}")
def call_tool(name: str, args: dict[str, Any], user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    allowed = SAAS_DIRECT_TOOLS if config.SAAS and not user.get("is_admin") else DIRECT_TOOLS
    if name not in allowed:
        raise HTTPException(404, "tool not available directly")
    text, err = tool_pkg.run(name, args, user["id"])
    data = json.loads(text)
    if err:
        raise HTTPException(400, data.get("error", "tool failed"))
    return data


@app.get("/api/odds/convert")
def convert(odds: int) -> dict[str, Any]:
    return {"decimal": om.american_to_decimal(odds), "implied_prob": om.implied_prob(odds)}


# ------------------------------------------------------------------ betting models
def _clean_model(body: ModelIn) -> tuple[str, dict[str, int]]:
    name = " ".join(body.name.split())
    if not 3 <= len(name) <= 30:
        raise HTTPException(400, "Give your model a name of 3 to 30 characters.")
    if not name.isprintable():
        raise HTTPException(400, "That name has characters that can't be shown.")
    try:
        weights = engine.clean_weights(body.sport, body.weights)
    except ValueError as e:
        raise HTTPException(400, str(e))
    if not engine.coverage(body.sport)["open"]:
        raise HTTPException(400, f"{body.sport.upper()} models aren't open yet.")
    return name, weights


def _own_model(model_id: int, user: dict[str, Any]) -> dict[str, Any]:
    m = db.get_model(model_id)
    if not m or m["user_id"] != user["id"]:
        raise HTTPException(404, "Model not found.")
    return m


def _show_model(m: dict[str, Any]) -> dict[str, Any]:
    return {k: m[k] for k in ("id", "version", "name", "sport", "weights", "status", "created_at")}


@app.get("/api/models")
def models_page(user: dict[str, Any] = Depends(model_user)) -> dict[str, Any]:
    """What the builder needs: each league's sliders and whether it is open, plus the user's own models."""
    leagues = []
    for s in ("nfl", "nba", "mlb", "nhl"):
        cov = engine.coverage(s)
        error = None if cov["ready"] else scheduler.ratings_error(s)
        leagues.append({"sport": s, "open": cov["open"], "thin": cov["thin"], "seasons": cov["seasons"], "needs": cov["needs"],
                        "state": "ready" if cov["ready"] else "failed" if error else "setup",
                        "error": error if user.get("is_admin") else None,
                        "market": "moneyline" if s in config.ML_SPORTS else "spread",
                        "factors": [{"key": f.key, "label": f.label, "about": f.about} for f in ratings.FACTORS[s]]})
    return {"leagues": leagues, "models": [_show_model(m) for m in db.list_models(user["id"])],
            "limit": plans.model_limit(user)}


@app.post("/api/models/test")
def models_test(body: ModelTestIn, _: dict[str, Any] = Depends(model_user)) -> dict[str, Any]:
    try:
        return engine.backtest(body.sport, body.weights)
    except ValueError as e:
        raise HTTPException(400, str(e))
    except LookupError as e:
        raise HTTPException(503, str(e))


@app.post("/api/models")
def models_save(body: ModelIn, user: dict[str, Any] = Depends(model_user)) -> dict[str, Any]:
    name, weights = _clean_model(body)
    limit = plans.model_limit(user)
    m = db.add_model(user["id"], name, body.sport, weights, limit)
    if m is None:
        raise HTTPException(402, f"Your plan includes {limit} active model{'s' if limit != 1 else ''}. Delete one to save another.")
    return _show_model(m)


@app.put("/api/models/{model_id}")
def models_change(model_id: int, body: ModelIn, user: dict[str, Any] = Depends(model_user)) -> dict[str, Any]:
    old = _own_model(model_id, user)
    name, weights = _clean_model(body)
    if body.sport != old["sport"]:
        raise HTTPException(400, "A model can't change leagues. Save a new one instead.")
    m = db.change_model(model_id, name, weights)
    if m is None:
        raise HTTPException(409, "This version is no longer active.")
    return _show_model(m)


@app.delete("/api/models/{model_id}")
def models_delete(model_id: int, user: dict[str, Any] = Depends(model_user)) -> dict[str, bool]:
    _own_model(model_id, user)
    return {"ok": db.retire_model(model_id)}


@app.get("/api/admin/models")
def admin_models(_: dict[str, Any] = Depends(admin_user)) -> dict[str, Any]:
    """How much tested history each league has, and whether its builder is open."""
    return {s: {**engine.coverage(s), "last_error": scheduler.ratings_error(s)} for s in config.SPORTS}


@app.post("/api/admin/models/build")
def admin_models_build(_: dict[str, Any] = Depends(admin_user)) -> dict[str, str]:
    """Download missing team stats and rebuild every league's ratings now (free; takes several minutes)."""
    threading.Thread(target=scheduler.build_ratings, daemon=True).start()
    return {"started": "ratings"}


# ------------------------------------------------------------------ public track record
_track_cache: dict[str, Any] = {"at": 0.0, "data": None}


@app.get("/api/track-record")
def track_record() -> dict[str, Any]:
    """Public: the whole ledger's results (no login). Cached for a minute."""
    if time.time() - _track_cache["at"] > 60 or _track_cache["data"] is None:
        _track_cache.update(at=time.time(), data=tracker.summary())
    return _track_cache["data"]


@app.get("/api/track-record/picks.csv", response_model=None)
def track_record_csv() -> Response:
    return Response(tracker.export_csv(), media_type="text/csv",
                    headers={"Content-Disposition": 'attachment; filename="jaiden-track-record.csv"'})


@app.get("/api/admin/track/pending")
def admin_track_pending(_: dict[str, Any] = Depends(admin_user)) -> dict[str, Any]:
    """Picks still pending after their game should be over, each with what it is waiting for (changes nothing)."""
    rows = tracker.pending_report()
    return {"count": len(rows), "picks": rows}


@app.get("/api/admin/track/audit")
def admin_track_audit(_: dict[str, Any] = Depends(admin_user)) -> dict[str, Any]:
    """Re-check graded props against the current player lookup and list any whose result would differ (read-only)."""
    return tracker.audit_graded()


@app.get("/api/admin/track/voids")
def admin_track_voids(_: dict[str, Any] = Depends(admin_user)) -> dict[str, Any]:
    """Preview: picks voided only because results hadn't loaded, and how they would grade now (changes nothing)."""
    return tracker.regrade_voids()


@app.get("/api/admin/track/voters")
def admin_track_voters(_: dict[str, Any] = Depends(admin_user)) -> dict[str, Any]:
    """How accurate each reference book has been on graded picks, and results before/after the method change."""
    return tracker.voter_report()


@app.get("/api/admin/odds/coverage")
def admin_odds_coverage(sport: str, _: dict[str, Any] = Depends(admin_user)) -> dict[str, Any]:
    """Which books quote both sides of each prop in the next game (spends a few Odds API credits)."""
    from jaiden.data import cache
    if sport not in config.SPORTS:
        raise HTTPException(400, "unknown league")
    try:
        return tracker.coverage(sport)
    except cache.SourceError as e:
        raise HTTPException(502, str(e)[:300])


@app.post("/api/admin/track/run")
def admin_track_run(task: str = "generate", _: dict[str, Any] = Depends(admin_user)) -> dict[str, Any]:
    """Run a tracker job now: generate (make today's picks), close (capture closing lines) or grade."""
    fn = {"generate": tracker.generate, "close": tracker.capture_closing, "grade": tracker.grade_pending,
          "post": social.post_daily, "regrade": lambda: tracker.regrade_voids(apply=True)}.get(task)
    if fn is None:
        raise HTTPException(400, "task must be generate, close, grade, post or regrade")
    threading.Thread(target=lambda: fn(), daemon=True).start()
    _track_cache["at"] = 0.0
    return {"started": task}


@app.post("/api/admin/agents/update")
def admin_agents_update(_: dict[str, Any] = Depends(admin_user)) -> dict[str, Any]:
    """Publish the current instructions and tools to the live agents. New chats use them right away."""
    try:
        return publish.update_from_server()
    except publish.PublishError as e:
        raise HTTPException(502, str(e))


@app.get("/api/admin/x")
def admin_x(_: dict[str, Any] = Depends(admin_user)) -> dict[str, Any]:
    """Posting mode, whether the keys are set, today's thread state and the last drafted thread."""
    return social.status()


@app.post("/api/admin/x/check")
def admin_x_check(_: dict[str, Any] = Depends(admin_user)) -> dict[str, Any]:
    """Test the X tokens (refreshing them if needed). Posts nothing."""
    return social.check()


@app.post("/api/admin/x/draft")
def admin_x_draft(fresh: bool = False, _: dict[str, Any] = Depends(admin_user)) -> dict[str, Any]:
    """Draft the daily post without posting it (works in any mode). `fresh=1` writes it again."""
    return social.draft(datetime.now(timezone.utc), fresh)


# ------------------------------------------------------------------ admin
@app.get("/api/admin/waitlist.csv")
def admin_waitlist_csv(_: dict[str, Any] = Depends(admin_user)) -> Response:
    rows = db.list_waitlist()
    body = "email,joined\n" + "".join(f"{r['email']},{r['created_at']}\n" for r in rows)
    return Response(body, media_type="text/csv", headers={"Content-Disposition": "attachment; filename=waitlist.csv"})


@app.get("/api/admin/summary")
def admin_summary(_: dict[str, Any] = Depends(admin_user)) -> dict[str, Any]:
    now = datetime.now(timezone.utc)
    day = now.replace(hour=0, minute=0, second=0, microsecond=0).isoformat(timespec="seconds")
    month = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0).isoformat(timespec="seconds")
    subs = db.subscription_counts()
    paying = {p: subs.get((p, "active"), 0) for p in plans.PAID}
    trialing = {p: subs.get((p, "trialing"), 0) for p in plans.PAID}
    by_agent_month = db.questions_by_agent(month)
    costs = db.cost_report(month)
    spend, measured = {}, {}
    for a, n in by_agent_month.items():
        r = costs.get(a, {"measured": 0, "cents": 0})
        avg = (r["cents"] / 100 / r["measured"]) if r["measured"] else None
        measured[a] = {"questions": n, "measured": r["measured"], "avg_cost": None if avg is None else round(avg, 3),
                       "spend": round(r["cents"] / 100, 2)}
        # real average where we have one, otherwise the configured estimate
        spend[a] = round(n * (avg if avg is not None else config.EST_COST_PER_QUESTION.get(a, 0.35)), 2)
    yearly = db.yearly_paying()
    mrr = round(sum(plans.PLANS[p].price * n for p, n in paying.items())
                + sum((plans.PLANS[p].annual_price / 12 - plans.PLANS[p].price) * n for p, n in yearly.items()), 2)
    fees = round(mrr * 0.029 + 0.30 * sum(paying.values()), 2)
    users = []
    for u in db.list_users(50):
        full = db.get_user(u["id"]) or u
        use = plans.usage(full, now)
        users.append({**u, "effective_plan": use["plan"], "used": use["used"], "limit": use["limit"]})
    return {
        "plans": db.plan_counts(), "paying": paying, "trialing": trialing,
        "mrr": mrr, "stripe_fees_month": fees,
        "cost_measured": measured,
        "margin_month": round(mrr - fees - sum(spend.values()), 2),
        "questions": {"today": db.count_questions(None, day), "month": db.count_questions(None, month),
                      "last_7_days": db.count_questions(None, (now - timedelta(days=7)).isoformat(timespec="seconds")),
                      "month_by_model": by_agent_month},
        "est_ai_spend_month": spend, "est_ai_spend_month_total": round(sum(spend.values()), 2),
        "cost_per_question": config.EST_COST_PER_QUESTION,
        "daily_question_limit": config.DAILY_QUESTION_LIMIT,
        "odds_credits": odds_api.credits(),
        "agents": runner.agent_status(),
        "storage": db.storage_report(),
        "waitlist": db.waitlist_count(),
        "x": social.status(),
        "tracker": {**tracker.summary(recent=0)["overall"], "enabled": config.TRACKER_ENABLED,
                    "last_run": db.cache_get("tracker:last_run")},
        "users": users,
    }
