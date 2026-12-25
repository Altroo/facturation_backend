"""Supplier dossier operations shared by saves and approved corrections."""

import json
from collections import Counter
from copy import copy
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, cast

from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone
from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied, ValidationError

from article.models import Article
from company.models import Company
from parameter.models import Marque
from stock.models import StockReceipt, StockReceiptLine
from stock.serializers import StockReceiptSerializer
from stock.services import activate_incoming, validate_receipt

from .compatibility import can_adopt_supplier_workflow, json_snapshot
from .corrections import consume_approval
from .documents import append_documents, document_uploads
from .historical_services import apply_historical_correction
from .history import business_snapshot, record_business_changes
from .models import (
    LogisticsOrder,
    LogisticsOrderLine,
    LogisticsProcessNote,
)
from .purchase import (
    CONDITIONS,
    action_step,
    create_purchase_schedule,
    payment_blocker,
    preparation_blocker,
    revise_purchase_condition,
    update_unsubmitted_purchase_total,
    validate_purchase_transition,
)
from .purchase_serializers import (
    PurchaseDossierSerializer,
    PurchasePaymentRequestSerializer,
    PurchaseProformaSerializer,
    PurchaseProgressSerializer,
)
from .selectors import get_order
from .serializers import (
    LOGISTICS_IMPORT_TITLE_FIELDS,
    LogisticsOrderUpdateSerializer,
    validate_logistics_document,
)
from .services import (
    assign_payment_task,
    clear_payment_installment_cache,
    get_locked_installment,
    send_payment_request_email,
)
from .suppliers import ensure_supplier
from .tasks import queue_purchase_creator_email
from .utils import get_next_numero_logistique


def create_purchase_dossier(company_id, user, data):
    serializer = PurchaseDossierSerializer(
        data=data, context={"company_id": company_id, "create": True}
    )
    serializer.is_valid(raise_exception=True)
    values = serializer.validated_data.copy()
    supplier = values.pop("fournisseur_record", None)
    brand_id = values.pop("marque", None)
    responsible_id = values.pop("responsable", None) or user.pk
    brand: Marque | None = (
        Marque.objects.filter(pk=brand_id, company_id=company_id).first()
        if brand_id
        else None
    )
    if "fournisseur_email" not in values and brand is not None:
        values["fournisseur_email"] = brand.email
    with transaction.atomic():
        # Number allocation also locks the company when no dossier exists yet.
        Company.objects.select_for_update().get(pk=company_id)
        supplier = supplier or ensure_supplier(
            company_id, values["fournisseur"], values.get("fournisseur_email", "")
        )
        if brand:
            supplier.marques.add(brand)
        order = LogisticsOrder.objects.create(
            company_id=company_id,
            fournisseur_record=supplier,
            numero_commande=get_next_numero_logistique(company_id),
            workflow_version=2,
            responsable_id=responsible_id,
            marque=brand,
            created_by_user=user,
            statut_commande_lancement="Terminée",
            statut="Proforma",
            statut_global="En attente externe",
            **values,
        )
        order.add_event(
            user=user,
            action="Création du dossier fournisseur",
            new_value=order.numero_commande,
        )
    return [order]


def _resolve_packages(order, lines, *, validated):
    """Validate package snapshots under the same lock used to save the lines."""
    ids = {row["article"] for row in lines}
    articles = Article.objects.filter(company_id=order.company_id).select_for_update().order_by("pk").in_bulk(ids)
    if articles.keys() != ids:
        raise ValidationError({"lignes": "Un article a changé ou a été supprimé. Rechargez le dossier."})
    saved = {
        pk: (article_id, option)
        for pk, article_id, option in order.lignes.values_list("pk", "article_id", "conditionnement")
    }
    for index, row in enumerate(lines, 1):
        article = articles[row["article"]]
        options = article.conditionnements
        selected = row.get("conditionnement")
        size = row.pop("quantite_par_colis", None)
        previous = saved.get(row.get("id"))
        if selected:
            if selected not in options and previous != (article.pk, selected):
                raise ValidationError({"lignes": f"Ligne {index} : conditionnement indisponible pour cet article."})
        elif size:
            # Suppliers may use different packs for a single reference. Keep
            # the imported size on this line without editing the catalogue.
            selected = next(
                (item for item in options if item["quantite"] == size),
                {"nom": "Colis", "quantite": size},
            )
        elif previous and previous[0] == article.pk:
            selected = previous[1]
        elif not validated and options:
            selected = options[0]
        if selected:
            row["conditionnement"] = selected
    return articles


def _create_purchase_lines(order, lines, *, articles=None):
    created = []
    if articles is None:
        articles = _resolve_packages(order, lines, validated=False)
    for line in lines:
        article = articles[line["article"]]
        new_line = LogisticsOrderLine.objects.create(
            commande=order,
            article=article,
            article_reference=article.reference,
            designation=article.designation,
            marque_name=str(article.marque) if article.marque_id else "",
            quantity=line["quantity"],
            conditionnement=line.get("conditionnement"),
            prix_achat=line["prix_achat"],
            devise_prix_achat=order.devise,
            expected_emplacement_id=line.get("expected_emplacement")
            or article.emplacement_id,
        )
        created.append(new_line)
    return created


def _apply_validated_proforma_lines(order, lines, removed_ids):
    existing = {line.pk: line for line in order.lignes.select_for_update().order_by("pk")}
    identifiers = [line.get("id") for line in lines]
    articles = _resolve_packages(order, lines, validated=True)
    if removed_ids is None and all(pk is None for pk in identifiers):
        if any("conditionnement" in row for row in lines):
            raise ValidationError({"lignes": "Rechargez le dossier pour modifier les conditionnements."})
        # Older clients resubmit every validated line without an ID. Accept a
        # round-trip, including repeated articles and changes in display order.
        saved = Counter(
            (line.article_id, line.quantity, line.prix_achat, line.expected_emplacement_id)
            for line in existing.values()
        )
        located = Counter(
            (line["article"], line["quantity"], line["prix_achat"], line["expected_emplacement"])
            for line in lines if "expected_emplacement" in line
        )
        unlocated = Counter(
            (line["article"], line["quantity"], line["prix_achat"])
            for line in lines if "expected_emplacement" not in line
        )
        remaining = Counter()
        for key, count in (saved - located).items():
            remaining[key[:3]] += count
        if not located - saved and remaining == unlocated:
            return
        raise ValidationError(
            {"lignes": "Rechargez le dossier pour corriger les quantités ou les prix des articles."}
        )

    retained = [pk for pk in identifiers if pk is not None]
    removed = set(removed_ids or ())
    additions = [data for data in lines if "id" not in data]
    if (
        len(set(retained)) != len(retained)
        or len(removed) != len(removed_ids or ())
        or set(retained) & removed
        or (set(retained) | removed) != existing.keys()
        or (additions and removed_ids is None)
    ):
        raise ValidationError(
            {"lignes": "La liste des articles a changé ou contient une ligne inconnue. Rechargez le dossier avant de proposer la correction."}
        )

    changes = []
    for data in lines:
        if "id" not in data:
            continue
        line = existing[data["id"]]
        if (
            data["article"] != line.article_id
            or data.get("expected_emplacement", line.expected_emplacement_id) != line.expected_emplacement_id
        ):
            raise ValidationError(
                {"lignes": "Corrigez les quantités ou les prix sans remplacer les articles ni leurs emplacements."}
            )
        if (
            (line.quantity, line.prix_achat) != (data["quantity"], data["prix_achat"])
            or data.get("conditionnement", line.conditionnement) != line.conditionnement
        ):
            changes.append((line, data))
    if not (changes or additions or removed):
        return

    purchase_cost = sum(
        (data["quantity"] * data["prix_achat"]).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
        for data in lines
    )
    total_cost = (
        order.cout_total - order.cout_achat + purchase_cost
        if order.devise_proforma_fournisseur == "MAD" else order.cout_total
    )
    if max(purchase_cost, total_cost) > Decimal("9999999999.99"):
        raise ValidationError(
            {"lignes": "Le coût des articles dépasse le montant maximal autorisé."}
        )
    if removed:
        # A receipt is a historical stock record. Keep its line accessible
        # through the receipt, but exclude it from the revised purchase.
        to_remove = order.lignes.filter(pk__in=removed)
        to_remove.filter(receipt_lines__isnull=False).update(removed_from_proforma=True)
        to_remove.filter(receipt_lines__isnull=True).delete()
    new_lines = _create_purchase_lines(order, additions, articles=articles)
    for line, data in changes:
        line.quantity = data["quantity"]
        line.prix_achat = data["prix_achat"]
        line.conditionnement = data.get("conditionnement", line.conditionnement)
        line.save(update_fields=["quantity", "prix_achat", "total_achat", "conditionnement"])

    _sync_receipt_after_line_edit(order)
    if new_lines:
        activate_incoming(order, lines=new_lines)


def _sync_receipt_after_line_edit(order):
    """Re-evaluate what is still expected without changing posted receipts."""
    if not order.company.stock_management_enabled:
        return
    pending = order.lignes.filter(
        article__type_article__iexact="produit", received_quantity__lt=F("quantity")
    ).exists()
    if pending:
        if order.statut == "Livraison client":
            raise ValidationError({
                "lignes": "La livraison client est confirmée. La correction ne peut pas créer de nouvelles quantités à recevoir."
            })
        if order.statut == "Réception locale":
            order.statut = "Dédouanement"
            order.date_reelle = None
    elif not order.date_reelle:
        last_receipt = (
            order.stock_receipts.filter(status=StockReceipt.STATUS_VALIDATED)
            .order_by("-date_validated").values_list("date_validated", flat=True).first()
        )
        if last_receipt:
            order.date_reelle = timezone.localdate(last_receipt)
            order.statut = "Réception locale"


def apply_purchase_action(order, request, approval, *, rollback_uploads):
    """Apply the same validated business operation for direct saves and accepted proposals."""
    pk = order.pk
    action = request.data.get("action")
    step = (
        action_step(order, request.data)
        if order.is_supplier_purchase
        else getattr(approval, "etape", None)
    )
    uploads = document_uploads(order, request.FILES, action, step)
    if not order.is_supplier_purchase:
        order = apply_historical_correction(order, request, approval)
        append_documents(order, uploads, step=step, user=request.user, rollback_uploads=rollback_uploads)
        return order
    if (
        order.statut == "Clôture"
        and request.data.get("action") != "relancer_notification"
    ):
        raise ValidationError({"dossier": "Ce dossier est clôturé."})
    if set(request.data) == {"action"} and action in {
        "dossier",
        "titre",
        "progression",
    }:
        return order
    decision = ""
    before = (
        business_snapshot(order, include_lines=action == "proforma")
        if action in {"dossier", "proforma", "titre", "progression"}
        else None
    )
    if action == "dossier":
        serializer = PurchaseDossierSerializer(
            data=request.data, context={"company_id": order.company_id, "order": order}
        )
        serializer.is_valid(raise_exception=True)
        values = serializer.validated_data.copy()
        supplier = values.pop("fournisseur_record", None)
        old_name = order.fournisseur
        for field, value in values.items():
            setattr(
                order,
                {"responsable": "responsable_id", "marque": "marque_id"}.get(
                    field, field
                ),
                value,
            )
        if supplier:
            order.fournisseur_record = supplier
        elif order.fournisseur != old_name or not order.fournisseur_record_id:
            order.fournisseur_record = ensure_supplier(
                order.company_id, order.fournisseur, order.fournisseur_email
            )
            if order.marque_id:
                order.fournisseur_record.marques.add(order.marque_id)
        order.save()
    elif action == "proforma":
        already_validated = order.is_proforma_step_complete
        if already_validated and not approval:
            raise ValidationError(
                {"proforma": "La proforma fournisseur est déjà validée."}
            )
        if (
            order.legacy_source_snapshot
            and order.lignes.filter(
                Q(proforma__isnull=False)
                | Q(source_line__isnull=False)
                | Q(client__isnull=False)
            ).exists()
            and "lignes" not in request.data
        ):
            raise ValidationError(
                {
                    "lignes": (
                        "Renseignez les quantités et prix de la proforma fournisseur. Les "
                        "anciennes lignes client ne sont pas des achats confirmés."
                    )
                }
            )
        data = copy(request.data)
        data["action"] = request.data.get("decision", "validate")
        serializer = PurchaseProformaSerializer(data=data, context={"order": order})
        serializer.is_valid(raise_exception=True)
        values = serializer.validated_data.copy()
        decision = cast(str, values.pop("action"))
        lines: list[dict[str, Any]] | None = values.pop("lignes", None)
        removed_ids = values.pop("lignes_retirees", None)
        if removed_ids and lines is None:
            raise ValidationError({"lignes": "Renseignez les articles de la proforma corrigée."})
        if approval and already_validated:
            if decision != "validate":
                raise ValidationError(
                    {
                        "decision": "Une correction doit conserver la validation de la proforma."
                    }
                )
            if values.get("devise_proforma_fournisseur", order.devise_proforma_fournisseur) != order.devise_proforma_fournisseur:
                raise ValidationError({"proforma": "La devise reste liée à l’échéancier validé."})
            if lines is not None:
                _apply_validated_proforma_lines(order, lines, removed_ids)
                lines = None
            total = values.get(
                "montant_proforma_fournisseur", order.montant_proforma_fournisseur
            )
            if values["condition_achat"] != order.condition_achat:
                revise_purchase_condition(order, values["condition_achat"], total)
            elif total != order.montant_proforma_fournisseur:
                update_unsubmitted_purchase_total(order, total)
        for field, value in values.items():
            setattr(order, field, value)
        order.devise = order.devise_proforma_fournisseur
        _, advance, method, _ = CONDITIONS[order.condition_achat]
        order.avance_pourcentage = advance
        order.methode_paiement = method
        if lines is not None:
            if StockReceiptLine.objects.filter(logistics_line__commande=order).exists():
                raise ValidationError(
                    {
                        "lignes": "Des réceptions utilisent déjà ces lignes. Elles ne peuvent plus être remplacées."
                    }
                )
            articles = _resolve_packages(order, lines, validated=False)
            order.lignes.all().delete()
            _create_purchase_lines(order, lines, articles=articles)
        getattr(order, "_prefetched_objects_cache", {}).pop("lignes", None)
        order.statut_proforma_conformite = {
            "control": "En contrôle",
            "request_correction": "Correction demandée",
            "validate": "Validée",
            "reject": "Refusée",
        }[decision]
        order.proforma_controlee_le = timezone.now()
        order.proforma_controlee_par = request.user
        if decision == "validate":
            order.proforma_validee_le = timezone.now()
            order.proforma_validee_par = request.user
            if not already_validated:
                create_purchase_schedule(order)
                activate_incoming(order)
            getattr(order, "_prefetched_objects_cache", {}).pop("echeances_paiement", None)
        order.save()
    elif action == "titre":
        allowed = LOGISTICS_IMPORT_TITLE_FIELDS - {
            "date_validation_titre_importation",
            "statut_titre_importation",
            "methode_paiement",
            "avance_pourcentage",
        }
        values = {key: value for key, value in request.data.items() if key in allowed}
        serializer = LogisticsOrderUpdateSerializer(
            order,
            data=values,
            partial=True,
            context={"approved_correction": bool(approval)},
        )
        serializer.is_valid(raise_exception=True)
        if approval and (
            serializer.validated_data.get(
                "montant_titre_importation", order.montant_titre_importation
            )
            != order.payment_total
            or serializer.validated_data.get(
                "devise_titre_importation", order.devise_titre_importation
            )
            != order.devise_proforma_fournisseur
        ):
            raise ValidationError(
                {
                    "titre": "Le montant et la devise doivent correspondre à la proforma validée."
                }
            )
        serializer.save()
    elif action == "progression":
        serializer = PurchaseProgressSerializer(
            data=request.data,
            context={"order": order, "approved_correction": bool(approval)},
        )
        serializer.is_valid(raise_exception=True)
        values = serializer.validated_data.copy()
        remark = values.pop("remarque", "").strip()
        confirm = values.pop("confirmer_production", False)
        target = values.pop(
            "statut",
            (
                "Expédition"
                if values.get("date_expedition_reelle")
                and not order.date_expedition_reelle
                else order.statut
            ),
        )
        for field, value in values.items():
            setattr(order, field, value)
        if confirm:
            reason = preparation_blocker(order)
            if reason:
                raise ValidationError({"production": reason})
            order.production_confirmee_le = (
                order.production_confirmee_le or timezone.now()
            )
            target = "Production"
        validate_purchase_transition(order, order.statut if approval else target)
        if not approval:
            order.statut = target
        order.save()
        append_documents(order, uploads, step=step, user=request.user, rollback_uploads=rollback_uploads)
        if remark:
            note = LogisticsProcessNote.objects.create(
                commande=order,
                user=request.user,
                statut=order.statut,
                remarque=(
                    f"Retard d’expédition ({order.date_expedition_prevue}) : " + remark
                    if order.date_expedition_prevue
                    and (order.date_expedition_reelle or timezone.localdate())
                    > order.date_expedition_prevue
                    else remark
                ),
            )
            order.add_event(
                user=request.user,
                action=(
                    "Explication du retard d’expédition"
                    if note.remarque.startswith("Retard d’expédition (")
                    else "Remarque ajoutée au dossier"
                ),
                note=note.remarque,
            )
    elif action == "reception":
        receipt_file = request.FILES.get("bon_reception_file")
        if receipt_file:
            validate_logistics_document(receipt_file)
        validate_purchase_transition(order, "Expédition", enforce_sequence=False)
        data = {
            "logistics_order": order.pk,
            "reference": request.data.get("reference", ""),
            "note": request.data.get("note", ""),
            "lines": request.data.get("lines", []),
        }
        if isinstance(data["lines"], str):
            try:
                data["lines"] = json.loads(data["lines"])
            except (ValueError, TypeError):
                raise ValidationError(
                    {"lines": "Les lignes de réception sont invalides."}
                )
        serializer = StockReceiptSerializer(data=data, context={"request": request})
        serializer.is_valid(raise_exception=True)
        receipt = serializer.save()
        validate_receipt(receipt, request.user)
        if receipt_file:
            order.bon_reception_file = receipt_file
            order.save(update_fields=["bon_reception_file", "date_updated"])
        details = [
            f"Référence : {receipt.reference or f'Réception #{receipt.pk}'}",
            "Quantités reçues :",
        ]
        for line in receipt.lines.select_related(
            "article", "emplacement", "logistics_line"
        ).order_by("id"):
            details.append(
                f"- {line.article.reference} : {line.quantity} ; emplacement {line.emplacement} ; "
                f"total reçu {line.logistics_line.received_quantity} / {line.logistics_line.quantity}"
            )
        if receipt.note:
            details.append(f"Note de réception :\n{receipt.note}")
        order.add_event(
            user=request.user,
            action="Réception de marchandises",
            new_value=(receipt.reference or f"Réception #{receipt.pk}")[:255],
            note="\n".join(details),
        )
        order.refresh_from_db()
    elif action == "corriger_paiement":
        if not approval:
            raise PermissionDenied(
                "Une correction de paiement nécessite une autorisation."
            )
        if set(request.data) - {
            "action",
            "etape",
            "correction_id",
            "echeance_id",
            "reference_paiement",
            "commentaire_paiement",
        }:
            raise ValidationError(
                {
                    "paiement": "Seuls la référence et le commentaire peuvent être corrigés."
                }
            )
        identifier = serializers.IntegerField(min_value=1).run_validation(
            request.data.get("echeance_id")
        )
        item = (
            order.echeances_paiement.select_for_update()
            .filter(pk=identifier, paiement_valide_le__isnull=False)
            .first()
        )
        if (
            not item
            or ("paiement" if item.declencheur == "advance" else "solde")
            != approval.etape
        ):
            raise ValidationError(
                {"echeance_id": "Paiement validé introuvable pour cette étape."}
            )
        reference = serializers.CharField(
            max_length=120, allow_blank=True
        ).run_validation(request.data.get("reference_paiement", ""))
        comment = serializers.CharField(
            max_length=4000, allow_blank=True
        ).run_validation(request.data.get("commentaire_paiement", ""))
        order.add_event(
            user=request.user,
            action="Correction de la référence du paiement",
            old_value=item.reference_bancaire,
            new_value=reference,
            note=comment,
        )
        item.reference_bancaire = reference
        item.commentaire = comment
        item.save(update_fields=["reference_bancaire", "commentaire", "date_updated"])
    elif action == "corriger_reception":
        if not approval:
            raise PermissionDenied(
                "Une correction de réception nécessite une autorisation."
            )
        if set(request.data) - {
            "action",
            "etape",
            "correction_id",
            "reception_id",
            "reference",
            "note",
        }:
            raise ValidationError(
                {
                    "reception": "Seuls la référence et la remarque peuvent être corrigées."
                }
            )
        identifier = serializers.IntegerField(min_value=1).run_validation(
            request.data.get("reception_id")
        )
        receipt = (
            StockReceipt.objects.select_for_update()
            .filter(pk=identifier, logistics_order=order, company_id=order.company_id)
            .first()
        )
        if not receipt:
            raise ValidationError(
                {"reception_id": "Réception introuvable pour ce dossier."}
            )
        reference = serializers.CharField(
            max_length=80, allow_blank=True
        ).run_validation(request.data.get("reference", ""))
        note = serializers.CharField(max_length=4000, allow_blank=True).run_validation(
            request.data.get("note", "")
        )
        order.add_event(
            user=request.user,
            action="Correction des informations de réception",
            old_value=receipt.reference,
            new_value=reference,
            note=f"Ancienne remarque : {receipt.note}\nNouvelle remarque : {note}",
        )
        receipt.reference, receipt.note = reference, note
        receipt.save(update_fields=["reference", "note"])
    elif action == "relancer_notification":
        try:
            item = order.echeances_paiement.get(
                pk=request.data.get("echeance_id"), paiement_valide_le__isnull=False
            )
        except (ValueError, TypeError, order.echeances_paiement.model.DoesNotExist):
            raise ValidationError({"echeance_id": "Paiement validé introuvable."})
        transaction.on_commit(lambda: queue_purchase_creator_email(item.pk))
        order.add_event(
            user=request.user,
            action="Relance de la notification au créateur demandée",
            new_value=f"Paiement de {item.montant_paye:.2f} {item.devise}",
        )
    else:
        raise ValidationError({"action": "Action inconnue."})
    if before is not None:
        recorded = record_business_changes(
            order, before, user=request.user, uploaded_fields=request.FILES
        )
        if action == "proforma" and not recorded:
            description = {
                "control": "Contrôle de la proforma fournisseur enregistré",
                "request_correction": "Correction de la proforma fournisseur demandée",
                "validate": "Proforma fournisseur validée",
                "reject": "Proforma fournisseur refusée",
            }[decision]
            order.add_event(
                user=request.user,
                action=description,
                new_value=order.numero_proforma_fournisseur,
            )
    consume_approval(order, approval, request.user)
    order.sync_global_status(preserve_manual=False)
    # Reload relation caches after changes to avoid returning stale form data.
    return get_order(pk)


def request_purchase_payment(order, request):
    serializer = PurchasePaymentRequestSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    item = get_locked_installment(order, serializer.validated_data["echeance_id"])
    if item.demandee_le or item.paiement_valide_le:
        raise ValidationError({"paiement": "Cette échéance a déjà été transmise."})
    reason = payment_blocker(order, item)
    if reason:
        raise ValidationError({"paiement": reason})
    if order.demande_paiement_email_statut in {"En attente", "Envoi en cours"}:
        raise ValidationError(
            {"email": "Attendez la fin de l’envoi de la demande précédente."}
        )
    if not (
        order.numero_domiciliation.strip()
        and order.banque.strip()
        and order.date_titre_importation
        and order.titre_importation_file
    ):
        raise ValidationError(
            {
                "titre": "Renseignez et vérifiez le titre d’importation avant la demande de paiement."
            }
        )
    if (
        order.montant_titre_importation != order.payment_total
        or order.devise_titre_importation != order.devise_proforma_fournisseur
    ):
        raise ValidationError(
            {
                "titre": (
                    "Vérifiez le montant et la devise du titre d’importation : ils doivent "
                    "correspondre à la proforma fournisseur."
                )
            }
        )
    item.date_echeance = serializer.validated_data["date_echeance"]
    item.demandee_le = timezone.now()
    item.save(update_fields=["date_echeance", "demandee_le", "date_updated"])
    clear_payment_installment_cache(order)
    assign_payment_task(order)
    order.date_validation_titre_importation = (
        order.date_validation_titre_importation or timezone.localdate()
    )
    order.statut_titre_importation = "Titre d'import validé – En attente de paiement"
    order.statut_banque_paiement = "En validation"
    order.statut_traitement_paiement = "Paiement à traiter"
    order.save()
    send_payment_request_email(order, request_user=request.user)
    return order


def adopt_supplier_workflow(order, *, user, data):
    """Called only by an explicit POST within the locked purchase transaction."""
    if not can_adopt_supplier_workflow(order):
        raise ValidationError(
            {
                "dossier": "Ce dossier a déjà engagé des opérations. Son parcours historique doit être conservé."
            }
        )
    serializer = PurchaseDossierSerializer(
        data=data, context={"company_id": order.company_id, "create": True}
    )
    serializer.is_valid(raise_exception=True)
    values = serializer.validated_data.copy()
    supplier = values.pop("fournisseur_record", None)
    responsible_id = values.pop("responsable", None) or order.responsable_id or user.pk
    # Validate a preserved default with the same active membership rules as an explicit choice.
    defaults = PurchaseDossierSerializer(
        data={"responsable": responsible_id}, context={"company_id": order.company_id}
    )
    defaults.is_valid(raise_exception=True)
    order.legacy_source_snapshot = json_snapshot(order)
    for field, value in values.items():
        setattr(order, "marque_id" if field == "marque" else field, value)
    order.responsable_id = responsible_id
    order.fournisseur_record = supplier or ensure_supplier(
        order.company_id, order.fournisseur, order.fournisseur_email
    )
    order.workflow_version = 2
    order.statut = "Proforma"
    order.statut_commande_lancement = "Terminée"
    order.prochaine_relance_proforma = None
    order.save()
    order.add_event(
        user=user,
        action="Passage au parcours d’achat fournisseur",
        old_value="Dossier issu de proformas client",
        new_value="Dossier d’achat fournisseur",
        note=(
            "Les documents, les liens d’origine et leurs données sont conservés. "
            "Les quantités et prix fournisseur seront renseignés lors du contrôle "
            "de la proforma fournisseur."
        ),
    )
