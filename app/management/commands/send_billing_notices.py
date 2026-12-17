"""Retry pending subscription emails after a mail delivery failure."""
import time

from django.core.management.base import BaseCommand

from app.billing_notifications import deliver_notice, outbox


class Command(BaseCommand):
    help = "Retry pending ScreenPilot subscription emails."

    def handle(self, *args, **options):
        pending = outbox.find({"sent_at": None, "$or": [
            {"lease_until": {"$exists": False}}, {"lease_until": {"$lte": time.time()}},
        ]}, {"_id": 1}).sort("created_at", 1).limit(100)
        for notice in pending:
            deliver_notice(notice["_id"])
