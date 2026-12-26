"""Documentary credit opening runs alongside the supplier payment schedule."""

from functools import partial

from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied, ValidationError

from notification.models import Notification

from .models import LogisticsDocumentaryCredit
from .permissions import (
    can_manage_logistics,
    has_payment_validation_permission,
    is_order_responsible,
)
from .serializers import CreditOpeningSerializer
from .services import get_accountant
from .tasks import deliver_documentary_credit_email

REQUEST = "demander_ouverture_credit"
OPEN = "enregistrer_ouverture_credit"
SENT = "confirmer_transmission_credit"
CREDIT_ACTIONS = {REQUEST, OPEN, SENT}


def _notify(order, credit, *, opened):
    recipient = (
        (order.created_by_user or order.responsable) if opened else credit.comptable
    )
    if not recipient:
        return
    title = (
        "Accusé d’ouverture à transmettre au fournisseur"
        if opened
        else "Ouverture de crédit documentaire demandée"
    )
    Notification.objects.create(
        user=recipient,
        title=title,
        message=f"{order.numero_commande} · {order.fournisseur}",
        notification_type="status_change",
        object_id=order.pk,
        target_url=f"/dashboard/logistique/{order.pk}?company_id={order.company_id}",
    )
    transaction.on_commit(
        partial(deliver_documentary_credit_email.delay, credit.pk, opened),
        robust=True,
    )


def apply_credit_action(order, request, rollback_uploads):
    # PurchaseWorkflowView holds the order row lock through the entire transition.
    user = request.user
    action = request.data["action"]
    credit = getattr(order, "credit_documentaire", None)
    if not order.is_supplier_purchase or order.condition_achat != "advance30_lc70":
        raise ValidationError(
            {"condition_achat": "Cette commande ne prévoit pas de crédit documentaire."}
        )
    if not order.is_proforma_step_complete:
        raise ValidationError({"dossier": "Validez d’abord la proforma fournisseur."})
    if order.statut == "Clôture":
        raise ValidationError({"dossier": "Ce dossier est clôturé."})

    if action == REQUEST:
        if not (
            is_order_responsible(user, order)
            and can_manage_logistics(user, order.company_id)
        ):
            raise PermissionDenied(
                "Seul le responsable de la commande peut demander l’ouverture."
            )
        if credit:
            raise ValidationError(
                {"credit_documentaire": "L’ouverture a déjà été demandée."}
            )
        if not any(
            item.declencheur != "advance" and not item.paiement_valide_le
            for item in order.echeances_paiement.all()
        ):
            raise ValidationError(
                {"credit_documentaire": "Aucun solde à régler par crédit documentaire."}
            )
        credit = LogisticsDocumentaryCredit.objects.create(
            commande=order, demande_par=user, comptable=get_accountant(order)
        )
        _notify(order, credit, opened=False)
        event = "Demande d’ouverture de crédit documentaire"
    elif not credit:
        raise ValidationError(
            {
                "credit_documentaire": "Demandez d’abord l’ouverture du crédit documentaire."
            }
        )
    elif action == OPEN:
        if not user.is_superuser and not (
            user.pk == credit.comptable_id
            and has_payment_validation_permission(user, order.company_id)
        ):
            raise PermissionDenied(
                "Seul le comptable affecté peut enregistrer cette ouverture."
            )
        if credit.ouvert_le:
            raise ValidationError(
                {"credit_documentaire": "L’ouverture est déjà enregistrée."}
            )
        serializer = CreditOpeningSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        receipt = serializer.validated_data["accuse_ouverture_file"]
        credit.accuse_ouverture_file.save(receipt.name, receipt, save=False)
        rollback_uploads.callback(credit.accuse_ouverture_file.delete, save=False)
        credit.ouvert_le = timezone.now()
        credit.ouvert_par = user
        credit.save(update_fields=["accuse_ouverture_file", "ouvert_le", "ouvert_par"])
        _notify(order, credit, opened=True)
        event = "Ouverture du crédit documentaire enregistrée"
    elif action == SENT:
        if not (
            can_manage_logistics(user, order.company_id)
            and (
                is_order_responsible(user, order) or user.pk == order.created_by_user_id
            )
        ):
            raise PermissionDenied(
                "Seuls le créateur ou le responsable peuvent confirmer la transmission."
            )
        if not credit.ouvert_le or not credit.accuse_ouverture_file:
            raise ValidationError(
                {
                    "credit_documentaire": "L’accusé d’ouverture n’est pas encore disponible."
                }
            )
        if credit.transmis_fournisseur_le:
            raise ValidationError(
                {"credit_documentaire": "La transmission a déjà été confirmée."}
            )
        credit.transmis_fournisseur_le = timezone.now()
        credit.transmis_par = user
        credit.save(update_fields=["transmis_fournisseur_le", "transmis_par"])
        event = "Accusé d’ouverture transmis au fournisseur"
    else:
        raise ValidationError({"action": "Action inconnue."})
    order.save(update_fields=["date_updated"])
    order.add_event(user=user, action=event)
