"""Explicit replacement of a rejected sale's e-CF; never reuse its fiscal number."""
from django.core.serializers.json import DjangoJSONEncoder
from django.db import connections, transaction
from django.forms.models import model_to_dict
import json

from .models import ElectronicInvoice, ElectronicInvoiceAttempt, ElectronicInvoiceSequence
from .workflow import ECFWorkflowError, _linked_sale_values, _settings_for_record
from .checkout import run_checkout


def retry_rejected(record, confirm_encf, actor):
    # Verify deployment before changing or allocating any fiscal document.
    connection = connections[record._state.db or 'default']
    if ElectronicInvoiceAttempt._meta.db_table not in connection.introspection.table_names():
        raise ECFWorkflowError(
            'Falta aplicar la migración 0014 del backend para guardar el historial de reintentos. '
            'Ejecuta python manage.py migrate y reinicia Gunicorn. No se ha reemitido la factura.'
        )
    with transaction.atomic():
        locked = ElectronicInvoice.objects.select_for_update().select_related('company', 'invoice__customer', 'sequence').get(pk=record.pk)
        if (locked.environment != 'prod' or locked.document_type not in {'31', '32'} or not locked.invoice_id
                or locked.status != 'rejected' or not locked.encf or locked.encf != confirm_encf
                or locked.checkout_in_progress or locked.dgii_code != 2):
            raise ECFWorkflowError('Solo se puede reemitir un E31/E32 rechazado por DGII, sin proceso activo y confirmando su e-NCF actual.')
        from sales.models import InvoicesHeader
        source = InvoicesHeader.objects.select_for_update().get(pk=locked.invoice_id)
        if source.company_id != locked.company_id or source.invoiceStatus or (source.ncf or '').strip():
            raise ECFWorkflowError('La venta está anulada o ya tiene un NCF; no se emitirá otro comprobante.')
        locked.invoice = source
        _settings_for_record(locked, require_range=False)
        _linked_sale_values(locked)
        ElectronicInvoiceSequence.sync_active(locked.company_id, locked.environment, locked.document_type)
        if not ElectronicInvoiceSequence.objects.filter(company_id=locked.company_id, environment=locked.environment,
                document_type=locked.document_type, active=True).exists():
            raise ECFWorkflowError('No hay rango autorizado disponible para un nuevo e-NCF. Agrega el próximo rango DGII antes de reintentar.')
        snapshot = model_to_dict(locked, exclude=('representation_pdf',))
        snapshot['representation_pdf'] = locked.representation_pdf.name
        snapshot['id'] = locked.pk
        snapshot['creation_date'] = locked.creation_date
        snapshot['updated_at'] = locked.updated_at
        ElectronicInvoiceAttempt.objects.create(electronic_invoice=locked, encf=locked.encf,
            snapshot=json.loads(json.dumps(snapshot, cls=DjangoJSONEncoder)), actor=actor)
        locked.status, locked.encf, locked.sequence, locked.track_id = 'draft', None, None, None
        locked.raw_xml = locked.signed_xml = locked.xml_hash = ''
        locked.representation_pdf = ''
        locked.rfce_xml = locked.signed_rfce_xml = ''
        locked.rfce_status, locked.rfce_code, locked.rfce_status_text, locked.rfce_messages = 'draft', None, '', []
        locked.rfce_sequence_used = locked.rfce_sent_at = locked.rfce_resolved_at = None
        locked.dgii_code, locked.dgii_status, locked.dgii_messages = None, '', []
        locked.portal_result, locked.portal_result_at = '', None
        locked.sent_at = locked.resolved_at = locked.automatic_retry_at = None
        locked.automatic_retry_count, locked.last_error = 0, ''
        locked.save()
    try:
        message = run_checkout(locked)
    except Exception as exc:
        message = str(exc)[:2000]
        ElectronicInvoice.objects.filter(pk=locked.pk).update(last_error=message)
    locked.refresh_from_db()
    return locked, message or ('DGII confirmó la aceptación del nuevo e-CF.' if locked.status in {'accepted', 'accepted_conditional'}
                              else 'DGII rechazó el nuevo e-CF; revisa el motivo en Ver detalle.' if locked.status == 'rejected'
                              else 'Nuevo intento preparado. Revisa su estado y continúa con las acciones disponibles.')
