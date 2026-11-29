import hashlib
import os
import sqlite3
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'MultiServices.settings')
import django
django.setup()
import pytest
from django.utils import timezone
from ecf.recovery import recovery_plan, recover_record, transport_record
from ecf.workflow import ECFWorkflowError


def record():
    ecf = '<ECF><TipoeCF>32</TipoeCF><RNCEmisor>132018559</RNCEmisor><eNCF>E320000001187</eNCF><MontoTotal>100.00</MontoTotal></ECF>'
    rfce = ecf.replace('ECF>', 'RFCE>')
    return SimpleNamespace(pk=1, environment='prod', status='ready', document_type='32', invoice_id=2,
                           company=SimpleNamespace(rnc='132018559'), encf='E320000001187', signed_xml=ecf,
                           xml_hash=hashlib.sha256(ecf.encode()).hexdigest(), signed_rfce_xml=rfce,
                           rfce_status='ready', sent_at=None, rfce_sent_at=None, checkout_in_progress=False,
                           updated_at=timezone.now() - timedelta(hours=1), save=MagicMock(), refresh_from_db=MagicMock())


def accepted(row):
    return dict(status='accepted', dgii_code=1, dgii_status='Aceptado',
                xml_sha256=hashlib.sha256(row.signed_rfce_xml.encode()).hexdigest(),
                sequence_used=True, result_at='2026-11-28T20:00:00+00:00')


@pytest.mark.parametrize('rfce_status', ['draft', 'ready'])
def test_unsent_ready_can_continue(rfce_status):
    row = record()
    row.rfce_status = rfce_status
    with patch('ecf.recovery.transport_record', return_value=None):
        assert recovery_plan(row)[0] == 'resume'


@pytest.mark.parametrize('rfce_status', ['sending', 'uncertain', 'accepted', 'rejected'])
def test_unknown_or_recorded_transport_is_never_resent(rfce_status):
    row = record()
    row.rfce_status = rfce_status
    with patch('ecf.recovery.transport_record', return_value=None), patch('ecf.recovery.run_checkout') as checkout:
        assert recover_record(row)[0] == 'reconcile'
    checkout.assert_not_called()


def test_prior_journal_attempt_blocks_duplicate_even_if_database_ready():
    with patch('ecf.recovery.transport_record', return_value={'status':'sending','dgii_code':None,'dgii_status':None}):
        assert recovery_plan(record())[0] == 'reconcile'


def test_matching_accepted_receipt_is_reconciled_without_resend():
    row = record()
    journal = accepted(row)
    with (patch('ecf.recovery.transport_record', return_value=journal),
          patch('ecf.recovery.ElectronicInvoice.objects.filter') as updates,
          patch('ecf.recovery.ElectronicInvoice.objects.select_for_update') as lock,
          patch('ecf.recovery.transaction.atomic'), patch('ecf.recovery.link_accepted_sale') as link,
          patch('ecf.recovery.run_checkout', return_value='') as checkout):
        updates.return_value.update.return_value = 1
        lock.return_value.select_related.return_value.get.return_value = row
        assert recover_record(row)[0] == 'accepted'
    assert row.encf == 'E320000001187'
    assert row.rfce_code == 1
    link.assert_called_once_with(row)
    checkout.assert_called_once_with(row)  # Acceptance only: PDF step, no fiscal send.


def test_other_rfce_hash_does_not_confirm_acceptance():
    row = record()
    journal = {**accepted(row), 'xml_sha256':'invalid'}
    with patch('ecf.recovery.transport_record', return_value=journal), pytest.raises(ECFWorkflowError):
        recovery_plan(row)


def test_tampered_ecf_is_blocked():
    row = record()
    row.signed_xml = row.signed_xml.replace('100.00', '99.00')
    with pytest.raises(ECFWorkflowError, match='hash'):
        recovery_plan(row)


def test_explicit_release_only_for_old_claim_without_attempt():
    row = record()
    row.checkout_in_progress = True
    with patch('ecf.recovery.transport_record', return_value=None):
        assert recovery_plan(row)[0] == 'busy'
        assert recovery_plan(row, release_stale=True)[0] == 'resume'
        row.updated_at = timezone.now()
        assert recovery_plan(row, release_stale=True)[0] == 'busy'


def test_missing_journal_audit_does_not_create_file(tmp_path):
    path = tmp_path / 'missing.sqlite3'
    with patch('ecf.recovery._production_registry_path', return_value=path):
        assert transport_record(record(), True) is None
    assert not path.exists()


def test_existing_journal_is_read_only(tmp_path):
    path = tmp_path / 'registry.sqlite3'
    with sqlite3.connect(path) as db:
        db.execute('CREATE TABLE ecf_test_runs (rnc TEXT, encf TEXT, status TEXT)')
        db.execute("INSERT INTO ecf_test_runs VALUES ('132018559','E320000001187','sending')")
    before = path.read_bytes()
    with patch('ecf.recovery._production_registry_path', return_value=path):
        assert transport_record(record(), True)['status'] == 'sending'
    assert before == path.read_bytes()


def test_rfce_timeout_is_not_left_as_ready_or_saved_in_an_oversized_status():
    from ecf.workflow import send_rfce_record
    row = record()
    row.signed_xml = row.signed_xml.replace('</ECF>', '<SignatureValue>abcdefghi</SignatureValue></ECF>')
    row.xml_hash = hashlib.sha256(row.signed_xml.encode()).hexdigest()
    row.signed_rfce_xml = row.signed_rfce_xml.replace('</RFCE>', '<CodigoSeguridadeCF>abcdef</CodigoSeguridadeCF></RFCE>')
    row.payload = {}
    config = SimpleNamespace(certificate_path='unused', certificate_password='unused', request_timeout_seconds=1)
    with (patch('ecf.workflow._validate_signed_company_identity'),
          patch('ecf.workflow._settings_for_record', return_value=config),
          patch('ecf.workflow.load_pkcs12'), patch('ecf.workflow.verify_xml_signature'),
          patch('ecf.workflow.validate_xsd'), patch('ecf.workflow._validate_rfce_xml'),
          patch('ecf.workflow.DGIIAuthenticator'), patch('ecf.workflow._rfce_registry_for_environment'),
          patch('ecf.workflow.DGIIRFCEClient') as client):
        client.return_value.send_rfce.side_effect = TimeoutError('timeout')
        with pytest.raises(ECFWorkflowError, match='incierto'):
            send_rfce_record(row)
    assert row.status == row.rfce_status == 'uncertain'
    assert len(row.rfce_status_text) <= 32
    assert 'conciliar' in row.last_error
    assert 'status' in row.save.call_args.kwargs['update_fields']
