from django.db import migrations


def record_release(apps, schema_editor):
    entry, _ = apps.get_model("ws", "ChangelogEntry").objects.using(
        schema_editor.connection.alias
    ).get_or_create(
        date="2026-11-27",
        platform="web",
        defaults={
            "version": "3.8.39",
            "title_fr": "Mise à jour des proformas fournisseurs en logistique",
            "title_en": "Supplier pro forma updates in logistics",
            "changes_fr": (
                "Joindre une nouvelle proforma fournisseur préremplit les informations lues "
                "dans le document, notamment le numéro et la date.\n"
                "Vous pouvez relire la pièce déjà jointe avant de soumettre une correction. "
                "L’approbation applique les valeurs proposées au dossier.\n"
                "Dans Transit et douane, vous pouvez ajouter plusieurs documents originaux."
            ),
            "changes_en": (
                "Uploading a revised supplier pro forma fills in readable fields from the "
                "document, including its number and date.\n"
                "You can reread the current attachment before proposing a correction. "
                "Approval applies the proposed values to the dossier.\n"
                "You can attach multiple original documents in Transit and customs."
            ),
            "is_published": False,
        },
    )
    if entry.version != "3.8.39":
        raise ValueError("Another changelog entry already exists for this release date")


class Migration(migrations.Migration):
    dependencies = [
        ("ws", "0024_internal_model_fallback"),
        ("logistique", "0028_multiple_original_documents"),
    ]
    operations = [migrations.RunPython(record_release, migrations.RunPython.noop)]
