"""Confirm uncertain RFCE using DGII's GET consultation, without resending."""
import hashlib
from datetime import timedelta

from django.db import transaction
from django.utils import timezone
from lxml import etree

from .checkout import run_checkout
from .issuance import link_accepted_sale
from .models import ElectronicInvoice
from .recovery import recovery_plan, transport_record
from .workflow import ECFWorkflowError, _rfce_registry_for_environment


def authorize_retry(record, consultation, actor):
    """Enable, but do not send, an identical RFCE after operator confirmation."""
    if consultation.get('codigo') != 0:
        raise ECFWorkflowError('Solo se habilita el reintento con respuesta explícita No encontrado (código 0). Un HTTP 204 no basta.')
    with transaction.atomic():
        locked = ElectronicInvoice.objects.select_for_update().select_related('company').get(pk=record.pk)
        if locked.checkout_in_progress and locked.updated_at >= timezone.now() - timedelta(minutes=10):
            raise ECFWorkflowError('Existe un proceso activo. Espera antes de habilitar el reintento.')
        if locked.signed_xml != record.signed_xml or locked.signed_rfce_xml != record.signed_rfce_xml:
            raise ECFWorkflowError('El XML cambió durante la consulta; vuelve a consultar.')
        params = query_parameters(locked)
        _rfce_registry_for_environment('prod').authorize_not_found_retry(
            rnc=params['rnc'], encf=params['encf'], signed_xml=locked.signed_rfce_xml.encode(),
            consultation=consultation, actor=actor,
        )
        locked.status = locked.rfce_status = 'ready'
        locked.last_error = ''
        locked.checkout_in_progress = False
        locked.save(update_fields=('status', 'rfce_status', 'last_error', 'checkout_in_progress', 'updated_at'))
    return locked


def query_parameters(record):
    # Reuses hash, issuer, document type, signed amount and transport checks.
    recovery_plan(record)
    if record.environment != 'prod' or record.document_type != '32' or record.status not in {'ready', 'uncertain'}:
        raise ECFWorkflowError('Solo se concilian RFCE productivos pendientes.')
    signed = record.signed_xml.encode('utf-8')
    from .workflow import _document_identity
    identity = ((record.company.rnc or '').strip(), record.encf, '32')
    if hashlib.sha256(signed).hexdigest() != record.xml_hash or _document_identity(signed) != identity:
        raise ECFWorkflowError('El XML firmado no coincide con el registro.')
    parser = etree.XMLParser(resolve_entities=False, no_network=True)
    ecf = etree.fromstring(signed, parser)
    from decimal import Decimal
    totals = ecf.xpath('.//*[local-name()="MontoTotal"]/text()')
    if len(totals) != 1 or Decimal(totals[0]) >= 250000:
        raise ECFWorkflowError('El importe no corresponde a un RFCE menor de RD$250,000.')
    signatures = ecf.xpath('./*[local-name()="Signature"]/*[local-name()="SignatureValue"]/text()')
    if len(signatures) != 1:
        raise ECFWorkflowError('No se encontró una firma única para obtener el código de seguridad.')
    security = ''.join(signatures[0].split())[:6]
    if len(security) != 6:
        raise ECFWorkflowError('Código de seguridad incompleto.')
    rfce = etree.fromstring(record.signed_rfce_xml.encode('utf-8'), parser)
    def value(name):
        nodes = rfce.xpath(f'.//*[local-name()="{name}"]/text()')
        return nodes[0].strip() if len(nodes) == 1 else ''
    if (etree.QName(rfce).localname != 'RFCE' or
            (value('RNCEmisor'), value('eNCF'), value('TipoeCF')) != identity or
            value('CodigoSeguridadeCF') != security):
        raise ECFWorkflowError('El RFCE firmado no corresponde al e-CF ni a su código de seguridad.')
    journal = transport_record(record, True)
    if journal and journal['xml_sha256'] != hashlib.sha256(record.signed_rfce_xml.encode()).hexdigest():
        raise ECFWorkflowError('El RFCE no coincide con el intento archivado; conciliar manualmente.')
    return dict(rnc=identity[0], encf=identity[1], security_code=security)


def apply_consultation(record, result, release_stale=False, *, allow_rejected=False):
    expected = {1: ('accepted', 'aceptado'), 2: ('rejected', 'rechazado'), 4: ('accepted_conditional', 'aceptado condicional')}
    code = result['codigo']
    if code not in expected:
        return {0: 'not_found', 3: 'processing'}.get(code, 'inconclusive')
    target, text = expected[code]
    if (str(result.get('estado', '')).strip().casefold() != text or
            str(result.get('rnc', '')).strip() != (record.company.rnc or '').strip() or
            str(result.get('encf', '')).strip() != record.encf):
        raise ECFWorkflowError('Código, estado o identidad de la consulta no coinciden.')
    messages = result.get('mensajes') or []
    if not isinstance(messages, list):
        raise ECFWorkflowError('La consulta devolvió mensajes inválidos.')
    with transaction.atomic():
        locked = ElectronicInvoice.objects.select_for_update().select_related('company').get(pk=record.pk)
        if locked.status not in ({'ready', 'uncertain', 'rejected'} if allow_rejected else {'ready', 'uncertain'}):
            return 'skip'
        if locked.checkout_in_progress and not (release_stale and locked.updated_at < timezone.now() - timedelta(minutes=10)):
            return 'busy'
        if locked.signed_xml != record.signed_xml or locked.signed_rfce_xml != record.signed_rfce_xml:
            raise ECFWorkflowError('El XML cambió durante la consulta; no se actualizó.')
        query_parameters(locked)
        # Archive the confirmed query result before updating Django. A crash can
        # then be recovered by recover_ready_ecf without submitting anything.
        journal = transport_record(locked, True)
        if journal is None:
            raise ECFWorkflowError('Falta el registro local del intento; conservar respuesta y revisar.')
        _rfce_registry_for_environment('prod').mark_result(
            rnc=(locked.company.rnc or '').strip(), encf=locked.encf, code=code,
            status=result['estado'], sequence_used=result.get('secuenciaUtilizada') if type(result.get('secuenciaUtilizada')) is bool else None,
            notes='Conciliado mediante consulta RFCE DGII (GET), sin reenvío.',
        )
        locked.status = locked.rfce_status = target
        locked.rfce_code = locked.dgii_code = code
        locked.rfce_status_text = locked.dgii_status = result['estado'].strip()
        locked.rfce_messages = locked.dgii_messages = messages
        used = result.get('secuenciaUtilizada')
        locked.rfce_sequence_used = used if isinstance(used, bool) else None
        locked.dgii_sequence_used = locked.rfce_sequence_used
        locked.rfce_resolved_at = locked.resolved_at = timezone.now()
        locked.checkout_in_progress = False
        locked.last_error = ''
        locked.save(update_fields=('status', 'rfce_status', 'rfce_code', 'dgii_code', 'rfce_status_text',
                                  'dgii_status', 'dgii_sequence_used', 'rfce_messages', 'dgii_messages', 'rfce_sequence_used',
                                  'rfce_resolved_at', 'resolved_at', 'checkout_in_progress', 'last_error', 'updated_at'))
        link_accepted_sale(locked)
    if target in {'accepted', 'accepted_conditional'}:
        run_checkout(locked)  # Already accepted: only completes the PDF.
    return target
