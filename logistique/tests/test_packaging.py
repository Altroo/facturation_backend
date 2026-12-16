import json
from decimal import Decimal

import pytest
from django.urls import reverse

from account.models import Membership, Role
from article.serializers import ArticleDetailSerializer, ArticleListSerializer
from logistique.purchase_serializers import PurchaseLineSerializer
from logistique.purchase_services import _apply_validated_proforma_lines
from logistique.selectors import get_order
from logistique.serializers import LogisticsOrderLineSerializer
from logistique.tests.helpers import create_dossier, save_proforma
from parameter.models import Unite

pytestmark = pytest.mark.django_db
BOX = {"nom": "Carton", "quantite": "5.120"}
PALLET = {"nom": "Palette", "quantite": "51.200"}


def configure(ctx):
    unit = Unite.objects.create(nom="m²", company=ctx.company)
    serializer = ArticleDetailSerializer(
        ctx.article,
        data={"unite": unit.pk, "conditionnements": [BOX, PALLET]},
        partial=True,
    )
    assert serializer.is_valid(), serializer.errors
    serializer.save()
    ctx.article.refresh_from_db()
    assert ArticleListSerializer(ctx.article).data["conditionnements"] == [BOX, PALLET]


def line(ctx, **extra):
    return {"article": ctx.article.pk, "quantity": "235.52", "prix_achat": "15", **extra}


@pytest.mark.parametrize("bad", [
    [{"nom": " ", "quantite": "1"}],
    [BOX, {**PALLET, "nom": " carton "}],
    [{**BOX, "quantite": "0.0001"}],
    [{**BOX, "quantite": "0"}],
    [{**BOX, "quantite": "-1"}],
    [{**BOX, "quantite": "NaN"}],
    [None],
    "invalid",
])
def test_bad_options(purchase_context, bad):
    ctx = purchase_context
    s = ArticleDetailSerializer(ctx.article, data={"conditionnements": bad}, partial=True)
    assert not s.is_valid()
    assert "conditionnements" in s.errors


def test_unit_required_and_scoped(purchase_context):
    ctx = purchase_context
    foreign = Unite.objects.create(nom="m²", company=ctx.foreign)
    for unit in (None, foreign.pk):
        s = ArticleDetailSerializer(ctx.article, data={"conditionnements": [BOX], "unite": unit}, partial=True)
        assert not s.is_valid()
        assert "unite" in s.errors


def test_dossier_packages_preserve_amounts_and_snapshot(purchase_context, django_assert_num_queries):
    ctx = purchase_context
    configure(ctx)
    order = create_dossier(ctx)
    response = save_proforma(ctx, order, total="7065.60", lignes=json.dumps([line(ctx), line(ctx, conditionnement=PALLET)]))
    assert response.status_code == 200, response.data
    assert order.cout_achat == Decimal("7065.60")
    saved = get_order(order.pk)
    with django_assert_num_queries(0):
        rows = LogisticsOrderLineSerializer(saved.lignes.all(), many=True).data
    assert [r["conditionnement"] for r in rows] == [BOX, PALLET]
    assert all(r["conditionnements"] == [BOX, PALLET] for r in rows)
    request = PurchaseLineSerializer(data=[line(ctx, id=r["id"], conditionnement=PALLET) for r in rows], many=True)
    request.is_valid(raise_exception=True)
    _apply_validated_proforma_lines(order, request.validated_data, [])
    ctx.article.conditionnements = [BOX]
    ctx.article.save(update_fields=["conditionnements"])
    _apply_validated_proforma_lines(order, request.validated_data, [])
    assert all(r.conditionnement == PALLET and r.quantity == Decimal("235.52") for r in order.lignes.all())


def test_cannot_reinterpret_saved_areas_as_pieces(purchase_context):
    ctx = purchase_context
    configure(ctx)
    order = create_dossier(ctx)
    response = save_proforma(ctx, order, total="3532.80", lignes=json.dumps([line(ctx)]))
    assert response.status_code == 200
    pieces = Unite.objects.create(nom="Pièce", company=ctx.company)
    ctx.article.conditionnements = []
    ctx.article.save(update_fields=["conditionnements"])
    for unit in (pieces.pk, None):
        update = ArticleDetailSerializer(ctx.article, data={"unite": unit}, partial=True)
        assert not update.is_valid() and "unite" in update.errors


def test_packaging_only_patch_preserves_pending_prices_and_stock(purchase_context):
    ctx = purchase_context
    configure(ctx)
    ctx.article.prix_vente = 0
    ctx.article.save(update_fields=["prix_vente"])
    url = reverse("article:article-detail", args=[ctx.article.pk])
    assert ctx.api.patch(url, {"conditionnements": []}, format="json").status_code == 403
    Membership.objects.filter(user=ctx.creator, company=ctx.company).update(
        role=Role.objects.get_or_create(name="Commercial")[0]
    )
    ctx.creator.role_cache = {}
    before = ctx.article.prix_achat
    for choices in ([PALLET, BOX], []):
        response = ctx.api.patch(url, {"conditionnements": choices}, format="json")
        assert response.status_code == 200, response.data
        ctx.article.refresh_from_db()
        assert ctx.article.conditionnements == choices
        assert ctx.article.prix_vente == 0 and ctx.article.prix_achat == before
        ctx.balance.refresh_from_db()
        assert ctx.balance.physical_quantity == 0


def test_foreign_package_not_accepted(purchase_context):
    ctx = purchase_context
    configure(ctx)
    order = create_dossier(ctx)
    bad = line(ctx, conditionnement={**BOX, "quantite": "10"})
    response = save_proforma(ctx, order, lignes=json.dumps([bad]))
    assert response.status_code == 400
    assert not order.lignes.exists()


def test_import_derives_exact_box_size_without_changing_article(purchase_context):
    ctx = purchase_context
    order = create_dossier(ctx)
    response = save_proforma(ctx, order, total="3532.80", lignes=json.dumps([line(ctx, colis=46)]))
    assert response.status_code == 200, response.data
    assert order.lignes.get().conditionnement == {"nom": "Colis", "quantite": "5.120"}
    ctx.article.refresh_from_db()
    assert ctx.article.conditionnements == []
    assert ctx.article.unite_id is None
    area = Unite.objects.create(nom="m²", company=ctx.company)
    assign_unit = ArticleDetailSerializer(ctx.article, data={"unite": area.pk}, partial=True)
    assert assign_unit.is_valid(), assign_unit.errors
    assign_unit.save()
    for kwargs in [{"colis": 0}, {"colis": 3}, {"colis": 46, "conditionnement": PALLET}]:
        assert not PurchaseLineSerializer(data=line(ctx, **kwargs)).is_valid()
