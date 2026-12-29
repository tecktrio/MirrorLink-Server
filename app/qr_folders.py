import base64
import binascii
import logging
import os
import re
from datetime import datetime, timezone
from functools import lru_cache
from urllib.parse import urlsplit
from uuid import UUID

from bson import ObjectId
from pymongo.errors import DuplicateKeyError
from rest_framework.response import Response
from s3_config import content_preview_url, stored_object_key

from .billing import administrator_ids
from .cloudfront import cloudfront_endpoint, cloudfront_signer, cloudfront_url
from .models import content_collection, db, menus_collection
from .site_resources import first_site
from .site_scope import owned_site, site_references

folders = db['qr_folders']
PRIVATE_SERVICES = ('ListQrFolders', 'SaveQrFolder', 'DeleteQrFolder')
FOLDER_FIELDS = {'administrator_id': 0, 'updated_at': 0}
VIDEO_FORMATS = {'mp4', 'mov', 'webm', 'm4v', 'avi', 'mkv'}
FRAME_WIDTH = 600
FRAME_HEIGHT = 760
MAX_FRAME_ELEMENTS = 12
MIN_CODE_SIZE = 140
MIN_FRAME_SIZE = 200
MAX_FRAME_SIZE = 1600
COLOR = re.compile(r'#[a-fA-F0-9]{6}')


logger = logging.getLogger(__name__)


@lru_cache(maxsize=1)
def qr_media_delivery():
    endpoint = os.getenv('MIRRORLINK_QR_CDN_URL', '').strip()
    if not endpoint:
        return None
    try:
        endpoint = cloudfront_endpoint(endpoint, 'MIRRORLINK_QR_CDN_URL')
        key_id = os.getenv('MIRRORLINK_QR_CDN_KEY_ID', '').strip()
        key_file = os.getenv('MIRRORLINK_QR_CDN_KEY_FILE', '').strip()
        if bool(key_id) != bool(key_file):
            raise ValueError('Signed QR media CDN requires both a public key ID and private key file.')
        signer = cloudfront_signer(key_id, key_file) if key_id and key_file else None
        return endpoint, signer
    except (OSError, ValueError, TypeError):
        logger.exception('QR media CDN configuration is invalid. Using S3 delivery.')
        return None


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



def frame_image(value):
    if value == '':
        return value
    if not isinstance(value, str) or len(value) > 1_400_000:
        raise ValueError('Use a PNG or JPEG under 1 MB for frame images.')
    prefix, _, encoded = value.partition(',')
    signatures = {'data:image/png;base64': b'\x89PNG\r\n\x1a\n', 'data:image/jpeg;base64': b'\xff\xd8\xff'}
    try:
        image = base64.b64decode(encoded, validate=True) if prefix in signatures else b''
    except (ValueError, binascii.Error):
        image = b''
    if not image or len(image) > 1_048_576 or not image.startswith(signatures[prefix]):
        raise ValueError('Use a PNG or JPEG under 1 MB for frame images.')
    return value

def frame_integer(value, minimum, maximum):
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError('Keep frame elements inside the design.')
    return value


def frame_position(point, radius_x, radius_y, width=FRAME_WIDTH, height=FRAME_HEIGHT):
    if not isinstance(point, dict):
        raise ValueError('Keep frame elements inside the design.')
    return {
        'x': frame_integer(point.get('x'), radius_x, width - radius_x),
        'y': frame_integer(point.get('y'), radius_y, height - radius_y),
    }


def frame_elements(elements, frame_width, frame_height):
    if not isinstance(elements, list) or len(elements) > MAX_FRAME_ELEMENTS:
        raise ValueError(f'A frame can hold up to {MAX_FRAME_ELEMENTS} text and image elements.')
    result = []
    image_length = 0
    for element in elements:
        if not isinstance(element, dict):
            raise ValueError('Choose a text or image element.')
        kind = element.get('type')
        if kind == 'text':
            size = frame_integer(element.get('size'), 12, 80)
            color = element.get('color')
            if not isinstance(color, str) or not COLOR.fullmatch(color):
                raise ValueError('Choose a valid text color.')
            weight = element.get('weight', 500)
            if weight not in (500, 700):
                raise ValueError('Choose regular or bold text.')
            result.append({
                'type': kind, 'text': text_field(element, 'text', 120), 'size': size,
                'color': color, 'weight': weight,
                **frame_position(element, 24, (size * 7 + 9) // 10, frame_width, frame_height),
            })
        elif kind == 'image':
            source = frame_image(element.get('source'))
            if not source:
                raise ValueError('Choose an image for each image element.')
            image_length += len(source)
            if image_length > 6_000_000:
                raise ValueError('The frame has too much image data. Use smaller images.')
            width = frame_integer(element.get('width'), 24, frame_width)
            height = frame_integer(element.get('height'), 24, frame_height)
            result.append({
                'type': kind, 'source': source, 'width': width, 'height': height,
                **frame_position(element, (width + 1) // 2, (height + 1) // 2, frame_width, frame_height),
            })
        else:
            raise ValueError('Choose a text or image element.')
    return result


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
    for field in ('codeColor', 'codeBackground'):
        if field in frame:
            value = frame[field]
            if not isinstance(value, str) or not COLOR.fullmatch(value):
                raise ValueError('Choose valid QR code colors.')
            design[field] = value
    if 'codeMargin' in frame:
        margin = frame['codeMargin']
        if type(margin) is not int or not 0 <= margin <= 8:
            raise ValueError('Choose a QR margin between 0 and 8.')
        design['codeMargin'] = margin
    if 'codeTransparent' in frame:
        transparent = frame['codeTransparent']
        if type(transparent) is not bool:
            raise ValueError('Choose a valid QR background setting.')
        design['codeTransparent'] = transparent
    if 'codePattern' in frame:
        pattern = frame['codePattern']
        if pattern not in ('square', 'rounded', 'dots'):
            raise ValueError('Choose a valid QR code pattern.')
        design['codePattern'] = pattern
    for field, minimum, maximum in (('titleSize', 16, 80), ('captionSize', 12, 60)):
        if field in frame:
            size = frame[field]
            if type(size) is not int or not minimum <= size <= maximum:
                raise ValueError(f'Choose a text size between {minimum} and {maximum}.')
            design[field] = size
    for field in ('backgroundImage', 'logoImage'):
        if field in frame:
            design[field] = frame_image(frame[field])
    if 'backgroundFit' in frame:
        if frame['backgroundFit'] not in ('cover', 'contain'):
            raise ValueError('Choose a valid background image fit.')
        design['backgroundFit'] = frame['backgroundFit']
    if 'imageShade' in frame:
        shade = frame['imageShade']
        if type(shade) is not int or not 0 <= shade <= 80:
            raise ValueError('Choose an image shade from 0 to 80.')
        design['imageShade'] = shade
    if 'borderColor' in frame:
        color = frame['borderColor']
        if not isinstance(color, str) or (color and not COLOR.fullmatch(color)):
            raise ValueError('Choose a valid border color.')
        design['borderColor'] = color

    for field, default_y in (('titlePosition', 115), ('captionPosition', 637)):
        point = frame.get(field, {'x': 300, 'y': default_y})
        design[field] = frame_position(point, 40, 36)

    width = frame_integer(frame.get('frameWidth', FRAME_WIDTH), MIN_FRAME_SIZE, MAX_FRAME_SIZE)
    height = frame_integer(frame.get('frameHeight', FRAME_HEIGHT), MIN_FRAME_SIZE, MAX_FRAME_SIZE)
    if 'frameWidth' in frame or 'frameHeight' in frame:
        design.update(frameWidth=width, frameHeight=height)

    code_size = frame_integer(frame.get('codeSize', 400), MIN_CODE_SIZE, min(width, height))
    code_radius = (code_size + 1) // 2
    design['codePosition'] = frame_position(frame.get('codePosition'), code_radius, code_radius, width, height)
    if 'codeSize' in frame:
        design['codeSize'] = code_size
    if 'elements' in frame:
        design['elements'] = frame_elements(frame['elements'], width, height)

    fields = {'name': name, 'items': refs, 'payments': links, 'frame': design}
    if 'loading_logo' in data:
        fields['loading_logo'] = frame_image(data['loading_logo'])
    return fields


def manage_folders(data, service, administrator):
    if not administrator:
        return error('Please sign in.', 401)
    owner_id = administrator['_id']
    owner = {'administrator_id': owner_id}
    site = None
    if service in ('ListQrFolders', 'SaveQrFolder') and data.get('site_id') is not None:
        site = owned_site(data['site_id'], administrator_ids(owner_id))
        if not site:
            return error('Site not found.', 404)
    if service == 'ListQrFolders':
        query = {**owner, 'site_id': site_references(site)} if site else owner
        return Response({'data': list(folders.find(query, FOLDER_FIELDS).sort('updated_at', -1))})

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
        site = site or first_site(owner_id)
        if site:
            fields['site_id'] = str(site['_id'])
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
    items = []
    delivery = qr_media_delivery()
    for ref in refs:
        entry = entries.get((ref['kind'], ref['id']))
        if entry:
            url = entry['url']
            prefixes = ('contents/',) if entry['kind'] == 'media' else ('menus/',)
            signed = content_preview_url(url, prefixes=prefixes, use_cdn=False)
            item = {**entry, 'url': signed or url}
            if delivery and (key := stored_object_key(url, prefixes)):
                endpoint, signer = delivery
                item['url'] = cloudfront_url(endpoint, signer, key, 3600)
                if signed:
                    item['fallback_url'] = signed
            items.append(item)
    return Response(
        {'data': {
            'name': folder['name'],
            'items': items,
            'payments': folder['payments'],
            'loading_logo': folder.get('loading_logo', ''),
        }},
        headers={'Cache-Control': 'no-store'},
    )
