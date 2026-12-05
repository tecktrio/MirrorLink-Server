"""Shared state and delivery URLs for live HLS streams."""
import os
import time
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from urllib.parse import quote, urlsplit

from botocore.signers import CloudFrontSigner
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from s3_config import AWS_STORAGE_BUCKET_NAME, get_s3_client


def manifest_key(mirror_id, generation):
    return f'hls/channels/{mirror_id}/{generation}.m3u8'


def signed_url(key, lifetime):
    return get_s3_client().generate_presigned_url(
        'get_object', Params={'Bucket': AWS_STORAGE_BUCKET_NAME, 'Key': key}, ExpiresIn=lifetime
    )


@lru_cache(maxsize=1)
def segment_delivery():
    endpoint = os.getenv('MIRRORLINK_HLS_CDN_URL', '').strip().rstrip('/')
    if not endpoint:
        return '', None, frozenset()

    url = urlsplit(endpoint)
    if url.scheme != 'https' or not url.hostname or url.netloc != url.hostname or url.path or url.query or url.fragment:
        raise ValueError('MIRRORLINK_HLS_CDN_URL must be an HTTPS hostname.')
    key_id = os.getenv('MIRRORLINK_HLS_CDN_KEY_ID', '').strip()
    key_file = os.getenv('MIRRORLINK_HLS_CDN_KEY_FILE', '').strip()
    screens = frozenset(os.getenv('MIRRORLINK_HLS_CDN_SCREENS', '').split())
    if not key_id or not key_file or not screens:
        raise ValueError('CloudFront segment delivery requires a public key ID, private key file, and screen IDs or *.')

    private_key = serialization.load_pem_private_key(Path(key_file).read_bytes(), password=None)
    if not isinstance(private_key, rsa.RSAPrivateKey) or private_key.key_size != 2048:
        raise ValueError('CloudFront segment delivery requires a 2048-bit RSA key.')

    def sign(message):
        return private_key.sign(message, padding.PKCS1v15(), hashes.SHA1())

    return endpoint, CloudFrontSigner(key_id, sign), screens


def segment_url(key, lifetime, mirror_id):
    endpoint, signer, screens = segment_delivery()
    if '*' not in screens and str(mirror_id) not in screens:
        return signed_url(key, lifetime)
    return signer.generate_presigned_url(
        f"{endpoint}/{quote(key)}",
        date_less_than=datetime.fromtimestamp(time.time() + lifetime, timezone.utc),
    )


def playback_status(mirror, include_url=False):
    status = mirror.get('live_hls', {})
    updated = status.get('updated', 0)
    available = bool(status.get('available')) and time.time() - updated < 20
    state = status.get('state', 'waiting') if time.time() - updated < 20 else 'waiting'
    result = {'state': state, 'available': available}
    if include_url and available:
        # Keep the manifest URL stable across polls until it needs renewing.
        issued = status.get('manifest_issued', 0)
        if issued + 1800 > time.time():
            result.update(url=status.get('url'), generation=status.get('generation'))
    return result


def timeline_snapshot(mirror):
    return {
        'administrator_id': mirror.get('administrator_id'),
        'contents': mirror.get('contents') or [],
        'timeslots': mirror.get('timeslots') or [],
        'disabled_contents': mirror.get('disabled_contents') or [],
        'content_durations': mirror.get('content_durations') or {},
        'hls_video_trims': mirror.get('hls_video_trims') or {},
        'photo_duration': mirror.get('photo_duration') or 5,
        'timezone': mirror.get('timezone'),
    }


def screen_update_status(mirror):
    job = mirror.get('hls_publish') or {}
    live = mirror.get('live_hls') or {}
    delivery = None
    if job.get('state') == 'ready' and (mirror.get('hls_timeline') or {}).get('revision') == job.get('id'):
        if mirror.get('is_active') is False or str(mirror.get('status', '')).lower() in ('inactive', 'disabled'):
            delivery = 'inactive'
        elif job.get('active_count') == 0:
            delivery = 'empty'
        elif job.get('changes_active_playlist') is False:
            delivery = 'unchanged'
        elif mirror.get('playback_state') == 'paused':
            delivery = 'paused'
        elif time.time() - live.get('updated', 0) >= 20:
            delivery = 'waiting'
        elif live.get('revision') == job['id'] and live.get('state') == 'ready':
            delivery = 'live'
        elif live.get('state') == 'error':
            delivery = 'error'
        else:
            delivery = 'switching'
    return {
        'id': job.get('id'),
        'state': job.get('state', 'idle'),
        'completed': job.get('completed', 0),
        'total': job.get('total'),
        'skipped': job.get('skipped', 0),
        'skippedItems': job.get('skipped_items', []),
        'reused': job.get('reused', 0),
        'converted': job.get('converted', 0),
        'delivery': delivery,
        'error': job.get('error'),
        'currentItemId': job.get('current_item_id'),
        'percent': job.get('percent'),
        'stage': job.get('stage'),
        'quality': job.get('quality'),
        'failedItemId': job.get('failed_item_id'),
    }


def program_date(timestamp):
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat(timespec='milliseconds')
