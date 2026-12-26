from django.db import migrations


def record_release(apps, schema_editor):
    entries = apps.get_model("ws", "ChangelogEntry").objects.using(
        schema_editor.connection.alias
    )
    entry, _ = entries.get_or_create(
        date="2026-12-26",
        platform="web",
        defaults={
            "version": "3.8.63",
            "title_fr": "Remise documentaire et ouverture de crédit documentaire",
            "title_en": "Documentary collection and letters of credit",
            "changes_fr": (
                "En cas de remise documentaire, le comptable peut valider le paiement sans joindre de justificatif bancaire.\n"
                "Après validation de la proforma, le responsable de la commande peut demander l’ouverture du crédit documentaire. "
                "L’avance de 30 % peut être réglée sans attendre l’ouverture du crédit.\n"
                "Le comptable doit joindre l’accusé d’ouverture. La logistique peut ensuite le télécharger, "
                "le transmettre au fournisseur et confirmer l’envoi dans le dossier."
            ),
            "changes_en": (
                "For documentary collections, the accountant can validate payment without attaching a bank receipt.\n"
                "Once the pro forma is approved, the order manager can request a letter of credit. "
                "The 30% advance can be paid while the request is pending.\n"
                "The accountant must attach the bank’s confirmation when recording the opening. "
                "Logistics can then download it, send it to the supplier and confirm delivery in the order."
            ),
            "is_published": False,
        },
    )
    if entry.version != "3.8.63":
        raise ValueError("Another changelog entry already exists for this release date")


class Migration(migrations.Migration):
    dependencies = [("ws", "0029_proforma_line_corrections_release")]
    operations = [migrations.RunPython(record_release, migrations.RunPython.noop)]
