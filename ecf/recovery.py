"""Resume existing production documents; never allocate replacement numbers."""
import hashlib
import sqlite3
from contextlib import closing
from datetime import timedelta
from decimal import Decimal

from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from lxml import etree

from .checkout import run_checkout
from .issuance import link_accepted_sale
from .models import ElectronicInvoice
from .workflow import _production_registry_path, _document_identity, ECFWorkflowError


def transport_record(record, rfce):
    path = _production_registry_path(rfce=rfce)
    if not path.exists():
        return None
    # Audit mode does not create or change the transport registry.
    with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)) as db:
        db.row_factory = sqlite3.Row
        row = db.execute('SELECT * FROM ecf_test_runs WHERE rnc=? AND encf=?',
                         ((record.company.rnc or '').strip(), record.encf)).fetchone()
        return dict(row) if row else None


def recovery_plan(record, release_stale=False, owned_claim=False):
    if record.environment != 'prod' or record.status != 'ready' or not record.encf or not record.invoice_id:
        return 'skip', 'No es un e-CF productivo ready asociado a una venta.', None
    signed = record.signed_xml.encode('utf-8')
    if not signed or hashlib.sha256(signed).hexdigest() != record.xml_hash:
        raise ECFWorkflowError('El XML firmado no coincide con su hash; revisar sin reenviar.')
    identity = ((record.company.rnc or '').strip(), record.encf, record.document_type)
    if _document_identity(signed) != identity:
        raise ECFWorkflowError('La identidad del XML no coincide con el registro.')
    root = etree.fromstring(signed, etree.XMLParser(resolve_entities=False, no_network=True))
    totals = root.xpath('.//*[local-name()="MontoTotal"]/text()')
    if len(totals) != 1:
        raise ECFWorkflowError('No se pudo determinar el total firmado.')
    small = record.document_type == '32' and Decimal(totals[0]) < Decimal('250000')
    journal = transport_record(record, small)
    action, reason = 'resume', 'Continuar con el mismo XML y e-NCF.'
    if journal:
        if (small and (journal['status'], (journal['dgii_status'] or '').strip().casefold()) ==
                {1: ('accepted', 'aceptado'), 4: ('accepted_conditional', 'aceptado condicional')}.get(journal['dgii_code'])):
            rfce = record.signed_rfce_xml.encode('utf-8')
            rfce_root = etree.fromstring(rfce, etree.XMLParser(resolve_entities=False, no_network=True)) if rfce else None
            rfce_identity = tuple(
                (rfce_root.xpath(f'.//*[local-name()="{name}"]/text()') or [''])[0].strip()
                for name in ('RNCEmisor', 'eNCF', 'TipoeCF')
            ) if rfce_root is not None else None
            if (not rfce or hashlib.sha256(rfce).hexdigest() != journal['xml_sha256']
                    or etree.QName(rfce_root).localname != 'RFCE' or rfce_identity != identity):
                raise ECFWorkflowError('La respuesta archivada no corresponde al RFCE firmado actual.')
            action, reason = 'sync', 'Restaurar aceptación ya confirmada en el registro de transporte; no reenviar.'
        else:
            action, reason = 'reconcile', 'Existe un intento de transporte: ' + journal['status'] + '. Conciliar; no reenviar.'
    elif record.sent_at or (small and (record.rfce_sent_at or record.rfce_status not in {'draft', 'ready'})):
        action, reason = 'reconcile', 'Hay evidencia de envío o estado RFCE incierto. Conciliar antes de reintentar.'
    if record.checkout_in_progress and not owned_claim:
        stale = record.updated_at < timezone.now() - timedelta(minutes=10)
        if not (release_stale and stale and action in {'resume', 'sync'}):
            return 'busy', 'En proceso o bloqueado; no se modifica la reserva de procesamiento.', journal
    return action, reason, journal


def recover_record(record, release_stale=False):
    action, reason, journal = recovery_plan(record, release_stale)
    if action not in {'resume', 'sync'}:
        return action, reason
    if record.checkout_in_progress:
        released = ElectronicInvoice.objects.filter(pk=record.pk, status='ready', checkout_in_progress=True,
                                                     updated_at=record.updated_at).update(checkout_in_progress=False)
        if not released:
            return 'busy', 'El registro cambió; se omitió.'
    if action == 'sync':
        claimed = ElectronicInvoice.objects.filter(pk=record.pk, status='ready', checkout_in_progress=False).update(checkout_in_progress=True)
        if not claimed:
            return 'busy', 'Otro proceso está trabajando este registro.'
        try:
            with transaction.atomic():
                record = ElectronicInvoice.objects.select_for_update().select_related('company').get(pk=record.pk)
                # Recheck persisted XML and journal after obtaining the claim.
                check, _, journal = recovery_plan(record, owned_claim=True)
                if check != 'sync':
                    raise ECFWorkflowError('La evidencia de aceptación cambió; se detuvo la recuperación.')
                record.status = record.rfce_status = journal['status']
                record.dgii_code = record.rfce_code = journal['dgii_code']
                record.dgii_status = record.rfce_status_text = journal['dgii_status']
                record.rfce_sequence_used = journal['sequence_used']
                record.resolved_at = record.rfce_resolved_at = parse_datetime(journal['result_at']) if journal['result_at'] else timezone.now()
                record.last_error = ''
                record.save(update_fields=('status', 'rfce_status', 'dgii_code', 'rfce_code', 'dgii_status',
                                           'rfce_status_text', 'rfce_sequence_used', 'resolved_at', 'rfce_resolved_at', 'last_error', 'updated_at'))
                link_accepted_sale(record)
        finally:
            ElectronicInvoice.objects.filter(pk=record.pk).update(checkout_in_progress=False)
    original_encf = record.encf
    message = run_checkout(record)
    record.refresh_from_db()
    if record.encf != original_encf:
        raise ECFWorkflowError('Se detectó un cambio inesperado del e-NCF; detener y revisar.')
    return record.status, message or record.dgii_status or record.rfce_status_text or 'Revisar estado y error registrado.'
