from django.db import migrations

VERSION = "3.8.66"
ADDITIONS = {
    "changes_fr": (
        "Le champ facultatif Titre est disponible avant Remarque dans les devis, factures pro forma, "
        "factures clients, avoirs et bons de livraison. Il propose de traduire, corriger "
        "la grammaire et reformuler le texte.",
        "Le titre apparaît au-dessus du tableau des articles sur le PDF. "
        "Le champ est vide pour les documents déjà créés.",
    ),
    "changes_en": (
        "Quotes, pro forma invoices, customer invoices, credit notes and delivery notes have "
        "an optional Title field above Remark with translation, grammar correction and rewriting.",
        "The title prints above the item table. Existing documents start with an empty title.",
    ),
}


def append_release(entry):
    if entry.version not in ("3.8.65", VERSION):
        raise ValueError("Unexpected web changelog version for 2026-12-30")
    entry.version = VERSION
    entry.title_fr = "Titre des documents et pièces jointes logistiques"
    entry.title_en = "Document titles and logistics attachments"
    for field, additions in ADDITIONS.items():
        lines = getattr(entry, field).splitlines()
        setattr(
            entry,
            field,
            "\n".join([*lines, *(line for line in additions if line not in lines)]),
        )


def record_release(apps, schema_editor):
    entries = apps.get_model("ws", "ChangelogEntry").objects.using(
        schema_editor.connection.alias
    )
    entry, _ = entries.get_or_create(
        date="2026-12-30", platform="web", defaults={"version": VERSION}
    )
    # The live entry is updated after both deployments are verified.
    if not entry.is_published:
        append_release(entry)
        entry.save(using=schema_editor.connection.alias)


class Migration(migrations.Migration):
    dependencies = [
        ("ws", "0032_logistics_attachment_limit_release"),
        ("devi", "0027_document_title"),
        ("facture_proforma", "0026_document_title"),
        ("facture_client", "0023_document_title"),
        ("facture_avoir", "0006_document_title"),
        ("bon_de_livraison", "0020_document_title"),
    ]
    operations = [migrations.RunPython(record_release, migrations.RunPython.noop)]
