import json
from collections import Counter

from django.core.management.base import BaseCommand, CommandError

from ecf.models import ElectronicInvoice
from ecf.recovery import recovery_plan, recover_record
from ecf.workflow import _settings_for_record


class Command(BaseCommand):
    help = 'Audita e-CF ready; --apply continúa los seguros y concilia aceptaciones archivadas sin duplicar envíos.'

    def add_arguments(self, parser):
        parser.add_argument('--company', type=int, required=True)
        parser.add_argument('--apply', action='store_true')
        parser.add_argument('--release-stale', action='store_true', help='Liberar bloqueos de más de 10 minutos SOLO si no hubo envío o hay aceptación archivada. Usar sin procesos de emisión activos.')

    def handle(self, *args, **options):
        rows = ElectronicInvoice.objects.filter(company_id=options['company'], environment='prod', status='ready').select_related('company', 'invoice', 'sequence').order_by('pk')
        ids = list(rows.values_list('pk', flat=True))
        self.stdout.write(f"{'APLICAR' if options['apply'] else 'SOLO AUDITORIA'}: {len(ids)} e-CF ready; empresa {options['company']}.")
        if options['apply'] and ids:
            try:
                _settings_for_record(rows.first(), require_range=False)
            except Exception as exc:
                raise CommandError(str(exc)) from exc
        counts = Counter()
        for pk in ids:
            record = rows.filter(pk=pk).first()
            if record is None:
                continue
            try:
                if options['apply']:
                    action, message = recover_record(record, options['release_stale'])
                else:
                    action, message, _ = recovery_plan(record, options['release_stale'])
            except Exception as exc:
                action, message = 'error', str(exc)
                if options['apply']:
                    ElectronicInvoice.objects.filter(pk=pk).update(last_error=message[:2000])
            counts[action] += 1
            self.stdout.write(json.dumps({'id': pk, 'factura': record.invoice.sequence if record.invoice_id else None,
                                          'encf': record.encf, 'resultado': action, 'mensaje': message,
                                          'ultimo_error': record.last_error}, ensure_ascii=False))
            self.stdout.flush()
        self.stdout.write(json.dumps(dict(counts), ensure_ascii=False))
        self.stdout.write('Los casos reconcile/busy/error NO se consideran aceptados. Revisar su diagnóstico antes de otro intento.')
