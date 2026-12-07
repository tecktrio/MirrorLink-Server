"""Register uploaded originals so they are available to the existing timeline editor."""
from bson import ObjectId

from .models import content_collection, mirror_collection


def register_media(*, content_id, owner_id, title, description, url, extension,
                   is_video, mirror=None, library_screen=None, thumbnail_url=None):
    record = {
        'administrator_id': ObjectId(owner_id),
        'mirror_id': mirror['_id'] if mirror else None,
        'content_title': title,
        'content_description': description,
        'content_url': url,
        'content_format': 'mp4' if is_video and extension not in ('webm', 'mov') else extension,
        'is_active': True,
        'order': len(mirror.get('contents', [])) + 1 if mirror else 1,
    }
    if thumbnail_url:
        record['thumbnail_url'] = thumbnail_url
    content_collection.update_one({'_id': content_id}, {'$setOnInsert': record}, upsert=True)
    if library_screen:
        result = mirror_collection.update_one(
            {'_id': library_screen['_id'], 'administrator_id': library_screen['administrator_id']},
            {'$addToSet': {'library_contents': str(content_id)}},
        )
        return bool(result.matched_count)
    return True
