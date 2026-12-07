"""Generate cached first-frame thumbnails for existing content records."""
from bson import ObjectId
from django.core.management.base import BaseCommand

from app.models import content_collection
from app.thumbnails import SKIP_FORMATS, create_and_store_thumbnail


class Command(BaseCommand):
    help = 'Generate thumbnail_url for content records that are missing one.'

    def add_arguments(self, parser):
        parser.add_argument(
            '--force', action='store_true',
            help='Regenerate thumbnails even when thumbnail_url already exists.',
        )
        parser.add_argument(
            '--limit', type=int, default=0,
            help='Only process the first N matching records (0 = all).',
        )

    def handle(self, *args, **options):
        query = {} if options['force'] else {'thumbnail_url': {'$in': [None, '']}}
        cursor = content_collection.find(query).sort('_id', -1)
        limit = options['limit']
        if limit and limit > 0:
            cursor = cursor.limit(limit)

        generated = skipped = failed = 0
        for item in cursor:
            content_id = item.get('_id')
            source = item.get('content_url')
            fmt = str(item.get('content_format') or '').lower().strip('.')
            if not content_id or not source or fmt in SKIP_FORMATS:
                skipped += 1
                continue

            thumb = create_and_store_thumbnail(
                content_id, source, content_format=fmt, timeout=45,
            )
            if not thumb:
                failed += 1
                self.stderr.write(f'  failed: {content_id} ({source})')
                continue

            if isinstance(content_id, ObjectId):
                content_collection.update_one(
                    {'_id': content_id}, {'$set': {'thumbnail_url': thumb}},
                )
            generated += 1
            if generated % 25 == 0:
                self.stdout.write(f'  generated {generated} thumbnails...')

        self.stdout.write(self.style.SUCCESS(
            f'Thumbnails generated: {generated}, skipped: {skipped}, failed: {failed}.'
        ))
