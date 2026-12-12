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
with patch('ecf.rejected_retry._settings_for_record'), patch('ecf.rejected_retry._linked_sale_values'):
    try: retry_rejected(row,row.encf,'tester')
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
        result,message=retry_rejected(row,'E320000000001','tester')
    assert result.encf=='E320000000002' and result.status=='accepted'
    history=ElectronicInvoiceAttempt.objects.get()
    assert history.encf=='E320000000001' and history.actor=='tester'
    assert history.snapshot['signed_xml']=='<old-signed/>' and history.snapshot['track_id']=='oldtrack'
    assert history.snapshot['dgii_messages'][0]['codigo']==2020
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
        pending,message=retry_rejected(result,result.encf,'tester2')
    assert pending.status=='draft' and 'DGII unavailable' in pending.last_error
    assert ElectronicInvoiceAttempt.objects.count()==2
    from django.db import connection
    before = ElectronicInvoice.objects.values().get(pk=pending.pk)
    with patch.object(connection.introspection,'table_names',return_value=[]):
        try: retry_rejected(pending,pending.encf,'tester3')
        except ECFWorkflowError as exc: assert '0014' in str(exc) and 'migrate' in str(exc)
        else: raise AssertionError('Missing history migration was ignored')
    assert ElectronicInvoice.objects.values().get(pk=pending.pk)==before
print('PASS: rejected retry preflight, archive, new number, no duplicate sale, resumable failure')
'''
    env = dict(os.environ, TEST_RETRY_DATABASE=str(tmp_path / 'rejected.sqlite3'))
    result = subprocess.run([sys.executable, '-c', code], cwd=Path(__file__).resolve().parents[1],
                            env=env, capture_output=True, text=True, timeout=90)
    assert result.returncode == 0, result.stdout + result.stderr
