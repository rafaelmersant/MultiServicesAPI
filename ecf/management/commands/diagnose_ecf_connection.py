"""Read-only checks: never signs, sends, retries or changes fiscal records."""
import socket
import time
from urllib.parse import urlparse

import requests
from django.core.management.base import BaseCommand
from django.db.models import Count

from ecf.config import Settings
from ecf.models import ElectronicInvoice


class Command(BaseCommand):
    help = 'Diagnóstico sin envíos ni cambios: pendientes, reintentos, DNS y conexión a semilla DGII.'

    def add_arguments(self, parser):
        parser.add_argument('--company', type=int, required=True)

    def handle(self, *args, **options):
        rows = ElectronicInvoice.objects.filter(company_id=options['company'], environment='prod',
            status__in=('ready', 'uncertain', 'submitted', 'processing'))
        for group in rows.values('status', 'checkout_in_progress', 'automatic_retry_count').annotate(total=Count('pk')):
            self.stdout.write(str(group))
        config = Settings.from_env()
        if config.environment != 'prod':
            self.stdout.write('ATENCIÓN: DGII_ENVIRONMENT no es prod: ' + config.environment)
            return
        url = config.auth_base_url.rstrip('/') + '/api/autenticacion/semilla'
        host = urlparse(url).hostname
        self.stdout.write('Endpoint: ' + url)
        try:
            addresses = sorted({item[4][0] for item in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)})
            self.stdout.write('DNS: ' + ', '.join(addresses))
        except OSError as exc:
            self.stdout.write(f'DNS ERROR: {type(exc).__name__}: {exc}')
        start = time.monotonic()
        try:
            # Semilla is public; no token, signature, certificate or fiscal XML is sent.
            response = requests.get(url, headers={'Accept': 'application/xml'}, timeout=(5, 20), allow_redirects=False)
            self.stdout.write(f'SEMILLA HTTP {response.status_code}; {time.monotonic()-start:.1f}s; contenido={len(response.content)} bytes')
        except requests.RequestException as exc:
            self.stdout.write(f'SEMILLA ERROR ({time.monotonic()-start:.1f}s): {type(exc).__name__}: {exc}')
        self.stdout.write('No se han enviado comprobantes ni modificado registros.')
