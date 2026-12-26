"""Collect step-labelled attachments, including earlier uploads on closed dossiers."""

from pathlib import Path

from rest_framework.exceptions import ValidationError

from .historical import EDIT_FIELDS
from .models import LogisticsOriginalDocument, LogisticsSupportingDocument

ORIGINAL_DOCUMENT_FILES = "documents_originaux_files"
SUPPORTING_DOCUMENT_FILES = "justificatifs_files"
# Singular fields belong to older dossiers. New uploads are append-only per step.
DOCUMENT_GROUPS = {
    ORIGINAL_DOCUMENT_FILES: (LogisticsOriginalDocument, "Document original"),
    SUPPORTING_DOCUMENT_FILES: (LogisticsSupportingDocument, "Justificatif"),
}

FIELDS = {
    "proforma_fournisseur_file": ("proforma", "Proforma fournisseur"),
    "titre_importation_file": ("titre", "Titre d’importation"),
    "documents_originaux_file": ("expedition", "Expédition et documents"),
    "justificatifs_file": ("couts", "Clôture et coût réel"),
    "bon_reception_file": ("reception", "Réception des marchandises"),
}


def document_label(field, number):
    return f"{DOCUMENT_GROUPS[field][1]}_{number}"


def document_uploads(order, files, action, step):
    from .serializers import validate_logistics_document

    groups = {}
    for field, (model, _) in DOCUMENT_GROUPS.items():
        uploads = files.getlist(field)
        if not uploads:
            continue
        if order.is_supplier_purchase:
            allowed = (
                action == "progression" and step in model.Etape.values and step != "dossier"
            )
        else:
            allowed = action == "historical" and field.removesuffix("s") in EDIT_FIELDS.get(step, set())
        if not allowed:
            raise ValidationError({field: "Ce document ne peut pas être joint à cette étape."})
        for upload in uploads:
            validate_logistics_document(upload)
        groups[field] = uploads
    return groups


def append_documents(order, groups, *, step, user, rollback_uploads):
    for field, uploads in groups.items():
        model, _ = DOCUMENT_GROUPS[field]
        for upload in uploads:
            document = model(commande=order, etape=step)
            document.file.save(upload.name, upload, save=False)
            rollback_uploads.callback(document.file.delete, save=False)
            document.save()
            order.add_event(
                user=user,
                action="Documents originaux" if field == ORIGINAL_DOCUMENT_FILES else "Justificatif joint",
                new_value=Path(document.file.name).name,
            )
        related = field.removesuffix("_files")
        getattr(order, "_prefetched_objects_cache", {}).pop(related, None)
    if groups:
        getattr(order, "_prefetched_objects_cache", {}).pop("events", None)


def existing_document_count(documents, field, step):
    return sum(
        1
        for doc in documents
        if doc["champ"] in (field, field.removesuffix("s"))
        and (
            doc["etape"] == step
            or (step == "transit" and doc["champ"] == "documents_originaux_file")
        )
    )


def dossier_documents(order, request=None):
    documents = []
    seen = set()
    counts = {}

    def add(field, name, step, label):
        if not name or (field, name) in seen:
            return
        seen.add((field, name))
        storage = order._meta.get_field("titre_importation_file").storage
        url = storage.url(name)
        document = {
            "champ": field,
            "etape": step,
            "etape_label": label,
            "nom": Path(name).name,
            "url": request.build_absolute_uri(url) if request else url,
        }
        group = field if field in DOCUMENT_GROUPS else f"{field}s"
        if group in DOCUMENT_GROUPS:
            key = (step, group)
            counts[key] = counts.get(key, 0) + 1
            document["libelle"] = document_label(group, counts[key])
            # The legacy original is also displayed first on the Transit form.
            if field == "documents_originaux_file":
                counts["transit", group] = counts[key]
        documents.append(document)

    if order.statut == "Clôture":
        for row in order.history.order_by("history_date", "history_id").values(
            *FIELDS, "statut"
        ):
            for field, (step, label) in FIELDS.items():
                if field == "justificatifs_file" and row["statut"] in {
                    "Transit",
                    "Dédouanement",
                }:
                    step, label = "transit", "Transit et dédouanement"
                elif field == "justificatifs_file" and row["statut"] == "Expédition":
                    step, label = "expedition", "Expédition et documents"
                add(field, row[field], step, label)
    for field, (step, label) in FIELDS.items():
        name = getattr(order, field).name
        if field == "justificatifs_file" and name:
            first_status = (
                order.history.filter(justificatifs_file=name)
                .order_by("history_date", "history_id")
                .values_list("statut", flat=True)
                .first()
            )
            if first_status in {"Transit", "Dédouanement"}:
                step, label = "transit", "Transit et dédouanement"
            elif first_status == "Expédition":
                step, label = "expedition", "Expédition et documents"
        add(field, name, step, label)
    for document in order.documents_originaux.all():
        add(
            ORIGINAL_DOCUMENT_FILES,
            document.file.name,
            document.etape,
            document.get_etape_display(),
        )
    for document in order.justificatifs.all():
        add(
            SUPPORTING_DOCUMENT_FILES,
            document.file.name,
            document.etape,
            document.get_etape_display(),
        )
    credit = getattr(order, "credit_documentaire", None)
    if credit and credit.accuse_ouverture_file:
        add(
            "accuse_ouverture_file",
            credit.accuse_ouverture_file.name,
            "credit_documentaire",
            "Crédit documentaire · Accusé d’ouverture",
        )
    for item in order.echeances_paiement.all():
        step, label = (
            ("paiement", "Avance et comptabilité")
            if item.declencheur == "advance"
            else ("solde", "Paiement et comptabilité")
        )
        add("justificatif_file", item.justificatif_file.name, step, label)
    for note in order.process_notes.all():
        add("fichier", note.fichier.name, "remarque", f"Remarque - {note.statut}")
    return documents
