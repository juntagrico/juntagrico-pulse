import datetime

from django.db import migrations, models
from django.utils import timezone


def set_reference_date(apps, schema_editor):
    # existing surveys were built from the subscriptions active when they were created
    Survey = apps.get_model('juntagrico_pulse', 'Survey')
    for survey in Survey.objects.all():
        survey.reference_date = timezone.localdate(survey.created_at)
        survey.save(update_fields=['reference_date'])


class Migration(migrations.Migration):

    dependencies = [
        ('juntagrico_pulse', '0004_remove_surveyresult_subscription_percent'),
    ]

    operations = [
        migrations.AddField(
            model_name='survey',
            name='reference_date',
            field=models.DateField(null=True),
        ),
        migrations.RunPython(set_reference_date, migrations.RunPython.noop),
        migrations.AlterField(
            model_name='survey',
            name='reference_date',
            field=models.DateField(
                default=datetime.date.today,
                help_text='Berücksichtigt werden Abos, Bestandteile und Mitglieder, die an diesem Tag aktiv sind.',
                verbose_name='Stichtag',
            ),
        ),
    ]
