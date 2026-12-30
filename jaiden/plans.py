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
    annual_price: int = 0   # USD per year when billed yearly (0 = no yearly option)
    models: int = 1         # active betting models


PLANS: dict[str, Plan] = {
    "free": Plan("free", "Free", 0, 3, "week", "sonnet", "Try Jaiden on a few questions a week"),
    "pro": Plan("pro", "Pro", 59, 120, "month", "sonnet", "Everything Jaiden does, for serious bettors", 449, models=10),
}
PAID = ("pro",)
RETIRED = {"sharp": "pro"}  # plans we no longer sell; existing subscribers are treated as Pro
ACTIVE_STATUSES = {"active", "trialing"}


class LimitReached(Exception):
    def __init__(self, message: str, plan: str):
        super().__init__(message)
        self.plan = plan


def effective_plan(user: dict[str, Any]) -> Plan:
    """A paid plan only counts while Stripe says the subscription is active or trialing."""
    key = RETIRED.get(user.get("plan") or "free", user.get("plan") or "free")
    if key in PAID and user.get("subscription_status") not in ACTIVE_STATUSES:
        key = "free"
    return PLANS.get(key, PLANS["free"])


def model_limit(user: dict[str, Any]) -> int:
    """How many active models a user may have. Admins and the local app get the largest plan's number."""
    if not config.SAAS or user.get("is_admin"):
        return max(p.models for p in PLANS.values())
    return effective_plan(user).models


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
            if end - start > timedelta(days=40):  # yearly subscribers still get a fresh allowance every 30 days
                k = int((now - start) / timedelta(days=30))
                return start + timedelta(days=30 * k), min(end, start + timedelta(days=30 * (k + 1)))
            return start, end
        return now - timedelta(days=30), now + timedelta(days=1)  # webhook hasn't filled the period in yet
    return now - timedelta(days=7), now


def usage(user: dict[str, Any], now: datetime | None = None) -> dict[str, Any]:
    plan = effective_plan(user)
    start, end = period_window(user, plan, now)
    since = start.isoformat(timespec="seconds")
    used = db.count_questions(user["id"], since)
    limit = plan.questions
    if plan.key in PAID and user.get("subscription_status") == "trialing":
        limit = min(limit, config.TRIAL_QUESTIONS)  # trials are capped so a cancelled trial can't cost a full month
    return {
        "plan": plan.key, "plan_name": plan.name, "price": plan.price, "model": plan.agent,
        "limit": limit, "used": used, "remaining": max(0, limit - used),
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
        if user.get("subscription_status") == "trialing" and plan.key in PAID:
            raise LimitReached(f"You've used your {u['limit']} trial questions. Keep going: your {plan.name} plan "
                               f"unlocks all {plan.questions} questions a month when the trial ends.", plan.key)
        nxt = (f"Upgrade to Pro for {PLANS['pro'].questions} a month." if plan.key == "free"
               else "Your questions reset at the start of your next billing period.")
        raise LimitReached(f"You've used all {plan.questions} questions on the {plan.name} plan {when}. {nxt}", plan.key)
    return PLANS[u["plan"]]


def public_plans() -> list[dict[str, Any]]:
    return [{"key": p.key, "name": p.name, "price": p.price, "questions": p.questions, "period": p.period,
             "model": config.MODELS[p.agent], "blurb": p.blurb, "annual_price": p.annual_price} for p in PLANS.values()]
