"""Append to the single web entry for today, keeping the live release until rollout."""

from django.db import migrations

VERSION = "3.8.64"
ADDITIONS = {
    "changes_fr": (
        "Dans « Préparation fournisseur », renseignez la date réelle de début de production. "
        "La date de confirmation dans l’application reste visible séparément.",
        "Utilisez « Proposer une modification » pour corriger la date de début de production. "
        "Les dates d’expédition prévue et réelle ne peuvent pas précéder le début de production.",
    ),
    "changes_en": (
        "In supplier preparation, enter the actual production start date. "
        "The time when confirmation was recorded remains visible separately.",
        "Use Propose a change to correct the production start date. Neither the planned nor the actual shipment "
        "can precede the start of production.",
    ),
}


def append_release(entry):
    if entry.version not in ("3.8.63", VERSION):
        raise ValueError("Unexpected web changelog version for 2026-12-26")
    entry.version = VERSION
    entry.title_fr = "Dates de production et paiements documentaires"
    entry.title_en = "Production dates, documentary collections and letters of credit"
    for field, lines in ADDITIONS.items():
        previous = getattr(entry, field).splitlines()
        setattr(
            entry,
            field,
            "\n".join([*previous, *(line for line in lines if line not in previous)]),
        )


def record_release(apps, schema_editor):
    entry = (
        apps.get_model("ws", "ChangelogEntry")
        .objects.using(schema_editor.connection.alias)
        .get(date="2026-12-26", platform="web")
    )
    # For a published same-day entry the release process runs append_release
    # atomically with the version update after the new frontend is healthy.
    if not entry.is_published:
        append_release(entry)
        entry.save(using=schema_editor.connection.alias)


class Migration(migrations.Migration):
    dependencies = [
        ("ws", "0030_documentary_credit_release"),
        ("logistique", "0035_supplier_production_start"),
    ]
    operations = [migrations.RunPython(record_release, migrations.RunPython.noop)]
