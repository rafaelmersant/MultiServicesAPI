import os
from pathlib import Path
import subprocess
import sys


def test_rejected_reissue_is_archived_and_does_not_duplicate_sale(tmp_path):
    code = r'''
import os
os.environ['DJANGO_SETTINGS_MODULE']='MultiServices.settings'
import MultiServices.settings as settings
settings.DATABASES={'default':{'ENGINE':'django.db.backends.sqlite3','NAME':os.environ['TEST_RETRY_DATABASE']}}
import django
django.setup()
from django.core.management import call_command
call_command('migrate','products',verbosity=0)
call_command('migrate','administration',verbosity=0)
call_command('migrate',verbosity=0)
from django.utils import timezone
from unittest.mock import patch
from administration.models import Company, Customer
from sales.models import InvoicesHeader
from ecf.models import ElectronicInvoice, ElectronicInvoiceSequence, ElectronicInvoiceAttempt
from ecf.rejected_retry import retry_rejected
from ecf.workflow import ECFWorkflowError
from ecf.checkout import _reserve
company=Company.objects.create(name='TEST ONLY')
customer=Customer.objects.create(company=company,firstName='TEST',lastName='ONLY',email='')
source=InvoicesHeader.objects.create(sequence=1,company=company,customer=customer,creationDate=timezone.now(),createdUser='test@example.test',subtotal=100,discount=5,itbis=14.49)
old_sequence=ElectronicInvoiceSequence.objects.create(company=company,environment='prod',document_type='32',authorized_start=1,authorized_end=1,current=1,active=False,authorization_reference='OLD')
row=ElectronicInvoice.objects.create(company=company,invoice=source,environment='prod',document_type='32',status='rejected',encf='E320000000001',sequence=old_sequence,
    raw_xml='<old/>',signed_xml='<old-signed/>',xml_hash='oldhash',track_id='oldtrack',dgii_code=2,dgii_status='Rechazado',dgii_messages=[{'codigo':2020,'valor':'TablaSubDescuento inválida'}])
def non_reusable(record):
    record.dgii_sequence_used=True
    record.save(update_fields=['dgii_sequence_used'])
with patch('ecf.rejected_retry._settings_for_record'), patch('ecf.rejected_retry._linked_sale_values'), patch('ecf.rejected_retry.refresh_rejection_status',side_effect=non_reusable):
    try: retry_rejected(row,row.encf,'tester',mode='new')
    except ECFWorkflowError as exc: assert 'rango' in str(exc)
    else: raise AssertionError('Missing range was ignored')
    row.refresh_from_db()
    assert row.status=='rejected' and row.signed_xml=='<old-signed/>' and not ElectronicInvoiceAttempt.objects.exists()
    new_sequence=ElectronicInvoiceSequence.objects.create(company=company,environment='prod',document_type='32',authorized_start=2,authorized_end=10,active=True,authorization_reference='NEW')
    def process(record):
        assert record.status=='draft' and record.encf is None and record.track_id is None
        assert record.signed_xml=='' and record.rfce_xml=='' and record.dgii_messages==[]
        _reserve(record)
        record.status='accepted'; record.save(update_fields=['status'])
    with patch('ecf.rejected_retry.run_checkout',side_effect=process), patch('ecf.checkout._linked_sale_values'):
        result,message=retry_rejected(row,'E320000000001','tester',mode='new')
    assert result.encf=='E320000000002' and result.status=='accepted'
    history=ElectronicInvoiceAttempt.objects.get()
    assert history.encf=='E320000000001' and history.actor=='tester'
    assert history.snapshot['signed_xml']=='<old-signed/>' and history.snapshot['track_id']=='oldtrack'
    assert history.snapshot['dgii_messages'][0]['codigo']==2020
    from ecf.serializers import ElectronicInvoiceSerializer
    from ecf.views import ECFCompanyViewSet
    from rest_framework.test import APIRequestFactory, force_authenticate
    from types import SimpleNamespace
    archived=ElectronicInvoiceSerializer().get_previous_attempts(result)
    assert archived[0]['encf']=='E320000000001' and archived[0]['is_archived']
    assert archived[0]['track_id']=='oldtrack' and archived[0]['replaced_by_encf']=='E320000000002'
    assert 'signed_xml' not in archived[0]
    factory=APIRequestFactory()
    user=SimpleNamespace(is_authenticated=True,company_id=company.pk,role='Caja')
    def get(action,params,pk=None,who=user):
        request=factory.get('/',params)
        force_authenticate(request,user=who)
        return ECFCompanyViewSet.as_view({'get':action})(request,**({'pk':pk} if pk else {}))
    original=ElectronicInvoice.objects.values().get(pk=result.pk)
    with patch('ecf.recovery.transport_record',return_value=None):
        audit=get('audit_encf',{'encf':'E320000000001'})
        assert audit.status_code==200 and audit.data['read_only']
        assert audit.data['sources'][0]['source']=='Intento anterior archivado'
        current=get('audit_encf',{'encf':result.encf})
        assert current.data['sources'][0]['source']=='Registro actual'
        missing=get('audit_encf',{'encf':'E320000000009'})
        assert not missing.data['sources'] and missing.data['ranges']
        assert 'no confirma' in missing.data['message']
        outsider=Company.objects.create(name='OUTSIDE TEST COMPANY')
        outside=get('audit_encf',{'encf':'E320000000001'},who=SimpleNamespace(is_authenticated=True,company_id=outsider.pk,role='Caja'))
        assert not outside.data['sources'] and not outside.data['ranges']
    xml=get('previous_attempt_xml',{'attempt':history.pk},pk=result.pk)
    assert xml.status_code==200 and xml.content==b'<old-signed/>'
    bad=get('previous_attempt_xml',{'attempt':999999},pk=result.pk)
    assert bad.status_code==404
    assert ElectronicInvoice.objects.values().get(pk=result.pk)==original
    source.refresh_from_db()
    assert source.subtotal==100 and source.discount==5
    assert str(source.itbis)=='14.490000' and source.discount==5 and not source.ncf
    assert InvoicesHeader.objects.count()==1 and ElectronicInvoice.objects.count()==1
    try: retry_rejected(result,'E320000000001','tester')
    except ECFWorkflowError: pass
    else: raise AssertionError('Accepted/stale request was retried')
    assert ElectronicInvoiceAttempt.objects.count()==1
    # A subsequent network failure keeps the new attempt resumable and the old snapshot.
    result.status='rejected'; result.dgii_code=2; result.save()
    with patch('ecf.rejected_retry.run_checkout',side_effect=RuntimeError('DGII unavailable')):
        pending,message=retry_rejected(result,result.encf,'tester2',mode='new')
    assert pending.status=='draft' and 'DGII unavailable' in pending.last_error
    assert ElectronicInvoiceAttempt.objects.count()==2
    from django.db import connection
    before = ElectronicInvoice.objects.values().get(pk=pending.pk)
    with patch.object(connection.introspection,'table_names',return_value=[]):
        try: retry_rejected(pending,pending.encf,'tester3')
        except ECFWorkflowError as exc: assert '0014' in str(exc) and 'migrate' in str(exc)
        else: raise AssertionError('Missing history migration was ignored')
    assert ElectronicInvoice.objects.values().get(pk=pending.pk)==before
    # A reused E31 can come from an exhausted range and must not consume another number.
    from datetime import date
    same_source=InvoicesHeader.objects.create(sequence=2,company=company,customer=customer,creationDate=timezone.now(),createdUser='test@example.test',subtotal=100,discount=5,itbis=14.49)
    same_sequence=ElectronicInvoiceSequence.objects.create(company=company,environment='prod',document_type='31',authorized_start=1,authorized_end=1,current=1,active=False,due_date=date(2099,12,31),authorization_reference='OLD E31')
    same=ElectronicInvoice.objects.create(company=company,invoice=same_source,environment='prod',document_type='31',status='rejected',encf='E310000000001',sequence=same_sequence,
        raw_xml='<old31/>',signed_xml='<old31-signed/>',xml_hash='old31hash',track_id='old31track',dgii_code=2,dgii_status='Rechazado')
    def reusable(record):
        record.dgii_sequence_used=False
        record.save(update_fields=['dgii_sequence_used'])
    counts=list(ElectronicInvoiceSequence.objects.values_list('pk','current'))
    total=ElectronicInvoiceAttempt.objects.count()
    with patch('ecf.rejected_retry.refresh_rejection_status',side_effect=reusable):
        checked,message=retry_rejected(same,same.encf,'tester')
        assert checked.dgii_sequence_used is False and checked.status=='rejected'
        assert ElectronicInvoiceAttempt.objects.count()==total
        deferred,message=retry_rejected(same,same.encf,'tester',mode='new')
        assert deferred.status=='rejected' and 'conservar' in message
        assert ElectronicInvoiceAttempt.objects.count()==total
        def reuse_process(record):
            assert record.status=='draft' and record.encf=='E310000000001' and record.sequence_id==same_sequence.pk
            assert record.rejected_retry_authorized and record.track_id is None and not record.signed_xml
            _reserve(record)
            record.status='accepted'; record.rejected_retry_authorized=False; record.signed_xml='<resigned31/>'
            record.save()
        with patch('ecf.rejected_retry.run_checkout',side_effect=reuse_process):
            reused,message=retry_rejected(same,same.encf,'tester',mode='same')
        assert reused.encf=='E310000000001' and reused.status=='accepted'
        assert list(ElectronicInvoiceSequence.objects.values_list('pk','current'))==counts
        archived=ElectronicInvoiceAttempt.objects.order_by('-pk').first()
        assert archived.snapshot['retry_mode']=='same' and archived.snapshot['track_id']=='old31track'
        assert archived.snapshot['dgii_sequence_used'] is False
    reused.status='rejected'; reused.dgii_code=2; reused.save()
    with patch('ecf.rejected_retry.refresh_rejection_status',side_effect=non_reusable):
        blocked,message=retry_rejected(reused,reused.encf,'tester',mode='same')
        assert blocked.status=='rejected' and 'utilizada' in message
    def unknown(record):
        record.dgii_sequence_used=None
        record.save(update_fields=['dgii_sequence_used'])
    with patch('ecf.rejected_retry.refresh_rejection_status',side_effect=unknown):
        blocked,message=retry_rejected(reused,reused.encf,'tester',mode='same')
        assert blocked.status=='rejected' and 'no confirmó' in message
    assert ElectronicInvoiceAttempt.objects.count()==total+1
    assert list(ElectronicInvoiceSequence.objects.values_list('pk','current'))==counts
print('PASS: rejected retry preflight, archive, new number, no duplicate sale, resumable failure')
'''
    env = dict(os.environ, TEST_RETRY_DATABASE=str(tmp_path / 'rejected.sqlite3'))
    result = subprocess.run([sys.executable, '-c', code], cwd=Path(__file__).resolve().parents[1],
                            env=env, capture_output=True, text=True, timeout=90)
    assert result.returncode == 0, result.stdout + result.stderr
