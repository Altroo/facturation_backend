"""Approved supplier line changes are independent of payments and posted stock."""

import json
from decimal import Decimal

import pytest
from django.urls import reverse
from django.utils import timezone

from logistique.tests.helpers import (
    authenticated,
    complete_transit,
    partial_receipt,
    purchase_post,
    ready_for_shipping,
    received_dossier,
    record_shipment,
    validated_dossier,
)
from stock.models import StockMovement, StockReceipt
from stock.services import incoming_quantity, prepare_balance_snapshots

pytestmark = pytest.mark.django_db


def propose(ctx, order, lines, removed=(), reason="Articles cassés à la livraison."):
    return purchase_post(
        ctx, order, "demander_modification", etape="proforma", remarque=reason,
        modifications={
            "action": "proforma", "condition_achat": order.condition_achat,
            "lignes": lines, "lignes_retirees": list(removed),
        },
    )


def decide(ctx, order, approve=True):
    return purchase_post(
        ctx, order, "approuver_modification" if approve else "refuser_modification",
        client=authenticated(ctx.responsible), demande_id=order.change_requests.get().pk,
    )


@pytest.mark.parametrize("approve", [True, False])
def test_paid_proforma_can_be_corrected_only_by_a_reasoned_proposal(purchase_context, approve):
    ctx = purchase_context
    order = validated_dossier(ctx, condition="advance100")
    order.echeances_paiement.update(
        demandee_le=timezone.now(), paiement_valide_le=timezone.now(), montant_paye=order.payment_total,
    )
    payments = list(order.echeances_paiement.values())
    old = order.lignes.get()
    lines = [{"article": old.article_id, "quantity": "3", "prix_achat": "32.0055"}]
    direct = purchase_post(
        ctx, order, "proforma", condition_achat=order.condition_achat,
        lignes=lines, lignes_retirees=[old.pk],
    )
    assert direct.status_code == 403
    assert propose(ctx, order, lines, [old.pk], reason="   ").status_code == 400
    assert not order.change_requests.exists()
    response = propose(ctx, order, lines, [old.pk])
    assert response.status_code == 200, response.data
    assert response.data["workflow"]["proforma_lines_editable"]
    assert not response.data["workflow"]["proforma_total_editable"]
    assert order.change_requests.get().remarque == "Articles cassés à la livraison."
    assert order.lignes.get().pk == old.pk
    assert incoming_quantity(ctx.balance) == 2
    response = decide(ctx, order, approve)
    assert response.status_code == 200, response.data
    assert list(order.echeances_paiement.values()) == payments
    assert response.data["montant_proforma_fournisseur"] == "100.01"
    assert (order.lignes.get().pk != old.pk) == approve
    assert incoming_quantity(ctx.balance) == (3 if approve else 2)
    assert response.data["cout_achat"] == ("96.02" if approve else "100.00")


def test_removed_received_line_keeps_receipt_history_and_can_be_reversed(purchase_context):
    ctx = purchase_context
    row = {"article": ctx.article.pk, "quantity": "2", "prix_achat": "50"}
    order = ready_for_shipping(ctx, lignes=json.dumps([row, row]), total="200")
    record_shipment(ctx, order)
    complete_transit(ctx, order)
    broken, kept = order.lignes.order_by("pk")
    response = purchase_post(ctx, order, "reception", lines=[
        {"logistics_line": line.pk, "article": line.article_id,
         "emplacement": ctx.location.pk, "quantity": "2"}
        for line in (broken, kept)
    ])
    assert response.status_code == 200, response.data
    receipt = order.stock_receipts.get()
    movements = list(StockMovement.objects.values())
    result = propose(ctx, order, [{**row, "id": kept.pk, "quantity": "1", "prix_achat": "49.9756"}], [broken.pk])
    assert result.status_code == 200, result.data
    assert len(result.data["lignes"]) == 2
    proposal = result.data["change_requests"][0]
    assert proposal["totaux_proposes"]["articles"] == "49.98"
    change = next(change for change in proposal["changes"] if change["field"] == "lignes")
    removed, revised = change["after"].splitlines()
    assert removed == "Ligne retirée"
    assert "quantité 1.000" in revised
    result = decide(ctx, order)
    assert result.status_code == 200, result.data
    assert [line["id"] for line in result.data["lignes"]] == [kept.pk]
    assert result.data["statut"] == "Réception locale"
    assert result.data["cout_achat"] == "49.98"
    assert order.lignes.get().prix_achat == Decimal("49.9756")
    assert order.lignes.get().received_quantity == 2
    assert receipt.lines.get(logistics_line_id=broken.pk).logistics_line.removed_from_proforma
    assert list(StockMovement.objects.values()) == movements
    ctx.balance.refresh_from_db()
    assert ctx.balance.physical_quantity == 4
    result = ctx.api.post(
        reverse("stock:receipt-action", args=[receipt.pk, "cancel"]) + f"?company_id={ctx.company.pk}",
        {}, format="json",
    )
    assert result.status_code == 200, result.data
    ctx.balance.refresh_from_db()
    assert ctx.balance.physical_quantity == 0
    assert incoming_quantity(ctx.balance) == 1
    assert order.lignes.get().pk == kept.pk


def test_added_quantity_reopens_receipt_with_correct_outstanding_stock(purchase_context):
    ctx = purchase_context
    order, receipt = received_dossier(ctx)
    line = order.lignes.get()
    row = {"article": line.article_id, "prix_achat": "50"}
    result = propose(ctx, order, [{**row, "id": line.pk, "quantity": "1"}, {**row, "quantity": "3"}])
    assert result.status_code == 200, result.data
    assert result.data["statut"] == "Réception locale"
    result = decide(ctx, order)
    assert result.status_code == 200, result.data
    assert result.data["date_reelle"] is None
    assert result.data["statut"] == "Dédouanement"
    assert incoming_quantity(ctx.balance) == 3
    assert prepare_balance_snapshots([ctx.balance])[ctx.balance.pk]["incoming_quantity"] == 3
    assert receipt.lines.get().quantity == 2
    added = order.lignes.exclude(pk=line.pk).get()
    result = purchase_post(ctx, order, "reception", lines=[{
        "logistics_line": added.pk, "article": added.article_id,
        "emplacement": ctx.location.pk, "quantity": "3",
    }])
    assert result.status_code == 200, result.data
    assert result.data["statut"] == "Réception locale"


def test_approved_reduction_completes_partial_receipt(purchase_context):
    ctx = purchase_context
    order = ready_for_shipping(ctx)
    record_shipment(ctx, order)
    partial_receipt(ctx, order, "REC-1", "")
    line = order.lignes.get()
    result = propose(ctx, order, [
        {"id": line.pk, "article": line.article_id, "quantity": "1", "prix_achat": "50"}
    ])
    assert result.status_code == 200, result.data
    assert incoming_quantity(ctx.balance) == 1
    result = decide(ctx, order)
    assert result.status_code == 200, result.data
    assert result.data["statut"] == "Réception locale"
    assert result.data["date_reelle"]
    assert incoming_quantity(ctx.balance) == 0
    assert StockMovement.objects.count() == 1


def test_draft_receipt_cannot_post_removed_article(purchase_context):
    ctx = purchase_context
    order = ready_for_shipping(ctx)
    record_shipment(ctx, order)
    complete_transit(ctx, order)
    old = order.lignes.get()
    draft = StockReceipt.objects.create(company=ctx.company, logistics_order=order, created_by=ctx.creator)
    draft.lines.create(logistics_line=old, article=ctx.article, emplacement=ctx.location, quantity=1)
    result = propose(ctx, order, [{"article": old.article_id, "quantity": "1", "prix_achat": "40"}], [old.pk])
    assert result.status_code == 200, result.data
    assert decide(ctx, order).status_code == 200
    result = ctx.api.post(
        reverse("stock:receipt-action", args=[draft.pk, "validate"]) + f"?company_id={ctx.company.pk}",
        {}, format="json",
    )
    assert result.status_code == 400, result.data
    assert "retiré" in str(result.data)
    assert not StockMovement.objects.exists()
