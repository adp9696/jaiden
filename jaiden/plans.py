"""Subscription plans: question caps, billing periods and which model each plan runs on."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from jaiden import config
from jaiden.store import db


@dataclass(frozen=True)
class Plan:
    key: str
    name: str
    price: int          # USD per month (display only; Stripe holds the real price)
    questions: int      # per period
    period: str         # "week" (rolling 7 days) or "month" (the Stripe billing period)
    agent: str          # key into config.MODELS
    blurb: str


PLANS: dict[str, Plan] = {
    "free": Plan("free", "Free", 0, 3, "week", "sonnet", "Try Jaiden on a few questions a week"),
    "pro": Plan("pro", "Pro", 29, 150, "month", "sonnet", "Daily research for regular bettors"),
    "sharp": Plan("sharp", "Sharp", 79, 300, "month", "opus", "Deepest research on our strongest model"),
}
PAID = ("pro", "sharp")
ACTIVE_STATUSES = {"active", "trialing"}


class LimitReached(Exception):
    def __init__(self, message: str, plan: str):
        super().__init__(message)
        self.plan = plan


def effective_plan(user: dict[str, Any]) -> Plan:
    """A paid plan only counts while Stripe says the subscription is active or trialing."""
    key = user.get("plan") or "free"
    if key in PAID and user.get("subscription_status") not in ACTIVE_STATUSES:
        key = "free"
    return PLANS.get(key, PLANS["free"])


def _parse(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None


def period_window(user: dict[str, Any], plan: Plan, now: datetime | None = None) -> tuple[datetime, datetime]:
    now = now or datetime.now(timezone.utc)
    if plan.period == "month":
        start, end = _parse(user.get("current_period_start")), _parse(user.get("current_period_end"))
        if start and end and start <= now < end:
            return start, end
        return now - timedelta(days=30), now + timedelta(days=1)  # webhook hasn't filled the period in yet
    return now - timedelta(days=7), now


def usage(user: dict[str, Any], now: datetime | None = None) -> dict[str, Any]:
    plan = effective_plan(user)
    start, end = period_window(user, plan, now)
    used = db.count_questions(user["id"], start.isoformat(timespec="seconds"))
    return {
        "plan": plan.key, "plan_name": plan.name, "price": plan.price, "model": plan.agent,
        "limit": plan.questions, "used": used, "remaining": max(0, plan.questions - used),
        "period": plan.period, "resets_at": None if plan.period == "week" else end.isoformat(timespec="seconds"),
        "status": user.get("subscription_status"), "had_trial": bool(user.get("had_trial")),
    }


def check_can_ask(user: dict[str, Any], now: datetime | None = None) -> Plan:
    """Raise LimitReached when the user (or the whole service, for the daily kill switch) is out of questions."""
    now = now or datetime.now(timezone.utc)
    if config.DAILY_QUESTION_LIMIT:
        day = now.replace(hour=0, minute=0, second=0, microsecond=0).isoformat(timespec="seconds")
        if db.count_questions(None, day) >= config.DAILY_QUESTION_LIMIT:
            raise LimitReached("Jaiden is at capacity for today. Please try again tomorrow.", "service")
    u = usage(user, now)
    if u["remaining"] <= 0:
        plan = PLANS[u["plan"]]
        when = "this week" if plan.period == "week" else "this billing period"
        nxt = "Upgrade to Pro for 150 a month." if plan.key == "free" else (
            "Upgrade to Sharp for 300 a month on our strongest model." if plan.key == "pro" else
            "Your questions reset at the start of your next billing period.")
        raise LimitReached(f"You've used all {plan.questions} questions on the {plan.name} plan {when}. {nxt}", plan.key)
    return PLANS[u["plan"]]


def public_plans() -> list[dict[str, Any]]:
    return [{"key": p.key, "name": p.name, "price": p.price, "questions": p.questions, "period": p.period,
             "model": config.MODELS[p.agent], "blurb": p.blurb} for p in PLANS.values()]
