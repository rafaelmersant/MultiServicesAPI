import os
import json
import sqlite3
from types import SimpleNamespace
from unittest.mock import patch, MagicMock

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'MultiServices.settings')
import django
django.setup()
import pytest

from ecf.dgii_reception import DGIIReceptionClient
from ecf.dgii_rfce import DGIIRFCEClient
from ecf.workflow import _allow_rejected_transport_retry, ECFWorkflowError
from ecf.workflow import query_record_result
from ecf.dgii_reception import ECFResult
from ecf.test_run_registry import ECFTestRegistry, DuplicateECFError


@pytest.mark.parametrize('changes,valid', [({}, True), ({'rnc': ''}, False),
    ({'encf': 'E310000000099'}, False), ({'track_id': 'other-track'}, False),
    ({'status': 'Aceptado'}, False)])
def test_fresh_rejected_query_validates_identity_before_storing_reuse_permission(changes, valid):
    row = SimpleNamespace(pk=1, track_id='original-track', status='rejected', environment='prod',
        encf='E310000000001', company=SimpleNamespace(rnc='132018559'), save=MagicMock())
    values = dict(track_id=row.track_id, code=2, status='Rechazado', rnc=row.company.rnc,
        encf=row.encf, sequence_used=False, reception_date='', messages=[])
    values.update(changes)
    config = SimpleNamespace(certificate_path='unused', certificate_password='unused',
        request_timeout_seconds=6, reception_base_url='https://example.test', result_base_url='https://example.test')
    with patch('ecf.workflow._settings_for_record', return_value=config), patch('ecf.workflow.load_pkcs12'), \
            patch('ecf.workflow.DGIIAuthenticator'), patch('ecf.workflow.DGIIReceptionClient') as client, \
            patch('ecf.workflow._registry_for_environment') as registry, patch('ecf.workflow.link_accepted_sale'):
        client.return_value.get_result.return_value = ECFResult(**values)
        if valid:
            query_record_result(row, allow_rejected=True)
            assert row.dgii_sequence_used is False
            assert registry.return_value.mark_result.call_args.kwargs['sequence_used'] is False
        else:
            with pytest.raises(ECFWorkflowError):
                query_record_result(row, allow_rejected=True)
            row.save.assert_not_called()
            registry.return_value.mark_result.assert_not_called()
        client.return_value.send_ecf.assert_not_called()


@pytest.mark.parametrize('flag,expected', [(False, False), (True, True), (None, None),
    ('false', None), (0, None), ('missing', None)])
@pytest.mark.parametrize('client', ['ecf', 'rfce'])
def test_only_explicit_boolean_sequence_flag_is_trusted(flag, expected, client):
    data = {'codigo': 2, 'estado': 'Rechazado', 'encf': 'E320000000001', 'rnc': '132018559'}
    if flag != 'missing':
        data['secuenciaUtilizada'] = flag
    response = SimpleNamespace(ok=True, status_code=200, json=lambda: data)
    if client == 'ecf':
        with patch('ecf.dgii_reception.requests.get', return_value=response):
            result = DGIIReceptionClient('https://example.test', 'https://example.test').get_result('track', 'token')
    else:
        with patch('ecf.dgii_rfce.requests.post', return_value=response):
            result = DGIIRFCEClient(environment='prod').send_rfce(b'<RFCE/>', 'token', 'test.xml')
    assert result.sequence_used is expected


@pytest.mark.parametrize('used', [True, None])
def test_transport_rejects_reuse_without_explicit_unused_confirmation(tmp_path, used):
    registry = ECFTestRegistry(tmp_path / 'registry.sqlite3')
    data = dict(rnc='132018559', encf='E310000000001', case_id='test', tipo_ecf='31', signed_xml=b'<old/>')
    registry.reserve_send(**data)
    registry.mark_result(rnc=data['rnc'], encf=data['encf'], code=2, status='Rechazado', sequence_used=used)
    row = SimpleNamespace(rejected_retry_authorized=True, company=SimpleNamespace(rnc=data['rnc']), encf=data['encf'])
    with pytest.raises(ECFWorkflowError, match='reutilizable'):
        _allow_rejected_transport_retry(row, registry)
    with pytest.raises(DuplicateECFError):
        registry.reserve_send(**data, allow_rejected_retry=True)


def test_authorized_reuse_archives_old_transport_and_blocks_second_send(tmp_path):
    registry = ECFTestRegistry(tmp_path / 'registry.sqlite3')
    data = dict(rnc='132018559', encf='E310000000001', case_id='test', tipo_ecf='31', signed_xml=b'<old/>')
    registry.reserve_send(**data)
    registry.mark_submitted(rnc=data['rnc'], encf=data['encf'], track_id='old-track')
    registry.mark_result(rnc=data['rnc'], encf=data['encf'], code=2, status='Rechazado', sequence_used=False)
    row = SimpleNamespace(rejected_retry_authorized=False, company=SimpleNamespace(rnc=data['rnc']), encf=data['encf'])
    assert _allow_rejected_transport_retry(row, registry) is False
    with pytest.raises(DuplicateECFError):
        registry.reserve_send(**data)
    row.rejected_retry_authorized = True
    assert _allow_rejected_transport_retry(row, registry) is True
    data['signed_xml'] = b'<corrected-and-resigned/>'
    registry.reserve_send(**data, allow_rejected_retry=True)
    with sqlite3.connect(registry.db_path) as db:
        previous = json.loads(db.execute('SELECT record_json FROM ecf_test_run_history').fetchone()[0])
    assert previous['track_id'] == 'old-track' and previous['sequence_used'] == 0
    with pytest.raises(ECFWorkflowError):
        _allow_rejected_transport_retry(row, registry)
    with pytest.raises(DuplicateECFError):
        registry.reserve_send(**data, allow_rejected_retry=True)
