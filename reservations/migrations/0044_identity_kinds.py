from django.db import migrations, models


class Migration(migrations.Migration):
    """The kinds of ID a check can hold: the seven the verification service offers, in the shop's words (labels only: no table or data changes)."""

    dependencies = [
        ('reservations', '0043_no_show_not_returned_calls'),
    ]

    operations = [
        migrations.AlterField(
            model_name='identitycheck',
            name='id_type',
            field=models.CharField(
                choices=[
                    ('philid', 'Philippine National ID (PhilSys / ePhilID)'), ('drivers_license', "Driver's License"), ('passport', 'Passport'),
                    ('acr_icard', 'Residence Permit — ACR I-Card'), ('sss', 'Social Security Card — SSS ID'),
                    ('philhealth', 'Health Care Insurance Card — PhilHealth ID'), ('bir_tin', 'Tax Card — BIR TIN ID'),
                    ('other', 'Other valid government ID'), ('umid', 'UMID'), ('prc', 'PRC ID'), ('voters_id', "Voter's ID"), ('postal', 'Postal ID'),
                ],
                default='other', max_length=16),
        ),
    ]
