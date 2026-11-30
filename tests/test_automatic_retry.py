import os
from contextlib import ExitStack
from dataclasses import dataclass
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'MultiServices.settings')
import django
django.setup()
import pytest
from ecf.automatic_retry import retry_checkout_once


@dataclass
class Config:
    certificate_path: str = 'unused'
    certificate_password: str = 'unused'
    request_timeout_seconds: int = 30


def record():
    return SimpleNamespace(pk=1, company_id=1, invoice_id=3, encf='E320000001209', environment='prod',
        document_type='32', status='ready', rfce_status='ready', track_id=None, last_error='',
        signed_xml='<ECF><MontoTotal>700.00</MontoTotal></ECF>', refresh_from_db=MagicMock())


def mocks():
    stack = ExitStack()
    values = {}
    for name in ('transport_record','run_checkout','query_parameters','_settings_for_record','load_pkcs12',
                 'DGIIAuthenticator','DGIIRFCEClient','apply_consultation','authorize_retry','send_rfce_record','query_record_result'):
        values[name] = stack.enter_context(patch('ecf.automatic_retry.'+name))
    values['transport_record'].return_value = None
    values['_settings_for_record'].return_value = Config()
    values['query_parameters'].return_value = dict(rnc='132018559',encf='E320000001209',security_code='abcdef')
    values['DGIIAuthenticator'].return_value.authenticate.return_value.token = 'unit-token'
    used = [False]
    claim = MagicMock()
    def once(**_):
        if used[0]: return 0
        used[0] = True
        return 1
    claim.update.side_effect = once
    pending = MagicMock()
    manager = stack.enter_context(patch('ecf.automatic_retry.ElectronicInvoice.objects.filter'))
    manager.side_effect = lambda **kwargs: claim if 'automatic_retry_at__isnull' in kwargs else pending
    values['claim'], values['pending'], values['manager'] = claim, pending, manager
    return stack, values


def test_ready_before_transmission_has_exactly_one_automatic_attempt():
    row = record()
    stack, m = mocks()
    with stack:
        m['run_checkout'].side_effect = lambda obj: setattr(obj,'status','accepted')
        assert 'aceptación' in retry_checkout_once(row)
        retry_checkout_once(row)
    m['run_checkout'].assert_called_once_with(row)
    m['send_rfce_record'].assert_not_called()
    assert row.encf == 'E320000001209'


def test_failed_retry_is_not_repeated_on_another_request():
    row = record()
    stack, m = mocks()
    with stack:
        m['run_checkout'].side_effect = RuntimeError('autenticación falló')
        assert 'autenticación falló' in retry_checkout_once(row)
        assert 'Ya se intentó' in retry_checkout_once(row)
    m['run_checkout'].assert_called_once()
    assert 'manual' not in str(m['claim'].update.call_args.kwargs)


@pytest.mark.parametrize('code,outcome', [(None,'inconclusive'),(3,'processing')])
def test_uncertain_receipt_never_resends_on_empty_or_processing_result(code,outcome):
    row = record()
    row.status = row.rfce_status = 'uncertain'
    stack, m = mocks()
    with stack:
        m['transport_record'].return_value = {'status':'sending'}
        m['DGIIRFCEClient'].return_value.query_rfce.return_value = {'codigo':code}
        m['apply_consultation'].return_value = outcome
        assert 'No se reenvió' in retry_checkout_once(row)
    m['authorize_retry'].assert_not_called()
    m['send_rfce_record'].assert_not_called()


def test_not_found_enables_one_identical_rfce_send_with_existing_token():
    row = record()
    row.status = row.rfce_status = 'uncertain'
    stack, m = mocks()
    with stack:
        m['transport_record'].return_value = {'status':'sending'}
        m['DGIIRFCEClient'].return_value.query_rfce.return_value = {'codigo':0}
        m['authorize_retry'].return_value = row
        m['send_rfce_record'].side_effect = lambda obj, **kwargs: setattr(obj,'status','accepted')
        retry_checkout_once(row)
    m['authorize_retry'].assert_called_once()
    assert m['authorize_retry'].call_args.args[2] == 'automatic-checkout:1:1'
    m['send_rfce_record'].assert_called_once_with(row, authenticated_token='unit-token', timeout_seconds=4)
    assert row.encf == 'E320000001209'
    assert m['run_checkout'].call_args.args[0].status == 'accepted'


def test_existing_acceptance_is_synchronized_without_second_send():
    row = record()
    row.status = row.rfce_status = 'uncertain'
    stack, m = mocks()
    with stack:
        m['transport_record'].return_value = {'status':'sending'}
        m['DGIIRFCEClient'].return_value.query_rfce.return_value = {'codigo':1}
        def accepted(obj, _):
            obj.status = 'accepted'
            return 'accepted'
        m['apply_consultation'].side_effect = accepted
        retry_checkout_once(row)
    m['send_rfce_record'].assert_not_called()
    m['authorize_retry'].assert_not_called()


@pytest.mark.parametrize('changes',[{'status':'draft'},{'status':'accepted'},{'environment':'cert'},{'encf':''}])
def test_not_eligible_documents_do_not_consume_retry(changes):
    row = record()
    for key,value in changes.items(): setattr(row,key,value)
    stack, m = mocks()
    with stack:
        retry_checkout_once(row)
    m['manager'].assert_not_called()
    m['run_checkout'].assert_not_called()


def test_another_worker_claim_is_not_released():
    row = record()
    stack, m = mocks()
    with stack:
        m['claim'].update.side_effect = None
        m['claim'].update.return_value = 0
        retry_checkout_once(row)
    m['run_checkout'].assert_not_called()
    assert 'checkout_in_progress' not in m['claim'].update.call_args.kwargs


def test_full_ecf_uncertain_without_trackid_is_not_resent():
    row = record()
    row.document_type, row.status = '31', 'uncertain'
    stack, m = mocks()
    with stack:
        assert 'conciliación manual' in retry_checkout_once(row)
    m['run_checkout'].assert_not_called()
    m['send_rfce_record'].assert_not_called()
