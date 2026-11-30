from django.db import migrations, models


def mark_previous_attempts(apps, schema_editor):
    apps.get_model('ecf', 'ElectronicInvoice').objects.using(schema_editor.connection.alias).filter(
        automatic_retry_at__isnull=False).update(automatic_retry_count=1)


class Migration(migrations.Migration):
    dependencies = [('ecf', '0011_electronicinvoice_automatic_retry_at')]
    operations = [migrations.AddField(
        model_name='electronicinvoice', name='automatic_retry_count',
        field=models.PositiveSmallIntegerField(default=0),
    ), migrations.RunPython(mark_previous_attempts, migrations.RunPython.noop)]
