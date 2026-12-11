"""Create Jaiden's Stripe products, prices, customer portal and webhook (run once per Stripe mode).

    python scripts/stripe_setup.py --app-url https://your-app.onrender.com

Uses STRIPE_SECRET_KEY from your environment or .env. Start with a TEST key (sk_test_...).
Run it again with your LIVE key only after the policy checks in the README. It prints the
environment variables to paste into Render. Re-running reuses what already exists.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from jaiden import config  # noqa: E402
from jaiden.plans import PAID, PLANS  # noqa: E402

EVENTS = ["checkout.session.completed", "customer.subscription.created", "customer.subscription.updated",
          "customer.subscription.deleted", "customer.subscription.trial_will_end", "customer.subscription.paused",
          "customer.subscription.resumed", "invoice.payment_failed"]


def meta(obj, key):
    """Metadata value from a Stripe object (newer stripe versions are not dicts, older ones are)."""
    m = getattr(obj, "metadata", None)
    if m is None:
        return None
    try:
        return m[key]
    except (KeyError, TypeError):
        return None


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--app-url", default=config.APP_URL, help="public URL of the hosted app (for the webhook)")
    args = ap.parse_args()
    if not config.STRIPE_SECRET_KEY:
        sys.exit("Set STRIPE_SECRET_KEY (a test key, sk_test_...) in your environment or .env first.")
    import stripe

    client = stripe.StripeClient(config.STRIPE_SECRET_KEY)
    live = config.STRIPE_SECRET_KEY.startswith(("sk_live", "rk_live"))
    print(f"Stripe {'LIVE' if live else 'test'} mode\n")

    existing = {meta(p, "jaiden_plan"): p for p in client.v1.products.list(params={"limit": 100, "active": True}).data
                if meta(p, "jaiden_plan")}
    prices: dict[str, str] = {}
    products: dict[str, str] = {}
    for key in PAID:
        plan = PLANS[key]
        product = existing.get(key) or client.v1.products.create(params={
            "name": f"Jaiden {plan.name}", "description": f"{plan.questions} research questions a month. {plan.blurb}.",
            "metadata": {"jaiden_plan": key},
        })
        products[key] = product.id
        listed = client.v1.prices.list(params={"product": product.id, "active": True, "limit": 20}).data
        for pkey, interval, dollars in ((key, "month", plan.price), (f"{key}_year", "year", plan.annual_price)):
            if not dollars:
                continue
            cents = dollars * 100
            found = [p for p in listed if p.unit_amount == cents and p.recurring and p.recurring.interval == interval]
            price = found[0] if found else client.v1.prices.create(params={
                "product": product.id, "currency": "usd", "unit_amount": cents, "recurring": {"interval": interval},
                "metadata": {"jaiden_plan": key},
            })
            prices[pkey] = price.id
            print(f"{plan.name}: product {product.id}, price {price.id} (${dollars}/{interval})")

    # Customer portal: switch between monthly and yearly, update the card, cancel at period end.
    portal = client.v1.billing_portal.configurations.create(params={
        "business_profile": {"headline": "Manage your Jaiden plan"},
        "default_return_url": f"{args.app_url}/app",
        "features": {
            "customer_update": {"enabled": True, "allowed_updates": ["email"]},
            "invoice_history": {"enabled": True},
            "payment_method_update": {"enabled": True},
            "subscription_cancel": {"enabled": True, "mode": "at_period_end"},
            "subscription_update": {
                "enabled": True, "default_allowed_updates": ["price"], "proration_behavior": "create_prorations",
                "products": [{"product": products[k], "prices": [v for pk, v in prices.items() if pk == k or pk == f"{k}_year"]}
                             for k in PAID],
            },
        },
    })
    print(f"customer portal configuration: {portal.id}")

    secret = None
    if args.app_url.startswith("https://"):
        url = f"{args.app_url}/api/stripe/webhook"
        hooks = [h for h in client.v1.webhook_endpoints.list(params={"limit": 100}).data if h.url == url]
        if hooks:
            client.v1.webhook_endpoints.update(hooks[0].id, params={"enabled_events": EVENTS})
            print(f"webhook already exists for {url} (its signing secret is in the Stripe dashboard)")
        else:
            hook = client.v1.webhook_endpoints.create(params={"url": url, "enabled_events": EVENTS})
            secret = hook.secret
            print(f"webhook created: {url}")
    else:
        print("No https app URL given, so no webhook was created. For local testing run:\n"
              "  stripe listen --forward-to localhost:8000/api/stripe/webhook")

    print("\nPaste these into Render (Environment) or your .env:\n")
    print(f"STRIPE_PRICE_PRO={prices['pro']}")
    print(f"STRIPE_PRICE_PRO_YEAR={prices['pro_year']}")
    print(f"STRIPE_PORTAL_CONFIG={portal.id}")
    if secret:
        print(f"STRIPE_WEBHOOK_SECRET={secret}")


if __name__ == "__main__":
    main()
