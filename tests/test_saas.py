"""Hosted (saas) mode: accounts, privacy between users, plan caps, Stripe webhooks, agent per plan."""
import hashlib
import hmac
import json
import time
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from jaiden import auth, config, plans
from jaiden.agent import runner
from jaiden.store import db
from jaiden.web import app as web

PW = "correct horse battery"
WHSEC = "whsec_test_secret"


@pytest.fixture(autouse=True)
def saas(monkeypatch):
    monkeypatch.setattr(config, "SAAS", True)
    monkeypatch.setattr(config, "BETA", False)
    monkeypatch.setattr(config, "APP_URL", "http://testserver")
    monkeypatch.setattr(config, "ADMIN_EMAILS", {"boss@example.com"})
    monkeypatch.setattr(config, "STRIPE_WEBHOOK_SECRET", WHSEC)
    monkeypatch.setattr(config, "DAILY_QUESTION_LIMIT", 0)
    for lim in (auth.login_limiter, auth.signup_limiter, auth.reset_limiter, auth.waitlist_limiter):
        lim.reset()
    web._turns.clear()
    yield


@pytest.fixture
def fake_turns(monkeypatch):
    """Replace the agent with a canned turn; records which agent each turn asked for."""
    calls = []

    def run_turn(chat_id, text, user_id="default", agent_key=None):
        chat_id = chat_id or f"c{len(calls)}"
        calls.append({"chat_id": chat_id, "user": user_id, "agent": agent_key})
        if not db.get_chat(chat_id):
            db.create_chat(chat_id, user_id, text, agent=agent_key)
        db.add_message(chat_id, "user", text)
        yield {"type": "chat", "chat_id": chat_id}
        yield {"type": "message_start", "id": "m1"}
        yield {"type": "message", "id": "m1", "text": "Bottom line: pass."}
        db.add_message(chat_id, "assistant", "Bottom line: pass.")
        yield {"type": "done"}

    monkeypatch.setattr(runner, "run_turn", run_turn)
    return calls


def client() -> TestClient:
    return TestClient(web.app, headers={"Origin": "http://testserver"})


def signup(email="a@example.com", c=None) -> TestClient:
    c = c or client()
    r = c.post("/api/auth/signup", json={"email": email, "password": PW, "age_ok": True})
    assert r.status_code == 200, r.text
    return c


def ask(c, text="Bills -3?", chat_id=None):
    return c.post("/api/chat", json={"message": text, "chat_id": chat_id})


def set_plan(email, plan, status="active", days_left=20):
    u = db.get_user_by_email(email)
    now = datetime.now(timezone.utc)
    db.update_user(u["id"], plan=plan, subscription_status=status,
                   current_period_start=(now - timedelta(days=30 - days_left)).isoformat(timespec="seconds"),
                   current_period_end=(now + timedelta(days=days_left)).isoformat(timespec="seconds"))


# ------------------------------------------------------------------ accounts
def test_signup_login_logout_and_me():
    c = signup()
    me = c.get("/api/me").json()
    assert me["mode"] == "saas" and me["user"]["email"] == "a@example.com"
    assert me["usage"]["plan"] == "free" and me["usage"]["limit"] == 3
    assert c.post("/api/auth/logout").status_code == 200
    assert c.get("/api/me").status_code == 401
    bad = c.post("/api/auth/login", json={"email": "a@example.com", "password": "wrong password!!"})
    assert bad.status_code == 401
    ok = c.post("/api/auth/login", json={"email": "A@Example.com ", "password": PW})
    assert ok.status_code == 200 and c.get("/api/me").status_code == 200


def test_signup_rules():
    c = client()
    assert c.post("/api/auth/signup", json={"email": "x@example.com", "password": PW}).status_code == 400  # no 21+
    assert c.post("/api/auth/signup", json={"email": "x@example.com", "password": "short", "age_ok": True}).status_code == 400
    assert c.post("/api/auth/signup", json={"email": "nope", "password": PW, "age_ok": True}).status_code == 400
    signup("x@example.com")
    dup = client().post("/api/auth/signup", json={"email": "X@example.com", "password": PW, "age_ok": True})
    assert dup.status_code == 409


def test_passwords_and_session_tokens_are_not_stored_in_plain_text():
    c = signup()
    u = db.get_user_by_email("a@example.com")
    assert PW not in u["password_hash"] and u["password_hash"].startswith("$argon2id$")
    token = c.cookies.get(auth.COOKIE)
    assert token and db.get_auth_session(token) is None
    assert db.get_auth_session(hashlib.sha256(token.encode()).hexdigest())


def test_cross_site_requests_are_blocked():
    c = signup()
    evil = c.post("/api/profile", headers={"Origin": "https://evil.example"}, json={})
    assert evil.status_code in (403, 405)
    r = c.put("/api/profile", headers={"Origin": "https://evil.example"}, json={"bankroll": 1})
    assert r.status_code == 403
    assert c.put("/api/profile", json={"bankroll": 1}).status_code == 200


def test_login_rate_limit():
    signup()
    c = client()
    codes = [c.post("/api/auth/login", json={"email": "a@example.com", "password": "wrong password!!"}).status_code
             for _ in range(12)]
    assert codes[0] == 401 and codes[-1] == 429


def test_password_reset_flow(monkeypatch):
    sent = []
    monkeypatch.setattr(auth, "send_email", lambda to, subject, html, fallback_note="": sent.append(html) or True)
    old = signup()
    c = client()
    assert c.post("/api/auth/forgot", json={"email": "a@example.com"}).json() == {"ok": True}
    assert c.post("/api/auth/forgot", json={"email": "nobody@example.com"}).json() == {"ok": True}  # no leak
    assert len(sent) == 1
    token = sent[0].split("#reset=")[1].split('"')[0]
    assert c.post("/api/auth/reset", json={"token": token, "password": "a whole new password"}).status_code == 200
    assert c.get("/api/me").status_code == 200                       # signed in by the reset
    assert old.get("/api/me").status_code == 401                     # other sessions signed out
    assert c.post("/api/auth/reset", json={"token": token, "password": "again again again"}).status_code == 400
    assert client().post("/api/auth/login", json={"email": "a@example.com", "password": "a whole new password"}).status_code == 200


def test_admin_flag_from_env_and_admin_api():
    boss = signup("boss@example.com")
    pleb = signup("pleb@example.com")
    assert boss.get("/api/me").json()["user"]["is_admin"] is True
    assert pleb.get("/api/admin/summary").status_code == 403
    s = boss.get("/api/admin/summary").json()
    assert s["plans"]["free"] == 2 and s["mrr"] == 0
    assert pleb.get("/admin", follow_redirects=False).status_code == 404
    assert boss.get("/admin").status_code == 200


# ------------------------------------------------------------------ privacy between users
def test_users_cannot_see_each_others_data(fake_turns):
    a, b = signup("a@example.com"), signup("b@example.com")
    assert ask(a, "Secret question").status_code == 200
    chat_id = a.get("/api/chats").json()[0]["chat_id"]
    assert b.get("/api/chats").json() == []
    assert b.get(f"/api/chats/{chat_id}/messages").status_code == 404
    assert b.post(f"/api/chats/{chat_id}/interrupt").status_code == 404
    assert ask(b, "hijack", chat_id).status_code == 404
    assert a.get(f"/api/chats/{chat_id}/messages").json()[0]["content"] == "Secret question"

    a.put("/api/profile", json={"bankroll": 5000, "name": "Alice"})
    assert b.get("/api/profile").json().get("name") != "Alice"
    bet = {"sport": "nfl", "event": "KC @ BUF", "market": "spreads", "selection": "KC", "odds": -110, "stake": 50}
    bet_id = a.post("/api/bets", json=bet).json()["id"]
    assert b.get("/api/bets").json() == []
    assert b.delete(f"/api/bets/{bet_id}").json() == {"deleted": False}
    assert len(a.get("/api/bets").json()) == 1


def test_delete_chat(fake_turns, monkeypatch):
    gone = []
    monkeypatch.setattr(web.runner, "delete_session", gone.append)
    a, b = signup("a@example.com"), signup("b@example.com")
    ask(a, "First"), ask(a, "Second")
    second, first = (c["chat_id"] for c in sorted(a.get("/api/chats").json(), key=lambda c: c["title"], reverse=True))
    db.set_chat_session(first, "sess_1")
    used = a.get("/api/me").json()["usage"]["used"]
    assert b.delete(f"/api/chats/{first}").status_code == 404                    # someone else's
    uid = db.get_chat(first)["user_id"]
    assert web._claim_turn(uid)
    assert a.delete(f"/api/chats/{first}").status_code == 409                    # still answering
    web._release_turn(uid)
    assert a.delete(f"/api/chats/{first}").json() == {"deleted": True}
    assert [c["chat_id"] for c in a.get("/api/chats").json()] == [second]
    assert db.get_messages(first) == [] and db.get_messages(second)
    assert a.get("/api/me").json()["usage"]["used"] == used                      # questions aren't handed back
    for _ in range(50):
        if gone:
            break
        time.sleep(0.02)
    assert gone == ["sess_1"]
    assert a.delete(f"/api/chats/{first}").status_code == 404


def test_logged_out_requests_are_rejected():
    c = client()
    for path in ("/api/chats", "/api/profile", "/api/bets", "/api/me", "/api/status"):
        assert c.get(path).status_code == 401, path
    assert c.get("/app", follow_redirects=False).headers["location"] == "/login"
    assert c.get("/").status_code == 200 and b"Simple pricing" in c.get("/").content
    assert c.get("/api/plans").json()[1]["price"] == 59


def test_direct_tools_are_limited_for_customers():
    c = signup()
    assert c.post("/api/tools/get_odds", json={"sport": "nfl"}).status_code == 404
    assert c.post("/api/tools/find_edges", json={}).status_code == 404
    assert c.post("/api/tools/bankroll_calc", json={"odds": -110, "win_prob": 0.55}).status_code == 200


# ------------------------------------------------------------------ plans and caps
def test_free_plan_cap_and_upgrade_message(fake_turns):
    c = signup()
    for _ in range(3):
        assert ask(c).status_code == 200
    r = ask(c)
    assert r.status_code == 402
    body = r.json()
    assert body["limit"] is True and body["plan"] == "free" and "Upgrade to Pro" in body["detail"]
    assert c.get("/api/me").json()["usage"]["remaining"] == 0
    assert [x["agent"] for x in fake_turns] == ["sonnet"] * 3


def test_free_week_is_rolling():
    c = signup()
    u = db.get_user_by_email("a@example.com")
    old = (datetime.now(timezone.utc) - timedelta(days=8)).isoformat(timespec="seconds")
    with db.connect() as conn:
        for _ in range(3):
            conn.execute("INSERT INTO usage(user_id, chat_id, created_at, plan, agent) VALUES(?,?,?,?,?)",
                         (u["id"], "c", old, "free", "sonnet"))
    assert c.get("/api/me").json()["usage"]["used"] == 0


def test_agent_follows_plan(fake_turns):
    c = signup()
    set_plan("a@example.com", "pro")
    ask(c)
    set_plan("a@example.com", "pro", status="past_due")  # unpaid: treated as Free
    assert c.get("/api/me").json()["usage"]["plan"] == "free"
    assert [x["agent"] for x in fake_turns] == ["sonnet"]


def test_retired_sharp_plan_acts_as_pro():
    c = signup()
    set_plan("a@example.com", "sharp")
    me = c.get("/api/me").json()["usage"]
    assert me["plan"] == "pro" and me["limit"] == 120


def test_trial_is_capped_at_25_questions(fake_turns):
    c = signup()
    set_plan("a@example.com", "pro", status="trialing")
    u = db.get_user_by_email("a@example.com")
    assert c.get("/api/me").json()["usage"]["limit"] == 25
    with db.connect() as conn:
        for _ in range(25):
            conn.execute("INSERT INTO usage(user_id, chat_id, created_at, plan, agent) VALUES(?,?,?,?,?)",
                         (u["id"], "c", datetime.now(timezone.utc).isoformat(timespec="seconds"), "pro", "sonnet"))
    r = ask(c)
    assert r.status_code == 402 and "trial" in r.json()["detail"]
    set_plan("a@example.com", "pro", status="active")  # converted: the full allowance applies
    assert c.get("/api/me").json()["usage"]["limit"] == 120 and ask(c).status_code == 200


def test_disposable_email_is_rejected():
    c = client()
    r = c.post("/api/auth/signup", json={"email": "x@mailinator.com", "password": "correct horse 99", "age_ok": True})
    assert r.status_code == 400


def test_question_cost_is_recorded_and_reported(monkeypatch):
    c = signup()
    set_plan("a@example.com", "pro")

    def run_turn(chat_id, text, user_id="default", agent_key=None):
        chat_id = chat_id or "cc1"
        db.create_chat(chat_id, user_id, text, agent=agent_key)
        yield {"type": "chat", "chat_id": chat_id}
        yield {"type": "message", "id": "m", "text": "ok"}
        yield {"type": "cost", "cents": 21}
        yield {"type": "done"}

    monkeypatch.setattr(runner, "run_turn", run_turn)
    ask(c)
    rep = db.cost_report("2000-01-01T00:00:00")
    assert rep["sonnet"] == {"questions": 1, "measured": 1, "cents": 21}


def test_old_opus_chat_cannot_continue_on_pro(fake_turns):
    c = signup()
    set_plan("a@example.com", "pro")
    db.create_chat("old1", db.get_user_by_email("a@example.com")["id"], "legacy", agent="opus")
    assert ask(c, "more", "old1").status_code == 409
    assert ask(c, "new chat").status_code == 200


def test_paid_cap_uses_billing_period(fake_turns):
    c = signup()
    set_plan("a@example.com", "pro")
    u = db.get_user_by_email("a@example.com")
    with db.connect() as conn:
        for _ in range(120):
            conn.execute("INSERT INTO usage(user_id, chat_id, created_at, plan, agent) VALUES(?,?,?,?,?)",
                         (u["id"], "c", datetime.now(timezone.utc).isoformat(timespec="seconds"), "pro", "sonnet"))
    r = ask(c)
    assert r.status_code == 402 and "next billing period" in r.json()["detail"]
    # a new billing period starts the count again
    now = datetime.now(timezone.utc)
    db.update_user(u["id"], current_period_start=(now + timedelta(seconds=1)).isoformat(timespec="seconds"),
                   current_period_end=(now + timedelta(days=30)).isoformat(timespec="seconds"))
    assert plans.usage(db.get_user(u["id"]), now + timedelta(seconds=2))["used"] == 0


def test_daily_kill_switch(fake_turns, monkeypatch):
    monkeypatch.setattr(config, "DAILY_QUESTION_LIMIT", 1)
    a, b = signup("a@example.com"), signup("b@example.com")
    assert ask(a).status_code == 200
    r = ask(b)
    assert r.status_code == 402 and r.json()["plan"] == "service"


def test_one_turn_at_a_time(fake_turns):
    c = signup()
    uid = db.get_user_by_email("a@example.com")["id"]
    web._turns.add(uid)
    assert ask(c).status_code == 429
    web._turns.clear()
    assert ask(c).status_code == 200
    assert uid not in web._turns  # released after the stream ends


def test_failed_start_does_not_use_a_question(monkeypatch):
    def broken(chat_id, text, user_id="default", agent_key=None):
        yield {"type": "chat", "chat_id": "x"}
        yield {"type": "error", "message": "Could not start a Jaiden session"}

    monkeypatch.setattr(runner, "run_turn", broken)
    c = signup()
    ask(c)
    assert c.get("/api/me").json()["usage"]["used"] == 0


# ------------------------------------------------------------------ Stripe webhooks
def _signed(event: dict) -> tuple[bytes, str]:
    payload = json.dumps(event).encode()
    t = int(time.time())
    sig = hmac.new(WHSEC.encode(), f"{t}.".encode() + payload, hashlib.sha256).hexdigest()
    return payload, f"t={t},v1={sig}"


def _post_event(c, event):
    payload, sig = _signed(event)
    return c.post("/api/stripe/webhook", content=payload,
                  headers={"Stripe-Signature": sig, "Content-Type": "application/json", "Origin": ""})


def _sub_event(eid, etype, uid, status, price="price_pro", **extra):
    now = int(time.time())
    sub = {"id": "sub_1", "object": "subscription", "customer": "cus_1", "status": status,
           "metadata": {"user_id": uid, "plan": "pro"},
           "items": {"data": [{"price": {"id": price}, "current_period_start": now, "current_period_end": now + 30 * 86400}]},
           **extra}
    return {"id": eid, "type": etype, "data": {"object": sub}}


def test_webhook_subscription_lifecycle(monkeypatch):
    monkeypatch.setattr(config, "STRIPE_PRICES", {"pro": "price_pro", "pro_year": "price_pro_year"})
    c = signup()
    uid = db.get_user_by_email("a@example.com")["id"]
    w = TestClient(web.app)  # Stripe sends no Origin header

    r = _post_event(w, {"id": "evt_0", "type": "checkout.session.completed",
                        "data": {"object": {"client_reference_id": uid, "customer": "cus_1", "subscription": "sub_1"}}})
    assert r.status_code == 200 and db.get_user(uid)["stripe_customer_id"] == "cus_1"

    _post_event(w, _sub_event("evt_1", "customer.subscription.created", uid, "trialing", trial_end=int(time.time()) + 7 * 86400))
    u = db.get_user(uid)
    assert u["plan"] == "pro" and u["subscription_status"] == "trialing" and u["had_trial"]
    assert c.get("/api/me").json()["usage"]["limit"] == 25  # trial cap

    _post_event(w, _sub_event("evt_2", "customer.subscription.updated", uid, "active", price="price_pro_year"))
    u = db.get_user(uid)
    assert u["plan"] == "pro" and u["billing_interval"] == "year"

    _post_event(w, {"id": "evt_3", "type": "invoice.payment_failed", "data": {"object": {"customer": "cus_1"}}})
    assert plans.effective_plan(db.get_user(uid)).key == "free"

    _post_event(w, _sub_event("evt_4", "customer.subscription.deleted", uid, "canceled"))
    u = db.get_user(uid)
    assert u["plan"] == "free" and u["stripe_subscription_id"] is None and u["had_trial"]  # no second trial


def test_webhook_rejects_bad_signatures_and_ignores_duplicates():
    signup()
    uid = db.get_user_by_email("a@example.com")["id"]
    w = TestClient(web.app)
    ev = _sub_event("evt_9", "customer.subscription.updated", uid, "active")
    payload, sig = _signed(ev)
    bad = w.post("/api/stripe/webhook", content=payload, headers={"Stripe-Signature": sig.replace("v1=", "v1=00")})
    assert bad.status_code == 400
    assert _post_event(w, ev).json()["status"] == "updated"
    assert _post_event(w, ev).json()["status"] == "duplicate"


def test_checkout_gives_trial_once(monkeypatch):
    seen = []

    class FakeSessions:
        def create(self, params):
            seen.append(params)
            return type("S", (), {"url": "https://checkout.stripe.test/x"})()

    fake = type("C", (), {})()
    fake.v1 = type("V", (), {"checkout": type("K", (), {"sessions": FakeSessions()})()})()
    monkeypatch.setattr("jaiden.billing._client", lambda: fake)
    monkeypatch.setattr(config, "STRIPE_PRICES", {"pro": "price_pro", "pro_year": "price_pro_year"})
    c = signup()
    assert c.post("/api/billing/checkout", json={"plan": "pro"}).json()["url"].startswith("https://checkout.stripe.test")
    assert seen[0]["subscription_data"]["trial_period_days"] == 7
    assert seen[0]["customer_email"] == "a@example.com" and seen[0]["line_items"][0]["price"] == "price_pro"
    db.update_user(db.get_user_by_email("a@example.com")["id"], had_trial=1)
    c.post("/api/billing/checkout", json={"plan": "pro", "interval": "year"})
    assert "trial_period_days" not in seen[1]["subscription_data"]
    assert seen[1]["line_items"][0]["price"] == "price_pro_year" and seen[1]["subscription_data"]["metadata"]["interval"] == "year"
    assert c.post("/api/billing/checkout", json={"plan": "platinum"}).status_code == 400


# ------------------------------------------------------------------ agents and shared odds
def test_runner_picks_agent_and_keeps_memory_per_user(monkeypatch):
    from tests.test_runner import FakeClient

    ids = {"environment_id": "env_1", "agents": {"sonnet": {"id": "agent_s", "version": 2},
                                                  "opus": {"id": "agent_o", "version": 5}}}
    monkeypatch.setattr(config, "IDS_JSON", json.dumps(ids))
    fake = FakeClient([type("E", (), {"type": "session.status_idle", "stop_reason": type("R", (), {"type": "end_turn"})()})()])
    monkeypatch.setattr(runner, "_client", lambda: fake)
    list(runner.run_turn("chat_s", "hi", "u1", "sonnet"))
    list(runner.run_turn("chat_o", "hi", "u1", "opus"))
    assert fake.created[0]["agent"] == {"type": "agent", "id": "agent_s", "version": 2}
    assert fake.created[1]["agent"] == {"type": "agent", "id": "agent_o", "version": 5}
    assert db.get_chat("chat_s")["agent"] == "sonnet" and db.get_chat("chat_o")["agent"] == "opus"
    assert db.get_memory_store("u1") == "memstore_1"
    assert fake.created[0]["resources"][0]["memory_store_id"] == fake.created[1]["resources"][0]["memory_store_id"]


def test_everyone_shares_one_odds_request(monkeypatch):
    from jaiden.data import odds_api

    monkeypatch.setattr(config, "ODDS_BOOKS", ["pinnacle", "draftkings", "fanduel", "caesars"])
    assert odds_api._books_param(["betrivers"]) == odds_api._books_param(["draftkings"]) == odds_api._books_param(None)
    assert "williamhill_us" in odds_api._books_param(None)


def test_local_mode_needs_no_login(monkeypatch):
    monkeypatch.setattr(config, "SAAS", False)
    c = TestClient(web.app)
    assert c.get("/api/me").json()["mode"] == "local"
    assert c.get("/api/chats").status_code == 200
    assert c.get("/").status_code == 200 and b'id="composer"' in c.get("/").content


def test_runner_sets_budget_and_reports_turn_cost(monkeypatch):
    from tests.test_runner import FakeClient, NS

    ids = {"environment_id": "env_1", "agents": {"sonnet": {"id": "agent_s", "version": 2},
                                                  "opus": {"id": "agent_o", "version": 5}}}
    monkeypatch.setattr(config, "IDS_JSON", json.dumps(ids))
    fake = FakeClient([NS(type="session.status_idle", stop_reason=NS(type="budget_reached"))])
    totals = iter(["30", "75"])
    fake.beta.sessions.retrieve = lambda sid: NS(usage=NS(list_cost=NS(amount=next(totals), currency="USD")))
    monkeypatch.setattr(runner, "_client", lambda: fake)
    out = list(runner.run_turn("chat_b", "hi", "u1", "sonnet"))
    assert fake.created[0]["budget"] == {"type": "limit", "max_list_cost": {"amount": "400", "currency": "USD"}}
    assert {"type": "cost", "cents": 30} in out
    assert any(e["type"] == "error" and "research allowance" in e["message"] for e in out)
    out = list(runner.run_turn("chat_b", "again", "u1", "sonnet"))
    assert {"type": "cost", "cents": 45} in out  # cumulative 75 minus the 30 already recorded


def test_annual_subscriber_gets_a_fresh_allowance_every_30_days(fake_turns):
    c = signup()
    uid = db.get_user_by_email("a@example.com")["id"]
    now = datetime.now(timezone.utc)
    start = now - timedelta(days=65)  # 3rd 30-day slice of a yearly period
    db.update_user(uid, plan="pro", subscription_status="active", billing_interval="year",
                   current_period_start=start.isoformat(timespec="seconds"),
                   current_period_end=(start + timedelta(days=365)).isoformat(timespec="seconds"))
    with db.connect() as conn:
        for days_ago in (70, 62):  # one from an earlier slice, one inside this slice
            conn.execute("INSERT INTO usage(user_id, chat_id, created_at, plan, agent) VALUES(?,?,?,?,?)",
                         (uid, "c", (now - timedelta(days=days_ago)).isoformat(timespec="seconds"), "pro", "sonnet"))
    u = plans.usage(db.get_user(uid), now)
    assert u["limit"] == 120 and u["used"] == 0
    assert datetime.fromisoformat(u["resets_at"]) <= now + timedelta(days=30)


def test_yearly_subscribers_count_as_449_over_12_in_mrr(monkeypatch):
    c = signup()
    uid = db.get_user_by_email("a@example.com")["id"]
    db.update_user(uid, is_admin=1, plan="pro", subscription_status="active", billing_interval="year")
    mrr = c.get("/api/admin/summary").json()["mrr"]
    assert abs(mrr - 449 / 12) < 0.01


def test_beta_blocks_checkout_and_marks_pages(monkeypatch):
    monkeypatch.setattr(config, "BETA", True)
    c = signup("beta@example.com")
    assert c.post("/api/billing/checkout", json={"plan": "pro"}).status_code == 403
    me = c.get("/api/me").json()
    assert me["beta"] is True and me["billing"] is False
    assert 'class="beta-pill"' in c.get("/").text and 'class="beta-pill"' in c.get("/track-record").text
    monkeypatch.setattr(config, "BETA", False)
    assert 'class="beta-pill"' not in c.get("/").text


def test_waitlist_collects_emails_once_and_only_admins_read_them():
    c = client()
    assert c.post("/api/waitlist", json={"email": "Fan@Example.com "}).json() == {"ok": True}
    assert c.post("/api/waitlist", json={"email": "fan@example.com"}).json() == {"ok": True}   # repeat is fine
    assert [r["email"] for r in db.list_waitlist()] == ["fan@example.com"]
    assert c.post("/api/waitlist", json={"email": "nope"}).status_code == 400
    assert c.post("/api/waitlist", json={"email": "x@mailinator.com"}).status_code == 400
    # a bot that fills the hidden field is silently ignored
    assert c.post("/api/waitlist", json={"email": "bot@example.com", "website": "http://spam"}).json() == {"ok": True}
    assert db.waitlist_count() == 1
    # the list is private
    assert c.get("/api/admin/waitlist.csv").status_code in (401, 403)
    admin = signup("boss@example.com")
    csv = admin.get("/api/admin/waitlist.csv")
    assert csv.status_code == 200 and "fan@example.com" in csv.text
    assert admin.get("/api/admin/summary").json()["waitlist"] == 1


def test_waitlist_is_rate_limited_per_ip():
    c = client()
    codes = [c.post("/api/waitlist", json={"email": f"p{i}@example.com"}).status_code for i in range(10)]
    assert codes.count(200) == 8 and 429 in codes
