from django.db import migrations


def record_release(apps, schema_editor):
    entry, _ = apps.get_model("ws", "ChangelogEntry").objects.using(
        schema_editor.connection.alias
    ).get_or_create(
        date="2026-11-28",
        platform="web",
        defaults={
            "version": "3.8.42",
            "title_fr": "Ajout de paiements par les comptables",
            "title_en": "Payment permission for accountants",
            "changes_fr": (
                "Les administrateurs peuvent activer « Ajouter un paiement » "
                "pour un comptable, société par société.\n"
                "Ce droit est désactivé par défaut et permet d’enregistrer "
                "un paiement depuis une facture client."
            ),
            "changes_en": (
                "Administrators can grant an accountant the Add payment permission "
                "for each company.\n"
                "The permission is off by default and allows accountants to record "
                "a payment from a customer invoice."
            ),
            "is_published": False,
        },
    )
    if entry.version != "3.8.42":
        raise ValueError("Another changelog entry already exists for this release date")


class Migration(migrations.Migration):
    dependencies = [
        ("accounts", "0021_membership_can_add_payment"),
        ("ws", "0025_supplier_proforma_release"),
    ]
    operations = [migrations.RunPython(record_release, migrations.RunPython.noop)]
