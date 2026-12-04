"""Shared state for the direct-to-S3 live streams."""
import time
from datetime import datetime, timezone

from s3_config import AWS_STORAGE_BUCKET_NAME, get_s3_client


def manifest_key(mirror_id, generation):
    return f'hls/channels/{mirror_id}/{generation}.m3u8'


def signed_url(key, lifetime):
    return get_s3_client().generate_presigned_url(
        'get_object', Params={'Bucket': AWS_STORAGE_BUCKET_NAME, 'Key': key}, ExpiresIn=lifetime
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
    return {
        'id': job.get('id'),
        'state': job.get('state', 'idle'),
        'completed': job.get('completed', 0),
        'total': job.get('total'),
        'skipped': job.get('skipped', 0),
        'error': job.get('error'),
        'currentItemId': job.get('current_item_id'),
        'failedItemId': job.get('failed_item_id'),
    }


def program_date(timestamp):
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat(timespec='milliseconds')
