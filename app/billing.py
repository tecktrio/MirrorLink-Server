import os
import time

import requests
from rest_framework.response import Response
from rest_framework.views import APIView

from .models import administrators_collection, users_collection, plans_collection
from .models import mirror_collection, sites_collection
from .recurring_billing import (
    RecurringBillingError, RazorpayWebhook, activate_free_plan, cancel_for_plan_change,
    cancel_renewal, prepare_existing_checkout, provider_plan_id, refresh_subscription,
    requires_cancellation, start_checkout, validate_checkout_plan,
)
from .billing_notifications import notify_subscription

SOURCE_APP_NAME = os.environ.get("BIGBURRY_SOURCE_APP", "mirrorlink").strip() or "mirrorlink"

FREE_PLAN = {
    "plan_id": "mirrorlink-free-monthly",
    "name": "ScreenPilot Free",
    "amount": 0.00,  # in INR
    "currency": "INR",
    "period": "monthly",
    "interval": 1,
    "total_count": None,
    "sites": 1,
    "max_mirrors": 1,
    "contents_per_mirror": None,
    "total_contents": None,
    "description": "Essential features to get started with 1 screen and unlimited content.",
    "benefits": [
        "1 site",
        "1 screen",
        "Unlimited content on mirror",
        "Unlimited logins for mirror",
        "Menus, streaming, queue displays and ad management",
        "All core features included",
    ],
}

STARTER_PLAN = {
    **FREE_PLAN,
    "plan_id": "mirrorlink-starter-monthly",
    "name": "ScreenPilot Starter",
    "amount": 1.00,
}

STANDARD_PLAN = {
    **FREE_PLAN,
    "plan_id": "mirrorlink-standard-monthly",
    "name": "ScreenPilot Standard",
    "amount": 499.00,
    "max_mirrors": 2,
    "description": "Manage two screens at one site with unlimited content.",
    "benefits": ["1 site", "2 screens", *FREE_PLAN["benefits"][2:]],
}

BUSINESS_PLAN = {
    "plan_id": "mirrorlink-business-monthly",
    "name": "ScreenPilot Business",
    "amount": 12000.00,  # in INR
    "currency": "INR",
    "period": "monthly",
    "interval": 1,
    "total_count": 120,
    "sites": None,
    "max_mirrors": None,
    "contents_per_mirror": None,
    "total_contents": None,
    "description": "Full ScreenPilot toolkit ready to scale with your business.",
    "benefits": [
        "Unlimited sites",
        "Unlimited screens",
        "Unlimited content on every mirror",
        "Unlimited logins for every mirror",
        "Menus, streaming, queue displays and ad management",
        "All core features included",
    ],
}

PLANS = [STARTER_PLAN, STANDARD_PLAN, BUSINESS_PLAN]

# Backward compatibility alias
PLAN = BUSINESS_PLAN

try:
    if plans_collection.count_documents({}) == 0:
        now = int(time.time())
        for p in PLANS:
            plans_collection.update_one(
                {"plan_id": p["plan_id"]},
                {"$setOnInsert": {**p, "created_at": now, "updated_at": now}},
                upsert=True
            )
except Exception as exc:
    print(f"[Billing] Error seeding default plans: {exc}", flush=True)

# Supported Country Database with standard currency ISO and display symbol
COUNTRY_CATALOG = [
    {"name": "India", "code": "IN", "currency": "INR", "symbol": "₹"},
    {"name": "United States", "code": "US", "currency": "USD", "symbol": "$"},
    {"name": "United Kingdom", "code": "GB", "currency": "GBP", "symbol": "£"},
    {"name": "United Arab Emirates", "code": "AE", "currency": "AED", "symbol": "AED "},
    {"name": "Saudi Arabia", "code": "SA", "currency": "SAR", "symbol": "SAR "},
    {"name": "Qatar", "code": "QA", "currency": "QAR", "symbol": "QAR "},
    {"name": "Kuwait", "code": "KW", "currency": "KWD", "symbol": "KWD "},
    {"name": "Oman", "code": "OM", "currency": "OMR", "symbol": "OMR "},
    {"name": "Bahrain", "code": "BH", "currency": "BHD", "symbol": "BHD "},
    {"name": "Singapore", "code": "SG", "currency": "SGD", "symbol": "S$"},
    {"name": "Canada", "code": "CA", "currency": "CAD", "symbol": "CA$"},
    {"name": "Australia", "code": "AU", "currency": "AUD", "symbol": "A$"},
    {"name": "Germany", "code": "DE", "currency": "EUR", "symbol": "€"},
    {"name": "France", "code": "FR", "currency": "EUR", "symbol": "€"},
    {"name": "Italy", "code": "IT", "currency": "EUR", "symbol": "€"},
    {"name": "Spain", "code": "ES", "currency": "EUR", "symbol": "€"},
    {"name": "Netherlands", "code": "NL", "currency": "EUR", "symbol": "€"},
    {"name": "Switzerland", "code": "CH", "currency": "CHF", "symbol": "CHF "},
    {"name": "Sweden", "code": "SE", "currency": "SEK", "symbol": "kr "},
    {"name": "Norway", "code": "NO", "currency": "NOK", "symbol": "kr "},
    {"name": "Denmark", "code": "DK", "currency": "DKK", "symbol": "kr "},
    {"name": "Poland", "code": "PL", "currency": "PLN", "symbol": "zł "},
    {"name": "Ireland", "code": "IE", "currency": "EUR", "symbol": "€"},
    {"name": "New Zealand", "code": "NZ", "currency": "NZD", "symbol": "NZ$"},
    {"name": "Japan", "code": "JP", "currency": "JPY", "symbol": "¥"},
    {"name": "South Korea", "code": "KR", "currency": "KRW", "symbol": "₩"},
    {"name": "China", "code": "CN", "currency": "CNY", "symbol": "¥"},
    {"name": "Hong Kong", "code": "HK", "currency": "HKD", "symbol": "HK$"},
    {"name": "Taiwan", "code": "TW", "currency": "TWD", "symbol": "NT$"},
    {"name": "Malaysia", "code": "MY", "currency": "MYR", "symbol": "RM "},
    {"name": "Indonesia", "code": "ID", "currency": "IDR", "symbol": "Rp "},
    {"name": "Philippines", "code": "PH", "currency": "PHP", "symbol": "₱"},
    {"name": "Thailand", "code": "TH", "currency": "THB", "symbol": "฿"},
    {"name": "Vietnam", "code": "VN", "currency": "VND", "symbol": "₫"},
    {"name": "South Africa", "code": "ZA", "currency": "ZAR", "symbol": "R "},
    {"name": "Brazil", "code": "BR", "currency": "BRL", "symbol": "R$ "},
    {"name": "Mexico", "code": "MX", "currency": "MXN", "symbol": "Mex$"},
    {"name": "Turkey", "code": "TR", "currency": "TRY", "symbol": "₺"},
    {"name": "Egypt", "code": "EG", "currency": "EGP", "symbol": "E£ "},
    {"name": "Nigeria", "code": "NG", "currency": "NGN", "symbol": "₦"},
    {"name": "Kenya", "code": "KE", "currency": "KES", "symbol": "KSh "},
    {"name": "Bangladesh", "code": "BD", "currency": "BDT", "symbol": "৳"},
    {"name": "Pakistan", "code": "PK", "currency": "PKR", "symbol": "₨ "},
    {"name": "Sri Lanka", "code": "LK", "currency": "LKR", "symbol": "Rs "},
    {"name": "Nepal", "code": "NP", "currency": "NPR", "symbol": "Rs "},
    {"name": "Israel", "code": "IL", "currency": "ILS", "symbol": "₪"},
    {"name": "Russia", "code": "RU", "currency": "RUB", "symbol": "₽"},
    {"name": "Austria", "code": "AT", "currency": "EUR", "symbol": "€"},
    {"name": "Belgium", "code": "BE", "currency": "EUR", "symbol": "€"},
    {"name": "Portugal", "code": "PT", "currency": "EUR", "symbol": "€"},
    {"name": "Finland", "code": "FI", "currency": "EUR", "symbol": "€"},
    {"name": "Greece", "code": "GR", "currency": "EUR", "symbol": "€"},
    {"name": "Czech Republic", "code": "CZ", "currency": "CZK", "symbol": "Kč "},
    {"name": "Hungary", "code": "HU", "currency": "HUF", "symbol": "Ft "},
    {"name": "Romania", "code": "RO", "currency": "RON", "symbol": "lei "},
    {"name": "Bulgaria", "code": "BG", "currency": "BGN", "symbol": "лв "},
    {"name": "Croatia", "code": "HR", "currency": "EUR", "symbol": "€"},
    {"name": "Morocco", "code": "MA", "currency": "MAD", "symbol": "DH "},
    {"name": "Ghana", "code": "GH", "currency": "GHS", "symbol": "GH₵ "},
    {"name": "Jordan", "code": "JO", "currency": "JOD", "symbol": "JD "},
    {"name": "Peru", "code": "PE", "currency": "PEN", "symbol": "S/ "},
    {"name": "Ukraine", "code": "UA", "currency": "UAH", "symbol": "₴"},
    {"name": "Kazakhstan", "code": "KZ", "currency": "KZT", "symbol": "₸"},
]

# Currency conversion rates cache in-memory (valid for 1 hour)
RATES_CACHE = {
    "timestamp": 0,
    "rates": {},
}


def get_client_ip(request):
    """Extract client IP handling forward headers."""
    x_forwarded_for = request.META.get("HTTP_X_FORWARDED_FOR")
    if x_forwarded_for:
        ip = x_forwarded_for.split(",")[0].strip()
    else:
        ip = request.META.get("REMOTE_ADDR", "").strip()
    return ip


def detect_client_country(request):
    """Detect client country and currency from IP address using free open geo-lookup APIs."""
    ip = get_client_ip(request)
    # Check if local/private IP
    is_private = not ip or ip.startswith("127.") or ip.startswith("10.") or ip.startswith("192.168.") or ip == "::1"

    # Try ipapi.co
    try:
        url = "https://ipapi.co/json/" if is_private else f"https://ipapi.co/{ip}/json/"
        r = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=3)
        if r.ok:
            data = r.json()
            code = data.get("country_code")
            name = data.get("country_name")
            curr = data.get("currency")
            if code and name:
                return {"code": code.upper(), "name": name, "currency": curr}
    except Exception:
        pass

    # Fallback to ip-api.com
    try:
        url = "http://ip-api.com/json/" if is_private else f"http://ip-api.com/json/{ip}"
        r = requests.get(url, timeout=3)
        if r.ok:
            data = r.json()
            if data.get("status") == "success":
                return {
                    "code": (data.get("countryCode") or "").upper(),
                    "name": data.get("country"),
                    "currency": None,
                }
    except Exception:
        pass

    # Default to India if detection fails
    return {"code": "IN", "name": "India", "currency": "INR"}


def fetch_exchange_rates():
    """Fetch live currency exchange rates from open exchange APIs with INR as base."""
    now = time.time()
    if RATES_CACHE["rates"] and (now - RATES_CACHE["timestamp"]) < 3600:
        return RATES_CACHE["rates"]

    # 1. Primary: open.er-api.com (Free open exchange API, unlimited, updated live)
    try:
        r = requests.get("https://open.er-api.com/v6/latest/INR", timeout=6)
        if r.ok:
            data = r.json()
            rates = data.get("rates")
            if rates and isinstance(rates, dict):
                RATES_CACHE["rates"] = rates
                RATES_CACHE["timestamp"] = now
                return rates
    except Exception as exc:
        print(f"[Currency] open.er-api fetch failed: {exc}", flush=True)

    # 2. Fallback: Frankfurter Open API
    try:
        r = requests.get("https://api.frankfurter.dev/v1/latest?base=INR", timeout=6)
        if r.ok:
            data = r.json()
            rates = data.get("rates", {})
            rates["INR"] = 1.0
            if rates:
                RATES_CACHE["rates"] = rates
                RATES_CACHE["timestamp"] = now
                return rates
    except Exception as exc:
        print(f"[Currency] frankfurter fetch failed: {exc}", flush=True)

    return RATES_CACHE["rates"] or {"INR": 1.0, "USD": 0.0106, "EUR": 0.0096, "GBP": 0.0080, "AED": 0.0389}


def convert_inr_to_country(amount_inr, country_code=None, country_name=None):
    """Convert an INR amount into the target country's currency."""
    target = None
    if country_code:
        code_upper = country_code.strip().upper()
        target = next((c for c in COUNTRY_CATALOG if c["code"] == code_upper), None)
    if not target and country_name:
        name_lower = country_name.strip().lower()
        target = next((c for c in COUNTRY_CATALOG if c["name"].lower() == name_lower), None)

    if not target:
        target = {"name": country_name or "India", "code": country_code or "IN", "currency": "INR", "symbol": "₹"}

    currency = target.get("currency", "INR")
    symbol = target.get("symbol", f"{currency} ")
    rates = fetch_exchange_rates()
    rate = rates.get(currency)

    if currency == "INR" or not rate:
        converted_amount = round(amount_inr, 2)
        rate = 1.0
    else:
        converted_amount = round(amount_inr * rate, 2)

    return {
        "country": target["name"],
        "country_code": target["code"],
        "currency": currency,
        "symbol": symbol,
        "rate": rate,
        "converted_amount": converted_amount,
        "base_amount": amount_inr,
        "base_currency": "INR",
    }


def get_current_plan():
    """Return the default Business plan."""
    return BUSINESS_PLAN


def plan_capacity(plan):
    sites = plan.get("sites", 1)
    if "max_mirrors" in plan:
        screens = plan["max_mirrors"]
    else:
        # Older plan documents derived their account allowance from these fields.
        per_site = plan.get("mirrors_per_site", 1)
        screens = sites * per_site if sites is not None and per_site is not None else None
    return {"sites": sites, "max_mirrors": screens}


def catalog_plan(plan, *, builtin=False):
    result = {**plan, **plan_capacity(plan)}
    result.pop("mirrors_per_site", None)
    if builtin and result["plan_id"] != FREE_PLAN["plan_id"]:
        result["razorpay_plan_id"] = provider_plan_id(result, allow_env=True)
        result["requires_checkout"] = True
    else:
        result["requires_checkout"] = bool(provider_plan_id(result))
        if not result["requires_checkout"]:
            result["amount"] = 0
    return result


def get_plan_by_id(plan_id):
    """Retrieve plan by id or name from DB first, then memory."""
    if not plan_id:
        return None
    try:
        doc = plans_collection.find_one({"$or": [{"plan_id": plan_id}, {"name": plan_id}]})
        if doc:
            clean = dict(doc)
            clean.pop("_id", None)
            return catalog_plan(clean)
    except Exception:
        pass
    for p in (*PLANS, FREE_PLAN):
        if p.get("plan_id") == plan_id or p.get("name") == plan_id:
            return catalog_plan(p, builtin=True)
    return None


def get_all_plans():
    """Return independent plan records for request-specific currency conversions."""
    try:
        docs = list(plans_collection.find({"is_active": {"$ne": False}}))
        if docs:
            cleaned = []
            for doc in docs:
                item = dict(doc)
                item.pop("_id", None)
                cleaned.append(catalog_plan(item))
            return sorted(cleaned, key=lambda p: float(p.get("amount") or 0))
    except Exception:
        pass
    return [catalog_plan(plan, builtin=True) for plan in (FREE_PLAN, *PLANS)]


def get_user_plan(user):
    """Resolve active subscription plan for a given administrator/user."""
    sub = (user or {}).get("subscription", {})
    plan_id = sub.get("plan_id")
    plan_name = sub.get("plan_name")
    if plan_id != FREE_PLAN["plan_id"] and sub.get("current_end") and sub["current_end"] <= time.time():
        return STARTER_PLAN
    if plan_id:
        found = get_plan_by_id(plan_id)
        if found:
            return found
    if plan_name:
        for p in (*PLANS, FREE_PLAN):
            if p.get("name") == plan_name:
                return p
    if sub.get("status") == "active":
        return BUSINESS_PLAN
    return STARTER_PLAN


def get_user_plan_limits(user):
    """Return account-wide site, screen, and content allowances."""
    plan = get_user_plan(user) or FREE_PLAN
    return {
        **plan_capacity(plan),
        # Older clients still read this field.
        "mirrors_per_site": None,
        "contents_per_mirror": plan.get("contents_per_mirror"),
        "total_contents": plan.get("total_contents"),
    }


def admin_from_key(login_key):
    if not login_key:
        return None
    return administrators_collection.find_one({"login_key": login_key})


def administrator_ids(administrator_id):
    return [administrator_id, str(administrator_id)]


def count_administrator_sites(administrator_id):
    return sites_collection.count_documents({"administrator_id": {"$in": administrator_ids(administrator_id)}})


def count_administrator_mirrors(administrator_id):
    return mirror_collection.count_documents({"administrator_id": {"$in": administrator_ids(administrator_id)}})


def error_response(error, status):
    return Response({"status_text": error, "status_code": status}, status=status)


def activate_user_subscription(admin_id, plan=None, order_id=None, payment_id=None, metadata=None):
    """Mark an administrator account active for the current billing cycle."""
    now = int(time.time())
    one_month_later = now + (30 * 86400)
    metadata = metadata or {}
    chosen_plan = plan or BUSINESS_PLAN

    sub_data = {
        "plan_name": chosen_plan["name"],
        "plan_id": chosen_plan["plan_id"],
        "status": "active",
        "current_start": now,
        "current_end": one_month_later,
        "charge_at": one_month_later if chosen_plan["amount"] else None,
        "source_app": metadata.get("source_app", SOURCE_APP_NAME),
        "order_id": order_id or metadata.get("order_id"),
        "payment_id": payment_id or metadata.get("payment_id"),
        "last_payment_at": now,
        "updated_at": now,
    }
    
    administrators_collection.update_one(
        {"_id": admin_id},
        {"$set": {"subscription": sub_data}}
    )
    users_collection.update_one(
        {"_id": admin_id},
        {"$set": {"subscription": sub_data}},
        upsert=True
    )
    return sub_data


def plan_is_active(user):
    if not user:
        return False
    subscription = user.get('subscription', {})
    status = subscription.get('status')
    plan_id = subscription.get('plan_id')
    if plan_id == 'mirrorlink-free-monthly':
        return status != 'cancelled'
    end = subscription.get('current_end')
    return bool(plan_id and status == 'active' and (not end or end > time.time()))


class Billing(APIView):
    """Handle the plan catalog, currency conversion, and Razorpay subscriptions."""

    def post(self, request):
        service = request.data.get("service")

        if service == "get_countries":
            return Response({
                "status_code": 200,
                "countries": COUNTRY_CATALOG,
            })

        if service == "convert_currency":
            plan_id = request.data.get("plan_id")
            current_plan = get_plan_by_id(plan_id) if plan_id else get_current_plan()
            if current_plan is None:
                return error_response("Choose a valid plan.", 400)
            inr_amount = float(current_plan.get("amount", BUSINESS_PLAN["amount"]))
            country_code = request.data.get("country_code")
            country_name = request.data.get("country_name")

            if not country_code and not country_name:
                detected = detect_client_country(request)
                country_code = detected.get("code")
                country_name = detected.get("name")

            conversion = convert_inr_to_country(inr_amount, country_code, country_name)
            all_plans = get_all_plans()
            for p in all_plans:
                p_amt = float(p.get("amount", 0))
                p["conversion"] = convert_inr_to_country(p_amt, country_code, country_name)

            return Response({
                "status_code": 200,
                "plan": current_plan,
                "plans": all_plans,
                "conversion": conversion,
                "countries": COUNTRY_CATALOG,
            })

        if service == "get_plan":
            plan_id = request.data.get("plan_id")
            current_plan = get_plan_by_id(plan_id) if plan_id else get_current_plan()
            if current_plan is None:
                return error_response("Choose a valid plan.", 400)
            inr_amount = float(current_plan.get("amount", BUSINESS_PLAN["amount"]))
            country_code = request.data.get("country_code")
            country_name = request.data.get("country_name")

            if not country_code and not country_name:
                detected = detect_client_country(request)
                country_code = detected.get("code")
                country_name = detected.get("name")

            conversion = convert_inr_to_country(inr_amount, country_code, country_name)
            all_plans = get_all_plans()
            for p in all_plans:
                p_amt = float(p.get("amount", 0))
                p["conversion"] = convert_inr_to_country(p_amt, country_code, country_name)

            return Response({
                "status_code": 200,
                "plan": current_plan,
                "plans": all_plans,
                "conversion": conversion,
                "countries": COUNTRY_CATALOG,
            })

        if service == "get_subscription":
            admin = admin_from_key(request.data.get("login_key"))
            if not admin:
                return error_response("Please sign in to view subscription details.", 401)
            try:
                saved = dict(refresh_subscription(admin))
            except RecurringBillingError:
                saved = dict(admin.get("subscription", {}))
            admin = {**admin, "subscription": saved}
            is_active = (saved.get("status") == "active" and bool(saved.get("plan_id"))) or (saved.get("plan_id") == FREE_PLAN["plan_id"] and saved.get("status") != "cancelled")

            # Check if active subscription has passed current_end
            current_end = saved.get("current_end")
            if is_active and current_end and current_end < int(time.time()):
                # Free plan auto-renews
                plan_id = saved.get("plan_id")
                plan_obj = get_plan_by_id(plan_id)
                if plan_obj and not plan_obj["requires_checkout"] and not saved.get("razorpay_subscription_id"):
                    saved = activate_user_subscription(
                        admin["_id"],
                        plan=plan_obj,
                        order_id="free_renew",
                        payment_id="free_tier"
                    )
                    notify_subscription(admin, saved, "renewed")
                    is_active = True
                else:
                    identity = {"_id": admin["_id"], "subscription": saved}
                    update = {"$set": {"subscription.status": "expired"}}
                    if administrators_collection.update_one(identity, update).matched_count:
                        users_collection.update_one(identity, update)
                        saved = {**saved, "status": "expired"}
                    else:
                        latest = administrators_collection.find_one({"_id": admin["_id"]}) or {}
                        saved = latest.get("subscription") or {}
                    is_active = plan_is_active({"subscription": saved})

            admin = {**admin, "subscription": saved}
            current_plan = get_user_plan(admin) or get_current_plan()
            if saved.get("razorpay_subscription_id") and saved.get("plan_id") == current_plan["plan_id"]:
                current_plan = {**current_plan, "amount": saved.get("amount", current_plan["amount"])}
            inr_amount = float(current_plan.get("amount", 0))
            conversion = convert_inr_to_country(inr_amount, "IN", "India")
            all_plans = get_all_plans()
            for p in all_plans:
                p_amt = float(p.get("amount", 0))
                p["conversion"] = convert_inr_to_country(p_amt, "IN", "India")

            return Response({
                "status_code": 200,
                "plan_active": is_active,
                "plan": current_plan,
                "plans": all_plans,
                "conversion": conversion,
                "subscription": saved,
            })

        if service in ("create_subscription", "cancel_renewal"):
            admin = admin_from_key(request.data.get("login_key"))
            if not admin:
                return error_response("Sign in to manage your subscription.", 401)
            try:
                if service == "cancel_renewal":
                    return Response({"status_code": 200, "subscription": cancel_renewal(admin)})
                plan_id = request.data.get("plan_id")
                chosen_plan = get_plan_by_id(plan_id) if isinstance(plan_id, str) else None
                if chosen_plan is None or chosen_plan.get("is_active") is False:
                    return error_response("Choose a valid plan.", 400)
                refresh_subscription(admin)
                admin = administrators_collection.find_one({"_id": admin["_id"]})
                if not admin:
                    return error_response("Sign in to manage your subscription.", 401)
                current = admin.get("subscription") or {}
                validated_checkout = None
                if requires_cancellation(current, chosen_plan["plan_id"]):
                    expected = {key: current.get(key) for key in ("plan_id", "razorpay_subscription_id", "current_start")}
                    if request.data.get("cancel_current") != expected:
                        return Response({"status_code": 409, "status_text": "Unsubscribe from your current plan to continue.",
                                         "cancel_current": expected, "current_plan_name": current.get("plan_name")},
                                        status=409)
                    if chosen_plan["requires_checkout"]:
                        validated_checkout = validate_checkout_plan(chosen_plan)
                    prepare_existing_checkout(admin)
                    admin = cancel_for_plan_change(admin, current)
                if chosen_plan["requires_checkout"]:
                    checkout = start_checkout(admin, chosen_plan, validated_checkout)
                    return Response({"status_code": 200, "plan": chosen_plan, **checkout})
                prepare_existing_checkout(admin)
                subscription = activate_free_plan(admin, chosen_plan)
                return Response({
                    "status_code": 200,
                    "status_text": f"{chosen_plan['name']} is active.",
                    "plan_active": True,
                    "plan": chosen_plan,
                    "subscription": subscription,
                })
            except RecurringBillingError as exc:
                return error_response(str(exc), exc.status)

        if service == "verify_subscription":
            return error_response("Open the pricing page to authorize monthly autopay.", 410)

        return error_response("Unknown billing service.", 400)


class BigBurryWebhook(APIView):
    """Acknowledge callbacks for the retired one-time checkout."""
    authentication_classes = []
    permission_classes = []

    def post(self, request):
        return Response(status=204)
