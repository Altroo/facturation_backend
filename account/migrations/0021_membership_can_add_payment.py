from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("accounts", "0020_ensure_logistics_role"),
    ]

    operations = [
        migrations.AddField(
            model_name="historicalmembership",
            name="can_add_payment",
            field=models.BooleanField(
                default=False,
                help_text="Autorise un comptable à enregistrer des paiements sur les factures client de cette société.",
                verbose_name="Ajouter un paiement",
            ),
        ),
        migrations.AddField(
            model_name="membership",
            name="can_add_payment",
            field=models.BooleanField(
                default=False,
                help_text="Autorise un comptable à enregistrer des paiements sur les factures client de cette société.",
                verbose_name="Ajouter un paiement",
            ),
        ),
    ]
