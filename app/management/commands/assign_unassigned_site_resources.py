from django.core.management.base import BaseCommand

from app.site_resources import assign_unassigned_resources, unassigned_accounts


class Command(BaseCommand):
    requires_system_checks = []
    help = 'Assign unassigned token screens and QR folders to the first site in each owning account.'

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true', help='Write assignments. By default, only report counts.')

    def handle(self, *args, **options):
        apply = options['apply']
        tokens = folders = skipped_tokens = skipped_folders = 0
        for owner_id in unassigned_accounts():
            site, token_count, folder_count = assign_unassigned_resources(owner_id, apply=apply)
            if site is None:
                skipped_tokens += token_count
                skipped_folders += folder_count
            else:
                tokens += token_count
                folders += folder_count
        action = 'Assigned' if apply else 'Would assign'
        self.stdout.write(f'{action} {tokens} token screen(s) and {folders} QR folder(s).')
        self.stdout.write(f'Accounts without sites: {skipped_tokens} token screen(s), {skipped_folders} QR folder(s).')
