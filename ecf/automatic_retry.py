"""One persistent automatic follow-up, using the existing XML and e-NCF."""
from dataclasses import replace
from decimal import Decimal
from datetime import timedelta

from django.db.models import F
from django.utils import timezone
from lxml import etree

from .checkout import run_checkout
from .models import ElectronicInvoice
from .recovery import transport_record
from .rfce_reconciliation import query_parameters, apply_consultation, authorize_retry
from .workflow import ECFWorkflowError, _settings_for_record, send_rfce_record, query_record_result
from .certificate import load_pkcs12
from .dgii_auth import DGIIAuthenticator
from .dgii_rfce import DGIIRFCEClient


MAX_AUTOMATIC_RETRIES = 5
RETRY_DELAYS_MINUTES = (2, 5, 10, 20, 30)


def retry_due(record, now=None):
    now = now or timezone.now()
    if record.automatic_retry_count >= MAX_AUTOMATIC_RETRIES:
        return False
    # Allow the original checkout and its immediate follow-up to finish first.
    previous = record.automatic_retry_at or record.updated_at
    delay = RETRY_DELAYS_MINUTES[min(record.automatic_retry_count, 4)]
    return previous <= now - timedelta(minutes=delay)


def retry_checkout_once(record, *, scheduled=False):
    record.refresh_from_db()
    pending_statuses = ('ready', 'uncertain', 'submitted', 'processing') if scheduled else ('ready', 'uncertain')
    if (record.environment != 'prod' or record.document_type not in {'31', '32'}
            or record.status not in pending_statuses or not record.encf
            or not record.invoice_id or not record.signed_xml):
        return 'Este comprobante no requiere un reintento automático.'
    # The database marker survives failed requests, browser reloads and restarts.
    # Do not release another worker's claim automatically.
    if scheduled and not retry_due(record):
        return 'Aún no corresponde otro reintento automático o se alcanzó el límite.'
    claim = ElectronicInvoice.objects.filter(
        pk=record.pk, status__in=pending_statuses, checkout_in_progress=False,
        automatic_retry_count=record.automatic_retry_count,
        automatic_retry_at=record.automatic_retry_at,
    )
    if not scheduled:
        claim = claim.filter(automatic_retry_at__isnull=True)
    claimed = claim.update(automatic_retry_at=timezone.now(), automatic_retry_count=F('automatic_retry_count') + 1)
    if not claimed:
        return 'Ya se intentó la recuperación automática o existe un proceso activo. Continúa desde Facturación e-CF.'
    try:
        root = etree.fromstring(record.signed_xml.encode(), etree.XMLParser(resolve_entities=False, no_network=True))
        totals = root.xpath('.//*[local-name()="MontoTotal"]/text()')
        if len(totals) != 1:
            raise ECFWorkflowError('El XML firmado no contiene un total único.')
        small = record.document_type == '32' and Decimal(totals[0]) < Decimal('250000')
        journal = transport_record(record, small)
        if small and (journal or record.rfce_status in {'sending', 'uncertain'} or record.status == 'uncertain'):
            params = query_parameters(record)
            # A separate HTTP request from the original checkout gives this
            # follow-up its own bounded network budget.
            timeout = 15 if scheduled else 4
            config = replace(_settings_for_record(record, require_range=False), request_timeout_seconds=timeout)
            certificate = load_pkcs12(config.certificate_path, config.certificate_password)
            token = DGIIAuthenticator(config, certificate).authenticate().token
            result = DGIIRFCEClient(environment='prod', timeout_seconds=timeout).query_rfce(**params, token=token)
            if result['codigo'] == 0:
                authorized = authorize_retry(record, result, f'automatic-checkout:{record.company_id}:{record.pk}')
                send_rfce_record(authorized, authenticated_token=token, timeout_seconds=timeout)
                if authorized.status in {'accepted', 'accepted_conditional'}:
                    run_checkout(authorized)  # Already accepted: PDF only.
            else:
                outcome = apply_consultation(record, result)
                if outcome not in {'accepted', 'accepted_conditional', 'rejected'}:
                    return _pending(record, 'DGII no confirmó un resultado definitivo. No se reenvió el RFCE; continúa manualmente.')
        elif journal or record.status == 'uncertain' or record.track_id:
            if record.track_id and record.status in {'uncertain', 'submitted', 'processing'}:
                query_record_result(record)
                if record.status in {'accepted', 'accepted_conditional'}:
                    run_checkout(record)
            else:
                return _pending(record, 'Existe evidencia de un envío previo. No se reenvió; requiere conciliación manual.')
        else:
            # No transport attempt exists: continue the same signed record.
            run_checkout(record)
        record.refresh_from_db()
        if record.status in {'accepted', 'accepted_conditional'}:
            return 'El reintento automático confirmó la aceptación de DGII.'
        return _pending(record, record.last_error or 'El reintento automático no completó la aceptación. Continúa desde Facturación e-CF.')
    except Exception as exc:
        return _pending(record, f'Reintento automático realizado sin completar: {str(exc)[:1400]}. Continúa desde Facturación e-CF.')


def _pending(record, message):
    ElectronicInvoice.objects.filter(pk=record.pk, status__in=('ready', 'uncertain', 'submitted', 'processing')).update(last_error=message[:2000])
    return message
