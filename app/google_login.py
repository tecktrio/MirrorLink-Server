"""Verify Google credentials and sign in existing ScreenPilot tenants."""
import json
import os
import re
import secrets
from pathlib import Path

from django.conf import settings

from google.auth.exceptions import GoogleAuthError, TransportError
from google.auth.transport.requests import Request
from google.oauth2 import id_token
from pymongo import ReturnDocument

from .models import administrators_collection


def google_client_id():
    return os.getenv('GOOGLE_TENANT_CLIENT_ID', '').strip() or google_web_credentials().get('client_id', '')


def google_web_credentials():
    path = os.getenv('GOOGLE_TENANT_CLIENT_SECRET_FILE', '').strip()
    root = Path(settings.BASE_DIR)
    paths = [root / path] if path else sorted(root.glob('client_secret*.apps.googleusercontent.com.json'))
    if len(paths) != 1:
        return {}
    try:
        credentials = json.loads(paths[0].read_text(encoding='utf-8'))['web']
    except (OSError, ValueError, KeyError, TypeError):
        return {}
    if not isinstance(credentials, dict) or not all(
        isinstance(credentials.get(key), str) and credentials[key]
        for key in ('client_id', 'client_secret')
    ):
        return {}
    return credentials


def authenticate_google_tenant(credential, client_id):
    if not isinstance(credential, str) or not 0 < len(credential) <= 8192:
        return None
    transport = Request()

    def fetch_certificate(*args, **kwargs):
        return transport(*args, **kwargs, timeout=5)

    try:
        claims = id_token.verify_oauth2_token(credential, fetch_certificate, client_id)
    except TransportError:
        raise
    except (ValueError, GoogleAuthError):
        return None

    subject = claims.get('sub')
    email = str(claims.get('email') or '').strip().lower()
    if not isinstance(subject, str) or not 0 < len(subject) <= 255 or claims.get('email_verified') is not True:
        return None

    linked = list(administrators_collection.find({'google_subject': subject}).limit(2))
    if linked:
        return linked[0] if len(linked) == 1 and not linked[0].get('is_superadmin') else None

    # Google is authoritative for Gmail and managed Google Workspace addresses.
    if not re.fullmatch(r'[^@\s]+@[^@\s]+\.[^@\s]+', email) or not (
        email.endswith('@gmail.com') or claims.get('hd')
    ):
        return None

    matches = list(administrators_collection.find({'email_id': email}).limit(2))
    if len(matches) != 1 or matches[0].get('is_superadmin'):
        return None
    return administrators_collection.find_one_and_update(
        {'_id': matches[0]['_id'], 'email_id': email, 'is_superadmin': {'$ne': True},
         '$or': [{'google_subject': {'$exists': False}}, {'google_subject': subject}]},
        {'$set': {'google_subject': subject}},
        return_document=ReturnDocument.AFTER,
    )


def google_tenant_login_key(tenant):
    if tenant.get('login_key'):
        return tenant['login_key']
    identity = {'_id': tenant['_id'], 'google_subject': tenant['google_subject'],
                'is_superadmin': {'$ne': True}}
    updated = administrators_collection.find_one_and_update(
        {**identity, 'login_key': {'$in': [None, '']}},
        {'$set': {'login_key': secrets.token_urlsafe(32)}},
        return_document=ReturnDocument.AFTER,
    ) or administrators_collection.find_one(identity, {'login_key': 1})
    return (updated or {}).get('login_key')
