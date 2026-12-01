import re
from datetime import datetime, timezone
from urllib.parse import urlsplit
from uuid import UUID

from bson import ObjectId
from pymongo.errors import DuplicateKeyError
from rest_framework.response import Response

from .billing import administrator_ids
from .models import content_collection, db, menus_collection

folders = db['qr_folders']
PRIVATE_SERVICES = ('ListQrFolders', 'SaveQrFolder', 'DeleteQrFolder')
FOLDER_FIELDS = {'administrator_id': 0, 'updated_at': 0}
VIDEO_FORMATS = {'mp4', 'mov', 'webm', 'm4v', 'avi', 'mkv'}
LAYOUT_LIMITS = {'title': (36, 724), 'code': (200, 560), 'caption': (36, 724)}
COLOR = re.compile(r'#[a-fA-F0-9]{6}')


def error(message, status=400):
    return Response({'status_text': message}, status=status)


def valid_folder_id(value):
    try:
        parsed = UUID(value)
        return parsed.version == 4 and str(parsed) == value
    except (ValueError, TypeError, AttributeError):
        return False


def https_url(value):
    if not isinstance(value, str) or not value or len(value) > 2048:
        return False
    if any(char.isspace() or ord(char) < 32 for char in value) or '\\' in value:
        return False
    try:
        parsed = urlsplit(value)
        return parsed.scheme == 'https' and bool(parsed.hostname) and parsed.username is None and parsed.password is None
    except ValueError:
        return False


def text_field(data, field, limit, required=False):
    value = data.get(field, '')
    if not isinstance(value, str) or len(value.strip()) > limit or (required and not value.strip()):
        raise ValueError(f'Enter a valid {field} of up to {limit} characters.')
    return value.strip()


def library_entries(items, owner_id):
    owner = {'administrator_id': {'$in': administrator_ids(owner_id)}}
    entries = {}
    for kind, collection in [('media', content_collection), ('menu', menus_collection)]:
        ids = [item['id'] for item in items if item['kind'] == kind]
        if not ids:
            continue
        projection = (
            {'content_title': 1, 'content_format': 1, 'content_url': 1}
            if kind == 'media' else {'title': 1, 'artwork_s3_url': 1, 'image_url': 1}
        )
        for doc in collection.find({**owner, '_id': {'$in': ids + [ObjectId(id_) for id_ in ids]}}, projection):
            id_ = str(doc['_id'])
            if kind == 'menu':
                url = doc.get('artwork_s3_url') or doc.get('image_url')
                title = doc.get('title') or 'Menu'
            else:
                url = doc.get('content_url')
                title = doc.get('content_title') or 'Untitled content'
            format_ = str(doc.get('content_format') or '').lower()
            if https_url(url) or (kind == 'menu' and isinstance(url, str) and url.startswith((
                'data:image/svg+xml;base64,', 'data:image/png;base64,', 'data:image/jpeg;base64,',
            ))):
                entries[(kind, id_)] = {
                    'id': id_, 'kind': kind, 'title': title, 'url': url,
                    'video': format_ in VIDEO_FORMATS or bool(re.search(
                        r'\.(mp4|mov|webm|m4v|avi|mkv)(?:[?#]|$)', url, re.IGNORECASE
                    )),
                }
    return entries


def validate_folder(data):
    if not isinstance(data, dict):
        raise ValueError('Provide folder details.')
    name = text_field(data, 'name', 100, required=True)

    items = data.get('items')
    if not isinstance(items, list) or len(items) > 100:
        raise ValueError('A folder can hold up to 100 library items.')
    refs = []
    for item in items:
        if not isinstance(item, dict) or item.get('kind') not in ('media', 'menu'):
            raise ValueError('Choose content from the library.')
        id_ = item.get('id')
        if not isinstance(id_, str) or not re.fullmatch(r'[0-9a-fA-F]{24}', id_):
            raise ValueError('Choose content from the library.')
        ref = {'kind': item['kind'], 'id': id_}
        if ref not in refs:
            refs.append(ref)

    payments = data.get('payments')
    if not isinstance(payments, list) or len(payments) > 10:
        raise ValueError('A folder can hold up to 10 payment links.')
    links = []
    for payment in payments:
        if not isinstance(payment, dict) or not https_url(payment.get('url')):
            raise ValueError('Enter a valid HTTPS checkout link for every payment option.')
        links.append({'label': text_field(payment, 'label', 60, required=True), 'url': payment['url']})

    frame = data.get('frame')
    if not isinstance(frame, dict):
        raise ValueError('Choose a frame design.')
    design = {
        'title': text_field(frame, 'title', 80),
        'caption': text_field(frame, 'caption', 120),
    }
    for field in ('background', 'ink'):
        value = frame.get(field)
        if not isinstance(value, str) or not COLOR.fullmatch(value):
            raise ValueError('Choose valid frame colors.')
        design[field] = value
    for field, (min_y, max_y) in LAYOUT_LIMITS.items():
        point = frame.get(f'{field}Position')
        min_x = 200 if field == 'code' else 40
        if (not isinstance(point, dict) or type(point.get('x')) is not int or type(point.get('y')) is not int
                or not min_x <= point['x'] <= 600 - min_x or not min_y <= point['y'] <= max_y):
            raise ValueError('Keep frame elements inside the design.')
        design[f'{field}Position'] = {'x': point['x'], 'y': point['y']}

    return {'name': name, 'items': refs, 'payments': links, 'frame': design}


def manage_folders(data, service, administrator):
    if not administrator:
        return error('Please sign in.', 401)
    owner_id = administrator['_id']
    owner = {'administrator_id': owner_id}
    if service == 'ListQrFolders':
        return Response({'data': list(folders.find(owner, FOLDER_FIELDS).sort('updated_at', -1))})

    id_ = data.get('folder_id')
    if not valid_folder_id(id_):
        return error('Choose a valid QR folder.')
    query = {**owner, '_id': id_}
    if service == 'DeleteQrFolder':
        if not folders.delete_one(query).deleted_count:
            return error('QR folder not found.', 404)
        return Response({'status_text': 'QR folder deleted.'})

    try:
        fields = validate_folder(data.get('folder'))
    except ValueError as exc:
        return error(str(exc))
    existing = folders.find_one(query, FOLDER_FIELDS)
    if not existing and data.get('create') is not True:
        return error('QR folder not found.', 404)

    available = library_entries(fields['items'], owner_id)
    previously_saved = {(item['kind'], item['id']) for item in (existing or {}).get('items', [])}
    if any((item['kind'], item['id']) not in available and (item['kind'], item['id']) not in previously_saved
           for item in fields['items']):
        return error('One or more selected items are unavailable in your library.')

    fields['updated_at'] = datetime.now(timezone.utc)
    if existing:
        if not folders.update_one(query, {'$set': fields}).matched_count:
            return error('QR folder not found.', 404)
    else:
        try:
            folders.update_one(query, {'$setOnInsert': fields}, upsert=True)
        except DuplicateKeyError:
            return error('The folder could not be created. Open a new folder and try again.', 409)
    saved = folders.find_one(query, FOLDER_FIELDS)
    if not saved:
        return error('QR folder not found.', 404)
    return Response({'data': saved})


def public_folder(id_):
    folder = folders.find_one({'_id': id_}) if valid_folder_id(id_) else None
    if not folder:
        return error('This QR folder is unavailable.', 404)
    refs = folder['items']
    entries = library_entries(refs, folder['administrator_id'])
    items = [entries[key] for item in refs if (key := (item['kind'], item['id'])) in entries]
    return Response({'data': {'name': folder['name'], 'items': items, 'payments': folder['payments']}})
