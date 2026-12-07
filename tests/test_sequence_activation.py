"""Exercise migrations and allocation against a new, isolated SQLite database."""
import os
import subprocess
import sys
from pathlib import Path


def test_sequence_activation_and_existing_reserved_documents(tmp_path):
    code = r'''
import os
os.environ['DJANGO_SETTINGS_MODULE'] = 'MultiServices.settings'
import MultiServices.settings as settings
settings.DATABASES = {'default': {'ENGINE': 'django.db.backends.sqlite3', 'NAME': os.environ['TEST_SEQUENCE_DATABASE']}}
import django
django.setup()
from django.core.management import call_command
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from datetime import date
from types import SimpleNamespace
from administration.models import Company
from ecf.models import ElectronicInvoiceSequence as Sequence
from ecf.issuance import validate_production_record
from ecf.serializers import ElectronicInvoiceSequenceSerializer
from ecf.views import ECFSequenceViewSet

call_command('migrate', 'products', verbosity=0)
call_command('migrate', 'administration', verbosity=0)
call_command('migrate', 'ecf', '0012', verbosity=0)
executor = MigrationExecutor(connection)
apps = executor.loader.project_state([('ecf', '0012_electronicinvoice_automatic_retry_count')]).apps
company = apps.get_model('administration', 'Company').objects.create(name='TEST ONLY')
OldSequence = apps.get_model('ecf', 'ElectronicInvoiceSequence')
def old(start, end, current):
    return OldSequence.objects.create(company_id=company.pk, environment='prod', document_type='32',
        authorized_start=start, authorized_end=end, current=current, active=True, authorization_reference='TEST')
completed = old(1, 2, 2)
running = old(3, 4, 3)
waiting = old(5, 6, None)
call_command('migrate', 'ecf', verbosity=0)
a, b, c = [Sequence.objects.get(pk=r.pk) for r in (completed, running, waiting)]
assert (a.active, a.queued, b.active, c.active, c.queued) == (False, False, True, False, True)
assert b.allocate_encf() == 'E320000000004'
b.refresh_from_db(); c.refresh_from_db()
assert not b.active and c.active and not c.queued
# Last reserved document can still be sent after its range is exhausted.
document = SimpleNamespace(environment='prod', sequence_id=b.pk, sequence=b, company_id=company.pk,
    document_type='32', encf='E320000000004', invoice_id=None)
validate_production_record(document)
document.encf='E320000000005'
try: validate_production_record(document)
except ValueError: pass
else: raise AssertionError('Inactive range allowed an unreserved number')
assert c.allocate_encf() == 'E320000000005'
other = Company.objects.create(name='OTHER TEST COMPANY')
unrelated = Sequence.objects.create(company=other, environment='prod', document_type='32', active=True,
    authorized_start=1, authorized_end=2, authorization_reference='OTHER')
disabled = Sequence.objects.create(company_id=company.pk, environment='prod', document_type='32', active=False,
    authorized_start=9, authorized_end=10, authorization_reference='DISABLED')
expired = Sequence.objects.create(company_id=company.pk, environment='prod', document_type='32', active=False, queued=True,
    authorized_start=7, authorized_end=8, due_date=date(2000,1,1), authorization_reference='EXPIRED')
request = SimpleNamespace(user=SimpleNamespace(company_id=company.pk, email='test@example.test'))
serializer = ElectronicInvoiceSequenceSerializer(data={'environment':'prod', 'document_type':'32',
    'authorized_start':11, 'authorized_end':12, 'active':True, 'authorization_reference':'NEXT'}, context={'request':request})
assert serializer.is_valid(), serializer.errors
view=ECFSequenceViewSet(); view.request=request
view.perform_create(serializer)
next_range=serializer.instance
assert not next_range.active and next_range.queued
assert c.allocate_encf() == 'E320000000006'
next_range.refresh_from_db(); expired.refresh_from_db(); unrelated.refresh_from_db(); disabled.refresh_from_db()
assert next_range.active and not expired.active and not expired.queued
assert unrelated.active and not disabled.active
assert Sequence.objects.filter(company_id=company.pk,environment='prod',document_type='32',active=True).count()==1
assert next_range.allocate_encf()=='E320000000011'
assert next_range.allocate_encf()=='E320000000012'
assert not Sequence.objects.filter(company_id=company.pk,environment='prod',document_type='32',active=True).exists()
print('PASS: migration, queued creation, exhaustion, rollover, isolation, reserved document validation')
'''
    env = dict(os.environ, TEST_SEQUENCE_DATABASE=str(tmp_path / 'sequences.sqlite3'))
    result = subprocess.run([sys.executable, '-c', code], cwd=Path(__file__).resolve().parents[1],
                            env=env, capture_output=True, text=True, timeout=90)
    assert result.returncode == 0, result.stdout + result.stderr
