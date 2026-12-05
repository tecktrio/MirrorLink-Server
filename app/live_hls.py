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
