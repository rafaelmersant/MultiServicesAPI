import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor

import pytest
from ecf.test_run_registry import ECFTestRegistry, RegistryError, DuplicateECFError


def setup_registry(tmp_path):
    registry = ECFTestRegistry(tmp_path / 'retry.sqlite3')
    data = dict(rnc='132018559', encf='E320000001187', case_id='api-rfce-1', tipo_ecf='RFCE-32', signed_xml=b'<RFCE>original</RFCE>')
    registry.reserve_send(**data)
    return registry, data


def authorize(registry, data, consultation=None):
    registry.authorize_not_found_retry(rnc=data['rnc'], encf=data['encf'], signed_xml=data['signed_xml'],
        consultation=consultation or {'codigo':0,'estado':'No encontrado'}, actor='operator@example.org')


def test_explicit_retry_preserves_original_xml_encf_and_history(tmp_path):
    registry, data = setup_registry(tmp_path)
    authorize(registry, data)
    assert registry.get(data['rnc'], data['encf']).status == 'retry_authorized'
    receipt = registry.reserve_send(**data)
    assert receipt.status == 'sending'
    with sqlite3.connect(registry.db_path) as db:
        snapshots = [json.loads(row[0]) for row in db.execute('SELECT record_json FROM ecf_test_run_history')]
    assert len(snapshots) == 2
    assert snapshots[0]['status'] == 'sending'
    assert snapshots[0]['manual_retry']['actor'] == 'operator@example.org'
    assert snapshots[0]['manual_retry']['consultation']['codigo'] == 0
    with pytest.raises(DuplicateECFError):
        registry.reserve_send(**data)


@pytest.mark.parametrize('consultation', [{'codigo':None,'http_status':204}, {'codigo':False},
    {'codigo':1,'estado':'Aceptado'}, {'codigo':0,'estado':'Aceptado'},
    {'codigo':0,'secuenciaUtilizada':True}, {'codigo':0,'encf':'E320000009999'}])
def test_inconclusive_or_conflicting_consultation_does_not_allow_retry(tmp_path, consultation):
    registry, data = setup_registry(tmp_path)
    with pytest.raises(RegistryError):
        authorize(registry, data, consultation)
    assert registry.get(data['rnc'], data['encf']).status == 'sending'


def test_already_accepted_receipt_is_never_reopened(tmp_path):
    registry, data = setup_registry(tmp_path)
    registry.mark_result(rnc=data['rnc'], encf=data['encf'], code=1, status='Aceptado', sequence_used=True)
    with pytest.raises(DuplicateECFError):
        authorize(registry, data)


def test_different_xml_is_blocked_after_authorization(tmp_path):
    registry, data = setup_registry(tmp_path)
    authorize(registry, data)
    with pytest.raises(DuplicateECFError):
        registry.reserve_send(**{**data, 'signed_xml':b'<RFCE>changed</RFCE>'})


def test_parallel_manual_sends_consume_authorization_once(tmp_path):
    registry, data = setup_registry(tmp_path)
    authorize(registry, data)
    def attempt(_):
        try:
            registry.reserve_send(**data)
            return 'send'
        except DuplicateECFError:
            return 'blocked'
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(attempt, range(2))) == ['blocked', 'send']
