"""Keep token screens and QR folders associated with their account's sites."""

from bson import ObjectId

from .models import db, mirror_collection, sites_collection

qr_folders = db['qr_folders']
UNASSIGNED = {'site_id': {'$in': [None, '']}}


def owner_references(owner_id):
    text = str(owner_id)
    return [text, ObjectId(text)] if ObjectId.is_valid(text) else [owner_id]


def first_site(owner_id):
    sites = sites_collection.find({'administrator_id': {'$in': owner_references(owner_id)}}, {'_id': 1})
    # ObjectId and string copies sort by the same creation order.
    return min(sites, key=lambda site: str(site['_id']), default=None)


def unassigned_accounts():
    token_owners = mirror_collection.distinct('administrator_id', {**UNASSIGNED, 'screen_type': 'token'})
    qr_owners = qr_folders.distinct('administrator_id', UNASSIGNED)
    return sorted({str(owner) for owner in [*token_owners, *qr_owners] if owner is not None})


def assign_unassigned_resources(owner_id, *, apply, site=None):
    query = {**UNASSIGNED, 'administrator_id': {'$in': owner_references(owner_id)}}
    token_query = {**query, 'screen_type': 'token'}
    site = site or first_site(owner_id)
    if site is None or not apply:
        return site, mirror_collection.count_documents(token_query), qr_folders.count_documents(query)
    token_result = mirror_collection.update_many(token_query, {'$set': {'site_id': site['_id']}})
    qr_result = qr_folders.update_many(query, {'$set': {'site_id': str(site['_id'])}})
    return site, token_result.modified_count, qr_result.modified_count
