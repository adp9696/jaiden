"""Stripe subscriptions: Checkout to subscribe, the Customer Portal to manage, webhooks as the source of truth."""
from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any

from fastapi import HTTPException

from jaiden import config
from jaiden.plans import ACTIVE_STATUSES, PAID
from jaiden.store import db

log = logging.getLogger("jaiden.billing")


def _client():
    if not config.STRIPE_SECRET_KEY:
        raise HTTPException(503, "Billing isn't set up yet (STRIPE_SECRET_KEY is missing).")
    import stripe

    return stripe.StripeClient(config.STRIPE_SECRET_KEY)


def _plan_for_price(price_id: str | None) -> tuple[str, str] | None:
    """(plan, interval) for one of our Stripe price ids."""
    key = next((k for k, v in config.STRIPE_PRICES.items() if v and v == price_id), None)
    if key is None:
        return None
    return (key[:-5], "year") if key.endswith("_year") else (key, "month")


def checkout_url(user: dict[str, Any], plan: str, interval: str = "month") -> str:
    if plan not in PAID:
        raise HTTPException(400, "Unknown plan.")
    if interval not in ("month", "year"):
        raise HTTPException(400, "Unknown billing interval.")
    price = config.price_for(plan, interval)
    if not price:
        raise HTTPException(503, f"Billing isn't set up yet (the {interval}ly price for {plan} is missing).")
    if user.get("stripe_subscription_id") and user.get("subscription_status") in ACTIVE_STATUSES | {"past_due"}:
        return portal_url(user)  # already subscribed: change plans in the portal, never a second subscription
    params: dict[str, Any] = {
        "mode": "subscription",
        "line_items": [{"price": price, "quantity": 1}],
        "client_reference_id": user["id"],
        "success_url": f"{config.APP_URL}/app?billing=success",
        "cancel_url": f"{config.APP_URL}/app?billing=cancel",
        "allow_promotion_codes": True,
        "subscription_data": {"metadata": {"user_id": user["id"], "plan": plan, "interval": interval}},
    }
    if config.TRIAL_DAYS and not user.get("had_trial"):
        params["subscription_data"]["trial_period_days"] = config.TRIAL_DAYS
    if user.get("stripe_customer_id"):
        params["customer"] = user["stripe_customer_id"]
    else:
        params["customer_email"] = user["email"]
    session = _client().v1.checkout.sessions.create(params=params)
    return session.url


def portal_url(user: dict[str, Any]) -> str:
    if not user.get("stripe_customer_id"):
        raise HTTPException(400, "You don't have a subscription yet.")
    params = {"customer": user["stripe_customer_id"], "return_url": f"{config.APP_URL}/app"}
    if config.STRIPE_PORTAL_CONFIG:
        params["configuration"] = config.STRIPE_PORTAL_CONFIG
    s = _client().v1.billing_portal.sessions.create(params=params)
    return s.url


# ------------------------------------------------------------------ webhooks
def handle_webhook(payload: bytes, signature: str | None) -> dict[str, Any]:
    if not config.STRIPE_WEBHOOK_SECRET:
        raise HTTPException(503, "STRIPE_WEBHOOK_SECRET is not set.")
    import stripe

    try:
        stripe.Webhook.construct_event(payload, signature, config.STRIPE_WEBHOOK_SECRET)
    except (ValueError, stripe.SignatureVerificationError):
        raise HTTPException(400, "Invalid Stripe signature.")
    event = json.loads(payload)
    return apply_event(event)


def apply_event(event: dict[str, Any]) -> dict[str, Any]:
    """Apply a verified Stripe event to our users table. Safe to receive the same event twice."""
    if db.stripe_event_seen(event["id"], event["type"]):
        return {"status": "duplicate"}
    obj = event["data"]["object"]
    t = event["type"]
    if t == "checkout.session.completed":
        uid = obj.get("client_reference_id")
        if uid and db.get_user(uid):
            db.update_user(uid, stripe_customer_id=obj.get("customer"),
                           stripe_subscription_id=obj.get("subscription") or None)
        return {"status": "linked", "user": uid}
    if t in ("customer.subscription.created", "customer.subscription.updated", "customer.subscription.deleted",
             "customer.subscription.trial_will_end", "customer.subscription.paused", "customer.subscription.resumed"):
        return _apply_subscription(obj, deleted=t == "customer.subscription.deleted")
    if t == "invoice.payment_failed":
        user = db.get_user_by_customer(obj.get("customer") or "")
        if user:
            db.update_user(user["id"], subscription_status="past_due")
        return {"status": "past_due"}
    return {"status": "ignored", "type": t}


def _ts(v: Any) -> str | None:
    return datetime.fromtimestamp(int(v), timezone.utc).isoformat(timespec="seconds") if v else None


def _apply_subscription(sub: dict[str, Any], deleted: bool) -> dict[str, Any]:
    uid = (sub.get("metadata") or {}).get("user_id")
    user = db.get_user(uid) if uid else None
    if not user and sub.get("customer"):
        user = db.get_user_by_customer(sub["customer"])
    if not user:
        log.warning("subscription %s matches no user", sub.get("id"))
        return {"status": "unmatched"}
    items = (sub.get("items") or {}).get("data") or [{}]
    item = items[0]
    known = _plan_for_price((item.get("price") or {}).get("id"))
    plan = known[0] if known else (sub.get("metadata") or {}).get("plan") or user["plan"]
    interval = known[1] if known else ((item.get("price") or {}).get("recurring") or {}).get("interval") \
        or (sub.get("metadata") or {}).get("interval") or "month"
    # Newer Stripe API versions put the billing period on the subscription item, older ones on the subscription.
    start = sub.get("current_period_start") or item.get("current_period_start")
    end = sub.get("current_period_end") or item.get("current_period_end")
    status = "canceled" if deleted else sub.get("status")
    changes: dict[str, Any] = {
        "stripe_customer_id": sub.get("customer") or user.get("stripe_customer_id"),
        "stripe_subscription_id": None if deleted else sub.get("id"),
        "subscription_status": status,
        "plan": "free" if deleted or status in ("canceled", "incomplete_expired") else plan,
        "current_period_start": _ts(start), "current_period_end": _ts(end),
        "billing_interval": interval,
    }
    if sub.get("trial_end") or status == "trialing":
        changes["had_trial"] = 1
    db.update_user(user["id"], **changes)
    return {"status": "updated", "user": user["id"], "plan": changes["plan"], "subscription_status": status}
