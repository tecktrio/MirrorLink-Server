"""Fast first-frame JPEG thumbnail generation for images and videos."""
import logging
import os
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError

from bson import ObjectId

from s3_config import (
    AWS_S3_CUSTOM_DOMAIN, AWS_S3_REGION_NAME, AWS_STORAGE_BUCKET_NAME,
    content_preview_url, is_s3_configured, upload_file_to_s3,
)
from .models import content_collection

logger = logging.getLogger(__name__)

THUMBNAIL_MAX_WIDTH = 320
THUMBNAIL_CACHE_CONTROL = 'public, max-age=31536000, immutable'
SKIP_FORMATS = {'svg', 'menu'}

TRUSTED_HOSTS = {
    f'{AWS_STORAGE_BUCKET_NAME}.s3.amazonaws.com',
    f'{AWS_STORAGE_BUCKET_NAME}.s3.{AWS_S3_REGION_NAME}.amazonaws.com',
    AWS_S3_CUSTOM_DOMAIN,
    'mirrorlink.bigburry.com',
}
TRUSTED_HOSTS.discard(None)


def trusted_source(source):
    """Only allow our own storage hosts or local files; never feed arbitrary URLs to FFmpeg."""
    if not isinstance(source, str) or not source:
        return False
    if source.startswith(('https://', 'http://')):
        parsed = urllib.parse.urlsplit(source)
        return parsed.hostname in TRUSTED_HOSTS
    return not source.startswith('data:') and os.path.isfile(source)


_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix='thumb-gen')
_pending_lock = threading.Lock()
_pending_ids = set()
_failed_until = {}
FAILURE_COOLDOWN_SECONDS = 600


def _ffmpeg_bin():
    return shutil.which('ffmpeg')


def generate_thumbnail_file(source_path_or_url, output_path, timeout=20):
    """Extract a scaled first-frame JPEG thumbnail from a local file or URL."""
    ffmpeg = _ffmpeg_bin()
    if not ffmpeg or not source_path_or_url:
        return False

    cmd = [
        ffmpeg,
        '-y',
        '-loglevel', 'error',
        '-i', str(source_path_or_url),
        '-vframes', '1',
        '-vf', f"scale='min({THUMBNAIL_MAX_WIDTH},iw)':-2",
        '-q:v', '5',
        '-f', 'image2',
        output_path,
    ]
    try:
        result = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
        return result.returncode == 0 and os.path.exists(output_path) and os.path.getsize(output_path) > 0
    except Exception as exc:
        logger.debug('Thumbnail ffmpeg error for %s: %s', source_path_or_url, exc)
        return False


def create_and_store_thumbnail(content_id, source_path_or_url, *, content_format='', timeout=20):
    """Generate a JPEG thumbnail and upload it to S3 (or local Contents/thumbnails)."""
    fmt = str(content_format or '').lower().strip('.')
    if fmt in SKIP_FORMATS or not source_path_or_url:
        return None
    if not trusted_source(source_path_or_url):
        logger.debug('Skipping untrusted thumbnail source: %s', source_path_or_url)
        return None

    cid = str(content_id)
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(suffix='.jpg', delete=False) as tmp:
            tmp_path = tmp.name

        if not generate_thumbnail_file(source_path_or_url, tmp_path, timeout=timeout):
            return None

        object_key = f'thumbnails/{cid}.jpg'
        if is_s3_configured():
            return upload_file_to_s3(
                tmp_path,
                object_name=object_key,
                content_type='image/jpeg',
                cache_control=THUMBNAIL_CACHE_CONTROL,
            )

        local_dir = os.path.join('Contents', 'thumbnails')
        os.makedirs(local_dir, exist_ok=True)
        local_path = os.path.join(local_dir, f'{cid}.jpg')
        shutil.copyfile(tmp_path, local_path)
        return f'https://mirrorlink.bigburry.com/Contents/thumbnails/{cid}.jpg'
    except Exception as exc:
        logger.debug('Failed to store thumbnail for %s: %s', cid, exc)
        return None
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def _backfill_thumbnail(content_id, source_url, content_format):
    cid = str(content_id)
    thumb_url = None
    try:
        # FFmpeg must read a trusted storage URL; CDN delivery is for viewers.
        signed = content_preview_url(source_url, use_cdn=False) or source_url
        thumb_url = create_and_store_thumbnail(cid, signed, content_format=content_format, timeout=25)
        if thumb_url and ObjectId.is_valid(cid):
            content_collection.update_one(
                {'_id': ObjectId(cid)},
                {'$set': {'thumbnail_url': thumb_url}},
            )
        if not thumb_url:
            with _pending_lock:
                _failed_until[cid] = time.monotonic() + FAILURE_COOLDOWN_SECONDS
        return thumb_url
    except Exception as exc:
        logger.debug('Thumbnail backfill failed for %s: %s', cid, exc)
        with _pending_lock:
            _failed_until[cid] = time.monotonic() + FAILURE_COOLDOWN_SECONDS
        return None
    finally:
        with _pending_lock:
            _pending_ids.discard(cid)


def generate_thumbnail_with_timeout(content_id, source_url, content_format='', wait_seconds=4.0):
    """Start thumbnail generation and wait briefly so fast files return with a thumbnail immediately."""
    cid = str(content_id)
    with _pending_lock:
        if cid in _pending_ids:
            return None
        _pending_ids.add(cid)
    future = _executor.submit(_backfill_thumbnail, cid, source_url, content_format)
    try:
        return future.result(timeout=wait_seconds)
    except FuturesTimeoutError:
        return None
    except Exception:
        return None


def ensure_content_thumbnail_async(item):
    """Queue background thumbnail generation for legacy content items missing thumbnail_url."""
    if not isinstance(item, dict) or item.get('thumbnail_url') or item.get('is_menu'):
        return
    cid = item.get('_id')
    source_url = item.get('content_url')
    fmt = str(item.get('content_format') or '').lower().strip('.')
    if not cid or not source_url or fmt in SKIP_FORMATS or str(source_url).startswith('data:'):
        return
    cid_str = str(cid)
    with _pending_lock:
        if cid_str in _pending_ids:
            return
        until = _failed_until.get(cid_str)
        if until and until > time.monotonic():
            return
        if len(_failed_until) > 4096:
            now = time.monotonic()
            for key in [k for k, v in _failed_until.items() if v <= now]:
                _failed_until.pop(key, None)
        _pending_ids.add(cid_str)
    _executor.submit(_backfill_thumbnail, cid_str, source_url, fmt)
