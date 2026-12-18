"""Generate a lightweight, silent MP4 for draft timeline playback."""
import logging
import shutil
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import BoundedSemaphore
from uuid import uuid4

from pymongo import ReturnDocument

from s3_config import (
    AWS_STORAGE_BUCKET_NAME, content_preview_url, delete_file_from_s3,
    get_s3_client, object_url, stored_object_key, upload_file_to_s3,
)
from .models import content_collection

PREFIX = 'editor-previews/'
VIDEO_FORMATS = {'mp4', 'mov', 'webm', 'm4v', 'avi', 'mkv', 'ogg', 'ogv'}
FORMATS = 'mov,mp4,m4a,3gp,3g2,mj2,matroska,webm,ogg,avi'
ENCODE_TIMEOUT = 300
logger = logging.getLogger(__name__)
_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='editor-preview')
_capacity = BoundedSemaphore(1)


def _generate(item, source_key, claim):
    identity = {'_id': item['_id'], 'content_url': item['content_url'], 'editor_preview.claim': claim}
    key = f"{PREFIX}{item['_id']}/{claim}.mp4"
    try:
        with TemporaryDirectory() as directory:
            source = Path(directory) / 'input'
            output = Path(directory) / 'preview.mp4'
            get_s3_client().download_file(AWS_STORAGE_BUCKET_NAME, source_key, str(source))
            subprocess.run([
                'ffmpeg', '-nostdin', '-v', 'error', '-protocol_whitelist', 'file,pipe',
                '-format_whitelist', FORMATS, '-threads', '1', '-filter_threads', '1',
                '-i', str(source), '-map', '0:v:0', '-an',
                '-vf', "scale='min(480,iw)':'min(270,ih)':force_original_aspect_ratio=decrease:force_divisible_by=2,setsar=1,fps=20",
                '-c:v', 'libx264', '-threads:v', '1', '-preset', 'ultrafast',
                '-pix_fmt', 'yuv420p', '-crf', '29', '-movflags', '+faststart', str(output),
            ], check=True, capture_output=True, timeout=ENCODE_TIMEOUT)
            if not upload_file_to_s3(str(output), object_name=key, content_type='video/mp4'):
                raise RuntimeError('Could not store editor preview')
        ready = {'state': 'ready', 'source_url': item['content_url'], 'key': key}
        if not content_collection.update_one(identity, {'$set': {'editor_preview': ready}}).matched_count:
            delete_file_from_s3(key)
    except Exception:
        logger.warning('Could not generate editor preview for %s', item['_id'], exc_info=True)
        content_collection.update_one(identity, {'$set': {'editor_preview': {
            'state': 'failed', 'source_url': item['content_url'], 'expires': time.time() + 600,
        }}})
    finally:
        _capacity.release()


def video_preview_status(item):
    source_url = item.get('content_url')
    source_key = stored_object_key(source_url, ('contents/',))
    fmt = str(item.get('content_format', '')).lower().lstrip('.')
    if not source_key or not (fmt in VIDEO_FORMATS or 'video' in fmt) or not shutil.which('ffmpeg') or not get_s3_client():
        return {'state': 'unavailable'}
    preview = item.get('editor_preview') or {}
    now = time.time()
    if preview.get('source_url') == source_url:
        if preview.get('state') == 'ready' and preview.get('key'):
            url = content_preview_url(object_url(preview['key']), (PREFIX,))
            return {'state': 'ready', 'url': url} if url else {'state': 'unavailable'}
        if preview.get('expires', 0) > now:
            return {'state': preview['state']}
    if not _capacity.acquire(blocking=False):
        return {'state': 'waiting'}
    claim = uuid4().hex
    pending = {'state': 'preparing', 'claim': claim, 'source_url': source_url, 'expires': now + 2 * ENCODE_TIMEOUT}
    try:
        claimed = content_collection.find_one_and_update(
            {'_id': item['_id'], 'content_url': source_url, 'editor_preview': item.get('editor_preview')},
            {'$set': {'editor_preview': pending}}, return_document=ReturnDocument.AFTER,
        )
        if claimed:
            _executor.submit(_generate, item, source_key, claim)
            return {'state': 'preparing'}
    except Exception:
        _capacity.release()
        raise
    _capacity.release()
    return {'state': 'waiting'}
