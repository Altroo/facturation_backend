from django.db import migrations


def record_release(apps, schema_editor):
    entries = apps.get_model("ws", "ChangelogEntry").objects.using(
        schema_editor.connection.alias
    )
    entry, _ = entries.get_or_create(
        date="2026-12-18",
        platform="web",
        defaults={
            "version": "3.8.60",
            "title_fr": "Aperçu et impression des documents PDF",
            "title_en": "PDF document preview and printing",
            "changes_fr": (
                "Les devis, factures, avoirs, bons de livraison, règlements et relevés clients "
                "s’ouvrent dans la fenêtre active, depuis le navigateur ou l’application "
                "installée.\n"
                "Imprimez ou téléchargez le PDF depuis l’aperçu."
            ),
            "changes_en": (
                "Quotes, invoices, credit notes, delivery notes, payments, and customer "
                "statements open in the current window in the browser and the installed app.\n"
                "Print or download the PDF from its preview."
            ),
            "is_published": False,
        },
    )
    if entry.version != "3.8.60":
        raise ValueError("Another changelog entry already exists for this release date")


class Migration(migrations.Migration):
    dependencies = [("ws", "0027_invoice_payment_visibility_release")]
    operations = [migrations.RunPython(record_release, migrations.RunPython.noop)]
