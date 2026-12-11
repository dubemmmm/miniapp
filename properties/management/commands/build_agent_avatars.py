from django.core.management.base import BaseCommand

from properties.avatars import build_avatar
from properties.models import UserProfile


class Command(BaseCommand):
    help = "Cut a face-centred avatar from each agent's profile photo (see properties/avatars.py)."

    def add_arguments(self, parser):
        parser.add_argument('--force', action='store_true', help='Rebuild avatars that already exist.')

    def handle(self, *args, **options):
        profiles = UserProfile.objects.exclude(photo='').exclude(photo__isnull=True).select_related('user')
        for profile in profiles:
            name = profile.user.get_full_name() or profile.user.username
            if profile.avatar and not options['force']:
                self.stdout.write(f'{name}: already has an avatar, skipped')
                continue
            result = build_avatar(profile)
            note = 'face found' if result == 'face' else 'no face found, used the upper-centre of the photo'
            self.stdout.write(f'{name}: avatar built ({note})')
