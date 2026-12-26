"""Business rules shared by the supplier dossier API and its UI."""

from decimal import ROUND_HALF_UP, Decimal

from rest_framework.exceptions import ValidationError

from .documents import ORIGINAL_DOCUMENT_FILES, SUPPORTING_DOCUMENT_FILES
from .historical import historical_steps

CONDITIONS = {
    "documentary100": (
        "100 % par remise documentaire",
        0,
        "Remise documentaire",
        "documentary",
    ),
    "advance30_lc70": (
        "30 % d’avance et 70 % par lettre de crédit (LC)",
        30,
        "LC",
        "scheduled",
    ),
    "advance30_documentary70": (
        "30 % d’avance et 70 % par remise documentaire",
        30,
        "Remise documentaire",
        "documentary",
    ),
    "advance100": (
        "100 % d’avance (total inférieur à 18 000)",
        100,
        "Virement",
        "advance",
    ),
    "advance30_transfer70": (
        "30 % d’avance et 70 % par virement",
        30,
        "Virement",
        "scheduled",
    ),
    "receipt100": ("Paiement à la réception", 0, "Virement", "receipt"),
    "shipment100": ("Paiement après l’expédition", 0, "Virement", "shipment"),
}


def validate_condition(code, total):
    if code not in CONDITIONS:
        raise ValidationError({"condition_achat": "Choisissez une condition d’achat."})
    if code == "advance100" and Decimal(total) >= Decimal("18000"):
        raise ValidationError(
            {
                "condition_achat": "Le paiement intégral d’avance est réservé aux montants inférieurs à 18 000 dans la devise de la proforma fournisseur."
            }
        )


def _split_purchase_total(total, percentages):
    assigned = Decimal("0")
    amounts = []
    for index, percentage in enumerate(percentages):
        amount = (
            total - assigned
            if index == len(percentages) - 1
            else (total * Decimal(percentage) / 100).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
        )
        assigned += amount
        amounts.append(amount)
    return amounts


def _schedule_matches_proforma(order, installments):
    return (
        bool(installments)
        and sum(item.pourcentage for item in installments) == 100
        and all(
            item.pourcentage > 0 and item.devise == order.devise_proforma_fournisseur
            for item in installments
        )
    )


def _payments_unsubmitted(order, installments):
    return (
        order.statut_paiement == "Non demandé"
        and order.demande_paiement_email_statut == "Non demandé"
        and not order.paiement_assigne_a_id
        and not (
            order.condition_achat == "advance30_lc70"
            and hasattr(order, "credit_documentaire")
        )
        and not any(
            item.demandee_le
            or item.execution_enregistree_le
            or item.paiement_valide_le
            or item.date_paiement
            or item.montant_paye
            or item.justificatif_file
            or item.reference_bancaire
            or item.statut_traitement != "Paiement à traiter"
            or item.preuve_email_statut != "Non demandé"
            for item in installments
        )
    )


def proforma_total_editable(order, installments):
    return _schedule_matches_proforma(order, installments) and _payments_unsubmitted(
        order, installments
    )


def proforma_condition_editable(order, installments):
    # Older schedules omit zero-cent legs. Their stored percentages may not
    # add up to 100, but their unpaid amounts must still cover the proforma.
    return (
        bool(installments) and _payments_unsubmitted(order, installments)
        and all(item.devise == order.devise_proforma_fournisseur for item in installments)
        and sum(item.montant_prevu for item in installments) == order.montant_proforma_fournisseur
        and not order.demande_paiement_envoyee_le
        and not order.paiement_valide_le
        and not order.montant_paiement
        and not order.swift_file
        and not any(
            item.date_echeance or item.banque or item.commentaire
            or item.preuve_envoyee_fournisseur_le or item.reception_confirmee_le
            for item in installments
        )
    )


def update_unsubmitted_purchase_total(order, total):
    # The purchase workflow holds the order lock. Recheck the installment state
    # at approval since accounting may have received a payment in the meantime.
    installments = list(order.echeances_paiement.select_for_update().order_by("pk"))
    if not _payments_unsubmitted(order, installments):
        raise ValidationError(
            {
                "montant_proforma_fournisseur": (
                    "Un paiement est déjà engagé. Faites corriger le montant avec la comptabilité."
                )
            }
        )
    amounts = _split_purchase_total(total, [item.pourcentage for item in installments])
    if not _schedule_matches_proforma(order, installments) or any(
        amount <= 0 for amount in amounts
    ):
        raise ValidationError(
            {
                "montant_proforma_fournisseur": (
                    "Ce montant ne peut pas être réparti sur les échéances actuelles."
                )
            }
        )
    for item, amount in zip(installments, amounts):
        if item.montant_prevu != amount:
            item.montant_prevu = amount
            item.save(update_fields=["montant_prevu", "date_updated"])


def _purchase_schedule_rows(condition, total):
    validate_condition(condition, total)
    _, advance, method, trigger = CONDITIONS[condition]
    legs = []
    if advance:
        legs.append((advance, "Virement", "advance"))
    if advance < 100:
        legs.append((100 - advance, method, trigger))
    amounts = _split_purchase_total(total, [percentage for percentage, _, _ in legs])
    return list(zip(legs, amounts))


def _save_planned_installments(order, rows, existing=()):
    # An open payment form refers to an installment by ID. Reusing the ID
    # is safe only when both the terms and the amount still match.
    ids_by_terms = {
        (item.pourcentage, item.methode_paiement, item.declencheur, item.montant_prevu): item.pk
        for item in existing
    }
    retained = set()
    for (percentage, method, trigger), amount in rows:
        if not amount:
            continue
        pk = ids_by_terms.get((percentage, method, trigger, amount))
        if pk is not None:
            retained.add(pk)
        else:
            order.echeances_paiement.create(
                pourcentage=percentage, montant_prevu=amount, devise=order.devise_proforma_fournisseur,
                methode_paiement=method, declencheur=trigger,
            )
    obsolete = [item.pk for item in existing if item.pk not in retained]
    if obsolete:
        order.echeances_paiement.filter(pk__in=obsolete).delete()


def create_purchase_schedule(order):
    rows = _purchase_schedule_rows(order.condition_achat, order.payment_total)
    if not order.echeances_paiement.exists():
        _save_planned_installments(order, rows)


def revise_purchase_condition(order, condition, total):
    installments = list(order.echeances_paiement.select_for_update().order_by("pk"))
    if not proforma_condition_editable(order, installments):
        raise ValidationError({
            "condition_achat": "Les conditions d’achat sont verrouillées pour cet échéancier déjà renseigné ou engagé."
        })
    rows = _purchase_schedule_rows(condition, total)
    if any(amount <= 0 for _, amount in rows):
        raise ValidationError({"condition_achat": "Ce montant ne peut pas être réparti selon ces conditions d’achat."})
    _save_planned_installments(order, rows, installments)


def receipt_complete(order):
    return bool(
        order.date_reelle
        and order.lignes.exists()
        and not any(
            line.received_quantity < line.quantity
            for line in order.lignes.all()
            if (line.article.type_article or "").lower() == "produit"
            and order.company.stock_management_enabled
        )
    )


def payment_blocker(order, installment):
    if not order.is_proforma_step_complete:
        return "Validez d’abord la proforma fournisseur."
    if order.statut_global == "Annulé":
        return "Rouvrez le dossier pour poursuivre."
    if (
        order.condition_achat == "advance30_lc70"
        and installment.declencheur != "advance"
    ):
        credit = getattr(order, "credit_documentaire", None)
        if credit and not credit.ouvert_le:
            return "En attente de l’accusé d’ouverture du crédit documentaire."
    if installment.declencheur == "documentary" and not (
        order.date_arrivee_maroc and order.documents_remis_banque_le
    ):
        return "En attente de l’arrivée au Maroc et de la remise des documents à la banque."
    if installment.declencheur == "shipment" and not order.date_expedition_reelle:
        return "En attente de l’expédition réelle."
    if installment.declencheur == "receipt" and not receipt_complete(order):
        return "En attente de la réception complète."
    return ""


def preparation_blocker(order):
    if not order.is_proforma_step_complete:
        return "Validez d’abord la proforma fournisseur."
    for item in order.echeances_paiement.all():
        if item.demandee_le and not item.paiement_valide_le:
            if item.justificatif_facultatif:
                return "Attendez la validation du paiement par le comptable."
            return "Attendez la validation du paiement et de son justificatif par le comptable."
        if item.declencheur == "advance" and not item.paiement_valide_le:
            return "Faites valider l’avance et son justificatif par le comptable."
        if item.declencheur == "advance" and not item.preuve_envoyee_fournisseur_le:
            return "Indiquez l’envoi du justificatif de l’avance au fournisseur."
    return ""


def purchase_steps(order):
    """Ordered business stages. Deferred payments stay after their triggering event."""
    items = list(order.echeances_paiement.all())
    advance = [item for item in items if item.declencheur == "advance"]
    balance = [item for item in items if item.declencheur != "advance"]
    received = receipt_complete(order)
    shipped = bool(order.date_expedition_reelle or received)
    title_done = bool(
        order.numero_domiciliation.strip()
        and order.banque.strip()
        and order.date_titre_importation
        and order.titre_importation_file
        and order.montant_titre_importation == order.payment_total
        and order.devise_titre_importation == order.devise_proforma_fournisseur
    )
    steps = [
        {"key": "dossier", "label": "Dossier", "completed": True},
        {
            "key": "proforma",
            "label": "Proforma et conformité",
            "completed": order.is_proforma_step_complete,
        },
        {"key": "titre", "label": "Titre d’importation", "completed": title_done},
    ]

    def payments(key, label, selected):
        return {
            "key": key,
            "label": label,
            "completed": bool(selected)
            and all(
                item.paiement_valide_le
                and (
                    item.declencheur != "advance" or item.preuve_envoyee_fournisseur_le
                )
                for item in selected
            ),
            "payment_ids": [item.pk for item in selected],
        }

    if advance:
        steps.append(payments("paiement", "Avance et comptabilité", advance))
    steps.extend(
        [
            {
                "key": "production",
                "label": "Préparation fournisseur",
                "completed": bool(
                    order.production_confirmee_le and order.date_expedition_prevue
                )
                or shipped,
            },
            {"key": "expedition", "label": "Expédition", "completed": shipped},
        ]
    )
    if balance and order.condition_achat not in {
        "documentary100",
        "advance30_documentary70",
        "receipt100",
    }:
        steps.append(payments("solde", "Paiement et comptabilité", balance))
    steps.append(
        {
            "key": "transit",
            "label": "Transit et douane",
            "completed": bool(
                received
                or (
                    order.date_arrivee_maroc
                    and (
                        order.condition_achat
                        not in {"documentary100", "advance30_documentary70"}
                        or order.documents_remis_banque_le
                    )
                )
            ),
        }
    )
    if balance and order.condition_achat in {
        "documentary100",
        "advance30_documentary70",
    }:
        steps.append(payments("solde", "Paiement et comptabilité", balance))
    steps.append(
        {
            "key": "reception",
            "label": "Réception et livraison",
            "completed": received and order.statut in {"Livraison client", "Clôture"},
        }
    )
    if balance and order.condition_achat == "receipt100":
        steps.append(payments("solde", "Paiement et comptabilité", balance))
    steps.append(
        {
            "key": "couts",
            "label": "Clôture et coût réel",
            "completed": order.statut == "Clôture",
        }
    )
    current = next((step["key"] for step in steps if not step["completed"]), "couts")
    # A submitted accounting task takes precedence, including future-dated balances.
    pending = next(
        (item for item in items if item.demandee_le and not item.paiement_valide_le),
        None,
    )
    if pending and order.is_proforma_step_complete:
        current = "paiement" if pending.declencheur == "advance" else "solde"
    current_index = next(
        index for index, step in enumerate(steps) if step["key"] == current
    )
    for index, step in enumerate(steps):
        step["accessible"] = index <= current_index
    return steps, current


def validate_purchase_transition(order, status, *, enforce_sequence=True):
    if not order.is_supplier_purchase:
        return
    stages = [
        "Proforma",
        "Production",
        "Expédition",
        "Transit",
        "Dédouanement",
        "Réception locale",
        "Livraison client",
        "Clôture",
    ]
    if status not in stages:
        raise ValidationError(
            {"statut": "Cette phase n’appartient pas au parcours d’achat fournisseur."}
        )
    if (
        enforce_sequence
        and status in stages
        and order.statut in stages
        and stages.index(status) < stages.index(order.statut)
    ):
        raise ValidationError(
            {"statut": "Cette action ferait revenir le dossier à une phase antérieure."}
        )
    if status in {
        "Production",
        "Expédition",
        "Transit",
        "Dédouanement",
        "Réception locale",
        "Livraison client",
        "Clôture",
    }:
        reason = preparation_blocker(order)
        if reason:
            raise ValidationError({"statut": reason})
        if not order.production_confirmee_le or not order.date_expedition_prevue:
            raise ValidationError(
                {
                    "statut": "Renseignez la confirmation de production et la date d’expédition prévue."
                }
            )
    if (
        status
        in {
            "Expédition",
            "Transit",
            "Dédouanement",
            "Réception locale",
            "Livraison client",
            "Clôture",
        }
        and not order.date_expedition_reelle
    ):
        raise ValidationError({"statut": "Renseignez la date réelle d’expédition."})
    if status in {
        "Réception locale",
        "Livraison client",
        "Clôture",
    } and not receipt_complete(order):
        raise ValidationError(
            {"statut": "Enregistrez la réception complète des articles."}
        )
    if status == "Clôture" and order.devise != "MAD" and order.cout_achat_mad is None:
        raise ValidationError(
            {
                "cout_achat_mad": "Renseignez le coût d’achat converti en MAD par la comptabilité avant la clôture."
            }
        )
    if status == "Clôture" and order.solde_restant:
        raise ValidationError({"statut": "Réglez le solde restant avant la clôture."})


def workflow_summary(order):
    if not order.is_supplier_purchase:
        steps, current = historical_steps(order)
        return {"etapes": steps, "etape_courante": current}
    items = list(order.echeances_paiement.all())
    reason = preparation_blocker(order)
    payments = [
        {
            "id": item.id,
            "declencheur": item.declencheur,
            "demande_possible": not item.demandee_le
            and not item.paiement_valide_le
            and not payment_blocker(order, item),
            "raison_attente": payment_blocker(order, item),
        }
        for item in items
    ]
    if not order.is_proforma_step_complete:
        action = "Renseigner et valider la proforma fournisseur"
    elif reason:
        action = reason
    elif not order.production_confirmee_le:
        action = (
            "Confirmer le début de production et renseigner la date d’expédition prévue"
        )
    elif not order.date_expedition_reelle:
        action = "Suivre la production puis enregistrer l’expédition"
    elif not receipt_complete(order):
        action = "Suivre le transit puis enregistrer les quantités reçues"
    elif order.solde_restant:
        action = "Régler le solde restant"
    else:
        action = (
            "Clôturer le dossier" if order.statut != "Clôture" else "Dossier clôturé"
        )
    if order.statut_global == "Annulé":
        action = "Dossier annulé"
    steps, current = purchase_steps(order)
    if order.statut_global != "Annulé" and order.statut != "Clôture":
        action = {
            "proforma": "Renseigner et valider la proforma fournisseur",
            "titre": "Renseigner et vérifier le titre d’importation",
            "paiement": reason or "Transmettre l’avance au comptable",
            "production": "Confirmer le début de production et renseigner la date d’expédition prévue",
            "expedition": "Enregistrer l’expédition réelle",
            "transit": "Renseigner l’arrivée au Maroc et les documents de transit",
            "reception": "Enregistrer les quantités reçues puis confirmer la livraison",
            "solde": "Terminer le paiement et sa validation comptable",
            "couts": "Vérifier les coûts et clôturer le dossier",
        }.get(current, action)
    return {
        "etapes": steps,
        "etape_courante": current,
        "prochaine_action": action,
        "preparation_possible": not reason,
        "raison_preparation": reason,
        "proforma_total_editable": proforma_total_editable(order, items),
        "proforma_condition_editable": proforma_condition_editable(order, items),
        "proforma_lines_editable": (
            order.is_proforma_step_complete
            and order.statut != "Clôture"
            and order.statut_global != "Annulé"
        ),
        "paiements": payments,
        "conditions": [
            {"value": key, "label": value[0]} for key, value in CONDITIONS.items()
        ],
    }


PROGRESS_FIELDS = {
    "production": {"date_debut_production", "date_expedition_prevue", "confirmer_production"},
    "expedition": {
        ORIGINAL_DOCUMENT_FILES,
        SUPPORTING_DOCUMENT_FILES,
        "date_expedition_reelle",
        "transport",
        "documents_originaux_requis",
        "statut_documents_originaux",
        "documents_originaux_file",
    },
    "transit": {
        ORIGINAL_DOCUMENT_FILES,
        SUPPORTING_DOCUMENT_FILES,
        "autres_frais_virement_actif",
        "autres_frais_virement",
        "description_frais_virement",
        "autres_frais_cash_actif",
        "autres_frais_cash",
        "description_frais_cash",
        "date_arrivee_maroc",
        "documents_remis_banque_le",
        "cout_transport",
        "frais_transit",
        "frais_douane",
        "tva",
    },
    "reception": {"date_reelle", "bon_reception_file"},
    "couts": {
        SUPPORTING_DOCUMENT_FILES,
        "cout_achat_mad",
        "autres_frais_virement_actif",
        "autres_frais_virement",
        "description_frais_virement",
        "autres_frais_cash_actif",
        "autres_frais_cash",
        "description_frais_cash",
        "cout_transport",
        "frais_transit",
        "frais_douane",
        "tva",
        "livraison_locale",
        "autres_frais",
    },
}


def action_step(order, data):
    action = data.get("action")
    if action == "corriger_paiement":
        step = data.get("etape")
        if step not in {"paiement", "solde"}:
            raise ValidationError(
                {"etape": "Choisissez l’étape du paiement à corriger."}
            )
        return step
    if action == "corriger_reception":
        return "reception"
    if action in {"dossier", "proforma", "titre", "reception"}:
        return action
    if action != "progression":
        return None
    step = data.get("etape")
    supplied = set(data) - {
        "action",
        "etape",
        "correction_id",
        "remarque",
        "statut",
        "justificatifs_file",
    }
    if not step and supplied == {ORIGINAL_DOCUMENT_FILES}:
        # Older clients sent original documents without a stage for transit.
        step = "expedition" if data.get("statut") == "Expédition" else "transit"
    if not step:
        step = next(
            (
                key
                for key, fields in PROGRESS_FIELDS.items()
                if supplied and supplied <= fields
            ),
            None,
        )
        if not step and not supplied:
            step = {
                "Production": "production",
                "Expédition": "expedition",
                "Transit": "transit",
                "Dédouanement": "transit",
                "Réception locale": "reception",
                "Livraison client": "reception",
                "Clôture": "couts",
            }.get(data.get("statut"))
            if not step and not data.get("statut"):
                return None
    if step not in PROGRESS_FIELDS or supplied - PROGRESS_FIELDS[step]:
        raise ValidationError(
            {"etape": "Modifiez uniquement les champs de l’étape sélectionnée."}
        )
    targets = {
        "production": {"Production"},
        "expedition": {"Expédition"},
        "transit": {"Transit", "Dédouanement"},
        "reception": {"Réception locale", "Livraison client"},
        "couts": {"Clôture"},
    }
    if data.get("statut") and data["statut"] not in targets[step] | {order.statut}:
        raise ValidationError(
            {"statut": "Cette phase ne correspond pas à l’étape sélectionnée."}
        )
    return step
