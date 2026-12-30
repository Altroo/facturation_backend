from django.db import migrations


def record_release(apps, schema_editor):
    entries = apps.get_model("ws", "ChangelogEntry").objects.using(
        schema_editor.connection.alias
    )
    entry, _ = entries.get_or_create(
        date="2026-12-30",
        platform="web",
        defaults={
            "version": "3.8.65",
            "title_fr": "Pièces jointes logistiques jusqu’à 20 Mo",
            "title_en": "Logistics attachments up to 20 MB",
            "changes_fr": "Vous pouvez joindre des fichiers allant jusqu’à 20 Mo chacun dans les dossiers logistiques.",
            "changes_en": "You can attach files up to 20 MB each to logistics dossiers.",
            "is_published": False,
        },
    )
    if entry.version != "3.8.65":
        raise ValueError("Another web changelog exists for this release date")


class Migration(migrations.Migration):
    dependencies = [("ws", "0031_supplier_production_start_release")]
    operations = [migrations.RunPython(record_release, migrations.RunPython.noop)]
