from bson import ObjectId

from .models import sites_collection


def owned_site(site_id, owner_ids):
    if not isinstance(site_id, str) or not site_id or len(site_id) > 120:
        return None
    ids = [site_id, ObjectId(site_id)] if ObjectId.is_valid(site_id) else [site_id]
    return sites_collection.find_one({'_id': {'$in': ids}, 'administrator_id': {'$in': owner_ids}})


def site_references(site):
    site_id = site['_id']
    text = str(site_id)
    return {'$in': [text, ObjectId(text)] if ObjectId.is_valid(text) else [site_id]}
