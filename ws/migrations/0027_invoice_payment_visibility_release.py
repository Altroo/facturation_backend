from django.db import migrations

CHANGES_FR = (
    "\nLes autorisations de paiement sont actualisées lorsque vous revenez "
    "dans l’application ou ouvrez une facture. Le bouton « Ajouter un paiement » "
    "est disponible sur les factures envoyées ou acceptées dont le solde reste dû."
)
CHANGES_EN = (
    "\nPayment permissions refresh when you return to the app or open an invoice. "
    "Add payment is available on sent or accepted invoices with a balance due."
)


def get_release(apps, schema_editor):
    return (
        apps.get_model("ws", "ChangelogEntry")
        .objects.using(schema_editor.connection.alias)
        .filter(date="2026-11-28", platform="web")
        .first()
    )


def update_release(apps, schema_editor):
    entry = get_release(apps, schema_editor)
    if entry is None:
        raise ValueError("Missing changelog entry for this release date")
    if entry.version == "3.8.43":
        return
    if entry.version != "3.8.42":
        raise ValueError("Unexpected changelog version for this release date")

    entry.version = "3.8.43"
    entry.changes_fr += CHANGES_FR
    entry.changes_en += CHANGES_EN
    entry.save(update_fields=["version", "changes_fr", "changes_en", "updated_at"])


def restore_release(apps, schema_editor):
    entry = get_release(apps, schema_editor)
    if entry is None or entry.version == "3.8.42":
        return
    if (
        entry.version != "3.8.43"
        or not entry.changes_fr.endswith(CHANGES_FR)
        or not entry.changes_en.endswith(CHANGES_EN)
    ):
        raise ValueError("Changelog entry was edited after this migration")

    entry.version = "3.8.42"
    entry.changes_fr = entry.changes_fr.removesuffix(CHANGES_FR)
    entry.changes_en = entry.changes_en.removesuffix(CHANGES_EN)
    entry.save(update_fields=["version", "changes_fr", "changes_en", "updated_at"])


class Migration(migrations.Migration):
    dependencies = [
        ("ws", "0026_accountant_payment_permission"),
    ]
    operations = [migrations.RunPython(update_release, restore_release)]
