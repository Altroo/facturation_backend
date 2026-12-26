from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import pytest
from django.core import mail
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from django.utils import timezone

from logistique.documentary_credit import OPEN, REQUEST, SENT
from logistique.models import LogisticsDocumentaryCredit
from logistique.purchase import payment_blocker, proforma_condition_editable
from logistique.stats import get_logistics_stats
from logistique.tasks import (
    deliver_documentary_credit_email,
    deliver_purchase_creator_email,
)
from logistique.tests.helpers import (
    authenticated,
    execute_installment,
    purchase_post,
    request_installment,
    validated_dossier,
)
from notification.models import Notification

pytestmark = pytest.mark.django_db


def request_credit(ctx, order):
    return purchase_post(ctx, order, REQUEST, client=authenticated(ctx.responsible))


def register_credit(ctx, order, **fields):
    return authenticated(ctx.accountant).post(
        reverse("logistique:logistique-purchase", args=[order.pk]),
        {"action": OPEN, **fields},
        format="multipart",
    )


def receipt(name="opening.pdf"):
    return SimpleUploadedFile(name, b"%PDF-1.4 opening", content_type="application/pdf")


def test_opening_runs_in_parallel_with_advance(
    purchase_context, django_capture_on_commit_callbacks
):
    ctx, callbacks = purchase_context, django_capture_on_commit_callbacks
    order = validated_dossier(ctx, condition="advance30_lc70", total="1000")
    advance = order.echeances_paiement.get(declencheur="advance")
    balance = order.echeances_paiement.get(declencheur="scheduled")
    with patch.object(deliver_documentary_credit_email, "delay") as enqueue, callbacks(
        execute=True
    ):
        response = request_credit(ctx, order)
    assert response.status_code == 200, response.data
    order.refresh_from_db()
    credit = order.credit_documentaire
    enqueue.assert_called_once_with(credit.pk, False)
    assert response.data["credit_documentaire"]["comptable"] == ctx.accountant.pk
    assert Notification.objects.filter(
        user=ctx.accountant, object_id=order.pk, title__icontains="crédit"
    ).exists()
    assert order.paiement_assigne_a_id is None
    assert order.statut_paiement == order.demande_paiement_email_statut == "Non demandé"
    assert not order.echeances_paiement.filter(demandee_le__isnull=False).exists()
    assert not proforma_condition_editable(order, [advance, balance])
    assert payment_blocker(order, balance)
    assert not payment_blocker(order, advance)
    assert deliver_documentary_credit_email(credit.pk, False)
    assert mail.outbox[-1].to == [ctx.accountant.email]
    assert {a.filename for a in mail.outbox[-1].attachments} == {
        "supplier.pdf",
        "title.pdf",
    }

    request_installment(ctx, order, advance, callbacks)
    execute_installment(ctx, order, advance, callbacks)
    assert order.solde_restant == Decimal("700")
    assert advance.justificatif_file
    assert not credit.ouvert_le
    with patch.object(deliver_documentary_credit_email, "delay") as enqueue, callbacks(
        execute=True
    ):
        response = register_credit(ctx, order, accuse_ouverture_file=receipt())
    assert response.status_code == 200, response.data
    enqueue.assert_called_once_with(credit.pk, True)
    order.refresh_from_db()
    assert order.solde_restant == Decimal("700")
    assert not payment_blocker(order, balance)
    assert response.data["credit_documentaire"]["ouvert_par"] == ctx.accountant.pk
    assert any(
        d["nom"] == "opening.pdf" and d["etape"] == "credit_documentaire"
        for d in response.data["documents"]
    )
    assert deliver_documentary_credit_email(credit.pk, True)
    assert mail.outbox[-1].to == [ctx.creator.email]
    assert [a.filename for a in mail.outbox[-1].attachments] == ["opening.pdf"]
    assert not deliver_documentary_credit_email(credit.pk, False)
    assert (
        register_credit(
            ctx, order, accuse_ouverture_file=receipt("other.pdf")
        ).status_code
        == 400
    )
    assert (
        purchase_post(
            ctx, order, SENT, client=authenticated(ctx.accountant)
        ).status_code
        == 403
    )
    response = purchase_post(ctx, order, SENT)
    assert response.status_code == 200
    assert response.data["credit_documentaire"]["transmis_par"] == ctx.creator.pk
    assert purchase_post(ctx, order, SENT).status_code == 400
    assert order.credit_documentaire.accuse_ouverture_file.name.endswith("opening.pdf")


def test_credit_permissions_receipt_and_sequence(purchase_context):
    ctx = purchase_context
    order = validated_dossier(ctx, condition="advance30_lc70", with_title=False)
    assert (
        register_credit(ctx, order, accuse_ouverture_file=receipt()).status_code == 400
    )
    assert purchase_post(ctx, order, REQUEST).status_code == 403
    assert (
        purchase_post(
            ctx, order, REQUEST, client=authenticated(ctx.outsider)
        ).status_code
        == 403
    )
    assert request_credit(ctx, order).status_code == 200
    assert request_credit(ctx, order).status_code == 400
    assert purchase_post(ctx, order, OPEN).status_code == 403
    assert purchase_post(ctx, order, SENT).status_code == 400
    for fields in ({}, {"accuse_ouverture_file": receipt("bad.exe")}):
        response = register_credit(ctx, order, **fields)
        assert (
            response.status_code == 400
            and "accuse_ouverture_file" in response.data["details"]
        )
    credit = LogisticsDocumentaryCredit.objects.get(commande=order)
    assert not credit.ouvert_le and not credit.accuse_ouverture_file
    order.statut_global = "Annulé"
    order.save(update_fields=["statut_global"])
    assert (
        register_credit(ctx, order, accuse_ouverture_file=receipt()).status_code == 400
    )


def test_no_credit_request_for_other_conditions(purchase_context):
    order = validated_dossier(purchase_context, condition="advance30_documentary70")
    assert request_credit(purchase_context, order).status_code == 400
    assert not LogisticsDocumentaryCredit.objects.exists()


def record_payment(ctx, order, item, callbacks, **extra):
    request_installment(ctx, order, item, callbacks)
    client = authenticated(ctx.accountant)
    response = client.post(
        reverse("logistique:logistique-start-payment", args=[order.pk]),
        {"echeance_id": item.pk},
        format="json",
    )
    assert response.status_code == 200, response.data
    response = client.post(
        reverse("logistique:logistique-record-payment-execution", args=[order.pk]),
        {
            "echeance_id": item.pk,
            "date_paiement": timezone.localdate().isoformat(),
            "montant_paye": str(item.montant_prevu),
            **extra,
        },
        format="json",
    )
    assert response.status_code == 200, response.data
    return client


@pytest.mark.parametrize("condition", ["documentary100", "advance30_documentary70"])
def test_collection_without_receipt(
    purchase_context, django_capture_on_commit_callbacks, condition
):
    ctx, callbacks = purchase_context, django_capture_on_commit_callbacks
    order = validated_dossier(ctx, condition=condition)
    if condition == "advance30_documentary70":
        advance = order.echeances_paiement.get(declencheur="advance")
        request_installment(ctx, order, advance, callbacks)
        execute_installment(ctx, order, advance, callbacks)
    previous = order.swift_file.name, order.date_upload_swift
    order.date_arrivee_maroc = order.documents_remis_banque_le = timezone.localdate()
    order.save()
    item = order.echeances_paiement.get(declencheur="documentary")
    client = record_payment(ctx, order, item, callbacks)
    url = reverse("logistique:logistique-validate-payment", args=[order.pk])
    response = client.post(
        url,
        {"echeance_id": item.pk, "swift_file": receipt("invalid.exe")},
        format="multipart",
    )
    assert response.status_code == 400
    response = client.post(url, {"echeance_id": item.pk}, format="multipart")
    assert response.status_code == 200, response.data
    order.refresh_from_db()
    item.refresh_from_db()
    assert order.statut_paiement == "Validé" and order.solde_restant == 0
    assert (
        not order.has_missing_swift and "SWIFT manquant" not in response.data["alerts"]
    )
    assert get_logistics_stats(ctx.company.pk)["swift_manquant"] == 0
    assert previous == (order.swift_file.name, order.date_upload_swift)
    assert not item.justificatif_file and item.justificatif_facultatif
    assert deliver_purchase_creator_email(item.pk)
    assert not mail.outbox[-1].attachments
    assert "transmettre le justificatif" not in mail.outbox[-1].body


@pytest.mark.parametrize(
    "trigger,method",
    [
        ("advance", "Remise documentaire"),
        ("scheduled", "LC"),
        ("documentary", "Virement"),
    ],
)
def test_no_waiver_for_other_legs_or_methods(
    purchase_context, django_capture_on_commit_callbacks, trigger, method
):
    ctx = purchase_context
    order = validated_dossier(
        ctx,
        condition="documentary100" if trigger == "documentary" else "advance30_lc70",
    )
    order.date_arrivee_maroc = order.documents_remis_banque_le = timezone.localdate()
    order.save()
    item = order.echeances_paiement.get(declencheur=trigger)
    client = record_payment(
        ctx, order, item, django_capture_on_commit_callbacks, methode_paiement=method
    )
    response = client.post(
        reverse("logistique:logistique-validate-payment", args=[order.pk]),
        {"echeance_id": item.pk},
        format="multipart",
    )
    assert response.status_code == 400 and "swift_file" in response.data["details"]


def test_opening_during_advance_keeps_its_accounting_state(
    purchase_context, django_capture_on_commit_callbacks
):
    ctx = purchase_context
    order = validated_dossier(ctx, condition="advance30_lc70")
    advance = order.echeances_paiement.get(declencheur="advance")
    request_installment(ctx, order, advance, django_capture_on_commit_callbacks)
    assert request_credit(ctx, order).status_code == 200
    assert (
        register_credit(ctx, order, accuse_ouverture_file=receipt()).status_code == 200
    )
    order.refresh_from_db()
    assert order.paiement_assigne_a == ctx.accountant
    assert order.statut_paiement == "En attente"
    assert not order.swift_file and not order.date_upload_swift
    assert order.solde_restant == order.payment_total
    execute_installment(ctx, order, advance, django_capture_on_commit_callbacks)


def test_partial_collection_allows_proof_on_either_part(
    purchase_context, django_capture_on_commit_callbacks
):
    ctx = purchase_context
    order = validated_dossier(ctx, condition="documentary100", total="100")
    order.date_arrivee_maroc = order.documents_remis_banque_le = timezone.localdate()
    order.save()
    item = order.echeances_paiement.get()
    client = record_payment(
        ctx, order, item, django_capture_on_commit_callbacks, montant_paye="40.00"
    )
    url = reverse("logistique:logistique-validate-payment", args=[order.pk])
    response = client.post(
        url, {"echeance_id": item.pk, "swift_file": None}, format="json"
    )
    assert response.status_code == 200, response.data
    order.refresh_from_db()
    assert order.solde_restant == Decimal("60")
    rest = order.echeances_paiement.exclude(pk=item.pk).get()
    assert rest.justificatif_facultatif
    execute_installment(ctx, order, rest, django_capture_on_commit_callbacks)
    assert order.statut_paiement == "Validé" and rest.justificatif_file


def test_receipt_rollback_removes_file(purchase_context, settings):
    ctx = purchase_context
    order = validated_dossier(ctx, condition="advance30_lc70")
    assert request_credit(ctx, order).status_code == 200
    with patch(
        "logistique.documentary_credit._notify", side_effect=RuntimeError("rollback")
    ):
        with pytest.raises(RuntimeError, match="rollback"):
            register_credit(ctx, order, accuse_ouverture_file=receipt())

    assert not list(Path(settings.MEDIA_ROOT).rglob("opening.pdf"))
    assert not LogisticsDocumentaryCredit.objects.get(commande=order).ouvert_le
