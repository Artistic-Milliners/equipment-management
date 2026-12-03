"""
Delete old read notifications so the table stays small.

    python manage.py purge_notifications            # read notifications older than 90 days
    python manage.py purge_notifications --days 30
"""
from datetime import timedelta

from django.core.management.base import BaseCommand
from django.utils import timezone

from core.models import Notification


class Command(BaseCommand):
    help = 'Delete read notifications older than --days (default 90)'

    def add_arguments(self, parser):
        parser.add_argument('--days', type=int, default=90)

    def handle(self, *args, days, **options):
        cutoff = timezone.now() - timedelta(days=days)
        deleted, _ = Notification.objects.filter(read_at__isnull=False, created_at__lt=cutoff).delete()
        self.stdout.write(self.style.SUCCESS(f'Deleted {deleted} read notification(s) older than {days} days.'))
