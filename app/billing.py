"""Stripe billing: checkout link (setup fee + monthly plan), webhook, customer portal."""
import logging

from . import db
from .config import settings

log = logging.getLogger("frontdesk.billing")


def enabled():
    return bool(settings.stripe_secret_key and not settings.demo_mode)


def _stripe():
    import stripe
    stripe.api_key = settings.stripe_secret_key
    return stripe


def plan(plan_id):
    for p in settings.site().get("plans", []):
        if p.get("id") == plan_id:
            return p
    return None


def create_checkout_link(business, owner_email=None, plan_id=None):
    p = plan(plan_id or business.get("plan") or "")
    if not p or not p.get("stripe_monthly_price_id"):
        raise ValueError("This plan has no Stripe price set. Add stripe_monthly_price_id in site_config.json.")
    items = [{"price": p["stripe_monthly_price_id"], "quantity": 1}]
    if p.get("stripe_setup_price_id"):
        items.append({"price": p["stripe_setup_price_id"], "quantity": 1})
    base = settings.public_base_url or "http://localhost:8000"
    kwargs = dict(
        mode="subscription",
        line_items=items,
        client_reference_id=business["id"],
        success_url=f"{base}/app?paid=1",
        cancel_url=f"{base}/app",
        metadata={"business_id": business["id"], "plan": p["id"]},
        subscription_data={"metadata": {"business_id": business["id"], "plan": p["id"]}},
    )
    if business.get("stripe_customer_id"):
        kwargs["customer"] = business["stripe_customer_id"]
    elif owner_email:
        kwargs["customer_email"] = owner_email
    session = _stripe().checkout.Session.create(**kwargs)
    db.update_business(business["id"], plan=p["id"])
    return session.url


def portal_link(business):
    if not business.get("stripe_customer_id"):
        return None
    base = settings.public_base_url or "http://localhost:8000"
    session = _stripe().billing_portal.Session.create(
        customer=business["stripe_customer_id"], return_url=f"{base}/app/settings")
    return session.url


STATUS_MAP = {"active": "active", "trialing": "active", "past_due": "past_due", "unpaid": "past_due",
              "canceled": "canceled", "incomplete": "pending", "incomplete_expired": "canceled", "paused": "paused"}


def handle_webhook(payload: bytes, signature: str):
    event = _stripe().Webhook.construct_event(payload, signature, settings.stripe_webhook_secret)
    etype, obj = event["type"], event["data"]["object"]

    if etype == "checkout.session.completed":
        biz_id = obj.get("client_reference_id") or (obj.get("metadata") or {}).get("business_id")
        if biz_id and db.get_business(biz_id):
            db.update_business(biz_id, stripe_customer_id=obj.get("customer"),
                               stripe_subscription_id=obj.get("subscription"), billing_status="active")
    elif etype in ("customer.subscription.updated", "customer.subscription.deleted", "customer.subscription.created"):
        biz_id = (obj.get("metadata") or {}).get("business_id")
        if biz_id and db.get_business(biz_id):
            status = "canceled" if etype.endswith("deleted") else STATUS_MAP.get(obj.get("status"), obj.get("status"))
            db.update_business(biz_id, billing_status=status, stripe_subscription_id=obj.get("id"),
                               stripe_customer_id=obj.get("customer"))
    elif etype == "invoice.payment_failed":
        for b in db.list_businesses():
            if b.get("stripe_customer_id") and b["stripe_customer_id"] == obj.get("customer"):
                db.update_business(b["id"], billing_status="past_due")
    return etype
