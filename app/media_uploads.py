"""Authenticated control requests for direct, resumable S3 multipart uploads."""
import hashlib
import logging
import mimetypes
import re
from pathlib import PurePath

from bson import ObjectId
from botocore.exceptions import BotoCoreError, ClientError
from pymongo.errors import DuplicateKeyError
from rest_framework.response import Response

from s3_config import AWS_STORAGE_BUCKET_NAME, get_s3_client, object_url
from .billing import administrator_ids, get_user_plan_limits
from .media_library import register_media
from .models import content_collection, db, mirror_collection
from .thumbnails import generate_thumbnail_with_timeout

PART_SIZE = 16 * 1024 * 1024
MAX_MEDIA_SIZE = 5000 * 1024 * 1024
VIDEOS = {'mp4', 'm4v', 'mov', 'webm', 'mkv', 'avi', 'ogg', 'ogv'}
IMAGES = {'jpg', 'jpeg', 'png', 'webp', 'gif', 'bmp'}
SERVICES = {'StartMediaUpload', 'SignMediaUploadPart', 'CompleteMediaUpload'}
sessions = db['media_uploads']
logger = logging.getLogger(__name__)


class UploadError(Exception):
    def __init__(self, message, status):
        super().__init__(message)
        self.status = status


def error_code(error):
    return str(error.response.get('Error', {}).get('Code', ''))


def media_target(administrator, screen_id, content_id=None):
    owner_id = administrator['_id']
    owner = {'administrator_id': {'$in': administrator_ids(owner_id)}}
    screen = None
    if screen_id:
        screen = mirror_collection.find_one({'_id': {'$in': [ObjectId(screen_id), screen_id]}, **owner})
        if not screen:
            raise UploadError('Screen not found.', 404)
    if content_id and content_collection.find_one({'_id': content_id, **owner}, {'_id': 1}):
        return screen
    maximum = get_user_plan_limits(administrator).get('total_contents')
    if maximum is not None and content_collection.count_documents(owner) >= maximum:
        raise UploadError(f'Your current plan allows up to {maximum} content items.', 400)
    return screen


def identify_session(data, administrator):
    key = data.get('upload_key')
    if not isinstance(key, str) or not re.fullmatch(r'[0-9a-f]{32}', key):
        raise UploadError('Invalid upload session.', 400)
    return hashlib.sha256(f"{administrator['_id']}:{key}".encode()).hexdigest()


def storage_params(session):
    return {'Bucket': AWS_STORAGE_BUCKET_NAME, 'Key': session['object_key']}


def part_count(session):
    return (session['size'] + PART_SIZE - 1) // PART_SIZE


def expected_size(session, number):
    return min(PART_SIZE, session['size'] - (number - 1) * PART_SIZE)


def uploaded_parts(client, session):
    params = {**storage_params(session), 'UploadId': session['s3_upload_id']}
    parts = {}
    for page in client.get_paginator('list_parts').paginate(**params):
        for part in page.get('Parts', []):
            number = part['PartNumber']
            if 1 <= number <= part_count(session) and part['Size'] == expected_size(session, number):
                if part.get('ChecksumSHA256'):
                    parts[number] = part
    return parts


def completed_object(client, session):
    try:
        obj = client.head_object(**storage_params(session))
    except ClientError as error:
        if error_code(error) in ('404', 'NotFound', 'NoSuchKey'):
            return False
        raise
    if obj['ContentLength'] != session['size'] or obj.get('Metadata', {}).get('upload-session') != session['_id']:
        raise UploadError('The uploaded object does not match this session.', 409)
    return True


def list_or_completed(client, session):
    try:
        return uploaded_parts(client, session)
    except ClientError as error:
        if error_code(error) != 'NoSuchUpload':
            raise
        if completed_object(client, session):
            return None
        raise UploadError('This upload expired. Start a new upload to continue.', 410) from error


def begin(client, data, administrator, session_id):
    size, filename = data.get('size'), data.get('filename')
    title, description = data.get('title'), data.get('description', '')
    screen_id, fingerprint = data.get('screen_id') or None, data.get('fingerprint')
    if type(size) is not int or not 1 <= size <= MAX_MEDIA_SIZE:
        raise UploadError('Choose a file no larger than 5,000 MB.', 400)
    if not isinstance(filename, str) or len(filename) > 255:
        raise UploadError('Invalid file name.', 400)
    extension = PurePath(filename).suffix.lower().lstrip('.')
    if extension not in VIDEOS | IMAGES:
        raise UploadError('This image or video format is unsupported.', 400)
    if not isinstance(title, str) or not title.strip() or len(title) > 500:
        raise UploadError('Enter a title of up to 500 characters.', 400)
    if not isinstance(description, str) or len(description) > 5000:
        raise UploadError('Enter a description of up to 5,000 characters.', 400)
    if screen_id and (not isinstance(screen_id, str) or not ObjectId.is_valid(screen_id)):
        raise UploadError('Invalid screen ID.', 400)
    if not isinstance(fingerprint, str) or not re.fullmatch(r'[0-9a-f]{64}', fingerprint):
        raise UploadError('Invalid file fingerprint.', 400)

    identity = {
        'size': size, 'fingerprint': fingerprint, 'extension': extension,
        'title': title.strip(), 'description': description, 'screen_id': screen_id,
    }
    session = sessions.find_one({'_id': session_id})
    if session:
        if any(session[field] != value for field, value in identity.items()):
            raise UploadError('Select the original file and upload details to resume.', 409)
    else:
        media_target(administrator, screen_id)
        content_id = ObjectId()
        candidate = {'_id': session_id, **identity, 'content_id': content_id,
                     'object_key': f'contents/{content_id}.{extension}'}
        params = storage_params(candidate)
        result = client.create_multipart_upload(
            **params, ContentType=mimetypes.guess_type(filename)[0] or 'application/octet-stream',
            ChecksumAlgorithm='SHA256', Metadata={'upload-session': session_id},
        )
        candidate['s3_upload_id'] = result['UploadId']
        # Concurrent starts of the same browser session must share the winning upload.
        try:
            inserted = sessions.update_one(
                {'_id': session_id}, {'$setOnInsert': candidate}, upsert=True
            ).upserted_id is not None
        except DuplicateKeyError:
            inserted = False
        if inserted:
            session = candidate
        else:
            try:
                client.abort_multipart_upload(**params, UploadId=candidate['s3_upload_id'])
            except (BotoCoreError, ClientError):
                logger.exception('Unable to clean up a duplicate multipart start')
            session = sessions.find_one({'_id': session_id})
            if any(session[field] != value for field, value in identity.items()):
                raise UploadError('Select the original file and upload details to resume.', 409)

    parts = None if session.get('completed') else list_or_completed(client, session)
    return {
        'part_size': PART_SIZE, 'uploaded': None if parts is None else
        {str(number): part['ChecksumSHA256'] for number, part in parts.items()},
    }


def sign_part(client, data, session):
    number, checksum = data.get('part_number'), data.get('checksum')
    if type(number) is not int or not 1 <= number <= part_count(session) or session.get('completed'):
        raise UploadError('Invalid upload part.', 400)
    if not isinstance(checksum, str) or not re.fullmatch(r'[A-Za-z0-9+/]{43}=', checksum):
        raise UploadError('Invalid upload part checksum.', 400)
    return {'url': client.generate_presigned_url('upload_part', Params={
        **storage_params(session), 'UploadId': session['s3_upload_id'],
        'PartNumber': number, 'ChecksumSHA256': checksum, 'ContentLength': expected_size(session, number),
    }, ExpiresIn=900)}


def complete(client, session, administrator):
    url = object_url(session['object_key'])
    if session.get('completed'):
        if not content_collection.find_one({'_id': session['content_id']}, {'_id': 1}):
            raise UploadError('This upload has already finished and its library item was removed.', 410)
        return {'status_code': 200, 'content_id': str(session['content_id']), 'content_url': url}

    screen = media_target(administrator, session['screen_id'], session['content_id'])
    parts = list_or_completed(client, session)
    if parts is not None:
        if len(parts) != part_count(session):
            raise UploadError('Some parts are still missing. Resume the upload.', 409)
        try:
            client.complete_multipart_upload(
                **storage_params(session), UploadId=session['s3_upload_id'],
                MultipartUpload={'Parts': [
                    {'PartNumber': part['PartNumber'], 'ETag': part['ETag'],
                     'ChecksumSHA256': part['ChecksumSHA256']}
                    for _, part in sorted(parts.items())
                ]},
            )
        except ClientError as error:
            if error_code(error) != 'NoSuchUpload' or not completed_object(client, session):
                raise
    if not completed_object(client, session):
        raise UploadError('Storage has not confirmed the upload. Retry to finish it.', 503)

    if not register_media(
        content_id=session['content_id'], owner_id=administrator['_id'], title=session['title'],
        description=session['description'], url=url, extension=session['extension'],
        is_video=session['extension'] in VIDEOS, library_screen=screen,
    ):
        raise UploadError('The file was saved to the global library, but the screen is unavailable.', 404)
    sessions.update_one({'_id': session['_id']}, {'$set': {'completed': True}})
    thumb_url = generate_thumbnail_with_timeout(
        session['content_id'], url, content_format=session['extension'], wait_seconds=4.0,
    )
    payload = {'status_code': 200, 'content_id': str(session['content_id']), 'content_url': url}
    if thumb_url:
        payload['thumbnail_url'] = thumb_url
    return payload


def media_upload(service, data, administrator):
    client = get_s3_client()
    if not client or not AWS_STORAGE_BUCKET_NAME:
        return Response({'status_text': 'Resumable storage is unavailable.'}, status=503)
    try:
        session_id = identify_session(data, administrator)
        if service == 'StartMediaUpload':
            return Response(begin(client, data, administrator, session_id))
        session = sessions.find_one({'_id': session_id})
        if not session:
            raise UploadError('Upload session not found.', 404)
        if service == 'SignMediaUploadPart':
            return Response(sign_part(client, data, session))
        return Response(complete(client, session, administrator))
    except UploadError as error:
        return Response({'status_text': str(error)}, status=error.status)
    except (BotoCoreError, ClientError):
        logger.exception('S3 multipart upload request failed')
        return Response({'status_text': 'Storage could not process the upload. Try resuming.'}, status=503)
