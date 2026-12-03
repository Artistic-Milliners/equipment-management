"""
Print a new key pair for browser push (VAPID). Run once and put the output in .env.prod on the server:

    python manage.py generate_vapid_keys

Keep the keys fixed afterwards: changing them makes every browser's existing subscription stop working
(users would have to click "Enable desktop alerts" again).
"""
import base64

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from django.core.management.base import BaseCommand


def _b64(raw):
    return base64.urlsafe_b64encode(raw).rstrip(b'=').decode()


class Command(BaseCommand):
    help = 'Generate a VAPID key pair for browser push notifications'

    def handle(self, *args, **options):
        key = ec.generate_private_key(ec.SECP256R1())
        private = key.private_numbers().private_value.to_bytes(32, 'big')
        public = key.public_key().public_bytes(serialization.Encoding.X962,
                                               serialization.PublicFormat.UncompressedPoint)
        self.stdout.write('Add these lines to .env.prod (and keep them secret / unchanged):\n')
        self.stdout.write(f'VAPID_PUBLIC_KEY={_b64(public)}')
        self.stdout.write(f'VAPID_PRIVATE_KEY={_b64(private)}')
        self.stdout.write('VAPID_SUBJECT=mailto:it@example.com   # change to a real contact address')
