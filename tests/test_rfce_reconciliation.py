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


def test_http_204_uses_official_general_status_query_without_resend():
    first, second = MagicMock(), MagicMock()
    first.status_code = 204
    second.status_code = 200
    second.json.return_value = {'codigo':1, 'estado':'Aceptado', 'rncEmisor':'132018559',
                                'ncfElectronico':'E320000001137', 'codigoSeguridad':'ab+c/d'}
    with patch('ecf.dgii_rfce.requests.get', side_effect=[first, second]) as get, patch('ecf.dgii_rfce.requests.post') as post:
        response = DGIIRFCEClient('prod').query_rfce(rnc='132018559', encf='E320000001137', security_code='ab+c/d', token='unit-token')
    assert response['codigo'] == 1
    assert response['encf'] == 'E320000001137'
    assert get.call_args.args[0] == 'https://ecf.dgii.gov.do/ecf/consultaestado/api/consultas/estado'
    assert get.call_args.kwargs['params']['codigoseguridad'] == 'ab+c/d'
    post.assert_not_called()


def test_both_services_204_remain_inconclusive_without_database_update():
    empty = MagicMock(status_code=204)
    with patch('ecf.dgii_rfce.requests.get', return_value=empty) as get:
        response = DGIIRFCEClient('prod').query_rfce(rnc='132018559', encf='E320000001137', security_code='abcdef', token='unit-token')
    assert get.call_count == 2
    assert response['codigo'] is None
    row = record()
    assert apply_consultation(row, response) == 'inconclusive'
    row.save.assert_not_called()


def test_fallback_wrong_security_code_is_rejected():
    first, second = MagicMock(status_code=204), MagicMock(status_code=200)
    second.json.return_value = {'codigo':1, 'estado':'Aceptado', 'rncEmisor':'132018559',
                                'ncfElectronico':'E320000001137', 'codigoSeguridad':'WRONG!'}
    with patch('ecf.dgii_rfce.requests.get', side_effect=[first, second]), pytest.raises(DGIIReceptionError, match='seguridad'):
        DGIIRFCEClient('prod').query_rfce(rnc='132018559', encf='E320000001137', security_code='abcdef', token='unit-token')


def test_manual_query_action_reports_204_and_keeps_issuance_untouched():
    from dataclasses import dataclass
    from rest_framework.test import APIRequestFactory, force_authenticate
    from ecf.views import ECFCompanyViewSet
    @dataclass
    class Config:
        certificate_path: str = 'unused'
        certificate_password: str = 'unused'
        request_timeout_seconds: int = 30
    row = record()
    row.refresh_from_db = MagicMock()
    request = APIRequestFactory().post('/query-rfce/', {}, format='json')
    force_authenticate(request, user=SimpleNamespace(is_authenticated=True, role='Caja', company_id=1))
    with (patch.object(ECFCompanyViewSet, 'get_object', return_value=row),
          patch.object(ECFCompanyViewSet, 'get_serializer') as serializer,
          patch('ecf.rfce_reconciliation.query_parameters', return_value=dict(rnc='132018559',encf=row.encf,security_code='abcdef')),
          patch('ecf.rfce_reconciliation.apply_consultation', return_value='inconclusive'),
          patch('ecf.workflow._settings_for_record', return_value=Config()),
          patch('ecf.certificate.load_pkcs12'), patch('ecf.dgii_auth.DGIIAuthenticator'),
          patch('ecf.dgii_rfce.DGIIRFCEClient') as client,
          patch('ecf.views.ElectronicInvoice.objects.filter') as updates):
        client.return_value.query_rfce.return_value = {'codigo':None,'http_status':204}
        serializer.return_value.data = {'status':'ready'}
        response = ECFCompanyViewSet.as_view({'post':'query_rfce'})(request)
    assert response.status_code == 200
    assert response.data['outcome'] == 'inconclusive'
    assert 'HTTP 204' in response.data['message']
    assert 'no se ha reenviado' in response.data['message']
    client.return_value.send_rfce.assert_not_called()
    assert set(updates.return_value.update.call_args.kwargs) == {'last_error'}


def test_attempted_rfce_cannot_be_rebuilt_or_resigned():
    from ecf.views import ECFCompanyViewSet
    from rest_framework.exceptions import ValidationError
    row = record()
    with pytest.raises(ValidationError, match='intento'):
        ECFCompanyViewSet().require_unsubmitted_rfce(row)


def test_enable_retry_changes_no_xml_or_sequence_and_does_not_send():
    from ecf.rfce_reconciliation import authorize_retry
    row = record()
    original_xml, original_rfce, original_encf = row.signed_xml, row.signed_rfce_xml, row.encf
    with (patch('ecf.rfce_reconciliation.transaction.atomic'),
          patch('ecf.rfce_reconciliation.ElectronicInvoice.objects.select_for_update') as lock,
          patch('ecf.rfce_reconciliation.query_parameters', return_value={'rnc':'132018559','encf':row.encf}),
          patch('ecf.rfce_reconciliation._rfce_registry_for_environment') as registry,
          patch('ecf.rfce_reconciliation.run_checkout') as checkout):
        lock.return_value.select_related.return_value.get.return_value = row
        authorize_retry(row, result(0, 'No encontrado'), 'operator@example.org')
    assert row.status == row.rfce_status == 'ready'
    assert (row.signed_xml, row.signed_rfce_xml, row.encf) == (original_xml, original_rfce, original_encf)
    registry.return_value.authorize_not_found_retry.assert_called_once()
    checkout.assert_not_called()


def test_enable_retry_refuses_http_204():
    from ecf.rfce_reconciliation import authorize_retry
    with pytest.raises(ECFWorkflowError, match='204'):
        authorize_retry(record(), {'codigo':None,'http_status':204}, 'operator@example.org')
