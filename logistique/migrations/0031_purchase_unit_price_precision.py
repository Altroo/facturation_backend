from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("logistique", "0030_multiple_supporting_documents")]

    operations = [
        migrations.AlterField(
            model_name="logisticsorderline",
            name="prix_achat",
            field=models.DecimalField(decimal_places=4, max_digits=12),
        ),
    ]
