import fcntl
import hashlib
import json
import logging
import math
import os
import shutil
import signal
import subprocess
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor, wait
from pathlib import Path
from tempfile import TemporaryDirectory, TemporaryFile
from threading import Event
from urllib.parse import unquote, urlsplit
from uuid import uuid4

from bson import ObjectId
from django.core.management.base import BaseCommand, CommandError
from pymongo import timeout
from pymongo.errors import DuplicateKeyError, PyMongoError
from pymongo.write_concern import WriteConcern

from app.views import get_owner_by_admin_id, plan_is_active
from app.conductor import MirrorConductor
from app.freestreamer import OWNER_ID, SCREEN_TYPE
from app.live_hls import manifest_key, program_date, segment_delivery, segment_url, signed_url, timeline_snapshot
from app.models import mirror_collection
from s3_config import (
    AWS_S3_CUSTOM_DOMAIN, AWS_S3_REGION_NAME, AWS_STORAGE_BUCKET_NAME, BASE_DIR,
    get_s3_client,
)

logger = logging.getLogger(__name__)
BUCKET = AWS_STORAGE_BUCKET_NAME
TARGET_DURATION = 3
MAX_CATCH_UP_SEGMENTS = 128
PLAYLIST_WINDOW_SECONDS = 24
DEFAULT_QUALITY = '540p'
# Width, height, average video bitrate, peak video bitrate, in kilobits.
QUALITIES = {'360p': (640, 360, 450, 650), '540p': (960, 540, 1200, 1500),
             '720p': (1280, 720, 2400, 3000), '1080p': (1920, 1080, 4500, 5500),
             '1440p': (2560, 1440, 8000, 10000), '2160p': (3840, 2160, 14000, 18000)}
LEGACY_QUALITIES = ('360p', '540p', '720p')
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


def encode_with_progress(command, progress_path, duration, report):
    if report is None or not duration:
        subprocess.run(command, check=True, capture_output=True, timeout=7200)
        return
    command = [command[0], '-progress', str(progress_path), *command[1:]]
    deadline = time.monotonic() + 7200
    with progress_path.open('w+') as progress, TemporaryFile() as errors:
        with subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=errors) as process:
            try:
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise subprocess.TimeoutExpired(command, 7200)
                    try:
                        result = process.wait(timeout=min(1, remaining))
                    except subprocess.TimeoutExpired:
                        for line in progress:
                            name, _, value = line.strip().partition('=')
                            if name == 'out_time_us' and value.lstrip('-').isdigit():
                                report('encoding', min(.9, max(0, int(value) / 1_000_000 / duration * .9)))
                        continue
                    if result:
                        errors.seek(0)
                        raise subprocess.CalledProcessError(result, command, stderr=errors.read())
                    return
            finally:
                if process.poll() is None:
                    process.kill()


def build_segments(client, item, revision, quality, source_file, on_convert=None, report=None):
    _, is_video, duration = item
    signature = json.dumps([item, 3] if quality == DEFAULT_QUALITY else [item, 3, quality]).encode()
    width, height, bitrate, peak = QUALITIES[quality]
    prefix = f'hls/assets/{hashlib.sha256(signature).hexdigest()}'
    index_key = f'{prefix}/segments.json'
    try:
        with client.get_object(Bucket=BUCKET, Key=index_key)['Body'] as body:
            return json.load(body), True
    except client.exceptions.NoSuchKey:
        pass

    if on_convert is not None:
        on_convert()

    with TemporaryDirectory() as directory:
        root = Path(directory)
        source = source_file()
        options = ['-format_whitelist', MEDIA_FORMATS, '-i', str(source)]
        encode_duration = duration
        audio = False
        if is_video:
            probe = json.loads(subprocess.run([
                'ffprobe', '-v', 'error', '-protocol_whitelist', 'file,pipe',
                '-format_whitelist', MEDIA_FORMATS, '-show_entries',
                'stream=codec_type,duration:format=duration', '-of', 'json', str(source),
            ], check=True, capture_output=True, timeout=60).stdout)
            streams = probe.get('streams', [])
            audio = any(stream.get('codec_type') == 'audio' for stream in streams)
            video = next((stream for stream in streams if stream.get('codec_type') == 'video'), {})
            for value in (video.get('duration'), probe.get('format', {}).get('duration')):
                try:
                    seconds = float(value)
                except (TypeError, ValueError):
                    continue
                if math.isfinite(seconds) and seconds > 0:
                    encode_duration = min(duration, seconds) if duration else seconds
                    break
        if not audio:
            options += ['-f', 'lavfi', '-i', 'anullsrc=r=48000:cl=stereo']
        still_frame = '' if is_video else f'tpad=stop_mode=clone:stop_duration={duration},'
        command = [
            'ffmpeg', '-nostdin', '-v', 'error', '-protocol_whitelist', 'file,pipe',
            *options, '-map', '0:v:0', '-map', '0:a:0' if audio else '1:a:0',
            '-af', 'apad', '-c:a', 'aac', '-ar', '48000', '-ac', '2', '-b:a', '96k', '-shortest',
            '-vf', f'scale={width}:{height}:force_original_aspect_ratio=decrease:force_divisible_by=2,'
                   f'pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1,{still_frame}fps=25',
            '-c:v', 'libx264', '-preset', 'fast', '-profile:v', 'main',
            '-pix_fmt', 'yuv420p', '-b:v', f'{bitrate}k', '-maxrate', f'{peak}k',
            '-bufsize', f'{2 * peak}k', '-g', '50', '-keyint_min', '50', '-sc_threshold', '0',
        ]
        if height > 720:
            command += ['-threads:v', '2']
        if duration is not None:
            command += ['-t', str(duration)]
        command += [
            '-f', 'hls', '-hls_time', '2', '-hls_list_size', '0',
            '-hls_segment_filename', str(root / 'part-%06d.ts'), str(root / 'index.m3u8'),
        ]
        encode_with_progress(command, root / 'ffmpeg.progress', encode_duration, report)
        lines = (root / 'index.m3u8').read_text().splitlines()
        total_parts = sum(line.startswith('part-') for line in lines)
        segments = []
        if report:
            report('saving', .9)
        for line in lines:
            if line.startswith('#EXTINF:'):
                seconds = float(line.removeprefix('#EXTINF:').rstrip(','))
            elif line.startswith('part-'):
                key = f'{prefix}/{revision}/{line}'
                client.upload_file(str(root / line), BUCKET, key, ExtraArgs={'ContentType': 'video/mp2t'})
                segments.append((seconds, key, not segments))
                if report:
                    report('saving', .9 + .1 * len(segments) / total_parts)
        if not segments:
            raise ValueError('Media produced no playable segments')
        client.put_object(Bucket=BUCKET, Key=index_key, Body=json.dumps(segments), ContentType='application/json')
        return segments, False


def build_renditions(client, item, qualities, on_convert=None, report=None):
    with TemporaryDirectory() as directory:
        source = Path(directory) / f"source{Path(urlsplit(item[0]).path).suffix}"

        def source_file():
            if not source.exists():
                download_source(client, item[0], source)
            return source

        tracks = {}
        reused = True
        for index, quality in enumerate(qualities):
            def report_rendition(stage, fraction):
                report(stage, quality, (index + fraction) / len(qualities))

            def start_rendition():
                if on_convert:
                    on_convert()
                if report:
                    report_rendition('encoding', 0)

            tracks[quality], cached = build_segments(
                client, item, uuid4().hex, quality, source_file,
                start_rendition if on_convert or report else None, report_rendition if report else None,
            )
            reused = reused and cached
            if report:
                report_rendition('checking', 1)
        base = tracks[DEFAULT_QUALITY]
        boundaries = [(duration, boundary) for duration, _, boundary in base]
        if any([(duration, boundary) for duration, _, boundary in track] != boundaries
               for track in tracks.values()):
            raise ValueError('Quality levels have different segment boundaries')

        return [
            (duration, {quality: track[index][1] for quality, track in tracks.items()}, boundary)
            for index, (duration, _, boundary) in enumerate(base)
        ], reused


def timeline_qualities(timeline):
    timeline = timeline or {}
    if timeline.get('qualities'):
        return tuple(timeline['qualities'])
    return LEGACY_QUALITIES if timeline.get('adaptive') else (DEFAULT_QUALITY,)


def playlist_inputs(conductor, mirror, content_ids=None):
    # Explicit overrides are tracked separately from duration estimates reported by legacy TVs.
    trims = mirror.get('hls_video_trims', {})
    items = []
    for content in conductor.get_active_contents(mirror, content_ids):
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


def scheduled_inputs(conductor, timeline):
    slots = [slot for slot in timeline['timeslots'] if isinstance(slot, dict)]
    has_default = any(slot.get('is_default') or slot.get('id') == 'default' for slot in slots)
    content_ids = [] if has_default else list(timeline['contents'])
    for slot in slots:
        content_ids.extend(slot.get('contents') or [])
    disabled = {str(value) for value in timeline['disabled_contents']}
    ordered = list(dict.fromkeys(str(value) for value in content_ids if str(value) not in disabled))
    media = playlist_inputs(conductor, timeline, ordered)
    resolved = {entry[0] for entry in media}
    return media, [content_id for content_id in ordered if content_id not in resolved]


def current_playlist(conductor, timeline):
    if not timeline:
        return ()
    items = {item[0]: tuple(item) for item in timeline['media']}
    return tuple(items[str(cid)] for cid in conductor.get_active_content_ids(timeline) if str(cid) in items)


def missing_item_details(timeline, missing):
    slots = [slot for slot in timeline['timeslots'] if isinstance(slot, dict)]
    if not any(slot.get('is_default') or slot.get('id') == 'default' for slot in slots):
        slots.append({'name': 'Default Timeslot', 'contents': timeline['contents']})
    names_by_id = {content_id: [] for content_id in missing}
    for slot in slots:
        name = slot.get('name') or slot.get('id') or 'Unnamed timeslot'
        for content_id in dict.fromkeys(map(str, slot.get('contents') or [])):
            if content_id in names_by_id:
                names_by_id[content_id].append(name)
    return [{'id': content_id, 'timeslots': names} for content_id, names in names_by_id.items()]


class Channel:
    def __init__(self, mirror_id, client, pool, publish_pool, manifest_pool, publish_qualities, status_collection):
        self.mirror_id = mirror_id
        self.client = client
        self.conductor = MirrorConductor(mirror_id)
        self.pool = pool
        self.publish_pool = publish_pool
        self.manifest_pool = manifest_pool
        self.publish_qualities = publish_qualities
        self.status_collection = status_collection
        self.generation = uuid4().hex
        self.active_inputs = self.pending_inputs = self.failed_inputs = None
        self.future = None
        self.segments = []
        self.window = deque()
        self.position = self.sequence = self.discontinuities = 0
        self.next_at = 0
        self.was_paused = False
        self.live_qualities = ()
        self.refresh_at = 0
        self.url = None
        self.issued = 0
        self.last_status = 0
        self.last_seek = time.time()
        self.clip_positions = {}
        self.clips_by_position = {}
        self.last_content_id = None
        self.desired_revision = None
        self.serving_revision = None
        self.published_revision = None
        self.inputs = ()
        self.next_inspection = 0
        self.eligible = False
        self.retry_at = 0
        self.account_active = False
        self.publish_id = None
        self.publish_future = None
        self.bootstrapped = False

    def prepare(self, inputs):
        segments = []
        positions = {}
        for content_id, url, is_video, duration, qualities in inputs:
            positions.setdefault(content_id, len(segments))
            prepared, _ = build_renditions(self.client, (url, is_video, duration), qualities)
            segments.extend(prepared)
        return segments, positions

    def publish_timeline(self, job):
        attempt = uuid4().hex
        job_filter = {'_id': self.mirror_id, 'hls_publish.id': job['id']}
        claimed = mirror_collection.update_one(
            {**job_filter, 'hls_publish.state': {'$in': ['queued', 'preparing']}},
            {'$set': {'hls_publish.state': 'preparing', 'hls_publish.attempt': attempt,
                      'hls_publish.completed': 0, 'hls_publish.total': None, 'hls_publish.skipped': 0,
                      'hls_publish.skipped_items': [], 'hls_publish.percent': 0,
                      'hls_publish.stage': None, 'hls_publish.quality': None,
                      'hls_publish.reused': 0, 'hls_publish.converted': 0}},
        )
        if not claimed.matched_count:
            return
        progress_filter = {**job_filter, 'hls_publish.attempt': attempt}
        timeline = job['timeline']
        failed_id = None
        try:
            media, missing = scheduled_inputs(self.conductor, timeline)
            skipped_items = missing_item_details(timeline, missing)
            mirror_collection.update_one(progress_filter, {'$set': {
                'hls_publish.total': len(media), 'hls_publish.skipped': len(missing),
                'hls_publish.skipped_items': skipped_items,
            }})
            if missing:
                logger.warning('Screen %s has unavailable schedule references: %s', self.mirror_id, ', '.join(missing))
                available_ids = {entry[0] for entry in media}
                active_ids = {str(value) for value in self.conductor.get_active_content_ids(timeline)}
                if not media or (active_ids.intersection(missing) and not active_ids.intersection(available_ids)):
                    mirror_collection.update_one(progress_filter, {'$set': {
                        'hls_publish.state': 'error',
                        'hls_publish.error': 'The schedule has no available media to publish. Replace the missing items and retry.',
                    }})
                    return
            reused = converted = 0
            for index, (content_id, url, is_video, duration) in enumerate(media, 1):
                failed_id = content_id

                def show_conversion():
                    mirror_collection.update_one(
                        progress_filter, {'$set': {'hls_publish.current_item_id': content_id}}
                    )

                last_report = None

                def report_conversion(stage, quality, fraction):
                    nonlocal last_report
                    percent = min(99, int((index - 1 + fraction) * 100 / len(media)))
                    update = (stage, quality, percent)
                    if update == last_report:
                        return
                    mirror_collection.update_one(progress_filter, {'$set': {
                        'hls_publish.percent': percent, 'hls_publish.stage': stage,
                        'hls_publish.quality': quality,
                    }})
                    last_report = update

                _, reused_segments = build_renditions(
                    self.client, (url, is_video, duration), self.publish_qualities,
                    on_convert=show_conversion, report=report_conversion,
                )
                reused += int(reused_segments)
                converted += int(not reused_segments)
                progress = mirror_collection.update_one(progress_filter, {'$set': {
                    'hls_publish.completed': index, 'hls_publish.current_item_id': None,
                    'hls_publish.reused': reused, 'hls_publish.converted': converted,
                }})
                if not progress.matched_count:
                    return
            snapshot = {**timeline, 'media': media, 'revision': job['id'], 'adaptive': True,
                        'qualities': list(self.publish_qualities)}
            previous = mirror_collection.find_one(progress_filter, {'hls_timeline': 1})
            if previous is None:
                return
            active = current_playlist(self.conductor, snapshot)
            previous_timeline = previous.get('hls_timeline') or {}
            previous_active = current_playlist(self.conductor, previous_timeline)
            updated_job = {
                'id': job['id'], 'state': 'ready', 'completed': len(media),
                'total': len(media), 'skipped': len(missing), 'skipped_items': skipped_items, 'reused': reused,
                'percent': 100,
                'converted': converted, 'active_count': len(active),
                'changes_active_playlist': active != previous_active
                or timeline_qualities(previous_timeline) != self.publish_qualities,
            }
            mirror_collection.update_one(progress_filter, {'$set': {
                'hls_timeline': snapshot,
                'hls_publish': updated_job,
                'last_published_at': program_date(time.time()),
            }})
        except Exception as error:
            if isinstance(error, subprocess.CalledProcessError):
                logger.error('FFmpeg could not prepare content %s: %s', failed_id, error.stderr)
            else:
                logger.exception('Screen update failed for screen %s, content %s', self.mirror_id, failed_id)
            message = 'A scheduled item could not be converted.' if failed_id else 'The scheduled media could not be loaded.'
            mirror_collection.update_one(progress_filter, {'$set': {
                'hls_publish.state': 'error',
                'hls_publish.error': message,
                'hls_publish.failed_item_id': failed_id,
            }})

    def inspect_timeline(self, mirror):
        self.account_active = (
            mirror.get('administrator_id') == OWNER_ID
            if mirror.get('screen_type') == SCREEN_TYPE
            else plan_is_active(get_owner_by_admin_id(mirror.get('administrator_id')))
        )
        self.eligible = (
            self.account_active and mirror.get('is_active') is not False
            and str(mirror.get('status', '')).lower() not in ('inactive', 'disabled')
        )
        timeline = mirror.get('hls_timeline')
        if not self.bootstrapped and timeline is None and (mirror.get('live_hls') or {}).get('available'):
            # Preserve the existing playlist when upgrading a screen already on air.
            snapshot = timeline_snapshot(mirror)
            media, _ = scheduled_inputs(self.conductor, snapshot)
            timeline = {**snapshot, 'media': media}
            migrated = mirror_collection.update_one(
                {'_id': self.mirror_id, 'hls_timeline': {'$exists': False}},
                {'$set': {'hls_timeline': timeline}},
            )
            if not migrated.matched_count:
                timeline = None
        self.bootstrapped = True
        self.desired_revision = (timeline or {}).get('revision')
        qualities = timeline_qualities(timeline)
        self.inputs = (
            tuple((*item, qualities) for item in current_playlist(self.conductor, timeline))
            if self.eligible else ()
        )

    def inspect_update(self, job):
        if self.publish_future is not None and self.publish_future.done():
            try:
                self.publish_future.result()
            except Exception:
                logger.exception('Could not record screen update for %s', self.mirror_id)
                self.publish_id = None
            self.publish_future = None
        if (self.account_active and self.publish_future is None and job
                and job.get('state') in ('queued', 'preparing') and job['id'] != self.publish_id):
            self.publish_id = job['id']
            self.publish_future = self.publish_pool.submit(self.publish_timeline, job)

    def status(self, state, available=False):
        now = time.time()
        self.status_collection.update_one({'_id': self.mirror_id}, {'$set': {'live_hls': {
            'state': state, 'available': available, 'updated': now, 'url': self.url,
            'manifest_issued': self.issued, 'generation': self.generation,
            'revision': self.published_revision,
            'content_id': str(self.last_content_id) if available and self.last_content_id else None,
        }}})
        self.last_status = now

    def media_key(self, quality):
        if quality == DEFAULT_QUALITY:
            return manifest_key(self.mirror_id, self.generation)
        return manifest_key(self.mirror_id, f'{self.generation}-{quality}')

    def master_key(self):
        return manifest_key(self.mirror_id, f'{self.generation}-master')

    def put_playlist(self, key, lines):
        self.client.put_object(
            Bucket=BUCKET, Key=key, Body=('\n'.join(lines) + '\n').encode(),
            ContentType='application/vnd.apple.mpegurl', CacheControl='no-store',
        )

    def write_media_playlist(self, quality):
        lines = [
            '#EXTM3U', '#EXT-X-VERSION:3', f'#EXT-X-TARGETDURATION:{TARGET_DURATION}',
            f'#EXT-X-MEDIA-SEQUENCE:{self.sequence}',
            f'#EXT-X-DISCONTINUITY-SEQUENCE:{self.discontinuities}',
            '#EXT-X-INDEPENDENT-SEGMENTS',
        ]
        for duration, _, boundary, starts, urls, _ in self.window:
            if boundary:
                lines.append('#EXT-X-DISCONTINUITY')
            lines.extend([f'#EXT-X-PROGRAM-DATE-TIME:{program_date(starts)}',
                          f'#EXTINF:{duration:.6f},', urls[quality]])
        self.put_playlist(self.media_key(quality), lines)

    def write_manifest(self):
        qualities = tuple(quality for quality in QUALITIES if all(quality in entry[1] for entry in self.window))
        if qualities != self.live_qualities:
            if self.live_qualities:
                self.generation = uuid4().hex
            self.live_qualities = qualities
            self.issued = 0
        if self.manifest_pool and len(qualities) > 1:
            writes = [self.manifest_pool.submit(self.write_media_playlist, quality) for quality in qualities]
            wait(writes)
            for write in writes:
                write.result()
        else:
            for quality in qualities:
                self.write_media_playlist(quality)

    def issue_playlist_url(self, now):
        key = self.media_key(DEFAULT_QUALITY)
        if len(self.live_qualities) > 1:
            lines = ['#EXTM3U', '#EXT-X-VERSION:3', '#EXT-X-INDEPENDENT-SEGMENTS']
            for quality in self.live_qualities:
                width, height, bitrate, peak = QUALITIES[quality]
                lines.extend([
                    f'#EXT-X-STREAM-INF:BANDWIDTH={(peak + 200) * 1000},'
                    f'AVERAGE-BANDWIDTH={(bitrate + 120) * 1000},RESOLUTION={width}x{height},FRAME-RATE=25.000',
                    signed_url(self.media_key(quality), 3600),
                ])
            key = self.master_key()
            self.put_playlist(key, lines)
        self.url = signed_url(key, 3600)
        self.issued = now

    def delete_manifests(self):
        self.client.delete_objects(Bucket=BUCKET, Delete={'Objects': [
            {'Key': self.media_key(quality)} for quality in QUALITIES
        ] + [{'Key': self.master_key()}]})

    def reset_window(self):
        if self.window:
            self.generation = uuid4().hex
            self.sequence = self.discontinuities = 0
            self.window.clear()
            self.issued = 0
            self.live_qualities = ()

    def tick(self, mirror):
        now = time.time()
        if now >= self.next_inspection:
            self.inspect_timeline(mirror)
            self.inspect_update(mirror.get('hls_publish'))
            self.next_inspection = now + 2
        if not self.eligible:
            if self.window:
                self.delete_manifests()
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
            self.published_revision = self.desired_revision
            if self.window:
                self.delete_manifests()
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
        self.apply_prepared_playlist(inputs, now)

        if self.active_inputs == inputs and self.serving_revision != self.desired_revision:
            # An update for a later timeslot can leave the current feed unchanged.
            self.serving_revision = self.desired_revision
            self.published_revision = self.desired_revision

        seek = mirror.get('live_hls_seek') or {}
        if self.segments and seek.get('timestamp', 0) > self.last_seek:
            self.last_seek = seek['timestamp']
            position = self.clip_positions.get(str(seek.get('content_id')))
            if position is not None:
                self.position = position

        now = time.time()
        paused = mirror.get('playback_state') == 'paused'
        buffered = self.queue_due_segments(inputs, now, paused)
        if self.window and self.window[0][5] + 3300 <= now:
            # A long pause can outlive its segment signatures.
            self.generation = uuid4().hex
            self.window = deque(
                (duration, keys, boundary, starts,
                 {quality: segment_url(key, 3600, self.mirror_id) for quality, key in keys.items()}, now)
                for duration, keys, boundary, starts, _, _ in self.window
            )
            self.issued = 0
            self.refresh_at = 0
        if self.window and now >= self.refresh_at:
            self.write_manifest()
            self.refresh_at = now + 20
        if self.window and (not self.issued or self.issued + 1500 < now):
            self.issue_playlist_url(now)
        if now >= self.last_status + 2:
            state = 'error' if self.failed_inputs == inputs else 'preparing' if (
                self.active_inputs != inputs or buffered < 9
            ) else 'ready'
            self.status(state, buffered >= 9)

    def apply_prepared_playlist(self, inputs, now):
        at_boundary = not self.segments or self.segments[self.position][2]
        if self.future and self.future.done() and (at_boundary or self.pending_inputs != inputs):
            try:
                prepared = self.future.result()
                if self.pending_inputs == inputs:
                    self.segments, self.clip_positions = prepared
                    self.clips_by_position = {position: cid for cid, position in self.clip_positions.items()}
                    self.position = 0
                    if self.serving_revision != self.desired_revision and self.last_content_id in self.clip_positions:
                        previous_position = self.clip_positions[self.last_content_id]
                        self.position = next(
                            (position for position in self.clips_by_position if position > previous_position), 0
                        )
                    self.serving_revision = self.desired_revision
                    self.active_inputs = inputs
                    self.failed_inputs = None
            except Exception:
                logger.exception('HLS preparation failed for screen %s', self.mirror_id)
                self.failed_inputs = self.pending_inputs
                self.retry_at = now + 60
            self.future = None

    def queue_due_segments(self, inputs, now, paused):
        buffered = sum(segment[0] for segment in self.window)
        if not self.segments:
            return buffered
        if not self.next_at or (self.was_paused and not paused):
            self.next_at = now
        self.was_paused = paused

        count = 0
        while self.next_at <= now and (not paused or buffered < 9) and count < MAX_CATCH_UP_SEGMENTS:
            self.apply_prepared_playlist(inputs, now)
            duration, keys, boundary = self.segments[self.position]
            self.last_content_id = self.clips_by_position.get(self.position, self.last_content_id)
            self.published_revision = self.serving_revision
            urls = {quality: segment_url(key, 3600, self.mirror_id) for quality, key in keys.items()}
            self.window.append((duration, keys, boundary, self.next_at, urls, now))
            self.position = (self.position + 1) % len(self.segments)
            self.next_at += duration
            buffered += duration
            count += 1
            while buffered - self.window[0][0] >= PLAYLIST_WINDOW_SECONDS:
                removed = self.window.popleft()
                buffered -= removed[0]
                self.discontinuities += int(removed[2])
                self.sequence += 1
            self.refresh_at = 0
        return buffered


def run_channel_tick(channel, mirror):
    try:
        channel.tick(mirror)
    except Exception:
        logger.exception('HLS publishing failed for screen %s', channel.mirror_id)
        channel.refresh_at = 0
        try:
            channel.status('error', bool(channel.url))
        except Exception:
            logger.exception('Unable to record stream status for screen %s', channel.mirror_id)


class Command(BaseCommand):
    help = 'Publish the direct S3 HLS feeds for MirrorLink screens.'

    def add_arguments(self, parser):
        for name in ('tick-workers', 'manifest-workers', 'prepare-workers', 'publish-workers'):
            parser.add_argument(f'--{name}', type=int)

    def handle(self, *args, **options):
        worker_counts = {}
        for name, default in (('tick_workers', 8), ('manifest_workers', 12),
                              ('prepare_workers', 2), ('publish_workers', 1)):
            try:
                count = options.get(name)
                if count is None:
                    count = int(os.getenv(f'MIRRORLINK_HLS_{name.upper()}', str(default)))
            except ValueError as exc:
                raise CommandError(f'{name} must be a positive integer.') from exc
            if count < 1:
                raise CommandError(f'{name} must be a positive integer.')
            worker_counts[name] = count
        max_quality = os.getenv('MIRRORLINK_HLS_MAX_QUALITY', '1080p').strip()
        if max_quality not in ('720p', '1080p', '1440p', '2160p'):
            raise CommandError('MIRRORLINK_HLS_MAX_QUALITY must be 720p, 1080p, 1440p, or 2160p.')
        publish_qualities = tuple(quality for quality in QUALITIES
                                  if QUALITIES[quality][1] <= QUALITIES[max_quality][1])
        scope = os.getenv('MIRRORLINK_HLS_SCREENS', '').split()
        if not all(ObjectId.is_valid(value) for value in scope):
            raise CommandError('MIRRORLINK_HLS_SCREENS must contain space-separated screen IDs.')
        try:
            _, _, cdn_screens = segment_delivery()
        except (OSError, ValueError, TypeError) as exc:
            raise CommandError(f'Invalid CloudFront segment delivery configuration: {exc}') from exc
        if cdn_screens != {'*'} and not all(ObjectId.is_valid(value) for value in cdn_screens):
            raise CommandError('MIRRORLINK_HLS_CDN_SCREENS must be * or contain space-separated screen IDs.')
        client = get_s3_client()
        if not BUCKET or not client or not all(shutil.which(tool) for tool in ('ffmpeg', 'ffprobe')):
            raise CommandError('Configured S3 storage, FFmpeg with libx264, and FFprobe are required.')

        query = {'_id': {'$in': [item for value in scope for item in (ObjectId(value), value)]}} if scope else {}
        query['screen_type'] = {'$ne': 'token'}
        leases = mirror_collection.database['live_hls_leases']
        status_collection = mirror_collection
        single_worker = os.getenv('MIRRORLINK_HLS_SINGLE_WORKER') == '1'
        worker_lock = None
        if single_worker:
            worker_lock = (Path(BASE_DIR) / '.hls-worker.lock').open('a')
            try:
                fcntl.flock(worker_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                worker_lock.close()
                raise CommandError('A local HLS worker already holds the lock.') from exc
            status_collection = status_collection.with_options(write_concern=WriteConcern(w=1))
        owner = uuid4().hex
        stopping = Event()
        wake = Event()
        old_handler = signal.signal(signal.SIGTERM, lambda *_: stopping.set())
        channels = {}
        mirrors = {}
        renewal = {}
        ticks = {}
        last_queued = {}
        refresh_at = 0
        discovery = None
        discovery_pool = ThreadPoolExecutor(max_workers=1)
        pool = ThreadPoolExecutor(max_workers=worker_counts['prepare_workers'])
        # Long draft conversions must not queue ahead of live schedule changes.
        publish_pool = ThreadPoolExecutor(max_workers=worker_counts['publish_workers'])
        tick_pool = ThreadPoolExecutor(max_workers=worker_counts['tick_workers'])
        manifest_pool = ThreadPoolExecutor(max_workers=worker_counts['manifest_workers'])

        def discover_screens():
            with timeout(5):
                return {mirror['_id']: mirror for mirror in mirror_collection.find(query)}

        def tick_screen(mirror, renew_at):
            mirror_id = mirror['_id']
            acquired = single_worker
            if not single_worker and time.monotonic() >= renew_at:
                timestamp = time.time()
                try:
                    with timeout(5):
                        leases.update_one(
                            {'_id': mirror_id, '$or': [{'owner': owner}, {'expires': {'$lt': timestamp}}]},
                            {'$set': {'owner': owner, 'expires': timestamp + 60}}, upsert=True,
                        )
                except DuplicateKeyError:
                    channels.pop(mirror_id, None)
                    return time.monotonic() + 2
                except PyMongoError:
                    logger.exception('Could not renew HLS lease for screen %s', mirror_id)
                    return 0
                renew_at = time.monotonic() + 15
                acquired = True
            if mirror_id not in channels and acquired:
                channels[mirror_id] = Channel(
                    mirror_id, client, pool, publish_pool, manifest_pool, publish_qualities, status_collection,
                )
            channel = channels.get(mirror_id)
            if channel is not None:
                run_channel_tick(channel, mirror)
            return renew_at

        try:
            while not stopping.is_set():
                wake.clear()
                now = time.monotonic()
                if discovery is not None and discovery.done():
                    try:
                        mirrors = discovery.result()
                    except PyMongoError:
                        logger.exception('Could not refresh HLS screen list')
                    discovery = None
                    refresh_at = now + 2
                if discovery is None and now >= refresh_at:
                    discovery = discovery_pool.submit(discover_screens)
                for mirror_id, tick in list(ticks.items()):
                    if tick.done():
                        ticks.pop(mirror_id)
                        renewal[mirror_id] = tick.result()
                for mirror_id in set(renewal) - mirrors.keys() - ticks.keys():
                    channel = channels.pop(mirror_id, None)
                    if channel and channel.window:
                        channel.delete_manifests()
                    if not single_worker:
                        leases.delete_one({'_id': mirror_id, 'owner': owner})
                    renewal.pop(mirror_id)
                    last_queued.pop(mirror_id, None)
                slots = worker_counts['tick_workers'] - len(ticks)
                if slots:
                    ready = sorted(
                        (mid for mid in mirrors if mid not in ticks and ObjectId.is_valid(mid)
                         and now - last_queued.get(mid, 0) >= 0.25),
                        key=lambda mid: last_queued.get(mid, 0),
                    )
                    for mirror_id in ready[:slots]:
                        last_queued[mirror_id] = now
                        ticks[mirror_id] = tick_pool.submit(tick_screen, mirrors[mirror_id], renewal.get(mirror_id, 0))
                        ticks[mirror_id].add_done_callback(lambda _: wake.set())
                wake.wait(0.25)
        except KeyboardInterrupt:
            pass
        finally:
            signal.signal(signal.SIGTERM, old_handler)
            try:
                discovery_pool.shutdown(wait=True, cancel_futures=True)
                tick_pool.shutdown(wait=True, cancel_futures=True)
                manifest_pool.shutdown(wait=True, cancel_futures=True)
                if single_worker:
                    worker_lock.close()
                else:
                    leases.delete_many({'owner': owner})
            finally:
                pool.shutdown(wait=False, cancel_futures=True)
                publish_pool.shutdown(wait=False, cancel_futures=True)
