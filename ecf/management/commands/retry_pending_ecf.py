import json

from django.core.management.base import BaseCommand

from ecf.automatic_retry import MAX_AUTOMATIC_RETRIES, retry_due, retry_checkout_once
from ecf.models import ElectronicInvoice


class Command(BaseCommand):
    help = 'Reintentos limitados de e-CF pendientes, con pausas y conciliación previa. Usar desde cron con flock.'

    def add_arguments(self, parser):
        parser.add_argument('--company', type=int, required=True)
        parser.add_argument('--limit', type=int, default=10)

    def handle(self, *args, **options):
        rows = ElectronicInvoice.objects.filter(
            company_id=options['company'], environment='prod', document_type__in=('31', '32'),
            status__in=('ready', 'uncertain', 'submitted', 'processing'), checkout_in_progress=False,
            automatic_retry_count__lt=MAX_AUTOMATIC_RETRIES, invoice__isnull=False,
        ).exclude(encf='').exclude(signed_xml='').order_by('automatic_retry_at', 'pk').iterator()
        processed = 0
        for record in rows:
            if processed >= max(1, min(options['limit'], 100)):
                break
            if not retry_due(record):
                continue
            message = retry_checkout_once(record, scheduled=True)
            record.refresh_from_db()
            self.stdout.write(json.dumps({'encf': record.encf, 'status': record.status,
                'attempt': record.automatic_retry_count, 'message': message}, ensure_ascii=False))
            self.stdout.flush()
            processed += 1
        self.stdout.write(f'Procesados: {processed}. Máximo {MAX_AUTOMATIC_RETRIES} intentos automáticos por comprobante.')
