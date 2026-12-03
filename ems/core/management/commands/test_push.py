"""
Send a test browser push to every browser a user has enabled desktop alerts on.

    python manage.py test_push <username>
"""
from django.core.management.base import BaseCommand, CommandError

from core.models import CustomUser, PushSubscription
from core.notifications import push_enabled, send_push


class Command(BaseCommand):
    help = 'Send a test push notification to a user'

    def add_arguments(self, parser):
        parser.add_argument('username')

    def handle(self, *args, username, **options):
        if not push_enabled():
            raise CommandError('VAPID_PUBLIC_KEY / VAPID_PRIVATE_KEY are not set.')
        user = CustomUser.objects.filter(username__iexact=username).first()
        if user is None:
            raise CommandError(f'No user "{username}".')
        subs = list(PushSubscription.objects.filter(user=user))
        if not subs:
            raise CommandError(f'{user.username} has not enabled desktop alerts in any browser yet.')
        payload = {'title': 'EMS test alert', 'body': 'Desktop alerts are working on this browser.',
                   'url': '/home', 'tag': 'ems-test'}
        ok = sum(send_push(sub, payload) for sub in subs)
        self.stdout.write(f'Sent to {ok} of {len(subs)} browser(s) for {user.username}. '
                          'Failures are in logs/ems.log.')
