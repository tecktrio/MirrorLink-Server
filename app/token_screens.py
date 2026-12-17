import json
import logging
import re
from tempfile import NamedTemporaryFile
from uuid import uuid4

from bson import ObjectId
from pymongo import ReturnDocument
from rest_framework.response import Response

from app.conductor import get_or_create_conductor
from app.models import mirror_collection
from app.site_scope import owned_site, site_references
from s3_config import content_preview_url, delete_file_from_s3, object_url, upload_file_to_s3

TOKEN_SERVICES = {
    'GetTokenScreens', 'SaveTokenTemplate', 'UpdateTokenNumber',
    'GetTokenScreen', 'UpdateTokenScreen', 'DeleteTokenScreen',
}
MAX_TOKEN_NUMBER = 999999
MAX_BACKGROUND_BYTES = 5 * 1024 * 1024
BACKGROUND_PREFIX = 'token-backgrounds/'
logger = logging.getLogger(__name__)
BUILTIN_TEMPLATES = [
    {'id': 'midnight', 'name': 'Midnight', 'background': '#102519', 'foreground': '#ffffff', 'weight': 700, 'size': 72},
    {'id': 'paper', 'name': 'Paper', 'background': '#ffffff', 'foreground': '#123522', 'weight': 900, 'size': 82},
]
templates = mirror_collection.database['token_templates']
HEX_COLOR = re.compile(r'#[0-9a-fA-F]{6}')


def reply(status=200, message='ok', **data):
    return Response({'status_code': status, 'status_text': message, **data}, status=status)


def token_number(value):
    return type(value) is int and 0 <= value <= MAX_TOKEN_NUMBER


def list_templates(owner_ids):
    return BUILTIN_TEMPLATES + [
        {'id': str(item['_id']), **item['template']}
        for item in templates.find({'administrator_id': {'$in': owner_ids}}).sort('_id', -1)
    ]


def resolve_template(template_id, owner_ids):
    for template in BUILTIN_TEMPLATES:
        if template['id'] == template_id:
            return template
    if isinstance(template_id, str) and ObjectId.is_valid(template_id):
        item = templates.find_one({'_id': ObjectId(template_id), 'administrator_id': {'$in': owner_ids}})
        if item:
            return {'id': template_id, **item['template']}
    return None


def screen_summary(screen):
    return {
        'id': str(screen['_id']), 'name': screen['mirror_name'],
        'description': screen.get('mirror_description', ''),
        'site_id': str(screen['site_id']) if screen.get('site_id') is not None else None,
        'is_active': screen.get('is_active', True),
        'display': public_token_display(screen),
    }


def public_token_display(screen):
    display = screen['token_display']
    style = dict(display['template'])
    key = style.pop('background_image_key', None)
    if key:
        style['background_image_url'] = content_preview_url(object_url(key), (BACKGROUND_PREFIX,))
    return {**display, 'template': style}


def upload_background(image, screen_id):
    if image.size > MAX_BACKGROUND_BYTES:
        raise ValueError('Choose a background image up to 5 MB.')
    header = image.read(12)
    image.seek(0)
    if header.startswith(b'\x89PNG\r\n\x1a\n'):
        extension, mime = 'png', 'image/png'
    elif header.startswith(b'\xff\xd8\xff'):
        extension, mime = 'jpg', 'image/jpeg'
    elif header[:4] == b'RIFF' and header[8:12] == b'WEBP':
        extension, mime = 'webp', 'image/webp'
    else:
        raise ValueError('Choose a PNG, JPEG, or WebP image.')
    key = f'{BACKGROUND_PREFIX}{screen_id}/{uuid4().hex}.{extension}'
    with NamedTemporaryFile(suffix=f'.{extension}') as temporary:
        for chunk in image.chunks():
            temporary.write(chunk)
        temporary.flush()
        if not upload_file_to_s3(temporary.name, object_name=key, content_type=mime):
            return None
    return key


def notify_viewer(screen_id):
    try:
        get_or_create_conductor(screen_id).publish('token_updated', {})
    except Exception:
        logger.exception('Could not notify token viewer %s', screen_id)


def update_screen(query, data, files, screen_id):
    try:
        style = json.loads(data['appearance'])
        background, foreground = style.get('background'), style.get('foreground')
        size, weight = style.get('size'), style.get('weight')
        font, fit, caption = style.get('font'), style.get('background_fit'), style.get('caption')
        name, description = data.get('name'), data.get('description', '')
        if not isinstance(name, str) or not 1 <= len(name.strip()) <= 120 or not isinstance(description, str) or len(description) > 250:
            raise ValueError('Enter a screen name and a description of up to 250 characters.')
        if not all(isinstance(color, str) and HEX_COLOR.fullmatch(color) for color in (background, foreground)):
            raise ValueError('Choose valid background and text colors.')
        if type(size) is not int or not 35 <= size <= 90 or type(weight) is not int or weight not in (400, 700, 900):
            raise ValueError('Choose a supported text size and weight.')
        if font not in ('sans', 'serif', 'mono') or fit not in ('cover', 'contain') or not isinstance(caption, str) or len(caption) > 80:
            raise ValueError('Choose a supported font and image fit, and enter a caption of up to 80 characters.')
    except (AttributeError, KeyError, TypeError):
        return reply(400, 'Enter valid token screen settings.')
    except ValueError as error:
        return reply(400, str(error))

    if not mirror_collection.find_one(query, {'_id': 1}):
        return reply(404, 'Token screen not found.')
    image = files.get('background_image') if files else None
    remove_image = data.get('remove_background') == 'true'
    key = None
    if image is not None:
        try:
            key = upload_background(image, screen_id)
        except ValueError as error:
            return reply(400, str(error))
        if key is None:
            return reply(503, 'Could not upload the background image.')
    prefix = 'token_display.template.'
    style_fields = {'background': background, 'foreground': foreground, 'size': size, 'weight': weight,
                    'font': font, 'background_fit': fit, 'caption': caption.strip()}
    update = {'$set': {**{prefix + field: value for field, value in style_fields.items()},
                       'mirror_name': name.strip(), 'mirror_description': description.strip()}}
    if key:
        update['$set'][prefix + 'background_image_key'] = key
    elif remove_image:
        update['$unset'] = {prefix + 'background_image_key': ''}
    previous = mirror_collection.find_one_and_update(query, update)
    if not previous:
        if key:
            delete_file_from_s3(key)
        return reply(404, 'Token screen not found.')
    old_key = previous['token_display']['template'].get('background_image_key')
    if old_key and (key or remove_image):
        delete_file_from_s3(old_key)
    screen = mirror_collection.find_one(query)
    if not screen:
        return reply(404, 'Token screen not found.')
    notify_viewer(screen['_id'])
    return reply(screen=screen_summary(screen))


def manage_tokens(service, data, owner_ids, files=None):
    owner_query = {'administrator_id': {'$in': owner_ids}, 'screen_type': 'token'}
    if service == 'GetTokenScreens':
        if data.get('site_id') is not None:
            site = owned_site(data['site_id'], owner_ids)
            if not site:
                return reply(404, 'Site not found.')
            owner_query['site_id'] = site_references(site)
        return reply(screens=[screen_summary(screen) for screen in mirror_collection.find(owner_query).sort('_id', -1)],
                     templates=list_templates(owner_ids))
    if service == 'SaveTokenTemplate':
        name = data.get('name')
        background = data.get('background')
        foreground = data.get('foreground')
        size = data.get('size')
        weight = data.get('weight')
        if not isinstance(name, str) or not 1 <= len(name.strip()) <= 80:
            return reply(400, 'Enter a template name between 1 and 80 characters.')
        if not all(isinstance(color, str) and HEX_COLOR.fullmatch(color) for color in (background, foreground)):
            return reply(400, 'Choose a valid background and number color.')
        if type(size) is not int or not 35 <= size <= 90 or type(weight) is not int or weight not in (400, 700, 900):
            return reply(400, 'Choose a supported number size and weight.')
        template = {'name': name.strip(), 'background': background, 'foreground': foreground,
                    'size': size, 'weight': weight}
        created = templates.insert_one({'administrator_id': owner_ids[0], 'template': template})
        return reply(template={'id': str(created.inserted_id), **template})

    screen_id = data.get('mirror_id')
    if not isinstance(screen_id, str) or not ObjectId.is_valid(screen_id):
        return reply(400, 'Select a token screen.')
    query = {**owner_query, '_id': {'$in': [ObjectId(screen_id), screen_id]}}
    if service in ('GetTokenScreen', 'UpdateTokenScreen', 'DeleteTokenScreen'):
        if data.get('site_id'):
            site = owned_site(data['site_id'], owner_ids)
            if not site:
                return reply(404, 'Site not found.')
            query['site_id'] = site_references(site)
        if service == 'UpdateTokenScreen':
            return update_screen(query, data, files, screen_id)
        screen = (mirror_collection.find_one_and_delete(query) if service == 'DeleteTokenScreen'
                  else mirror_collection.find_one(query))
        if not screen:
            return reply(404, 'Token screen not found.')
        if service == 'DeleteTokenScreen':
            key = screen['token_display']['template'].get('background_image_key')
            if key:
                delete_file_from_s3(key)
            notify_viewer(screen['_id'])
            return reply(message='Token screen deleted.')
        return reply(screen=screen_summary(screen))
    action = data.get('action')
    if action == 'set':
        number = data.get('number')
        if not token_number(number):
            return reply(400, f'Enter a whole number from 0 to {MAX_TOKEN_NUMBER}.')
        update = {'$set': {'token_display.number': number}}
    elif action in ('increase', 'decrease'):
        increasing = action == 'increase'
        query['token_display.number'] = {'$lt': MAX_TOKEN_NUMBER} if increasing else {'$gt': 0}
        update = {'$inc': {'token_display.number': 1 if increasing else -1}}
    else:
        return reply(400, 'Choose increase, decrease, or set.')
    screen = mirror_collection.find_one_and_update(query, update, return_document=ReturnDocument.AFTER)
    if screen is None:
        if not mirror_collection.find_one({**owner_query, '_id': query['_id']}, {'_id': 1}):
            return reply(404, 'Token screen not found.')
        return reply(409, 'This token number is already at its limit.')
    get_or_create_conductor(screen['_id']).publish('token_updated', {})
    return reply(screen=screen_summary(screen))
