"""Browser-based Google OAuth for mobile clients without native OAuth credentials."""
import base64
import hashlib
import os
import re
import secrets
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from urllib.parse import urlencode

import requests
from django.http import HttpResponse, HttpResponseRedirect
from django.views.decorators.http import require_GET
from google.auth.exceptions import TransportError
from pymongo import ReturnDocument
from rest_framework.response import Response

from db_connection import db
from .billing import plan_is_active
from .google_login import authenticate_google_tenant, google_tenant_login_key, google_web_credentials
from .models import administrators_collection

_flows = db['google_mobile_login_flows']
_lifetime = timedelta(minutes=5)
_default_callback = 'https://screenpilot.bigburry.com/api/GoogleMobileCallback'


@lru_cache(maxsize=1)
def _ensure_expiry_index():
    _flows.create_index('expires_at', expireAfterSeconds=0)


def _digest(value):
    return hashlib.sha256(value.encode('ascii')).digest()


def _token(value):
    return isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9_-]{43}', value)


def _active(state):
    return {'_id': state, 'expires_at': {'$gt': datetime.now(timezone.utc)}}


def _api(status, message, **data):
    response = Response({'status_code': status, 'status_text': message, **data}, status=status)
    response['Cache-Control'] = 'no-store'
    return response


def start_mobile_google():
    credentials = google_web_credentials()
    if not credentials:
        return _api(503, 'Google sign-in is unavailable.')
    callback = os.getenv('GOOGLE_MOBILE_REDIRECT_URI') or _default_callback
    state, browser_key, poll_key, verifier = (secrets.token_urlsafe(32) for _ in range(4))
    _ensure_expiry_index()
    _flows.insert_one({
        '_id': state,
        'browser_hash': _digest(browser_key),
        'poll_hash': _digest(poll_key),
        'verifier': verifier,
        'redirect_uri': callback,
        'expires_at': datetime.now(timezone.utc) + _lifetime,
        'status': 'created',
    })
    start_url = callback.rsplit('/', 1)[0] + '/GoogleMobileBegin'
    return _api(200, 'ok', state=state, poll_key=poll_key,
                authorization_url=start_url + '?' + urlencode({'state': state, 'key': browser_key}))


@require_GET
def begin_mobile_google(request):
    state, key = request.GET.get('state'), request.GET.get('key')
    credentials = google_web_credentials()
    if not (_token(state) and _token(key) and credentials):
        return _browser_result(False)
    flow = _flows.find_one_and_update(
        {**_active(state), 'browser_hash': _digest(key), 'status': 'created'},
        {'$set': {'status': 'pending'}}, return_document=ReturnDocument.AFTER,
    )
    if not flow:
        return _browser_result(False)
    challenge = base64.urlsafe_b64encode(_digest(flow['verifier'])).decode('ascii').rstrip('=')
    query = urlencode({
        'client_id': credentials['client_id'],
        'redirect_uri': flow['redirect_uri'],
        'response_type': 'code',
        'scope': 'openid email',
        'state': state,
        'code_challenge': challenge,
        'code_challenge_method': 'S256',
        'prompt': 'select_account',
    })
    response = HttpResponseRedirect('https://accounts.google.com/o/oauth2/v2/auth?' + query)
    response.set_cookie('screenpilot_google_' + state, key, max_age=int(_lifetime.total_seconds()),
                        httponly=True, secure=True, samesite='Lax', path='/')
    return _browser_headers(response)


@require_GET
def finish_mobile_google(request):
    state = request.GET.get('state')
    if not _token(state):
        return _browser_result(False)
    cookie = 'screenpilot_google_' + state
    key = request.COOKIES.get(cookie)
    if not _token(key):
        return _browser_result(False)
    identity = {**_active(state), 'browser_hash': _digest(key)}
    flow = _flows.find_one_and_update(
        {**identity, 'status': 'pending'}, {'$set': {'status': 'exchanging'}},
    )
    if not flow:
        return _browser_result(False)

    credentials = google_web_credentials()
    code = request.GET.get('code')
    tenant = None
    if credentials and code and not request.GET.get('error'):
        try:
            token = requests.post('https://oauth2.googleapis.com/token', data={
                'client_id': credentials['client_id'],
                'client_secret': credentials['client_secret'],
                'code': code,
                'code_verifier': flow['verifier'],
                'grant_type': 'authorization_code',
                'redirect_uri': flow['redirect_uri'],
            }, timeout=10)
            token.raise_for_status()
            tenant = authenticate_google_tenant(token.json().get('id_token'), credentials['client_id'])
        except (requests.RequestException, TransportError, ValueError):
            pass

    result = {'status': 'complete', 'tenant_id': tenant['_id'],
              'google_subject': tenant['google_subject']} if tenant else {'status': 'failed'}
    _flows.update_one({**identity, 'status': 'exchanging'},
                      {'$set': result, '$unset': {'verifier': '', 'browser_hash': ''}})
    response = _browser_result(bool(tenant))
    response.delete_cookie(cookie, path='/', samesite='Lax')
    return response


def poll_mobile_google(state, key):
    if not (_token(state) and _token(key)):
        return _api(400, 'Invalid Google sign-in request.')
    identity = {**_active(state), 'poll_hash': _digest(key)}
    flow = _flows.find_one_and_delete({**identity, 'status': {'$in': ['complete', 'failed']}})
    if flow is None:
        if _flows.find_one(identity, {'_id': 1}):
            return _api(202, 'Waiting for Google sign-in.')
        return _api(410, 'Google sign-in expired. Try again.')
    if flow['status'] == 'complete':
        tenant = administrators_collection.find_one({
            '_id': flow['tenant_id'], 'google_subject': flow['google_subject'],
            'is_superadmin': {'$ne': True},
        })
        login_key = google_tenant_login_key(tenant) if tenant else None
        if login_key:
            return _api(200, 'ok', login_key=login_key, plan_active=plan_is_active(tenant))
    return _api(401, 'We couldn’t find a ScreenPilot account for the Google account you selected. '
                'Check which account you selected or create a new ScreenPilot account.')


def _browser_headers(response):
    response['Cache-Control'] = 'no-store'
    response['Referrer-Policy'] = 'no-referrer'
    return response


def _browser_result(success):
    message = ('Google sign-in complete. Return to ScreenPilot.'
               if success else 'Google sign-in could not be completed. Return to ScreenPilot to try again.')
    return _browser_headers(HttpResponse(message, content_type='text/plain; charset=utf-8'))
