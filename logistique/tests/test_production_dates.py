from datetime import timedelta

import pytest
from django.utils import timezone

from logistique.tests.helpers import authenticated, purchase_post, validated_dossier

pytestmark = pytest.mark.django_db


def day(offset):
    return (timezone.localdate() + timedelta(days=offset)).isoformat()


def propose(ctx, order, start, planned):
    return purchase_post(
        ctx,
        order,
        "demander_modification",
        etape="production",
        remarque="Correction de la date communiquée par le fournisseur",
        modifications={
            "action": "progression",
            "confirmer_production": False,
            "date_debut_production": start,
            "date_expedition_prevue": planned,
            "remarque": "Articles disponibles en stock",
        },
    )


def approve(ctx, order):
    return purchase_post(
        ctx,
        order,
        "approuver_modification",
        client=authenticated(ctx.responsible),
        demande_id=order.change_requests.get(statut="pending").pk,
    )


@pytest.mark.parametrize(
    "start,plan,field",
    [
        (None, 0, "date_debut_production"),
        (1, 2, "date_debut_production"),
        (-1, -2, "date_expedition_prevue"),
    ],
)
def test_confirmation_checks_dates(purchase_context, start, plan, field):
    ctx = purchase_context
    order = validated_dossier(ctx, condition="documentary100")
    response = purchase_post(
        ctx,
        order,
        "progression",
        confirmer_production=True,
        date_expedition_prevue=day(plan),
        remarque="Livraison annoncée",
        **({"date_debut_production": day(start)} if start is not None else {}),
    )
    assert response.status_code == 400 and field in response.data["details"]
    order.refresh_from_db()
    assert not order.date_debut_production and not order.production_confirmee_le


def test_plan_then_confirm_with_actual_start_and_early_shipment(purchase_context):
    ctx = purchase_context
    order = validated_dossier(ctx, condition="documentary100")
    draft = purchase_post(ctx, order, "progression", date_expedition_prevue=day(2))
    assert draft.status_code == 200, draft.data
    assert not draft.data["production_confirmee_le"]
    result = purchase_post(
        ctx,
        order,
        "progression",
        confirmer_production=True,
        date_debut_production=day(-2),
    )
    assert result.status_code == 200, result.data
    assert result.data["date_debut_production"] == day(-2)
    assert result.data["production_confirmee_le"]
    invalid = purchase_post(ctx, order, "progression", date_expedition_reelle=day(-3))
    assert (
        invalid.status_code == 400
        and "date_expedition_reelle" in invalid.data["details"]
    )
    valid = purchase_post(ctx, order, "progression", date_expedition_reelle=day(-2))
    assert valid.status_code == 200, valid.data
    assert propose(ctx, order, day(-1), day(2)).status_code == 400


def test_correct_missing_supplier_start_without_changing_confirmation(purchase_context):
    ctx = purchase_context
    order = validated_dossier(ctx, condition="documentary100")
    confirmed = timezone.now()
    order.production_confirmee_le = confirmed
    order.date_expedition_prevue = timezone.localdate() - timedelta(days=3)
    order.statut = "Production"
    order.save()
    assert (
        purchase_post(
            ctx, order, "progression", date_debut_production=day(-4)
        ).status_code
        == 403
    )
    assert propose(ctx, order, day(-2), day(-3)).status_code == 400
    result = propose(ctx, order, day(-3), day(-3))
    assert result.status_code == 200, result.data
    order.refresh_from_db()
    assert order.date_debut_production is None
    changes = order.change_requests.get().changes
    assert changes == [
        {
            "field": "date_debut_production",
            "label": "Date de début de production",
            "before": "",
            "after": order.date_expedition_prevue.strftime("%d/%m/%Y"),
        }
    ]
    result = approve(ctx, order)
    assert result.status_code == 200, result.data
    order.refresh_from_db()
    assert order.date_debut_production == order.date_expedition_prevue
    assert order.production_confirmee_le == confirmed
    assert order.events.filter(
        action="Modification : Date de début de production"
    ).exists()
    assert propose(ctx, order, None, day(-3)).status_code == 400
    assert propose(ctx, order, day(-5), day(-4)).status_code == 200
    assert approve(ctx, order).status_code == 200
    order.refresh_from_db()
    assert order.date_debut_production.isoformat() == day(-5)
    assert order.production_confirmee_le == confirmed


def test_review_rechecks_actual_shipping_recorded_while_pending(purchase_context):
    ctx = purchase_context
    order = validated_dossier(ctx, condition="documentary100")
    result = purchase_post(
        ctx,
        order,
        "progression",
        confirmer_production=True,
        date_debut_production=day(-5),
        date_expedition_prevue=day(1),
    )
    assert result.status_code == 200, result.data
    assert propose(ctx, order, day(0), day(1)).status_code == 200
    assert (
        purchase_post(
            ctx, order, "progression", date_expedition_reelle=day(-2)
        ).status_code
        == 200
    )
    result = approve(ctx, order)
    assert (
        result.status_code == 400 and "date_debut_production" in result.data["details"]
    )
    order.refresh_from_db()
    assert order.date_debut_production.isoformat() == day(-5)
    assert order.change_requests.get().statut == "pending"
