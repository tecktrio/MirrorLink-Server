import hashlib
import json
import logging
import os
import shutil
import signal
import subprocess
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from urllib.parse import unquote, urlsplit
from uuid import uuid4

from bson import ObjectId
from django.core.management.base import BaseCommand, CommandError
from pymongo.errors import DuplicateKeyError

from app.views import get_owner_by_admin_id, plan_is_active
from app.conductor import MirrorConductor
from app.live_hls import manifest_key, program_date, signed_url
from app.models import mirror_collection
from s3_config import (
    AWS_S3_CUSTOM_DOMAIN, AWS_S3_REGION_NAME, AWS_STORAGE_BUCKET_NAME, BASE_DIR,
    get_s3_client,
)

logger = logging.getLogger(__name__)
BUCKET = AWS_STORAGE_BUCKET_NAME
TARGET_DURATION = 3
MEDIA_FORMATS = "mov,mp4,m4a,3gp,3g2,mj2,matroska,webm,ogg,avi,image2,jpeg_pipe,png_pipe,webp_pipe,gif,bmp_pipe"


def download_source(client, url, destination):
    parsed = urlsplit(url)
    key = unquote(parsed.path).lstrip('/')
    s3_hosts = {
        f'{BUCKET}.s3.{AWS_S3_REGION_NAME}.amazonaws.com',
        f'{BUCKET}.s3.amazonaws.com', AWS_S3_CUSTOM_DOMAIN,
    }
    # Only read assets from MirrorLink storage. Never feed an arbitrary URL to FFmpeg.
    if parsed.scheme == 'https' and parsed.hostname in s3_hosts and key.startswith('contents/'):
        client.download_file(BUCKET, key, str(destination))
        return
    if parsed.hostname == 'mirrorlink.bigburry.com' and key.startswith('Contents/'):
        path = BASE_DIR / 'Contents' / Path(key).name
        shutil.copyfile(path, destination)
        return
    raise ValueError('Media source is outside configured MirrorLink storage')


def build_segments(client, item, revision):
    url, is_video, duration = item
    signature = json.dumps([item, 3]).encode()
    prefix = f'hls/assets/{hashlib.sha256(signature).hexdigest()}'
    index_key = f'{prefix}/segments.json'
    try:
        with client.get_object(Bucket=BUCKET, Key=index_key)['Body'] as body:
            return json.load(body)
    except client.exceptions.NoSuchKey:
        pass

    with TemporaryDirectory() as directory:
        root = Path(directory)
        suffix = Path(urlsplit(url).path).suffix
        source = root / f'source{suffix}'
        download_source(client, url, source)
        options = ['-format_whitelist', MEDIA_FORMATS, '-i', str(source)]
        audio = subprocess.run([
            'ffprobe', '-v', 'error', '-protocol_whitelist', 'file,pipe',
            '-format_whitelist', MEDIA_FORMATS,
            '-select_streams', 'a:0', '-show_entries', 'stream=index',
            '-of', 'csv=p=0', str(source),
        ], check=True, capture_output=True, timeout=60).stdout.strip() if is_video else b''
        if not audio:
            options += ['-f', 'lavfi', '-i', 'anullsrc=r=48000:cl=stereo']
        still_frame = '' if is_video else f'tpad=stop_mode=clone:stop_duration={duration},'
        command = [
            'ffmpeg', '-nostdin', '-v', 'error', '-protocol_whitelist', 'file,pipe',
            *options, '-map', '0:v:0', '-map', '0:a:0' if audio else '1:a:0',
            '-af', 'apad', '-c:a', 'aac', '-ar', '48000', '-ac', '2', '-b:a', '96k', '-shortest',
            '-vf', 'scale=960:540:force_original_aspect_ratio=decrease:force_divisible_by=2,'
                   f'pad=960:540:(ow-iw)/2:(oh-ih)/2,setsar=1,{still_frame}fps=25',
            '-c:v', 'libx264', '-preset', 'fast', '-profile:v', 'main',
            '-pix_fmt', 'yuv420p', '-b:v', '1200k', '-maxrate', '1500k',
            '-bufsize', '3000k', '-g', '50', '-keyint_min', '50', '-sc_threshold', '0',
        ]
        if duration is not None:
            command += ['-t', str(duration)]
        command += [
            '-f', 'hls', '-hls_time', '2', '-hls_list_size', '0',
            '-hls_segment_filename', str(root / 'part-%06d.ts'), str(root / 'index.m3u8'),
        ]
        subprocess.run(command, check=True, capture_output=True, timeout=7200)
        segments = []
        for line in (root / 'index.m3u8').read_text().splitlines():
            if line.startswith('#EXTINF:'):
                seconds = float(line.removeprefix('#EXTINF:').rstrip(','))
            elif line.startswith('part-'):
                key = f'{prefix}/{revision}/{line}'
                client.upload_file(str(root / line), BUCKET, key, ExtraArgs={'ContentType': 'video/mp2t'})
                segments.append((seconds, key, not segments))
        if not segments:
            raise ValueError('Media produced no playable segments')
        client.put_object(Bucket=BUCKET, Key=index_key, Body=json.dumps(segments), ContentType='application/json')
        return segments


def playlist_inputs(conductor, mirror):
    # Explicit overrides are tracked separately from duration estimates reported by legacy TVs.
    trims = mirror.get('hls_video_trims', {})
    items = []
    for content in conductor.get_active_contents(mirror):
        url = content.get('content_url')
        if not url:
            url = ''
        suffix = Path(urlsplit(url).path).suffix.lower()
        is_video = 'video' in str(content.get('content_format', '')).lower() or suffix in {
            '.mp4', '.webm', '.ogg', '.ogv', '.mov', '.m4v', '.mkv', '.avi'
        }
        duration = trims.get(str(content['_id'])) if is_video else max(2, content['duration'])
        items.append((str(content['_id']), url, is_video, duration))
    return tuple(items)


class Channel:
    def __init__(self, mirror_id, client, pool):
        self.mirror_id = mirror_id
        self.client = client
        self.conductor = MirrorConductor(mirror_id)
        self.pool = pool
        self.generation = uuid4().hex
        self.active_inputs = self.pending_inputs = self.failed_inputs = None
        self.future = None
        self.segments = []
        self.window = deque()
        self.position = self.sequence = self.discontinuities = 0
        self.next_at = 0
        self.refresh_at = 0
        self.url = None
        self.issued = 0
        self.last_status = 0
        self.last_seek = time.time()
        self.clip_positions = {}
        self.inputs = ()
        self.next_inspection = 0
        self.eligible = False
        self.retry_at = 0

    def prepare(self, inputs):
        segments = []
        positions = {}
        for content_id, url, is_video, duration in inputs:
            positions.setdefault(content_id, len(segments))
            segments.extend(build_segments(self.client, (url, is_video, duration), uuid4().hex))
        return segments, positions

    def status(self, state, available=False):
        now = time.time()
        mirror_collection.update_one({'_id': self.mirror_id}, {'$set': {'live_hls': {
            'state': state, 'available': available, 'updated': now, 'url': self.url,
            'manifest_issued': self.issued, 'generation': self.generation,
        }}})
        self.last_status = now

    def write_manifest(self):
        lines = [
            '#EXTM3U', '#EXT-X-VERSION:3', f'#EXT-X-TARGETDURATION:{TARGET_DURATION}',
            f'#EXT-X-MEDIA-SEQUENCE:{self.sequence}',
            f'#EXT-X-DISCONTINUITY-SEQUENCE:{self.discontinuities}',
            '#EXT-X-INDEPENDENT-SEGMENTS',
        ]
        for duration, _, boundary, starts, url, _ in self.window:
            if boundary:
                lines.append('#EXT-X-DISCONTINUITY')
            lines.extend([f'#EXT-X-PROGRAM-DATE-TIME:{program_date(starts)}',
                          f'#EXTINF:{duration:.6f},', url])
        self.client.put_object(
            Bucket=BUCKET, Key=manifest_key(self.mirror_id, self.generation), Body=('\n'.join(lines) + '\n').encode(),
            ContentType='application/vnd.apple.mpegurl', CacheControl='no-store',
        )

    def reset_window(self):
        if self.window:
            self.generation = uuid4().hex
            self.sequence = self.discontinuities = 0
            self.window.clear()
            self.issued = 0

    def tick(self, mirror):
        now = time.time()
        if now >= self.next_inspection:
            self.eligible = (
                mirror.get('is_active') is not False
                and str(mirror.get('status', '')).lower() not in ('inactive', 'disabled')
                and plan_is_active(get_owner_by_admin_id(mirror.get('administrator_id')))
            )
            self.inputs = playlist_inputs(self.conductor, mirror) if self.eligible else ()
            self.next_inspection = now + 2
        if not self.eligible:
            if self.window:
                self.client.delete_object(Bucket=BUCKET, Key=manifest_key(self.mirror_id, self.generation))
            self.reset_window()
            self.segments = []
            self.active_inputs = None
            self.position = 0
            self.next_at = 0
            if now >= self.last_status + 2:
                self.status('waiting')
            return

        inputs = self.inputs
        if not inputs:
            if self.window:
                self.client.delete_object(Bucket=BUCKET, Key=manifest_key(self.mirror_id, self.generation))
            self.reset_window()
            self.segments = []
            self.active_inputs = None
            self.position = 0
            self.next_at = 0
            if now >= self.last_status + 2:
                self.status('empty')
            return

        if self.future is None and inputs != self.active_inputs and (inputs != self.failed_inputs or now >= self.retry_at):
            self.pending_inputs = inputs
            self.future = self.pool.submit(self.prepare, inputs)
        at_boundary = not self.segments or self.segments[self.position][2]
        if self.future and self.future.done() and (at_boundary or self.pending_inputs != inputs):
            try:
                prepared = self.future.result()
                if self.pending_inputs == inputs:
                    self.segments, self.clip_positions = prepared
                    self.position = 0
                    self.active_inputs = inputs
                    self.failed_inputs = None
            except Exception:
                logger.exception('HLS preparation failed for screen %s', self.mirror_id)
                self.failed_inputs = self.pending_inputs
                self.retry_at = now + 60
            self.future = None

        seek = mirror.get('live_hls_seek') or {}
        if self.segments and seek.get('timestamp', 0) > self.last_seek:
            self.last_seek = seek['timestamp']
            position = self.clip_positions.get(str(seek.get('content_id')))
            if position is not None:
                self.position = position

        buffered = sum(segment[0] for segment in self.window)
        paused = mirror.get('playback_state') == 'paused'
        if self.segments and (not paused or buffered < 9) and now >= self.next_at:
            duration, key, boundary = self.segments[self.position]
            start = self.next_at if 0 <= now - self.next_at < 1 else now
            self.window.append((duration, key, boundary, start, signed_url(key, 3600), now))
            self.position = (self.position + 1) % len(self.segments)
            self.next_at = start + duration
            buffered += duration
            while buffered - self.window[0][0] >= 14:
                removed = self.window.popleft()
                buffered -= removed[0]
                self.discontinuities += int(removed[2])
                self.sequence += 1
            self.refresh_at = 0
        if self.window and self.window[0][5] + 3300 <= now:
            # A long pause can outlive its segment signatures. Publish a new
            # playlist URI before changing any segment URI in the old window.
            self.generation = uuid4().hex
            self.window = deque(
                (duration, key, boundary, starts, signed_url(key, 3600), now)
                for duration, key, boundary, starts, _, _ in self.window
            )
            self.issued = 0
            self.refresh_at = 0
        if self.window and now >= self.refresh_at:
            self.write_manifest()
            self.refresh_at = now + 20
        if self.window and self.issued + 1500 < now:
            self.url = signed_url(manifest_key(self.mirror_id, self.generation), 3600)
            self.issued = now
        if now >= self.last_status + 2:
            state = 'error' if self.failed_inputs == inputs else 'preparing' if (
                self.active_inputs != inputs or buffered < 9
            ) else 'ready'
            self.status(state, buffered >= 9)


class Command(BaseCommand):
    help = 'Publish the direct S3 HLS feeds for MirrorLink screens.'

    def handle(self, *args, **options):
        scope = os.getenv('MIRRORLINK_HLS_SCREENS', '').split()
        if not all(ObjectId.is_valid(value) for value in scope):
            raise CommandError('MIRRORLINK_HLS_SCREENS must contain space-separated screen IDs.')
        client = get_s3_client()
        if not BUCKET or not client or not all(shutil.which(tool) for tool in ('ffmpeg', 'ffprobe')):
            raise CommandError('Configured S3 storage, FFmpeg with libx264, and FFprobe are required.')

        query = {'_id': {'$in': [item for value in scope for item in (ObjectId(value), value)]}} if scope else {}
        leases = mirror_collection.database['live_hls_leases']
        owner = uuid4().hex
        stopping = Event()
        old_handler = signal.signal(signal.SIGTERM, lambda *_: stopping.set())
        channels = {}
        mirrors = {}
        renewal = {}
        refresh_at = 0
        pool = ThreadPoolExecutor(max_workers=2)
        try:
            while not stopping.wait(0.25):
                now = time.monotonic()
                if now >= refresh_at:
                    mirrors = {mirror['_id']: mirror for mirror in mirror_collection.find(query)}
                    refresh_at = now + 2
                    for mirror_id in set(renewal) - mirrors.keys():
                        channel = channels.pop(mirror_id, None)
                        if channel and channel.window:
                            client.delete_object(Bucket=BUCKET, Key=manifest_key(mirror_id, channel.generation))
                        leases.delete_one({'_id': mirror_id, 'owner': owner})
                        renewal.pop(mirror_id)
                for mirror_id, mirror in mirrors.items():
                    if not ObjectId.is_valid(mirror_id):
                        continue
                    if time.monotonic() >= renewal.get(mirror_id, 0):
                        timestamp = time.time()
                        try:
                            leases.update_one(
                                {'_id': mirror_id, '$or': [{'owner': owner}, {'expires': {'$lt': timestamp}}]},
                                {'$set': {'owner': owner, 'expires': timestamp + 60}}, upsert=True,
                            )
                        except DuplicateKeyError:
                            channels.pop(mirror_id, None)
                            renewal[mirror_id] = time.monotonic() + 2
                            continue
                        renewal[mirror_id] = time.monotonic() + 15
                        if mirror_id not in channels:
                            channels[mirror_id] = Channel(mirror_id, client, pool)
                    channel = channels.get(mirror_id)
                    if channel is None:
                        continue
                    try:
                        channel.tick(mirror)
                    except Exception:
                        logger.exception('HLS publishing failed for screen %s', mirror_id)
                        channel.status('error')
                        channel.refresh_at = 0
        except KeyboardInterrupt:
            pass
        finally:
            signal.signal(signal.SIGTERM, old_handler)
            try:
                leases.delete_many({'owner': owner})
            finally:
                pool.shutdown(wait=False, cancel_futures=True)
