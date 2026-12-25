"""Proposed step edits remain separate from the dossier until accepted."""

import json
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace

from django.core.files import File
from django.core.serializers.json import DjangoJSONEncoder
from django.db import transaction
from django.utils.datastructures import MultiValueDict
from rest_framework import serializers
from rest_framework.exceptions import ValidationError

from article.models import Article

from .documents import (
    DOCUMENT_GROUPS,
    document_label,
    document_uploads,
    dossier_documents,
    existing_document_count,
)
from .history import BUSINESS_FIELDS, business_snapshot
from .models import LogisticsChangeRequestFile, purchase_price_text
from .purchase import action_step
from .serializers import LogisticsSupplierProformaReviewSerializer, validate_logistics_document

FILE_FIELDS = {
    "proforma_fournisseur_file",
    "titre_importation_file",
    "documents_originaux_file",
    "justificatifs_file",
}
ACTIONS = {
    "dossier",
    "proforma",
    "titre",
    "progression",
    "corriger_paiement",
    "corriger_reception",
    "historical",
}
CONTROL_FIELDS = {"action", "etape", "correction_id"}


def _json(value):
    return json.loads(json.dumps(value, cls=DjangoJSONEncoder))


def state_for(order, data, *, include_schedule=False, include_line_ids=False):
    """Compare only submitted values so another step can progress while review is pending."""
    result = {}
    fields = {field.name: field for field in order._meta.fields}
    for key in data:
        if key in CONTROL_FIELDS:
            continue
        if key in fields:
            value = getattr(order, fields[key].attname)
            result[key] = value.name if hasattr(value, "name") else value
    if "marques" in data:
        result["marques"] = list(
            order.marques.order_by("pk").values_list("pk", flat=True)
        )
    if "lignes" in data:
        line_fields = ["article_id", "quantity", "prix_achat", "expected_emplacement_id", "conditionnement"]
        if include_line_ids:
            line_fields.append("id")
        result["lignes"] = list(order.lignes.order_by("pk").values(*line_fields))
        for line in result["lignes"]:
            line["prix_achat"] = purchase_price_text(line["prix_achat"])
            if not line["conditionnement"]:  # compatible with proposals predating packaging
                line.pop("conditionnement")
    if include_schedule:
        result["echeancier_paiement"] = list(
            order.echeances_paiement.select_for_update().order_by("pk").values(
                "id", "montant_prevu", "pourcentage", "devise", "methode_paiement", "declencheur", "date_echeance"
            )
        )
    if data.get("action") == "corriger_paiement":
        item = order.echeances_paiement.filter(pk=data.get("echeance_id")).first()
        if item:
            result["paiement"] = {
                "id": item.pk,
                "reference": item.reference_bancaire,
                "commentaire": item.commentaire,
                "montant": item.montant_paye,
                "devise": item.devise,
            }
    if data.get("action") == "corriger_reception":
        item = order.stock_receipts.filter(
            pk=data.get("reception_id"), company_id=order.company_id
        ).first()
        if item:
            result["reception"] = {
                "id": item.pk,
                "reference": item.reference,
                "note": item.note,
            }
    return _json(result)


def _line_commitments(order):
    """An approver must see a fresh proposal if accounting or receipts progressed."""
    return _json({
        "payments": list(order.echeances_paiement.order_by("pk").values_list(
            "pk", "demandee_le", "execution_enregistree_le", "paiement_valide_le", "montant_paye"
        )),
        "receipts": list(order.stock_receipts.order_by("pk").values_list("pk", "status")),
        "received_on": order.date_reelle,
    })


def display_values(order, data, *, original_line_ids=()):
    values = business_snapshot(
        order, include_lines="lignes" in data, original_line_ids=original_line_ids
    )
    if data.get("action") == "proforma" and ("montant_proforma_fournisseur" in data or "condition_achat" in data):
        triggers = {"advance": "Avance", "scheduled": "Paiement à échéance", "documentary": "Remise documentaire",
                    "shipment": "Après expédition", "receipt": "À la réception"}
        values["echeancier_paiement"] = "\n".join(
            f"{triggers.get(item.declencheur, 'Paiement')} "
            f"{item.pourcentage:.0f} % : {item.montant_prevu:.2f} {item.devise} · {item.methode_paiement}"
            for item in order.echeances_paiement.order_by("pk")
        )
    if not order.is_supplier_purchase:
        values.update(
            description=order.description or "",
            marques=", ".join(
                order.marques.order_by("pk").values_list("nom", flat=True)
            ),
            methode_paiement=order.methode_paiement or "",
            avance_pourcentage=str(order.avance_pourcentage or ""),
        )
    if data.get("action") == "corriger_paiement":
        item = order.echeances_paiement.filter(pk=data.get("echeance_id")).first()
        if item:
            values.update(
                reference_paiement=item.reference_bancaire,
                commentaire_paiement=item.commentaire,
            )
    if data.get("action") == "corriger_reception":
        item = order.stock_receipts.filter(
            pk=data.get("reception_id"), company_id=order.company_id
        ).first()
        if item:
            values.update(reference=item.reference, note=item.note)
    return values


def prepare_proposal(order, item, request, apply_action):
    """Run the real update in a rolled-back savepoint, then retain its proposed differences."""
    raw = request.data.get("modifications")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (TypeError, ValueError):
            raise ValidationError({"modifications": "La proposition est illisible."})
    data = serializers.JSONField().run_validation(raw)
    if not isinstance(data, dict) or data.get("action") not in ACTIONS:
        raise ValidationError(
            {"modifications": "Renseignez les modifications de l’étape."}
        )
    if set(data) & {"correction_id", "modifications", "demande_id"}:
        raise ValidationError(
            {
                "modifications": "La proposition contient des informations non autorisées."
            }
        )
    data["etape"] = item.etape
    groups = document_uploads(order, request.FILES, data["action"], item.etape)
    current_documents = dossier_documents(order) if groups else []
    selected = (
        item.etape
        if data["action"] == "historical" and not order.is_supplier_purchase
        else action_step(order, data)
    )
    if selected != item.etape:
        raise ValidationError(
            {"etape": "La proposition doit concerner uniquement l’étape sélectionnée."}
        )
    files = {
        field: file for field, file in request.FILES.items() if field not in DOCUMENT_GROUPS
    }
    if set(files) - FILE_FIELDS:
        raise ValidationError(
            {"fichiers": "Ce document ne peut pas être joint à cette correction."}
        )
    for uploaded in files.values():
        validate_logistics_document(uploaded)
    initial_data = {**data, **{field: None for field in files}}
    if data["action"] == "proforma":
        initial_data.setdefault("proforma_fournisseur_file", None)
    amount_field = "montant_proforma_fournisseur"
    includes_schedule = (
        data["action"] == "proforma" and order.is_proforma_step_complete
        and data.get("condition_achat", order.condition_achat) != order.condition_achat
    )
    if data["action"] == "proforma" and order.is_proforma_step_complete and amount_field in data:
        try:
            field = LogisticsSupplierProformaReviewSerializer().fields[amount_field]
            proposed_total = field.run_validation(data[amount_field])
        except ValidationError as exc:
            raise ValidationError({amount_field: exc.detail}) from exc
        includes_schedule = includes_schedule or proposed_total != order.montant_proforma_fournisseur
    lines = data.get("lignes")
    include_line_ids = "lignes_retirees" in data or (
        isinstance(lines, list) and any(isinstance(line, dict) and "id" in line for line in lines)
    )
    item.original_data = state_for(
        order, initial_data, include_schedule=includes_schedule, include_line_ids=include_line_ids,
    )
    before = display_values(order, data)
    original_paths = {field: getattr(order, field).name for field in files}
    # Stream a copy during preview; storage must not move the temporary upload.
    preview_files = {
        field: File(uploaded.file, name=uploaded.name)
        for field, uploaded in files.items()
    }
    preview = SimpleNamespace(
        user=request.user,
        data={**data, **preview_files},
        FILES=MultiValueDict({field: [file] for field, file in preview_files.items()}),
        method="POST",
    )
    preview_order = order
    try:
        with transaction.atomic():
            preview_order = apply_action(order, preview, item)
            original_ids = []
            if data["action"] == "proforma" and order.is_supplier_purchase and "lignes_retirees" in data and isinstance(lines, list):
                if order.is_proforma_step_complete:
                    original_ids = [line["id"] for line in item.original_data["lignes"]]
                default_locations = _new_article_locations(order, lines)
                if default_locations:
                    item.original_data["emplacements_articles_ajoutes"] = default_locations
            after = display_values(preview_order, data, original_line_ids=original_ids)
            if original_ids:
                added = sum("id" not in line for line in lines)
                before["lignes"] += "\nNouvelle ligne" * added
            for field in files:
                if getattr(preview_order, field).name == original_paths[field]:
                    raise ValidationError(
                        {
                            field: "Ce document ne peut pas être modifié dans cette étape."
                        }
                    )
            labels = {
                **BUSINESS_FIELDS,
                "lignes": "Articles de la proforma fournisseur",
                "echeancier_paiement": "Échéancier de paiement",
                "reference_paiement": "Référence du paiement",
                "commentaire_paiement": "Commentaire du paiement",
                "reference": "Référence de réception",
                "note": "Remarque de réception",
                "description": "Remarque du dossier",
                "marques": "Marques",
                "marque": "Marque",
                "methode_paiement": "Méthode de paiement",
                "avance_pourcentage": "Avance (%)",
            }
            item.changes = [
                {
                    "field": field,
                    "label": labels.get(field, field),
                    "before": before[field],
                    "after": files[field].name if field in files else new_value,
                }
                for field, new_value in after.items()
                if before.get(field) != new_value or field in files
            ]
            staged_files = dict(files)
            for field, uploads in groups.items():
                offset = existing_document_count(current_documents, field, item.etape)
                for index, file in enumerate(uploads):
                    key = f"{field}_{index}"
                    staged_files[key] = file
                    item.changes.append({
                        "field": key,
                        "label": document_label(field, offset + index + 1),
                        "before": "",
                        "after": file.name,
                    })
            if not item.changes:
                raise ValidationError(
                    {
                        "modifications": "Modifiez au moins un champ avant d’envoyer la proposition."
                    }
                )
            transaction.set_rollback(True)
    finally:
        # File storage is not transactional. Remove only files generated by this preview.
        for field, original in original_paths.items():
            candidate = getattr(preview_order, field)
            if candidate.name and candidate.name != original:
                candidate.storage.delete(candidate.name)
        order.refresh_from_db()
        order._prefetched_objects_cache = {}
        item.refresh_from_db(fields=["statut", "applied_at"])
        for uploaded in files.values():
            uploaded.seek(0)
    if data["action"] == "proforma" and any(change["field"] == "lignes" for change in item.changes):
        item.original_data["engagements_lignes"] = _line_commitments(order)
    item.proposed_data = _json(data)
    item.save(update_fields=["proposed_data", "original_data", "changes"])
    stored = []
    try:
        for field, uploaded in staged_files.items():
            document = LogisticsChangeRequestFile.objects.create(
                request=item,
                field=field,
                original_name=Path(uploaded.name).name,
                file=uploaded,
            )
            stored.append(document)
    except Exception:
        for document in stored:
            document.file.delete(save=False)
        raise


def _new_article_locations(order, lines):
    article_id = serializers.IntegerField(min_value=1)
    added = [
        (article_id.run_validation(line["article"]), line.get("expected_emplacement"))
        for line in lines if "id" not in line
    ]
    defaults = {pk for pk, location in added if not location}
    if not defaults:
        return []
    # Lock all added articles in the same order as line creation, including
    # those with explicit locations, before checking mutable catalog defaults.
    catalog = Article.objects.select_for_update().filter(
        company_id=order.company_id, pk__in=[pk for pk, _ in added]
    ).order_by("pk").values("pk", "emplacement_id")
    return [article for article in catalog if article["pk"] in defaults]


def apply_proposal(order, item, request, apply_action):
    data = dict(item.proposed_data)
    documents = list(item.files.order_by("pk"))
    current_data = {**data, **{document.field: None for document in documents}}
    if "proforma_fournisseur_file" in item.original_data:
        current_data.setdefault("proforma_fournisseur_file", None)
    current = state_for(
        order,
        current_data,
        include_schedule="echeancier_paiement" in item.original_data,
        include_line_ids=any("id" in line for line in item.original_data.get("lignes", [])),
    )
    if "emplacements_articles_ajoutes" in item.original_data:
        current["emplacements_articles_ajoutes"] = _new_article_locations(order, data["lignes"])
    if "engagements_lignes" in item.original_data:
        current["engagements_lignes"] = _line_commitments(order)
        if current["engagements_lignes"] != item.original_data["engagements_lignes"]:
            raise ValidationError({
                "lignes": "Un paiement ou une réception a changé depuis la proposition. Refusez-la et demandez une nouvelle proposition."
            })
    if current != item.original_data:
        raise ValidationError(
            {
                "modifications": "Des valeurs ont changé depuis cette proposition. Refusez-la et demandez une nouvelle proposition."
            }
        )
    with ExitStack() as stack:
        files = MultiValueDict()
        for document in documents:
            opened = stack.enter_context(document.file.open("rb"))
            uploaded = File(opened.file, name=document.original_name)
            group, _, index = document.field.rpartition("_")
            if group in DOCUMENT_GROUPS and index.isdigit():
                files.appendlist(group, uploaded)
            else:
                files.setlist(document.field, [uploaded])
        proposal = SimpleNamespace(
            user=request.user, data={**data, **files.dict()}, FILES=files, method="POST"
        )
        apply_action(order, proposal, item)
