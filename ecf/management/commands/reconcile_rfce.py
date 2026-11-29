import json
from collections import Counter

from django.core.management.base import BaseCommand, CommandError

from ecf.certificate import load_pkcs12
from ecf.dgii_auth import DGIIAuthenticator
from ecf.dgii_rfce import DGIIRFCEClient
from ecf.models import ElectronicInvoice
from ecf.rfce_reconciliation import query_parameters, apply_consultation
from ecf.workflow import _settings_for_record


class Command(BaseCommand):
    help = 'Consulta RFCE pendientes directamente en DGII. Nunca reenvía XML. --apply registra resultados confirmados.'

    def add_arguments(self, parser):
        parser.add_argument('--company', type=int, required=True)
        parser.add_argument('--apply', action='store_true')
        parser.add_argument('--release-stale', action='store_true')

    def handle(self, *args, **options):
        rows = ElectronicInvoice.objects.filter(company_id=options['company'], environment='prod', document_type='32',
                                                 status__in=('ready', 'uncertain')).select_related('company', 'invoice', 'sequence').order_by('pk')
        ids = list(rows.values_list('pk', flat=True))
        self.stdout.write(f"CONSULTA RFCE: {len(ids)} pendientes; empresa {options['company']}. Sin reenvíos.")
        if not ids:
            return
        try:
            config = _settings_for_record(rows.first(), require_range=False)
            certificate = load_pkcs12(config.certificate_path, config.certificate_password)
            token = DGIIAuthenticator(config, certificate).authenticate().token
        except Exception as exc:
            raise CommandError(str(exc)) from exc
        client = DGIIRFCEClient(environment='prod', timeout_seconds=config.request_timeout_seconds)
        counts = Counter()
        for pk in ids:
            row = rows.filter(pk=pk).first()
            if row is None:
                continue
            try:
                params = query_parameters(row)
                result = client.query_rfce(**params, token=token)
                outcome = apply_consultation(row, result, options['release_stale']) if options['apply'] else 'consulted'
                message = {'respuesta_dgii': result}
            except Exception as exc:
                outcome, message = 'error', {'error': str(exc)}
            counts[outcome] += 1
            self.stdout.write(json.dumps({'factura': row.invoice.sequence if row.invoice_id else None,
                                          'encf': row.encf, 'resultado': outcome, **message}, ensure_ascii=False))
            self.stdout.flush()
        self.stdout.write(json.dumps(dict(counts), ensure_ascii=False))
        self.stdout.write('not_found/processing/inconclusive/error/busy requieren revisión; NO se han reenviado ni marcado aceptados.')
