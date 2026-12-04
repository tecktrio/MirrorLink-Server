"""Shared state for the opt-in, direct-to-S3 HLS pilot."""
import os
import time
from datetime import datetime, timezone

from s3_config import AWS_STORAGE_BUCKET_NAME, get_s3_client


def enabled(mirror):
    return str(mirror['_id']) in os.getenv('MIRRORLINK_HLS_SCREENS', '').split()


def manifest_key(mirror_id, generation):
    return f'hls/channels/{mirror_id}/{generation}.m3u8'


def signed_url(key, lifetime):
    return get_s3_client().generate_presigned_url(
        'get_object', Params={'Bucket': AWS_STORAGE_BUCKET_NAME, 'Key': key}, ExpiresIn=lifetime
    )


def playback_status(mirror, include_url=False):
    if not enabled(mirror):
        return {'state': 'disabled'}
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


def program_date(timestamp):
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat(timespec='milliseconds')
