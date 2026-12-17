"""Deliver subscription notices with durable, per-event deduplication."""
import logging
import time
import uuid

from django.core.mail import get_connection, send_mail
from pymongo import ReturnDocument

from db_connection import db

logger = logging.getLogger(__name__)
outbox = db["billing_email_outbox"]

_messages = {
    "subscribed": ("Subscription activated", "Your {plan} subscription is active."),
    "renewed": ("Subscription renewed", "Your {plan} subscription renewed successfully."),
    "cancelled": ("Subscription cancelled", "Your {plan} subscription has been cancelled."),
    "renewal_cancelled": ("Autopay stopped", "Your {plan} subscription will end after the current billing period."),
    "completed": ("Subscription ended", "Your {plan} subscription has ended."),
}


def deliver_notice(notice_id):
    now = time.time()
    claim = uuid.uuid4().hex
    notice = outbox.find_one_and_update(
        {"_id": notice_id, "sent_at": None, "$or": [
            {"lease_until": {"$exists": False}}, {"lease_until": {"$lte": now}},
        ]},
        {"$set": {"claim": claim, "lease_until": now + 120}},
        return_document=ReturnDocument.AFTER,
    )
    if not notice:
        return
    identity = {"_id": notice_id, "claim": claim}
    try:
        sent = send_mail(notice["subject"], notice["body"], None, [notice["email"]],
                         connection=get_connection(timeout=10))
        if sent != 1:
            raise RuntimeError("Mail backend did not accept the notice")
    except Exception:
        logger.exception("Could not send a subscription notice")
        outbox.update_one(identity, {"$unset": {"claim": "", "lease_until": ""}})
        return
    outbox.update_one(identity, {
        "$set": {"sent_at": time.time()},
        "$unset": {"claim": "", "lease_until": ""},
    })


def notify_subscription(admin, subscription, event, cycle=None):
    email = admin.get("email_id")
    if not email:
        return
    reference = (subscription.get("razorpay_subscription_id") or subscription.get("notification_ref")
                 or f'{subscription.get("plan_id")}:{subscription.get("current_start")}')
    notice_id = f'{admin["_id"]}:{reference}:{event}:{cycle or ""}'
    subject, body = _messages[event]
    outbox.update_one({"_id": notice_id}, {"$setOnInsert": {
        "email": email,
        "subject": f"ScreenPilot · {subject}",
        "body": body.format(plan=subscription.get("plan_name") or "ScreenPilot") + "\n\nYou can view your billing details in ScreenPilot.",
        "created_at": time.time(),
    }}, upsert=True)
    deliver_notice(notice_id)
