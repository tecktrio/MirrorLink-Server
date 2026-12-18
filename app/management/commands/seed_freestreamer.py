from django.core.management.base import BaseCommand

from app.freestreamer import CATEGORIES, seed_screens


class Command(BaseCommand):
    help = 'Create the three FreeStreamer screens without changing existing playlists or state.'

    def handle(self, *args, **options):
        seed_screens()
        for slug, screen_id in CATEGORIES.items():
            self.stdout.write(f'{slug}  {screen_id}')
