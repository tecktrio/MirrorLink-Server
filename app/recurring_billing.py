"""Razorpay hosted subscriptions. Payment credentials stay on the server."""

import hashlib
import hmac
import json
import logging
import os
import re
import time
import uuid
from decimal import Decimal
from urllib.parse import urlsplit

import requests
from rest_framework.response import Response
from rest_framework.views import APIView

from .models import administrators_collection, users_collection

logger = logging.getLogger(__name__)

_PLAN_VARIABLES = {
    "mirrorlink-starter-monthly": "RAZORPAY_STARTER_PLAN_ID",
    "mirrorlink-standard-monthly": "RAZORPAY_STANDARD_PLAN_ID",
    "mirrorlink-business-monthly": "RAZORPAY_BUSINESS_PLAN_ID",
}
_TERMINAL = {"cancelled", "completed", "expired"}


class RecurringBillingError(Exception):
    def __init__(self, message, status=502):
        super().__init__(message)
        self.status = status


def provider_plan_id(plan, *, allow_env=False):
    db_plan_id = str((plan or {}).get("razorpay_plan_id") or "").strip()
    if db_plan_id or not allow_env:
        return db_plan_id
    return os.environ.get(_PLAN_VARIABLES.get(plan["plan_id"], ""), "").strip()


def _provider(method, path, **kwargs):
    key = os.getenv("RAZORPAY_KEY_ID", "").strip()
    secret = os.getenv("RAZORPAY_KEY_SECRET", "").strip()
    if not key or not secret:
        raise RecurringBillingError("Monthly autopay is currently unavailable.", 503)
    try:
        response = requests.request(
            method, f"https://api.razorpay.com/v1/{path}",
            auth=(key, secret), timeout=10, **kwargs,
        )
        if not response.ok:
            try:
                err_body = response.json()
                desc = err_body.get("error", {}).get("description") or err_body.get("error", {}).get("reason")
            except ValueError:
                desc = None
            logger.warning("Razorpay %s %s -> %s: %s", method, path, response.status_code, response.text[:400])
            print(f"[Razorpay] {method} {path} -> {response.status_code}: {response.text[:300]}", flush=True)
            msg = f"Razorpay error ({response.status_code}): {desc}" if desc else f"Could not reach Razorpay subscription services ({response.status_code})."
            raise RecurringBillingError(msg, 502)
        return response.json()
    except RecurringBillingError:
        raise
    except (requests.RequestException, ValueError) as exc:
        logger.warning("Razorpay %s %s exception: %s", method, path, exc)
        print(f"[Razorpay] {method} {path} exception: {exc}", flush=True)
        raise RecurringBillingError("Could not reach Razorpay subscription services.") from exc


def _subscription_path(subscription_id):
    if not isinstance(subscription_id, str) or not re.fullmatch(r"sub_[A-Za-z0-9]+", subscription_id):
        raise RecurringBillingError("Invalid Razorpay subscription reference.")
    return f"subscriptions/{subscription_id}"


def _checkout_url(subscription):
    url = subscription.get("short_url", "")
    parsed = urlsplit(url)
    if parsed.scheme != "https" or parsed.netloc not in {"rzp.io", "razorpay.com", "checkout.razorpay.com"}:
        raise RecurringBillingError("Razorpay did not return a valid checkout link.")
    return url


def _sync(admin, previous, entity, *, pending):
    subscription_id = previous["razorpay_subscription_id"]
    if entity.get("id") != subscription_id or entity.get("plan_id") != previous["razorpay_plan_id"]:
        raise RecurringBillingError("Razorpay subscription does not match the selected plan.")
    provider_status = entity.get("status")
    if pending and provider_status not in {"active", "authenticated", *_TERMINAL}:
        return None
    field = "billing_checkout" if pending else "subscription"
    query = {"_id": admin["_id"], f"{field}.razorpay_subscription_id": subscription_id}
    if pending and provider_status in _TERMINAL:
        administrators_collection.update_one(query, {"$unset": {field: ""}})
        return None
    current_end = entity.get("current_end") or previous.get("current_end")
    status = "active" if provider_status in {"active", "authenticated"} or (current_end or 0) > time.time() else (provider_status or "inactive")
    subscription = {
        **previous,
        "status": status,
        "provider_status": provider_status,
        "current_start": entity.get("current_start") or previous.get("current_start"),
        "current_end": current_end,
        "charge_at": None if previous.get("cancel_at_cycle_end") or provider_status in _TERMINAL else entity.get("charge_at"),
        "paid_count": entity.get("paid_count", previous.get("paid_count", 0)),
        "total_count": entity.get("total_count", previous.get("total_count")),
    }
    subscription.pop("short_url", None)
    replaces_sub_id = subscription.pop("replaces_subscription_id", None)
    subscription.pop("expire_by", None)
    update = {"$set": {"subscription": subscription}}
    if pending:
        update["$unset"] = {"billing_checkout": ""}
    else:
        query["subscription"] = previous
    if administrators_collection.update_one(query, update).matched_count:
        users_collection.update_one({"_id": admin["_id"]}, {"$set": {"subscription": subscription}}, upsert=True)
        if pending and replaces_sub_id and replaces_sub_id != subscription_id:
            try:
                _provider("POST", f"{_subscription_path(replaces_sub_id)}/cancel", json={"cancel_at_cycle_end": 0})
            except RecurringBillingError as exc:
                print(f"[Razorpay] Auto-cancel previous subscription {replaces_sub_id} skipped: {exc}", flush=True)
        return subscription
    return None


def refresh_subscription(admin):
    pending = admin.get("billing_checkout") or {}
    subscription = admin.get("subscription") or {}
    if pending.get("razorpay_subscription_id"):
        result = _sync(admin, pending, _provider("GET", _subscription_path(pending["razorpay_subscription_id"])), pending=True)
        if result:
            return result
    if subscription.get("razorpay_subscription_id") and (subscription.get("current_end") or 0) <= time.time() and subscription.get("provider_status") not in _TERMINAL:
        return _sync(admin, subscription, _provider("GET", _subscription_path(subscription["razorpay_subscription_id"])), pending=False) or subscription
    return subscription


def create_razorpay_plan(plan):
    """Create a Razorpay subscription plan (Razorpay plans are immutable, so price/cycle edits create a new plan)."""
    amount = float(plan.get("amount") or 0)
    if amount <= 0:
        return ""
    period = str(plan.get("period") or "monthly").lower()
    if period not in {"daily", "weekly", "monthly", "yearly"}:
        period = "monthly"
    interval = max(1, int(plan.get("interval") or 1))
    currency = str(plan.get("currency") or "INR").upper()
    amount_subunits = int(round(Decimal(str(amount)) * 100))
    created = _provider("POST", "plans", json={
        "period": period,
        "interval": interval,
        "item": {
            "name": str(plan.get("name") or plan.get("plan_id") or "ScreenPilot Plan")[:255],
            "amount": amount_subunits,
            "currency": currency,
            "description": str(plan.get("description") or "")[:500],
        },
        "notes": {"screenpilot_plan_id": str(plan.get("plan_id") or "")},
    })
    return str(created.get("id") or "")


def delete_razorpay_plan(razorpay_plan_id):
    """Attempt to delete a plan on Razorpay (Razorpay plans are immutable and cannot be deleted via API)."""
    pid = str(razorpay_plan_id or "").strip()
    if not pid or not re.fullmatch(r"plan_[A-Za-z0-9]+", pid):
        return False
    _provider("DELETE", f"plans/{pid}")
    return True


def activate_free_plan(admin, plan):
    current = admin.get("subscription") or {}
    if current.get("razorpay_subscription_id") and (
        current.get("provider_status") not in _TERMINAL
        or (current.get("current_end") or 0) > time.time()
    ):
        raise RecurringBillingError("An existing Razorpay subscription must end before switching to a free plan.", 409)
    if current.get("status") == "active" and current.get("plan_id") == plan["plan_id"] and current.get("current_end") is None:
        return current

    now = int(time.time())
    subscription = {
        "plan_id": plan["plan_id"],
        "plan_name": plan["name"],
        "amount": 0,
        "status": "active",
        "current_start": now,
        "current_end": None,
        "charge_at": None,
        "updated_at": now,
    }
    # Do not overwrite a subscription or checkout changed by a concurrent webhook or request.
    query = {
        "_id": admin["_id"],
        "subscription": admin.get("subscription"),
        "billing_checkout": None,
    }
    update = {"$set": {"subscription": subscription}}
    if not administrators_collection.update_one(query, update).matched_count:
        raise RecurringBillingError("A subscription change is already pending. Refresh and try again.", 409)
    users_collection.update_one({"_id": admin["_id"]}, update, upsert=True)
    return subscription


def start_checkout(admin, plan, current_plan=None):
    gateway_plan_id = provider_plan_id(plan)
    if not os.getenv("RAZORPAY_WEBHOOK_SECRET", "").strip() or not re.fullmatch(r"plan_[A-Za-z0-9]+", gateway_plan_id):
        raise RecurringBillingError("Monthly autopay for this plan is currently unavailable.", 503)
    current = refresh_subscription(admin)
    is_current_active = (
        current.get("status") == "active"
        and (not current.get("current_end") or current["current_end"] > time.time())
        and current.get("provider_status") not in _TERMINAL
    )
    current_amount = float((current_plan or {}).get("amount") or current.get("amount") or 0)
    target_amount = float(plan.get("amount") or 0)

    replaces_subscription_id = None
    if is_current_active and current_amount > 0:
        if current.get("plan_id") == plan["plan_id"]:
            if current.get("razorpay_subscription_id"):
                return {"subscription": current, "status_text": "This subscription is already set up."}
        elif target_amount < current_amount:
            raise RecurringBillingError("Downgrading to a lower plan is not available. You can only upgrade to a higher plan.", 400)
        elif current.get("razorpay_subscription_id"):
            replaces_subscription_id = current["razorpay_subscription_id"]

    account = administrators_collection.find_one({"_id": admin["_id"]}, {"billing_checkout": 1}) or {}
    pending = account.get("billing_checkout") or {}
    if pending.get("razorpay_subscription_id"):
        stale = pending.get("plan_id") != plan["plan_id"]
        if not stale:
            try:
                live_pending = _provider("GET", _subscription_path(pending["razorpay_subscription_id"]))
                if live_pending.get("status") in _TERMINAL:
                    stale = True
            except RecurringBillingError:
                stale = True
        if not stale:
            return {"checkout_url": _checkout_url(pending), "provider": "razorpay"}
        administrators_collection.update_one({"_id": admin["_id"]}, {"$unset": {"billing_checkout": ""}})

    token = uuid.uuid4().hex
    now = int(time.time())
    reservation = administrators_collection.update_one(
        {"_id": admin["_id"], "$or": [
            {"billing_checkout": {"$exists": False}},
            {"billing_checkout.reserved_at": {"$lt": now - 90}, "billing_checkout.razorpay_subscription_id": {"$exists": False}},
        ]},
        {"$set": {"billing_checkout": {"token": token, "reserved_at": now}}},
    )
    if not reservation.matched_count:
        raise RecurringBillingError("Checkout is already being prepared. Try again shortly.", 409)
    owner = {"_id": admin["_id"], "billing_checkout.token": token}
    try:
        details = _provider("GET", f"plans/{gateway_plan_id}")
        item = details.get("item", {})
        expected_period = str(plan.get("period") or "monthly").lower()
        expected_interval = max(1, int(plan.get("interval") or 1))
        expected_currency = str(plan.get("currency") or "INR").upper()
        amount = int(round(Decimal(str(plan["amount"])) * 100))
        if (
            details.get("period") != expected_period
            or details.get("interval") != expected_interval
            or item.get("amount") != amount
            or item.get("currency") != expected_currency
        ):
            raise RecurringBillingError("The Razorpay monthly plan does not match the advertised price.", 503)
        entity = _provider("POST", "subscriptions", json={
            "plan_id": gateway_plan_id,
            "total_count": 120,
            "total_count": 36,
            "quantity": 1,
            "customer_notify": 1,
        })
        url = _checkout_url(entity)
        _subscription_path(entity.get("id"))
        checkout_doc = {
            "plan_id": plan["plan_id"],
            "plan_name": plan["name"],
            "amount": plan["amount"],
            "currency": expected_currency,
            "razorpay_plan_id": gateway_plan_id,
            "razorpay_subscription_id": entity["id"],
            "short_url": url,
        }
        if replaces_subscription_id:
            checkout_doc["replaces_subscription_id"] = replaces_subscription_id
        saved = administrators_collection.update_one(owner, {"$set": {"billing_checkout": checkout_doc}})
        if not saved.matched_count:
            raise RecurringBillingError("Could not save the checkout. Try again.")
        return {"checkout_url": url, "provider": "razorpay"}
    except Exception:
        administrators_collection.update_one(owner, {"$unset": {"billing_checkout": ""}})
        raise


def cancel_renewal(admin):
    current = admin.get("subscription") or {}
    subscription_id = current.get("razorpay_subscription_id")
    if current.get("cancel_at_cycle_end") or current.get("provider_status") in _TERMINAL:
        return current
    if subscription_id:
        try:
            entity = _provider("POST", f"{_subscription_path(subscription_id)}/cancel", json={"cancel_at_cycle_end": 1})
            if entity.get("id") != subscription_id:
                raise RecurringBillingError("Could not confirm cancellation.")
        except RecurringBillingError as exc:
            # If Razorpay reports the subscription is already cancelled/completed/expired, sync local state cleanly
            live = None
            try:
                live = _provider("GET", _subscription_path(subscription_id))
            except RecurringBillingError:
                pass
            if not live or live.get("status") not in _TERMINAL:
                raise exc
    elif current.get("status") != "active":
        raise RecurringBillingError("This account has no active autopay subscription.", 400)

    query = {"_id": admin["_id"]}
    update = {"$set": {"subscription.cancel_at_cycle_end": True, "subscription.charge_at": None}}
    administrators_collection.update_one(query, update)
    users_collection.update_one(query, update)
    return {**current, "cancel_at_cycle_end": True, "charge_at": None}


class RazorpayWebhook(APIView):
    authentication_classes = []
    permission_classes = []

    def post(self, request):
        secret = os.getenv("RAZORPAY_WEBHOOK_SECRET", "").strip()
        if not secret:
            return Response(status=503)
        body = request.body
        expected = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, request.headers.get("X-Razorpay-Signature", "")):
            return Response(status=403)
        try:
            event = json.loads(body)
            if not str(event.get("event", "")).startswith("subscription."):
                return Response(status=204)
            reference = event["payload"]["subscription"]["entity"]["id"]
            admin = administrators_collection.find_one({"$or": [
                {"billing_checkout.razorpay_subscription_id": reference},
                {"subscription.razorpay_subscription_id": reference},
            ]})
            if admin:
                pending = (admin.get("billing_checkout") or {}).get("razorpay_subscription_id") == reference
                state = admin["billing_checkout" if pending else "subscription"]
                _sync(admin, state, _provider("GET", _subscription_path(reference)), pending=pending)
            return Response(status=204)
        except (KeyError, TypeError, ValueError):
            return Response(status=400)
        except RecurringBillingError as exc:
            return Response(status=exc.status)
