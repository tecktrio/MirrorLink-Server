"""Count successful viewer requests and summarize them by site and screen."""

from collections import defaultdict
from datetime import datetime, timedelta, timezone
from hashlib import sha256

from pymongo import timeout
from pymongo.errors import PyMongoError
from rest_framework.response import Response

from .billing import administrator_ids, count_administrator_mirrors, get_user_plan_limits
from .models import mirror_collection
from .site_scope import owned_site, site_references

counters = mirror_collection.database['site_viewer_requests']
PERIODS = {'24h': (24, 'hour'), '7d': (7, 'day'), '30d': (30, 'day')}


def site_prefix(owner_id, site_id):
    key = f'{owner_id}:{site_id}'.encode()
    return sha256(key).hexdigest() + ':'


def bucket_prefix(prefix, hour):
    return prefix + hour.strftime('%Y%m%d%H') + ':'


def record_viewer_request(screen):
    site_id = screen.get('site_id')
    owner_id = screen.get('administrator_id')
    if not site_id or not owner_id:
        return
    now = datetime.now(timezone.utc)
    hour = now.replace(minute=0, second=0, microsecond=0)
    screen_id = str(screen['_id'])
    counter_id = bucket_prefix(site_prefix(owner_id, site_id), hour) + screen_id
    try:
        # Analytics must not prevent a screen from receiving its feed.
        with timeout(0.1):
            counters.update_one({'_id': counter_id}, {
                '$inc': {'requests': 1},
                '$set': {
                    'hour': hour, 'screen_id': screen_id,
                    'name': screen.get('mirror_name', '') or 'Unnamed screen',
                    'screen_type': screen.get('screen_type', 'broadcaster'),
                },
            }, upsert=True)
    except PyMongoError:
        return


def get_site_analytics(data, administrator):
    owner_id = administrator['_id']
    owner_ids = administrator_ids(owner_id)
    period = data.get('period', '7d')
    if not isinstance(period, str) or period not in PERIODS:
        return Response({'status_code': 400, 'status_text': 'Choose a supported date range.'}, status=400)
    site = owned_site(data.get('site_id'), owner_ids)
    if not site:
        return Response({'status_code': 404, 'status_text': 'Site not found.'}, status=404)

    length, unit = PERIODS[period]
    now = datetime.now(timezone.utc)
    step = timedelta(hours=1) if unit == 'hour' else timedelta(days=1)
    current = now.replace(minute=0, second=0, microsecond=0)
    if unit == 'day':
        current = current.replace(hour=0)
    start = current - (length - 1) * step
    end = current + step
    prefix = site_prefix(site['administrator_id'], site['_id'])
    time_query = {'_id': {'$gte': bucket_prefix(prefix, start), '$lt': bucket_prefix(prefix, end)}}

    def date_key(point):
        return point.strftime('%Y-%m-%dT%H:00:00Z') if unit == 'hour' else point.strftime('%Y-%m-%d')

    screen_info = {
        str(screen['_id']): {
            'id': str(screen['_id']), 'name': screen.get('mirror_name') or 'Unnamed screen',
            'screen_type': screen.get('screen_type', 'broadcaster'),
        }
        for screen in mirror_collection.find(
            {'administrator_id': {'$in': owner_ids}, 'site_id': site_references(site)},
            {'mirror_name': 1, 'screen_type': 1},
        )
    }
    used = len(screen_info)
    tokens = sum(screen['screen_type'] == 'token' for screen in screen_info.values())
    screen_limit = get_user_plan_limits(administrator)['max_mirrors']
    account_used = count_administrator_mirrors(owner_id)
    available = None if screen_limit is None else max(0, screen_limit - account_used)
    elsewhere = max(0, account_used - used)
    total_capacity = None if screen_limit is None else max(0, screen_limit - elsewhere)
    capacity = {
        'used': used, 'broadcasting': used - tokens, 'tokens': tokens,
        'available': available, 'total': total_capacity,
        'account_used': account_used, 'account_limit': screen_limit,
    }
    totals = defaultdict(int)
    screen_buckets = defaultdict(lambda: defaultdict(int))
    buckets = {date_key(start + index * step): 0 for index in range(length)}
    for row in counters.find(time_query, {'hour': 1, 'screen_id': 1, 'requests': 1, 'name': 1, 'screen_type': 1}):
        screen_id = row['screen_id']
        screen_info.setdefault(screen_id, {'id': screen_id, 'name': row['name'], 'screen_type': row['screen_type']})
        totals[screen_id] += row['requests']
        key = date_key(row['hour'])
        buckets[key] += row['requests']
        screen_buckets[screen_id][key] += row['requests']

    screens = [
        {**info, 'requests': totals[screen_id], 'series': [screen_buckets[screen_id][point] for point in buckets]}
        for screen_id, info in screen_info.items()
    ]
    screens.sort(key=lambda screen: (-screen['requests'], screen['name'].casefold(), screen['id']))
    return Response({
        'status_code': 200, 'status_text': 'ok', 'period': period, 'bucket': unit,
        'total_requests': sum(buckets.values()), 'screens': screens, 'capacity': capacity,
        'series': [{'time': point, 'requests': count} for point, count in buckets.items()],
    })
