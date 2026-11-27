"""Collect step-labelled attachments, including earlier uploads on closed dossiers."""

from pathlib import Path

from rest_framework.exceptions import ValidationError

from .models import LogisticsOriginalDocument

ORIGINAL_DOCUMENT_FILES = "documents_originaux_files"
ORIGINAL_DOCUMENT_LABEL = "Documents originaux"

FIELDS = {
    "proforma_fournisseur_file": ("proforma", "Proforma fournisseur"),
    "titre_importation_file": ("titre", "Titre d’importation"),
    "documents_originaux_file": ("expedition", "Expédition et documents"),
    "justificatifs_file": ("couts", "Clôture et coût réel"),
    "bon_reception_file": ("reception", "Réception des marchandises"),
}


def original_document_label(number):
    return f"Document original {number}"


def validate_original_document_step(order, action, step):
    if order.is_supplier_purchase:
        allowed = action == "progression" and step in LogisticsOriginalDocument.Etape.values
    else:
        allowed = action == "historical" and step == LogisticsOriginalDocument.Etape.EXPEDITION
    if not allowed:
        raise ValidationError(
            {
                ORIGINAL_DOCUMENT_FILES: (
                    "Joignez ces documents à l’étape Expédition ou Transit et douane."
                )
            }
        )


def dossier_documents(order, request=None):
    documents = []
    seen = set()
    original_counts = {}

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
        if field in {"documents_originaux_file", ORIGINAL_DOCUMENT_FILES}:
            number = original_counts.get(step, 0) + 1
            original_counts[step] = number
            document["libelle"] = original_document_label(number)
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
