import re

from bson import ObjectId
from pymongo import ReturnDocument
from rest_framework.response import Response

from app.conductor import get_or_create_conductor
from app.models import mirror_collection
from app.site_scope import owned_site, site_references

TOKEN_SERVICES = {'GetTokenScreens', 'SaveTokenTemplate', 'UpdateTokenNumber'}
MAX_TOKEN_NUMBER = 999999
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
        'display': screen['token_display'],
    }


def manage_tokens(service, data, owner_ids):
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
