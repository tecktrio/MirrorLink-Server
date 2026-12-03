import re
import secrets
from datetime import datetime, timedelta, timezone
from functools import lru_cache

from rest_framework.response import Response

from .models import db


PAIRING_LIFETIME_SECONDS = 120
TOKEN_PATTERN = re.compile(r"[A-Za-z0-9_-]{32}")


@lru_cache(maxsize=1)
def pairing_sessions():
    sessions = db["screen_pairing_sessions"]
    sessions.create_index("expires_at", expireAfterSeconds=0)
    return sessions


def valid_token(value):
    return isinstance(value, str) and TOKEN_PATTERN.fullmatch(value) is not None


def start_pairing(data):
    sessions = pairing_sessions()
    previous_code = data.get("previous_code")
    previous_key = data.get("previous_key")
    if valid_token(previous_code) and valid_token(previous_key):
        sessions.delete_one({"_id": previous_code, "viewer_key": previous_key})

    code = secrets.token_urlsafe(24)
    viewer_key = secrets.token_urlsafe(24)
    expires_at = datetime.now(timezone.utc) + timedelta(seconds=PAIRING_LIFETIME_SECONDS)
    sessions.insert_one({"_id": code, "viewer_key": viewer_key, "expires_at": expires_at})
    return Response({"code": code, "viewer_key": viewer_key})


def pairing_status(data):
    code = data.get("code")
    viewer_key = data.get("viewer_key")
    if not valid_token(code) or not valid_token(viewer_key):
        return Response({"status_text": "Invalid pairing session."}, status=400)

    session = pairing_sessions().find_one({
        "_id": code,
        "viewer_key": viewer_key,
        "expires_at": {"$gt": datetime.now(timezone.utc)},
    }, {"mirror_id": 1})
    if session is None:
        return Response({"status_text": "Pairing code expired."}, status=410)
    return Response({"mirror_id": session.get("mirror_id")})


def claim_pairing(code, mirror_id):
    if not valid_token(code):
        return Response({"status_text": "Scan a ScreenPilot pairing QR code."}, status=400)

    now = datetime.now(timezone.utc)
    result = pairing_sessions().update_one({
        "_id": code,
        "expires_at": {"$gt": now},
        "mirror_id": {"$exists": False},
    }, {"$set": {
        "mirror_id": str(mirror_id),
        "expires_at": now + timedelta(seconds=PAIRING_LIFETIME_SECONDS),
    }})
    if not result.matched_count:
        return Response({"status_text": "This code expired or has already been used. Scan the current QR code on the TV."}, status=409)
    return Response({"mirror_id": str(mirror_id)})
