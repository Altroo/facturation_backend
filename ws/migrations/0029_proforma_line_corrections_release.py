from django.db import migrations


def record_release(apps, schema_editor):
    entries = apps.get_model("ws", "ChangelogEntry").objects.using(
        schema_editor.connection.alias
    )
    entry, _ = entries.get_or_create(
        date="2026-12-25",
        platform="web",
        defaults={
            "version": "3.8.62",
            "title_fr": "Correction des lignes de la proforma fournisseur",
            "title_en": "Correcting supplier pro forma lines",
            "changes_fr": (
                "Dans « Proforma fournisseur et conformité », cliquez sur « Proposer une modification » pour "
                "ajouter ou retirer un article, corriger une quantité ou modifier un prix, même après un paiement ou une réception.\n"
                "Indiquez le motif de la modification. Le responsable peut vérifier chaque ligne modifiée ou retirée avant de valider.\n"
                "Les paiements et les mouvements de stock déjà enregistrés sont conservés."
            ),
            "changes_en": (
                "In the supplier pro forma and compliance step, select Propose a change to add or remove an item, "
                "correct a quantity or edit a price, even after payment or receipt.\n"
                "Enter the reason for the change. The reviewer can check each edited or removed line before approval.\n"
                "Existing payments and stock movements are preserved."
            ),
            "is_published": False,
        },
    )
    if entry.version != "3.8.62":
        raise ValueError("Another changelog entry already exists for this release date")


class Migration(migrations.Migration):
    dependencies = [("ws", "0028_in_app_pdf_release")]
    operations = [migrations.RunPython(record_release, migrations.RunPython.noop)]
