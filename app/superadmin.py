"""Superadmin API for multi-tenant management, screens, contents, plans, and subscription tracking."""
import base64
import hashlib
import hmac
import json
import os
import re
import time

from bson import ObjectId
from django.conf import settings
from django.contrib.auth.hashers import check_password
from rest_framework.response import Response
from rest_framework.views import APIView

from s3_config import delete_file_from_s3
from .recurring_billing import RecurringBillingError, create_razorpay_plan, delete_razorpay_plan
from .billing import (
    FREE_PLAN,
    PLANS,
    administrator_ids,
    get_plan_by_id,
    get_user_plan,
    plan_capacity,
)
from .models import (
    administrators_collection,
    content_collection,
    menus_collection,
    mirror_collection,
    plans_collection,
    sites_collection,
    users_collection,
)
from .live_hls import playback_status
from . import enquiries, freestreamer
from .playlist_content import MENU_ARTWORK_FIELDS, find_playlist_content, menu_as_content
from .site_resources import owner_references
from .views import format_mirror_doc, serialize_doc, with_content_preview

TOKEN_TTL_SECONDS = 86400  # 24 hours


def _signing_secret():
    return (os.environ.get('SUPERADMIN_SECRET') or settings.SECRET_KEY or 'mirrorlink-superadmin').encode('utf-8')


def _sign_token(payload):
    body = base64.urlsafe_b64encode(json.dumps(payload, separators=(',', ':')).encode('utf-8')).decode('ascii').rstrip('=')
    sig = hmac.new(_signing_secret(), body.encode('utf-8'), hashlib.sha256).hexdigest()
    return f'{body}.{sig}'


def _verify_token(token):
    if not isinstance(token, str) or '.' not in token:
        return None
    body, sig = token.rsplit('.', 1)
    expected = hmac.new(_signing_secret(), body.encode('utf-8'), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected):
        return None
    try:
        padded = body + '=' * (-len(body) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded.encode('ascii')).decode('utf-8'))
    except Exception:
        return None
    if not isinstance(payload, dict) or payload.get('exp', 0) < time.time():
        return None
    return payload


def _authenticate_credentials(email, password):
    email_norm = str(email or '').strip().lower()
    raw_password = str(password or '')
    if not email_norm or not raw_password:
        return None

    env_email = (os.environ.get('SUPERADMIN_EMAIL') or '').strip().lower()
    env_password = os.environ.get('SUPERADMIN_PASSWORD')
    if env_password and email_norm == env_email and hmac.compare_digest(raw_password, env_password):
        return {'email': env_email, 'name': os.environ.get('SUPERADMIN_NAME', 'Superadmin'), 'role': 'superadmin'}

    admin = administrators_collection.find_one({
        'is_superadmin': True,
        '$or': [{'email': email_norm}, {'username': email_norm}],
    })
    if admin and check_password(raw_password, admin.get('password_hash', '')):
        return {
            'id': str(admin['_id']),
            'email': admin.get('email') or admin.get('username') or email_norm,
            'name': admin.get('full_name') or admin.get('username') or 'Superadmin',
            'role': 'superadmin',
        }
    return None


def _get_superadmin(request):
    auth_header = request.META.get('HTTP_AUTHORIZATION', '')
    token = ''
    if auth_header.startswith('Bearer '):
        token = auth_header[7:].strip()
    if not token:
        token = request.data.get('token') or ''
    return _verify_token(token)


def _safe_int(val, default, minimum=1, maximum=100):
    try:
        parsed = int(val)
        return max(minimum, min(maximum, parsed))
    except (TypeError, ValueError):
        return default


def _tenant_email(admin):
    for value in (admin.get('email_id'), admin.get('email'), admin.get('username')):
        if isinstance(value, str) and re.fullmatch(r'[^\s@?#]+@[^\s@?#]+', value.strip()):
            return value.strip()
    return ''


def _sanitize_tenant(admin_doc):
    sub = dict(admin_doc.get('subscription') or {})
    plan = get_user_plan(admin_doc) or FREE_PLAN
    return {
        '_id': str(admin_doc['_id']),
        'username': admin_doc.get('username') or '',
        'email': _tenant_email(admin_doc),
        'full_name': admin_doc.get('full_name') or admin_doc.get('name') or admin_doc.get('username') or '',
        'phone': admin_doc.get('phone') or '',
        'is_superadmin': bool(admin_doc.get('is_superadmin')),
        'created_at': admin_doc.get('created_at'),
        'subscription': serialize_doc(sub),
        'plan': {
            'plan_id': plan.get('plan_id'),
            'name': plan.get('name'),
            'amount': plan.get('amount', 0),
            'currency': plan.get('currency', 'INR'),
            'period': plan.get('period', 'monthly'),
        },
        'subscription_status': sub.get('status') or ('active' if plan.get('amount', 0) > 0 else 'free'),
    }


def _old_plan_summary(subscription):
    return {
        'plan_id': subscription['plan_id'],
        'name': 'Old',
        'amount': subscription.get('amount') or 0,
        'currency': subscription.get('currency') or 'INR',
        'period': subscription.get('period') or 'monthly',
    }


def _tenant_lookup_map(include_contact=False):
    mapping = {}
    fields = {'username': 1, 'email': 1, 'email_id': 1, 'full_name': 1, 'name': 1}
    if include_contact:
        fields['phone'] = 1
    for admin in administrators_collection.find({}, fields):
        info = {
            '_id': str(admin['_id']),
            'name': admin.get('full_name') or admin.get('name') or admin.get('username') or admin.get('email') or 'Unknown',
            'email': _tenant_email(admin),
        }
        if include_contact:
            info['phone'] = str(admin.get('phone') or '')
        mapping[str(admin['_id'])] = info
    return mapping


def _site_lookup_map():
    mapping = {}
    for site in sites_collection.find({}, {'site_name': 1}):
        mapping[str(site['_id'])] = site.get('site_name') or 'Unnamed Site'
    return mapping


def _all_db_plans():
    docs = list(plans_collection.find({}))
    if not docs:
        docs = PLANS
    result = []
    for doc in docs:
        plan = {**doc, **plan_capacity(doc)}
        plan.pop('mirrors_per_site', None)
        result.append(serialize_doc(plan))
    if not any(plan.get('plan_id') == FREE_PLAN['plan_id'] for plan in result):
        result.append({**FREE_PLAN, 'is_builtin_default': True})
    return sorted(result, key=lambda p: float(p.get('amount') or 0))


class Superadmin(APIView):
    def post(self, request):
        service = request.data.get('service')

        if service == 'login':
            admin = _authenticate_credentials(request.data.get('email'), request.data.get('password'))
            if not admin:
                return Response({'status_code': 401, 'status_text': 'Invalid superadmin credentials.'}, status=401)
            payload = {**admin, 'exp': int(time.time()) + TOKEN_TTL_SECONDS}
            return Response({
                'status_code': 200,
                'status_text': 'ok',
                'token': _sign_token(payload),
                'admin': admin,
            })

        session = _get_superadmin(request)
        if not session:
            return Response({'status_code': 401, 'status_text': 'Superadmin authentication required.'}, status=401)

        if service in (
            'ListFreeStreamer', 'InitializeFreeStreamer', 'UploadFreeStreamerMedia',
            'SaveFreeStreamerDraft', 'PublishFreeStreamer', 'SetFreeStreamerActive',
        ):
            if not os.environ.get('SUPERADMIN_SECRET'):
                return freestreamer.response(503, 'Configure SUPERADMIN_SECRET to manage FreeStreamer.')
            return freestreamer.manage(service, request)

        if service == 'ListEnquiries':
            if not os.environ.get('SUPERADMIN_SECRET'):
                return Response({
                    'status_code': 503,
                    'status_text': 'Configure SUPERADMIN_SECRET to view enquiries.',
                }, status=503)
            return enquiries.list_enquiries(request)

        if service == 'VerifySession':
            return Response({'status_code': 200, 'status_text': 'ok', 'admin': session})

        if service == 'GetDashboardOverview':
            admins = list(administrators_collection.find({}))
            mirrors = list(mirror_collection.find({}))
            sites_count = sites_collection.count_documents({})
            contents_count = content_collection.count_documents({})
            menus_count = menus_collection.count_documents({})

            now = time.time()
            online_screens = 0
            active_screens = 0
            for m in mirrors:
                formatted = format_mirror_doc(m)
                if formatted.get('is_active'):
                    active_screens += 1
                if formatted.get('is_online'):
                    online_screens += 1

            active_paid_subs = 0
            estimated_mrr_inr = 0.0
            catalog = {plan['plan_id']: plan for plan in _all_db_plans() if plan.get('plan_id')}
            plan_breakdown = {
                plan_id: {'plan_id': plan_id, 'name': plan['name'], 'count': 0, 'amount': plan.get('amount', 0)}
                for plan_id, plan in catalog.items() if plan.get('is_active') is not False
            }
            old_count = 0
            tenant_rows = []
            for a in admins:
                t = _sanitize_tenant(a)
                sub = a.get('subscription') or {}
                stored_id = sub.get('plan_id')
                if stored_id and stored_id not in catalog:
                    old_count += 1
                    t['plan'] = _old_plan_summary(sub)
                else:
                    plan_id = stored_id or t['plan']['plan_id']
                    plan = catalog.get(plan_id) or t['plan']
                    row = plan_breakdown.setdefault(plan_id, {
                        'plan_id': plan_id, 'name': plan['name'], 'count': 0, 'amount': plan['amount'],
                    })
                    row['count'] += 1

                sub_active = sub.get('status') == 'active' and (not sub.get('current_end') or sub['current_end'] > now)
                if sub_active and float(t['plan']['amount'] or 0) > 0:
                    active_paid_subs += 1
                    estimated_mrr_inr += float(t['plan']['amount'] or 0)
                tenant_rows.append(t)

            if old_count:
                plan_breakdown[None] = {'plan_id': None, 'name': 'Old', 'count': old_count, 'amount': None}

            tenant_rows.sort(key=lambda x: str(x.get('created_at') or x['_id']), reverse=True)
            return Response({
                'status_code': 200,
                'status_text': 'ok',
                'metrics': {
                    'total_tenants': len(admins),
                    'active_paid_subscriptions': active_paid_subs,
                    'estimated_mrr_inr': round(estimated_mrr_inr, 2),
                    'total_sites': sites_count,
                    'total_screens': len(mirrors),
                    'active_screens': active_screens,
                    'online_screens': online_screens,
                    'total_contents': contents_count,
                    'total_menus': menus_count,
                },
                'plan_breakdown': list(plan_breakdown.values()),
                'recent_tenants': tenant_rows[:6],
            })

        if service == 'ListTenants':
            search = str(request.data.get('search') or '').strip().lower()
            plan_filter = str(request.data.get('plan_filter') or 'all').strip()
            status_filter = str(request.data.get('status_filter') or 'all').strip().lower()
            page = _safe_int(request.data.get('page'), 1, 1, 10000)
            limit = _safe_int(request.data.get('limit'), 25, 1, 200)

            sites_by_owner = {}
            for s in sites_collection.find({}, {'administrator_id': 1}):
                oid = str(s.get('administrator_id') or '')
                sites_by_owner[oid] = sites_by_owner.get(oid, 0) + 1

            screens_by_owner = {}
            online_by_owner = {}
            for m in mirror_collection.find({}, {'administrator_id': 1, 'is_active': 1, 'status': 1, 'last_viewer_seen_at': 1}):
                oid = str(m.get('administrator_id') or '')
                screens_by_owner[oid] = screens_by_owner.get(oid, 0) + 1
                if format_mirror_doc(m).get('is_online'):
                    online_by_owner[oid] = online_by_owner.get(oid, 0) + 1

            contents_by_owner = {}
            for c in content_collection.find({}, {'administrator_id': 1}):
                oid = str(c.get('administrator_id') or '')
                contents_by_owner[oid] = contents_by_owner.get(oid, 0) + 1

            menus_by_owner = {}
            for mn in menus_collection.find({}, {'administrator_id': 1}):
                oid = str(mn.get('administrator_id') or '')
                menus_by_owner[oid] = menus_by_owner.get(oid, 0) + 1

            items = []
            for admin in administrators_collection.find({}).sort('_id', -1):
                t = _sanitize_tenant(admin)
                oid = t['_id']
                t['sites_count'] = sites_by_owner.get(oid, 0)
                t['screens_count'] = screens_by_owner.get(oid, 0)
                t['online_screens_count'] = online_by_owner.get(oid, 0)
                t['contents_count'] = contents_by_owner.get(oid, 0)
                t['menus_count'] = menus_by_owner.get(oid, 0)

                if search:
                    haystack = f"{t['full_name']} {t['username']} {t['email']} {t['phone']} {oid}".lower()
                    if search not in haystack:
                        continue
                if plan_filter != 'all' and t['plan']['plan_id'] != plan_filter:
                    continue
                if status_filter != 'all' and str(t['subscription_status']).lower() != status_filter:
                    continue
                items.append(t)

            total = len(items)
            start = (page - 1) * limit
            return Response({
                'status_code': 200,
                'status_text': 'ok',
                'total': total,
                'page': page,
                'limit': limit,
                'data': items[start:start + limit],
            })

        if service == 'GetTenantDetails':
            tenant_id = request.data.get('tenant_id')
            if not tenant_id or not ObjectId.is_valid(str(tenant_id)):
                return Response({'status_code': 400, 'status_text': 'Valid tenant_id is required.'}, status=400)
            admin = administrators_collection.find_one({'_id': ObjectId(str(tenant_id))})
            if not admin:
                return Response({'status_code': 404, 'status_text': 'Tenant not found.'}, status=404)

            owner_ids = administrator_ids(admin['_id'])
            site_map = _site_lookup_map()
            sites = [serialize_doc(s) for s in sites_collection.find({'administrator_id': {'$in': owner_ids}}).sort('_id', -1)]
            screens = []
            for m in mirror_collection.find({'administrator_id': {'$in': owner_ids}}).sort('_id', -1):
                fm = format_mirror_doc(m)
                fm['site_name'] = site_map.get(str(m.get('site_id') or ''), 'Unassigned')
                screens.append(fm)

            contents = [
                serialize_doc(with_content_preview(c))
                for c in content_collection.find({'administrator_id': {'$in': owner_ids}}).sort('_id', -1)
            ]
            menus = []
            for mn in menus_collection.find({'administrator_id': {'$in': owner_ids}}, MENU_ARTWORK_FIELDS).sort('_id', -1):
                entry = menu_as_content(mn)
                if entry:
                    menus.append(serialize_doc(entry))

            tenant = _sanitize_tenant(admin)
            subscription = admin.get('subscription') or {}
            stored_id = subscription.get('plan_id')
            if stored_id and not any(plan.get('plan_id') == stored_id for plan in _all_db_plans()):
                tenant['plan'] = _old_plan_summary(subscription)

            return Response({
                'status_code': 200,
                'status_text': 'ok',
                'tenant': tenant,
                'sites': sites,
                'screens': screens,
                'contents': contents,
                'menus': menus,
            })

        if service == 'UpdateTenantSubscription':
            tenant_id = request.data.get('tenant_id')
            plan_id = request.data.get('plan_id')
            status = str(request.data.get('status') or 'active').strip().lower()
            duration_days = _safe_int(request.data.get('duration_days'), 30, 1, 3650)

            if not tenant_id or not ObjectId.is_valid(str(tenant_id)):
                return Response({'status_code': 400, 'status_text': 'Valid tenant_id is required.'}, status=400)
            admin = administrators_collection.find_one({'_id': ObjectId(str(tenant_id))})
            if not admin:
                return Response({'status_code': 404, 'status_text': 'Tenant not found.'}, status=404)

            plan = get_plan_by_id(plan_id)
            if not plan:
                return Response({'status_code': 404, 'status_text': 'Plan not found.'}, status=404)

            now = int(time.time())
            existing_sub = dict(admin.get('subscription') or {})
            updated_sub = {
                **existing_sub,
                'plan_id': plan['plan_id'],
                'plan_name': plan['name'],
                'status': status,
                'current_start': now,
                'current_end': now + (duration_days * 86400) if status == 'active' else now,
                'updated_by_superadmin': session.get('email'),
                'updated_at': now,
            }
            administrators_collection.update_one({'_id': admin['_id']}, {'$set': {'subscription': updated_sub}})
            users_collection.update_one({'_id': admin['_id']}, {'$set': {'subscription': updated_sub}}, upsert=True)
            refreshed = administrators_collection.find_one({'_id': admin['_id']})
            return Response({'status_code': 200, 'status_text': 'Subscription updated.', 'tenant': _sanitize_tenant(refreshed)})

        if service == 'GetScreenDetails':
            screen_id = request.data.get('mirror_id')
            if not isinstance(screen_id, str) or not screen_id or len(screen_id) > 120:
                return Response({'status_code': 400, 'status_text': 'Valid mirror_id is required.'}, status=400)
            fields = ('mirror_name', 'mirror_description', 'screen_type', 'mirror_width', 'mirror_height',
                      'is_active', 'status', 'last_viewer_seen_at', 'administrator_id', 'site_id',
                      'token_display', 'live_hls', 'playback_state')
            mirror = mirror_collection.find_one({'_id': {'$in': owner_references(screen_id)}},
                                                {field: 1 for field in fields})
            if not mirror:
                return Response({'status_code': 404, 'status_text': 'Screen not found.'}, status=404)

            owner_id = mirror.get('administrator_id')
            owner = administrators_collection.find_one(
                {'_id': {'$in': owner_references(owner_id)}},
                {'username': 1, 'email': 1, 'email_id': 1, 'phone': 1, 'full_name': 1, 'name': 1},
            ) if owner_id else None
            site_id = mirror.get('site_id')
            site = sites_collection.find_one(
                {'_id': {'$in': owner_references(site_id)}}, {'site_name': 1},
            ) if site_id else None
            formatted = format_mirror_doc(mirror)
            screen = {key: formatted.get(key) for key in (
                '_id', 'mirror_name', 'mirror_description', 'screen_type', 'mirror_width', 'mirror_height',
                'is_online', 'is_active', 'last_viewer_seen_at',
            )}
            screen['site_name'] = (site or {}).get('site_name') or 'Unassigned'
            tenant = None
            if owner:
                tenant = {
                    '_id': str(owner['_id']),
                    'name': owner.get('full_name') or owner.get('name') or owner.get('username') or owner.get('email') or 'Unnamed account',
                    'email': _tenant_email(owner),
                    'phone': str(owner.get('phone') or ''),
                }
            playback = {'checked_at': time.time(), 'state': 'offline'}
            if screen['is_online']:
                if screen['screen_type'] == 'token':
                    display = mirror.get('token_display') or {}
                    playback.update(state='token', number=display.get('number'),
                                    template=(display.get('template') or {}).get('name'))
                else:
                    live = playback_status(mirror)
                    playback['state'] = live['state']
                    if live['available']:
                        playback['state'] = 'paused' if mirror.get('playback_state') == 'paused' else 'live'
                        content_id = (mirror.get('live_hls') or {}).get('content_id')
                        if content_id and ObjectId.is_valid(content_id):
                            content = find_playlist_content(ObjectId(content_id), owner_id)
                            playback['content'] = {
                                'title': (content or {}).get('content_title') or 'Untitled content',
                                'format': (content or {}).get('content_format') or '',
                            }
            return Response({'status_code': 200, 'status_text': 'ok', 'screen': screen,
                             'tenant': tenant, 'playback': playback})

        if service == 'ListAllScreens':
            search = str(request.data.get('search') or '').strip().lower()
            status_filter = str(request.data.get('status_filter') or 'all').strip().lower()
            tenant_id = str(request.data.get('tenant_id') or '').strip()
            page = _safe_int(request.data.get('page'), 1, 1, 10000)
            limit = _safe_int(request.data.get('limit'), 30, 1, 200)

            presence_only = request.data.get('presence_only') is True
            tenants = _tenant_lookup_map(include_contact=presence_only)
            sites = _site_lookup_map()
            items = []
            for m in mirror_collection.find({}).sort('_id', -1):
                fm = format_mirror_doc(m)
                owner_id = str(m.get('administrator_id') or '')
                if tenant_id and owner_id != tenant_id:
                    continue
                owner = tenants.get(owner_id, {'name': 'Unknown', 'email': ''})
                fm['tenant_id'] = owner_id
                fm['tenant_name'] = owner['name']
                fm['tenant_email'] = owner['email']
                fm['site_name'] = sites.get(str(m.get('site_id') or ''), 'Unassigned')
                fm['contents_count'] = len(m.get('contents') or [])
                fm['timeslots_count'] = len(m.get('timeslots') or [])

                if status_filter == 'online' and not fm.get('is_online'):
                    continue
                if status_filter == 'offline' and (not fm.get('is_active') or fm.get('is_online')):
                    continue
                if status_filter == 'active' and not fm.get('is_active'):
                    continue
                if status_filter == 'inactive' and fm.get('is_active'):
                    continue
                if search:
                    haystack = f"{fm.get('mirror_name', '')} {fm.get('_id', '')} {fm['tenant_name']} {fm['tenant_email']} {fm['site_name']}".lower()
                    if search not in haystack:
                        continue
                if presence_only:
                    fm = {
                        key: fm.get(key) for key in (
                            '_id', 'mirror_name', 'screen_type', 'site_name', 'tenant_id',
                            'tenant_name', 'tenant_email', 'last_viewer_seen_at',
                        )
                    }
                    fm['tenant_phone'] = owner.get('phone', '')
                items.append(fm)

            total = len(items)
            start = (page - 1) * limit
            return Response({
                'status_code': 200,
                'status_text': 'ok',
                'total': total,
                'page': page,
                'limit': limit,
                'data': items[start:start + limit],
            })

        if service == 'ToggleScreenStatus':
            mirror_id = request.data.get('mirror_id')
            if not mirror_id or not ObjectId.is_valid(str(mirror_id)):
                return Response({'status_code': 400, 'status_text': 'Valid mirror_id is required.'}, status=400)
            is_active = bool(request.data.get('is_active'))
            result = mirror_collection.update_one(
                {'_id': ObjectId(str(mirror_id)), 'screen_type': {'$ne': freestreamer.SCREEN_TYPE}},
                {'$set': {'is_active': is_active, 'status': 'active' if is_active else 'inactive'}},
            )
            if not result.matched_count:
                return Response({'status_code': 404, 'status_text': 'Screen not found.'}, status=404)
            return Response({'status_code': 200, 'status_text': 'ok', 'is_active': is_active})

        if service == 'ListAllContents':
            search = str(request.data.get('search') or '').strip().lower()
            format_filter = str(request.data.get('format_filter') or 'all').strip().lower()
            tenant_id = str(request.data.get('tenant_id') or '').strip()
            page = _safe_int(request.data.get('page'), 1, 1, 10000)
            limit = _safe_int(request.data.get('limit'), 36, 1, 200)

            tenants = _tenant_lookup_map()
            items = []
            start = (page - 1) * limit
            total = 0

            def collect(item, owner_id, owner, preview=False):
                nonlocal total
                if start <= total < start + limit:
                    doc = serialize_doc(with_content_preview(item) if preview else item)
                    doc['tenant_id'] = owner_id
                    doc['tenant_name'] = owner['name']
                    doc['tenant_email'] = owner['email']
                    items.append(doc)
                total += 1

            for c in content_collection.find({}).sort('_id', -1):
                owner_id = str(c.get('administrator_id') or '')
                if tenant_id and owner_id != tenant_id:
                    continue
                fmt = str(c.get('content_format') or '').lower()
                is_vid = fmt in {'mp4', 'mov', 'webm', 'm4v', 'avi', 'mkv', 'ogg', 'ogv'} or 'video' in fmt
                if format_filter == 'videos' and not is_vid:
                    continue
                if format_filter == 'images' and (is_vid or fmt == 'menu'):
                    continue
                if format_filter == 'menus':
                    continue

                owner = tenants.get(owner_id, {'name': 'Unknown', 'email': ''})
                title = str(c.get('content_title') or '')
                if search:
                    haystack = f"{title} {fmt} {owner['name']} {owner['email']}".lower()
                    if search not in haystack:
                        continue
                collect(c, owner_id, owner, preview=True)

            if format_filter in ('all', 'menus'):
                for mn in menus_collection.find({}, MENU_ARTWORK_FIELDS).sort('_id', -1):
                    owner_id = str(mn.get('administrator_id') or '')
                    if tenant_id and owner_id != tenant_id:
                        continue
                    entry = menu_as_content(mn)
                    if not entry:
                        continue
                    owner = tenants.get(owner_id, {'name': 'Unknown', 'email': ''})
                    if search:
                        haystack = f"{entry.get('content_title', '')} menu {owner['name']} {owner['email']}".lower()
                        if search not in haystack:
                            continue
                    collect(entry, owner_id, owner)

            return Response({
                'status_code': 200,
                'status_text': 'ok',
                'total': total,
                'page': page,
                'limit': limit,
                'data': items,
            })

        if service == 'DeleteContentAsSuperadmin':
            content_id = request.data.get('content_id')
            if not content_id or not ObjectId.is_valid(str(content_id)):
                return Response({'status_code': 400, 'status_text': 'Valid content_id is required.'}, status=400)
            oid = ObjectId(str(content_id))
            content = content_collection.find_one({'_id': oid})
            if not content:
                return Response({'status_code': 404, 'status_text': 'Content not found.'}, status=404)
            if content.get('administrator_id') == freestreamer.OWNER_ID:
                return freestreamer.response(409, 'FreeStreamer media is managed separately.')
            for field in ('content_url', 'thumbnail_url'):
                if content.get(field):
                    try:
                        delete_file_from_s3(content[field])
                    except Exception:
                        pass
            mirror_collection.update_many({}, {'$pull': {'contents': oid, 'library_contents': str(oid)}})
            content_collection.delete_one({'_id': oid})
            return Response({'status_code': 200, 'status_text': 'Content deleted.'})

        if service == 'ListPlans':
            plans = _all_db_plans()
            counts = {}
            for admin in administrators_collection.find({}, {'subscription': 1}):
                pid = (get_user_plan(admin) or FREE_PLAN).get('plan_id')
                if pid:
                    counts[pid] = counts.get(pid, 0) + 1
            for p in plans:
                p['subscribers_count'] = counts.get(p.get('plan_id'), 0)
            return Response({'status_code': 200, 'status_text': 'ok', 'data': plans})

        if service == 'SavePlan':
            name = str(request.data.get('name') or '').strip()
            if not name:
                return Response({'status_code': 400, 'status_text': 'name is required.'}, status=400)
            period = str(request.data.get('period') or 'monthly')
            raw_oid = str(request.data.get('_id') or '').strip()
            plan_id = str(request.data.get('plan_id') or '').strip()

            existing = None
            if raw_oid and ObjectId.is_valid(raw_oid):
                existing = plans_collection.find_one({'_id': ObjectId(raw_oid)})
            if not existing and plan_id:
                existing = plans_collection.find_one({'plan_id': plan_id})
            if existing:
                plan_id = existing.get('plan_id') or plan_id
            if not plan_id:
                slug = re.sub(r'[^a-z0-9]+', '-', name.lower()).strip('-') or f'plan-{int(time.time())}'
                plan_id = f'mirrorlink-{slug}-{period}'
            existing = existing or {}

            def read_limit(key, previous):
                value = request.data.get(key, previous)
                if value is None or str(value).strip().lower() in ('', 'unlimited'):
                    return None
                text = str(value).strip()
                if not re.fullmatch(r'[0-9]{1,19}', text) or int(text) > 2**63 - 1:
                    raise ValueError(key)
                return int(text)

            try:
                amount = float(request.data.get('amount', 0))
            except (TypeError, ValueError):
                return Response({'status_code': 400, 'status_text': 'Invalid amount.'}, status=400)

            previous_limits = {**existing, **plan_capacity(existing)} if existing else {}
            fields = {'sites': 'Site limit', 'max_mirrors': 'Total screen limit',
                      'contents_per_mirror': 'Content per screen limit', 'total_contents': 'Total content limit'}
            try:
                capacity = {key: read_limit(key, previous_limits.get(key)) for key in fields}
            except ValueError as exc:
                return Response({'status_code': 400,
                                 'status_text': f'{fields[exc.args[0]]} must be a non-negative whole number or unlimited.'}, status=400)

            benefits = request.data.get('benefits')
            if isinstance(benefits, str):
                benefits = [b.strip() for b in benefits.splitlines() if b.strip()]
            elif not isinstance(benefits, list):
                benefits = []

            razorpay_plan_id = str(request.data.get('razorpay_plan_id') or existing.get('razorpay_plan_id') or '').strip()
            currency = str(request.data.get('currency') or 'INR').upper()
            period = str(request.data.get('period') or 'monthly')
            interval = _safe_int(request.data.get('interval'), 1, 1, 12)
            description = str(request.data.get('description') or '')
            warning = ''

            pricing_changed = (
                float(existing.get('amount') or 0) != round(amount, 2)
                or str(existing.get('currency') or 'INR').upper() != currency
                or str(existing.get('period') or 'monthly') != period
                or int(existing.get('interval') or 1) != interval
            )
            explicit_unchanged = razorpay_plan_id and razorpay_plan_id == str(existing.get('razorpay_plan_id') or '')
            should_create_razorpay = round(amount, 2) > 0 and (not razorpay_plan_id or (existing and pricing_changed and explicit_unchanged))

            if should_create_razorpay:
                try:
                    razorpay_plan_id = create_razorpay_plan({
                        'plan_id': plan_id,
                        'name': name,
                        'amount': round(amount, 2),
                        'currency': currency,
                        'period': period,
                        'interval': interval,
                        'description': description,
                    })
                except RecurringBillingError as exc:
                    warning = f'Saved locally, but Razorpay plan sync skipped: {exc}'

            now = int(time.time())
            doc = {
                'plan_id': plan_id,
                'name': name,
                'amount': round(amount, 2),
                'currency': currency,
                'period': period,
                'interval': interval,
                'razorpay_plan_id': razorpay_plan_id,
                **capacity,
                'description': description,
                'benefits': benefits,
                'is_active': request.data.get('is_active', True) is not False,
                'updated_at': now,
            }
            if existing.get('_id'):
                plans_collection.update_one({'_id': existing['_id']}, {'$set': doc, '$unset': {'mirrors_per_site': ''}})
            else:
                plans_collection.update_one(
                    {'plan_id': plan_id},
                    {'$set': doc, '$setOnInsert': {'created_at': now}},
                    upsert=True,
                )
            resp = {'status_code': 200, 'status_text': 'Plan saved.', 'data': doc}
            if warning:
                resp['warning'] = warning
            return Response(resp)

        if service == 'DeletePlan':
            plan_id = str(request.data.get('plan_id') or '').strip()
            if not plan_id:
                return Response({'status_code': 400, 'status_text': 'plan_id is required.'}, status=400)
            query = {'$or': [{'plan_id': plan_id}, *([{'_id': ObjectId(plan_id)}] if ObjectId.is_valid(plan_id) else [])]}
            existing = plans_collection.find_one(query)
            if not existing:
                return Response({'status_code': 404, 'status_text': 'Plan not found.'}, status=404)
            warning = ''
            rzp_plan_id = str(existing.get('razorpay_plan_id') or '').strip()
            if rzp_plan_id:
                try:
                    delete_razorpay_plan(rzp_plan_id)
                except RecurringBillingError:
                    warning = (
                        f'Deleted "{existing.get("name") or plan_id}" from database. '
                        f'Note: Razorpay does not support deleting plans via API ({rzp_plan_id} remains inactive in Razorpay).'
                    )
            plans_collection.delete_one({'_id': existing['_id']})
            resp = {'status_code': 200, 'status_text': 'Plan deleted.'}
            if warning:
                resp['warning'] = warning
            return Response(resp)

        if service == 'ListSubscriptions':
            status_filter = str(request.data.get('status_filter') or 'all').strip().lower()
            plan_filter = str(request.data.get('plan_filter') or 'all').strip()
            search = str(request.data.get('search') or '').strip().lower()

            rows = []
            for admin in administrators_collection.find({}).sort('_id', -1):
                t = _sanitize_tenant(admin)
                sub = t['subscription']
                if status_filter != 'all' and str(t['subscription_status']).lower() != status_filter:
                    continue
                if plan_filter != 'all' and t['plan']['plan_id'] != plan_filter:
                    continue
                if search:
                    haystack = f"{t['full_name']} {t['email']} {sub.get('razorpay_subscription_id', '')} {t['plan']['name']}".lower()
                    if search not in haystack:
                        continue
                rows.append({
                    'tenant_id': t['_id'],
                    'tenant_name': t['full_name'],
                    'tenant_email': t['email'],
                    'plan_id': t['plan']['plan_id'],
                    'plan_name': t['plan']['name'],
                    'amount': t['plan']['amount'],
                    'currency': t['plan']['currency'],
                    'status': t['subscription_status'],
                    'provider_status': sub.get('provider_status') or '',
                    'razorpay_subscription_id': sub.get('razorpay_subscription_id') or '',
                    'current_start': sub.get('current_start'),
                    'current_end': sub.get('current_end'),
                    'charge_at': sub.get('charge_at'),
                    'paid_count': sub.get('paid_count', 0),
                    'total_count': sub.get('total_count'),
                    'cancel_at_cycle_end': bool(sub.get('cancel_at_cycle_end')),
                })

            return Response({'status_code': 200, 'status_text': 'ok', 'total': len(rows), 'data': rows})

        return Response({'status_code': 400, 'status_text': f'Unknown superadmin service: {service}'}, status=400)
