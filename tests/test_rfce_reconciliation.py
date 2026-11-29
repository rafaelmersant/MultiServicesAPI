import hashlib
import os
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'MultiServices.settings')
import django
django.setup()
import pytest
from django.utils import timezone
from ecf.dgii_rfce import DGIIRFCEClient
from ecf.exceptions import DGIIReceptionError
from ecf.rfce_reconciliation import query_parameters, apply_consultation
from ecf.workflow import ECFWorkflowError


def record():
    xml = '<ECF><TipoeCF>32</TipoeCF><RNCEmisor>132018559</RNCEmisor><eNCF>E320000001137</eNCF><MontoTotal>100.00</MontoTotal><Signature><SignatureValue>ab+c/dMORE</SignatureValue></Signature></ECF>'
    rfce = '<RFCE><TipoeCF>32</TipoeCF><RNCEmisor>132018559</RNCEmisor><eNCF>E320000001137</eNCF><CodigoSeguridadeCF>ab+c/d</CodigoSeguridadeCF></RFCE>'
    return SimpleNamespace(pk=1, environment='prod', status='ready', document_type='32', invoice_id=2,
                           company=SimpleNamespace(rnc='132018559'), encf='E320000001137', signed_xml=xml,
                           signed_rfce_xml=rfce, xml_hash=hashlib.sha256(xml.encode()).hexdigest(),
                           checkout_in_progress=False, updated_at=timezone.now() - timedelta(hours=1),
                           rfce_status='sending', sent_at=None, rfce_sent_at=None, save=MagicMock())


def result(code=1, text='Aceptado'):
    return dict(codigo=code, estado=text, rnc='132018559', encf='E320000001137', secuenciaUtilizada=True, mensajes=[])


def journal(row):
    return dict(status='sending', dgii_code=None, dgii_status=None,
                xml_sha256=hashlib.sha256(row.signed_rfce_xml.encode()).hexdigest())


def test_official_get_consultation_never_submits_xml():
    with patch('ecf.dgii_rfce.requests.get') as get, patch('ecf.dgii_rfce.requests.post') as post:
        get.return_value.status_code = 200
        get.return_value.json.return_value = result()
        response = DGIIRFCEClient(environment='prod').query_rfce(rnc='132018559', encf='E320000001137', security_code='ab+c/d', token='unit-token')
    assert response['codigo'] == 1
    assert get.call_args.args[0] == 'https://fc.dgii.gov.do/ecf/consultarfce/api/Consultas/Consulta'
    assert get.call_args.kwargs['params']['Cod_Seguridad_eCF'] == 'ab+c/d'
    assert get.call_args.kwargs['allow_redirects'] is False
    post.assert_not_called()


def test_consultation_rejects_response_for_another_encf():
    with patch('ecf.dgii_rfce.requests.get') as get:
        get.return_value.status_code = 200
        get.return_value.json.return_value = {**result(), 'encf':'E320000009999'}
        with pytest.raises(DGIIReceptionError, match='no corresponde'):
            DGIIRFCEClient('prod').query_rfce(rnc='132018559', encf='E320000001137', security_code='abcdef', token='unit-token')


def test_extracts_original_security_code_and_verifies_archived_hash():
    row = record()
    with patch('ecf.rfce_reconciliation.transport_record', return_value=journal(row)), patch('ecf.recovery.transport_record', return_value=journal(row)):
        assert query_parameters(row)['security_code'] == 'ab+c/d'


def test_tampered_rfce_is_not_queried_or_applied():
    row = record()
    with patch('ecf.rfce_reconciliation.transport_record', return_value={**journal(row), 'xml_sha256':'bad'}), patch('ecf.recovery.transport_record', return_value=journal(row)):
        with pytest.raises(ECFWorkflowError, match='intento archivado'):
            query_parameters(row)


@pytest.mark.parametrize('code,text,target', [(1,'Aceptado','accepted'), (4,'Aceptado Condicional','accepted_conditional'), (2,'Rechazado','rejected')])
def test_records_only_confirmed_dgii_response_without_resending(code, text, target):
    row = record()
    with (patch('ecf.rfce_reconciliation.transaction.atomic'),
          patch('ecf.rfce_reconciliation.ElectronicInvoice.objects.select_for_update') as lock,
          patch('ecf.rfce_reconciliation.query_parameters'),
          patch('ecf.rfce_reconciliation.transport_record', return_value=journal(row)),
          patch('ecf.rfce_reconciliation._rfce_registry_for_environment') as registry,
          patch('ecf.rfce_reconciliation.link_accepted_sale') as link,
          patch('ecf.rfce_reconciliation.run_checkout') as checkout):
        lock.return_value.select_related.return_value.get.return_value = row
        assert apply_consultation(row, result(code,text)) == target
    assert row.status == row.rfce_status == target
    assert row.encf == 'E320000001137'
    registry.return_value.mark_result.assert_called_once()
    link.assert_called_once_with(row)
    assert checkout.called == (code in {1,4})
    if checkout.called:
        assert checkout.call_args.args[0].status in {'accepted','accepted_conditional'}


@pytest.mark.parametrize('code,target', [(0,'not_found'), (3,'processing')])
def test_not_found_or_processing_never_changes_states_or_allows_resend(code,target):
    row = record()
    with patch('ecf.rfce_reconciliation.ElectronicInvoice.objects.select_for_update') as lock:
        assert apply_consultation(row, result(code,'No encontrado')) == target
    lock.assert_not_called()
    assert row.status == 'ready'


def test_contradictory_code_and_status_does_not_accept():
    with pytest.raises(ECFWorkflowError, match='no coinciden'):
        apply_consultation(record(), result(1,'Rechazado'))


def test_active_checkout_is_not_unlocked():
    row = record()
    row.checkout_in_progress = True
    row.updated_at = timezone.now()
    with patch('ecf.rfce_reconciliation.transaction.atomic'), patch('ecf.rfce_reconciliation.ElectronicInvoice.objects.select_for_update') as lock:
        lock.return_value.select_related.return_value.get.return_value = row
        assert apply_consultation(row, result(), release_stale=True) == 'busy'
    row.save.assert_not_called()
