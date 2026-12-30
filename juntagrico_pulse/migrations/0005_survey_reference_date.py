import datetime

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('juntagrico_pulse', '0004_remove_surveyresult_subscription_percent'),
    ]

    operations = [
        # existing surveys get the day of the migration, so open surveys keep asking about today's parts
        migrations.AddField(
            model_name='survey',
            name='reference_date',
            field=models.DateField(
                default=datetime.date.today,
                help_text='Berücksichtigt werden Abos, Bestandteile und Mitglieder, die an diesem Tag aktiv sind.',
                verbose_name='Stichtag',
            ),
        ),
    ]
