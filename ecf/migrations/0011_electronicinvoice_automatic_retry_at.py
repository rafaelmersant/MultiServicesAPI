from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('ecf', '0010_checkout_claim')]
    operations = [migrations.AddField(
        model_name='electronicinvoice', name='automatic_retry_at',
        field=models.DateTimeField(blank=True, null=True),
    )]
