"""Platform-owned public HLS channels and their Superadmin controls."""

import os
from tempfile import NamedTemporaryFile
from urllib.parse import urlencode
from uuid import uuid4

from bson import ObjectId
from pymongo.errors import DuplicateKeyError
from rest_framework.decorators import api_view
from rest_framework.response import Response

from s3_config import delete_file_from_s3, upload_file_to_s3
from .live_hls import playback_status, screen_update_status, timeline_snapshot
from .models import content_collection, mirror_collection


SCREEN_TYPE = 'freestreamer'
OWNER_ID = 'platform:freestreamer'
CATEGORIES = {
    'nature': ObjectId('f5ee00000000000000000001'),
    'cityscapes': ObjectId('f5ee00000000000000000002'),
    'abstract': ObjectId('f5ee00000000000000000003'),
}
UPLOAD_TYPES = {'.mp4': 'video/mp4', '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.png': 'image/png'}
MAX_UPLOAD_BYTES = 50 * 1024 * 1024
MAX_PLAYLIST_ITEMS = 100


def channel_query(slug):
    if not isinstance(slug, str) or slug not in CATEGORIES:
        return None
    return {'_id': CATEGORIES[slug], 'screen_type': SCREEN_TYPE, 'administrator_id': OWNER_ID}


def response(status=200, message='ok', **data):
    return Response(
        {'status_code': status, 'status_text': message, **data}, status=status,
        headers={'Cache-Control': 'no-store'},
    )


def seed_screens():
    for slug in CATEGORIES:
        query = channel_query(slug)
        try:
            mirror_collection.update_one(query, {'$setOnInsert': {
                **query, 'mirror_name': slug.title(), 'is_active': False, 'status': 'inactive',
                'contents': [], 'hls_timeline': {}, 'timezone': 'UTC', 'playback_state': 'playing',
            }}, upsert=True)
        except DuplicateKeyError:
            if not mirror_collection.find_one(query, {'_id': 1}):
                raise


PUBLIC_SCREEN_FILTER = {
    'screen_type': SCREEN_TYPE,
    'administrator_id': OWNER_ID,
    'is_active': True,
    'hls_timeline.revision': {'$exists': True},
}


@api_view(['GET'])
def list_public_categories(request):
    screens = mirror_collection.find(
        {**PUBLIC_SCREEN_FILTER, '_id': {'$in': list(CATEGORIES.values())}},
        {'mirror_name': 1},
    )
    names = {screen['_id']: screen['mirror_name'] for screen in screens}
    viewer_url = (os.getenv('SCREENPILOT_VIEWER_URL') or 'https://screen.bigburry.com').rstrip('/')
    categories = [
        {
            'slug': slug,
            'name': names[screen_id],
            'viewer_url': f"{viewer_url}/?{urlencode({'freestreamer': slug})}",
        }
        for slug, screen_id in CATEGORIES.items() if screen_id in names
    ]
    return response(categories=categories)


def get_public_stream(slug):
    query = channel_query(slug)
    screen = mirror_collection.find_one(
        {**query, **PUBLIC_SCREEN_FILTER},
        {'live_hls': 1},
    ) if query else None
    if not screen:
        return response(404, 'Channel is offline.')
    return response(stream=playback_status(screen, include_url=True))


def upload_media(file):
    from pathlib import Path

    extension = Path(file.name).suffix.lower() if file else ''
    if extension not in UPLOAD_TYPES or not 0 < file.size <= MAX_UPLOAD_BYTES:
        return response(400, 'Choose an MP4, JPEG, or PNG file up to 50 MiB.')
    content_id = ObjectId()
    key = f'contents/freestreamer/{content_id}{extension}'
    with NamedTemporaryFile(suffix=extension) as source:
        for chunk in file.chunks():
            source.write(chunk)
        source.flush()
        url = upload_file_to_s3(source.name, key, UPLOAD_TYPES[extension])
    if not url:
        return response(503, 'FreeStreamer media storage is unavailable.')
    try:
        content_collection.insert_one({
            '_id': content_id, 'administrator_id': OWNER_ID, 'content_title': file.name,
            'content_url': url, 'content_format': UPLOAD_TYPES[extension],
        })
    except Exception:
        # The insert may have succeeded even if the client did not receive acknowledgement.
        if not content_collection.find_one({'_id': content_id}, {'_id': 1}):
            delete_file_from_s3(key)
        raise
    return response(201, media={'id': str(content_id), 'title': file.name})


def manage(service, request):
    if service == 'ListFreeStreamer':
        channels = []
        for slug in CATEGORIES:
            screen = mirror_collection.find_one(channel_query(slug))
            if screen:
                channels.append({
                    'slug': slug, 'name': screen['mirror_name'],
                    'active': screen.get('is_active') is True,
                    'playlist': [str(item) for item in screen.get('contents', [])],
                    'update': screen_update_status(screen),
                    'stream': playback_status(screen),
                })
        media = [
            {'id': str(item['_id']), 'title': item['content_title']}
            for item in content_collection.find({'administrator_id': OWNER_ID}, {'content_title': 1}).sort('_id', -1)
        ]
        return response(channels=channels, media=media)

    if service == 'InitializeFreeStreamer':
        seed_screens()
        return response()
    if service == 'UploadFreeStreamerMedia':
        return upload_media(request.FILES.get('file'))

    query = channel_query(request.data.get('slug'))
    screen = mirror_collection.find_one(query) if query else None
    if not screen:
        return response(404, 'Channel not found.')
    if service == 'SetFreeStreamerActive':
        active = request.data.get('active')
        if not isinstance(active, bool):
            return response(400, 'Specify whether the channel should be active.')
        mirror_collection.update_one(query, {'$set': {
            'is_active': active, 'status': 'active' if active else 'inactive',
        }})
        return response()

    items = request.data.get('playlist')
    if not isinstance(items, list) or len(items) > MAX_PLAYLIST_ITEMS or any(
        not isinstance(item, str) or not ObjectId.is_valid(item) for item in items
    ):
        return response(400, 'Choose up to 100 FreeStreamer media items.')
    ids = [ObjectId(item) for item in items]
    owned = content_collection.count_documents({'_id': {'$in': ids}, 'administrator_id': OWNER_ID})
    if owned != len(set(ids)):
        return response(400, 'Every playlist item must belong to the FreeStreamer library.')

    updates = {'contents': [str(item) for item in ids]}
    if service == 'PublishFreeStreamer':
        if not ids:
            return response(400, 'Add media before publishing.')
        query['hls_publish.state'] = {'$nin': ['queued', 'preparing']}
        updates['hls_publish'] = {
            'id': uuid4().hex, 'state': 'queued', 'completed': 0,
            'timeline': timeline_snapshot({**screen, **updates}),
        }
    result = mirror_collection.update_one(query, {'$set': updates})
    if not result.matched_count:
        return response(409, 'A publish is already in progress.')
    return response()
