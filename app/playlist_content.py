from .billing import administrator_ids
from .models import content_collection, menus_collection


MENU_ARTWORK_FIELDS = {
    'administrator_id': 1, 'title': 1, 'artwork_s3_url': 1, 'image_url': 1,
}


def menu_as_content(menu):
    artwork = menu.get('artwork_s3_url') or menu.get('image_url')
    if artwork:
        return {
            '_id': menu['_id'],
            'administrator_id': menu['administrator_id'],
            'content_title': menu.get('title') or 'Menu',
            'content_url': artwork,
            'content_format': 'menu',
            'is_menu': True,
        }
    return None


def find_playlist_content(content_id, owner_id, *, owned_only=False):
    query = {'_id': content_id}
    owner = {'administrator_id': {'$in': administrator_ids(owner_id)}}
    media = content_collection.find_one({**query, **owner} if owned_only else query)
    if media or not owner_id:
        return media
    menu = menus_collection.find_one({**query, **owner}, MENU_ARTWORK_FIELDS)
    return menu_as_content(menu) if menu else None
