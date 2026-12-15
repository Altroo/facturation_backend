import io
import json
import shutil
from datetime import date
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from django.utils import timezone
from reportlab.pdfgen import canvas

from article.models import Article
from logistique.models import LogisticsOrder, LogisticsOriginalDocument
from logistique.stats import get_logistics_stats
from logistique.supplier_proforma import parse_supplier_proforma
from logistique.tests.helpers import authenticated, purchase_post, validated_dossier
from stock.models import StockReceipt

pytestmark = pytest.mark.django_db

SUPPLIER_HEADER = """Codice Cliente         Agente / Sales          Tipo Documento / Document Type
Data / Date
PRE INVOICE
N. 026001 27/11/2026
Spedizione A / Ship To                         Porto / Carriage (Incoterms 2020)
Client                                         EXW EX WORKS
Moneta / Currency
EUR
"""
SUPPLIER_TOTAL = "TOTALE FATTURA / TOTAL AMOUNT                100,01"


def pdf(name="revised.pdf"):
    stream = io.BytesIO()
    document = canvas.Canvas(stream)
    for page in range(6):
        start = document.beginText(20, 780)
        start.setFont("Courier", 7)
        for line in SUPPLIER_HEADER.splitlines():
            start.textLine(line)
        if page == 4:
            start.textLine(SUPPLIER_TOTAL)
        document.drawText(start)
        document.showPage()
    document.save()
    return SimpleUploadedFile(name, stream.getvalue(), content_type="application/pdf")


@pytest.mark.skipif(not shutil.which("pdftotext") or not shutil.which("pdfinfo"), reason="Poppler unavailable")
@pytest.mark.parametrize("attachment_replaced", [False, True])
def test_read_six_page_revised_proforma_and_apply_it_through_approval(purchase_context, attachment_replaced):
    ctx = purchase_context
    order = validated_dossier(ctx)
    order.date_proforma_fournisseur = date(2026, 11, 20)
    old_number, old_date = order.numero_proforma_fournisseur, order.date_proforma_fournisseur
    order.proforma_fournisseur_file = pdf()
    order.save(update_fields=["proforma_fournisseur_file", "date_proforma_fournisseur"])
    installment = order.echeances_paiement.first()
    installment.demandee_le = timezone.now()
    installment.save(update_fields=["demandee_le"])
    endpoint = reverse("logistique:logistique-extract-proforma", args=[order.pk])
    assert authenticated(ctx.reader).post(endpoint, {}, format="multipart").status_code == 403
    result = ctx.api.post(endpoint, {"file": pdf()}, format="multipart")
    reread = ctx.api.post(endpoint, {}, format="json")
    assert result.status_code == reread.status_code == 200, (result.data, reread.data)
    assert reread.data == result.data
    assert result.data["fields"] == {
        "numero_proforma_fournisseur": "026001",
        "date_proforma_fournisseur": "2026-11-27",
        "montant_proforma_fournisseur": "100.01",
        "devise_proforma_fournisseur": "EUR",
        "incoterm": "EXW",
    }

    # Active accounting tasks take priority over the current logistics step.
    proposal = purchase_post(
        ctx, order, "demander_modification", etape="proforma",
        remarque="Référence et date du document révisé.",
        modifications={
            "action": "proforma", "decision": "validate",
            "condition_achat": order.condition_achat,
            **result.data["fields"],
        },
    )
    assert proposal.status_code == 200, proposal.data
    order.refresh_from_db()
    assert (order.numero_proforma_fournisseur, order.date_proforma_fournisseur) == (old_number, old_date)
    if attachment_replaced:
        order.proforma_fournisseur_file = pdf("newer.pdf")
        order.save(update_fields=["proforma_fournisseur_file"])
    decision = purchase_post(
        ctx, order, "approuver_modification", client=authenticated(ctx.responsible),
        demande_id=order.change_requests.get().pk,
    )
    if attachment_replaced:
        assert decision.status_code == 400, decision.data
        order.refresh_from_db()
        assert order.numero_proforma_fournisseur == old_number
        assert order.change_requests.get().statut == "pending"
        return
    assert decision.status_code == 200, decision.data
    assert decision.data["numero_proforma_fournisseur"] == "026001"
    assert str(decision.data["date_proforma_fournisseur"]) == "2026-11-27"
    installment.refresh_from_db()
    assert installment.demandee_le
    assert order.echeances_paiement.count() == 2


def test_disagreeing_totals_are_left_for_manual_review():
    result = parse_supplier_proforma(
        SUPPLIER_HEADER + SUPPLIER_TOTAL + "\nMontant total : 201,99 EUR"
    )
    assert "montant_proforma_fournisseur" not in result["fields"]
    assert result["fields"]["numero_proforma_fournisseur"] == "026001"
    assert result["warnings"]


COLUMN_PROFORMA = """\
Variable symbol (use for payment identification):           00000002
                      Proforma invoice No.: TEST-2388/26                 Page No.
Delivery terms:CFR                                                         Tax ID: 0000000
Place of tax liability: MA               Date of issue: 05.11.2026        Due date:
Purchase order No.: OTHER-1234/26                                         30.11.2026

                                                          Amount in EUR
                                      Total               12 345,67
                                      Deposit paid:        2 345,67
                                      Total to be paid:   10 000,00
"""


def test_column_proforma_reads_gross_total_and_ignores_due_date_and_balance():
    assert parse_supplier_proforma(COLUMN_PROFORMA) == {
        "fields": {
            "numero_proforma_fournisseur": "TEST-2388/26",
            "date_proforma_fournisseur": "2026-11-05",
            "montant_proforma_fournisseur": "12345.67",
            "devise_proforma_fournisseur": "EUR",
            "incoterm": "CFR",
        },
        "warnings": [],
    }


def test_column_proforma_does_not_fall_back_to_amount_payable():
    text = COLUMN_PROFORMA.replace("Total               12 345,67", "")
    result = parse_supplier_proforma(text)
    assert "montant_proforma_fournisseur" not in result["fields"]
    assert result["fields"]["numero_proforma_fournisseur"] == "TEST-2388/26"
    assert "montant total" in result["warnings"][0]


def test_column_total_reads_separated_currency_without_shortening_the_amount():
    result = parse_supplier_proforma("Total Amount: 1 234,56   EUR")["fields"]
    assert result["montant_proforma_fournisseur"] == "1234.56"
    assert result["devise_proforma_fournisseur"] == "EUR"
    assert "montant_proforma_fournisseur" not in parse_supplier_proforma(
        "Total Amount: 1  234,56 EUR"
    )["fields"]


def test_summary_with_conflicting_currencies_leaves_financial_fields_for_review():
    result = parse_supplier_proforma("Amount in EUR\nTotal: 1 234,56 USD")
    assert result["fields"] == {}
    assert result["warnings"]


def test_summary_excluding_tax_does_not_supply_a_gross_total():
    result = parse_supplier_proforma("Amount in EUR excluding tax\nTotal: 950 EUR")
    assert not result["fields"]


def test_unrelated_column_headers_do_not_override_issue_fields():
    result = parse_supplier_proforma(
        COLUMN_PROFORMA
        + "\nDate     Due date\nProforma invoice No.     Page No.\nCurrency     Amount"
    )
    assert result["fields"]["devise_proforma_fournisseur"] == "EUR"
    assert result["fields"]["date_proforma_fournisseur"] == "2026-11-05"
    assert result["fields"]["numero_proforma_fournisseur"] == "TEST-2388/26"
    assert not result["warnings"]


def transit_dossier(ctx, *, complete=False):
    order = validated_dossier(ctx, condition="documentary100")
    order.statut = "Transit"
    order.production_confirmee_le = timezone.now()
    order.date_expedition_prevue = timezone.localdate()
    order.date_expedition_reelle = timezone.localdate()
    order.documents_originaux_file = SimpleUploadedFile(
        "ancien.pdf", b"%PDF-1.4", content_type="application/pdf"
    )
    if complete:
        order.date_arrivee_maroc = timezone.localdate()
        order.documents_remis_banque_le = timezone.localdate()
    order.save()
    return order


def originals():
    return [
        SimpleUploadedFile(name, b"%PDF-1.4", content_type="application/pdf")
        for name in ("packing-list.pdf", "certificat.pdf")
    ]


def test_transit_appends_both_groups_and_numbers_existing_files(purchase_context):
    ctx = purchase_context
    order = transit_dossier(ctx)
    order.justificatifs_file = SimpleUploadedFile("old.pdf", b"%PDF-old", content_type="application/pdf")
    order.save()
    endpoint = reverse("logistique:logistique-purchase", args=[order.pk])
    data = {"action": "progression", "etape": "transit", "statut": "Transit"}
    for n in (1, 2):
        result = ctx.api.post(endpoint, {
            **data, "justificatifs_files": originals(), "documents_originaux_files": originals(),
        }, format="multipart")
        assert result.status_code == 200, result.data
        assert order.justificatifs.count() == order.documents_originaux.count() == 2 * n
    response = ctx.api.get(reverse("logistique:logistique-detail", args=[order.pk]))
    docs = [d for d in response.data["documents"] if d.get("libelle")]
    assert len({doc["url"] for doc in docs}) == 10
    for label, old in (("Document original", "ancien.pdf"), ("Justificatif", "old.pdf")):
        group = [d for d in docs if d.get("libelle", "").startswith(label)]
        assert [d["libelle"] for d in group] == [f"{label}_{i}" for i in range(1, 6)]
        assert [d["nom"] for d in group] == [old] + ["packing-list.pdf", "certificat.pdf"] * 2
    order.statut = "Clôture"
    order.save()
    closed = ctx.api.get(reverse("logistique:logistique-detail", args=[order.pk]))
    assert {d["url"] for d in closed.data["documents"] if d.get("libelle")} == {d["url"] for d in docs}


def test_mixed_proposal_preserves_both_groups_and_existing_proof(purchase_context):
    ctx = purchase_context
    order = transit_dossier(ctx)
    order.justificatifs.create(etape="expedition", file=originals()[0])
    result = ctx.api.post(reverse("logistique:logistique-purchase", args=[order.pk]), {
        "action": "demander_modification", "etape": "expedition", "remarque": "Compléter les pièces.",
        "modifications": json.dumps({"action": "progression"}),
        "documents_originaux_files": originals(), "justificatifs_files": originals(),
    }, format="multipart")
    assert result.status_code == 200, result.data
    assert order.justificatifs.count() == 1 and not order.documents_originaux.exists()
    changes = result.data["change_requests"][0]["changes"]
    assert [c["label"] for c in changes] == [
        "Document original_2", "Document original_3", "Justificatif_2", "Justificatif_3",
    ]
    assert len({c["file_url"] for c in changes}) == 4
    approved = purchase_post(
        ctx, order, "approuver_modification", client=authenticated(ctx.responsible),
        demande_id=order.change_requests.get().pk,
    )
    assert approved.status_code == 200, approved.data
    docs = [d for d in approved.data["documents"] if d["etape"] == "expedition"]
    assert len({d["url"] for d in docs}) == 6
    assert {d["libelle"] for d in docs} == {
        "Document original_1", "Justificatif_1", *(c["label"] for c in changes),
    }
    assert order.justificatifs.filter(etape="expedition").count() == 3
    assert order.documents_originaux.filter(etape="expedition").count() == 2


def test_invalid_supporting_document_rejects_whole_batch(purchase_context):
    ctx = purchase_context
    order = transit_dossier(ctx)
    endpoint = reverse("logistique:logistique-purchase", args=[order.pk])
    invalid = SimpleUploadedFile("bad.exe", b"bad", content_type="application/octet-stream")
    for payload in [
        {"etape": "production", "justificatifs_files": originals()},
        {"etape": "transit", "documents_originaux_files": originals(), "justificatifs_files": [*originals(), invalid]},
    ]:
        result = ctx.api.post(endpoint, {"action": "progression", **payload}, format="multipart")
        assert result.status_code == 400, result.data
        assert not order.justificatifs.exists() and not order.documents_originaux.exists()


def test_historical_current_step_supports_multiple_proofs(purchase_context):
    ctx = purchase_context
    order = LogisticsOrder.objects.create(
        company=ctx.company, numero_commande="HIST-DOCS", workflow_version=1, responsable=ctx.responsible,
    )
    endpoint = reverse("logistique:logistique-detail", args=[order.pk])
    result = ctx.api.put(endpoint, {"etape": "dossier", "justificatifs_files": originals()}, format="multipart")
    assert result.status_code == 200, result.data
    assert [(d["etape"], d["libelle"]) for d in result.data["documents"]] == [
        ("dossier", "Justificatif_1"), ("dossier", "Justificatif_2"),
    ]


def test_only_originals_clear_missing_document_count(purchase_context):
    ctx = purchase_context
    order = transit_dossier(ctx)
    order.documents_originaux_file = None
    order.save()
    endpoint = reverse("logistique:logistique-purchase", args=[order.pk])
    for field, expected in (("justificatifs_files", 1), ("documents_originaux_files", 0)):
        result = ctx.api.post(
            endpoint, {"action": "progression", "etape": "transit", field: originals()},
            format="multipart",
        )
        assert result.status_code == 200, result.data
        assert get_logistics_stats(ctx.company.pk)["documents_non_recus"] == expected


def test_transit_keeps_all_original_documents_and_the_old_attachment(purchase_context):
    ctx = purchase_context
    order = transit_dossier(ctx)
    endpoint = reverse("logistique:logistique-purchase", args=[order.pk])
    data = {
        "action": "progression",
        "etape": "transit",
        "statut": "Transit",
        "documents_originaux_files": originals(),
    }
    rejected = ctx.api.post(endpoint, {**data, "etape": "production"}, format="multipart")
    assert rejected.status_code == 400
    needs_approval = ctx.api.post(
        endpoint, {**data, "etape": "expedition", "documents_originaux_files": originals()},
        format="multipart",
    )
    assert needs_approval.status_code == 403
    assert not order.documents_originaux.exists()
    result = ctx.api.post(endpoint, {**data, "documents_originaux_files": originals()}, format="multipart")
    assert result.status_code == 200, result.data
    assert [item["nom"] for item in result.data["documents"] if item["etape"] == "transit"] == [
        "packing-list.pdf", "certificat.pdf",
    ]
    assert order.documents_originaux.count() == 2
    order.refresh_from_db()
    assert order.documents_originaux_file.name.endswith("/ancien.pdf")


def test_transit_proposal_stages_each_original_then_appends_on_approval(purchase_context):
    ctx = purchase_context
    order = transit_dossier(ctx, complete=True)
    response = ctx.api.post(
        reverse("logistique:logistique-purchase", args=[order.pk]),
        {
            "action": "demander_modification",
            "etape": "transit",
            "remarque": "Joindre les documents du transporteur.",
            "modifications": '{"action": "progression", "statut": "Transit"}',
            "documents_originaux_files": originals(),
        },
        format="multipart",
    )
    assert response.status_code == 200, response.data
    assert not order.documents_originaux.exists()
    item = order.change_requests.get()
    assert item.files.count() == 2
    changes = response.data["change_requests"][0]["changes"]
    assert {change["after"] for change in changes if "file_url" in change} == {
        "packing-list.pdf", "certificat.pdf",
    }
    approved = purchase_post(
        ctx, order, "approuver_modification", client=authenticated(ctx.responsible), demande_id=item.pk
    )
    assert approved.status_code == 200, approved.data
    assert order.documents_originaux.count() == 2
    assert order.documents_originaux_file.name.endswith("/ancien.pdf")


@pytest.mark.parametrize("historical", [False, True])
def test_expedition_correction_appends_all_originals_to_the_right_step(
    purchase_context, historical,
):
    ctx = purchase_context
    if historical:
        order = LogisticsOrder.objects.create(
            company=ctx.company, numero_commande="HIST-EXPEDITION",
            workflow_version=1, responsable=ctx.responsible, statut="Transit",
            statut_commande_lancement="Terminée", statut_paiement="Validé",
            documents_originaux_file=SimpleUploadedFile(
                "ancien.pdf", b"%PDF-1.4", content_type="application/pdf",
            ),
        )
    else:
        order = transit_dossier(ctx)

    order.documents_originaux.create(
        file=SimpleUploadedFile("transit.pdf", b"%PDF-1.4", content_type="application/pdf"),
    )
    response = ctx.api.post(
        reverse("logistique:logistique-purchase", args=[order.pk]),
        {
            "action": "demander_modification",
            "etape": "expedition",
            "remarque": "Ajouter les documents d’expédition.",
            "modifications": json.dumps({"action": "historical" if historical else "progression"}),
            "documents_originaux_files": originals(),
        },
        format="multipart",
    )
    assert response.status_code == 200, response.data
    assert order.documents_originaux.count() == 1
    item = order.change_requests.get()
    proposed = response.data["change_requests"][0]["changes"]
    assert [(change["label"], change["after"]) for change in proposed] == [
        ("Document original_2", "packing-list.pdf"),
        ("Document original_3", "certificat.pdf"),
    ]
    assert len({change["file_url"] for change in proposed}) == 2

    approved = purchase_post(
        ctx, order, "approuver_modification", client=authenticated(ctx.responsible),
        demande_id=item.pk,
    )
    assert approved.status_code == 200, approved.data
    assert approved.data["change_requests"][0]["statut"] == "applied"
    assert approved.data["statut"] == "Transit"
    documents = [d for d in approved.data["documents"] if d["etape"] == "expedition"]
    assert [(document["libelle"], document["nom"]) for document in documents] == [
        ("Document original_1", "ancien.pdf"),
        ("Document original_2", "packing-list.pdf"),
        ("Document original_3", "certificat.pdf"),
    ]
    assert len({document["url"] for document in documents}) == 3
    assert [d["nom"] for d in approved.data["documents"] if d["etape"] == "transit"] == [
        "transit.pdf",
    ]


@pytest.mark.parametrize("label", ["N° de proforma:PF-123", "Pro Forma #PF-123"])
def test_reference_labels_without_spacing(label):
    assert parse_supplier_proforma(label)["fields"]["numero_proforma_fournisseur"] == "PF-123"


def test_original_document_upload_rolls_back_files_after_storage_failure(purchase_context, tmp_path):
    ctx = purchase_context
    order = transit_dossier(ctx)
    storage = LogisticsOriginalDocument._meta.get_field("file").storage
    original_save = storage.save
    prior_files = {file for file in tmp_path.rglob("*") if file.is_file()}

    def save_first_only(name, file, **kwargs):
        if file.name == "certificat.pdf":
            raise OSError("Storage unavailable")
        return original_save(name, file, **kwargs)

    with patch.object(storage, "save", side_effect=save_first_only):
        with pytest.raises(OSError, match="Storage unavailable"):
            ctx.api.post(
                reverse("logistique:logistique-purchase", args=[order.pk]),
                {
                    "action": "progression",
                    "etape": "transit",
                    "statut": "Transit",
                    "documents_originaux_files": originals(),
                },
                format="multipart",
            )
    assert not order.documents_originaux.exists()
    assert {file for file in tmp_path.rglob("*") if file.is_file()} == prior_files


@pytest.mark.parametrize("with_title", [False, True])
def test_approved_proforma_total_updates_only_unsubmitted_installments(
    purchase_context, with_title,
):
    ctx = purchase_context
    order = validated_dossier(
        ctx, condition="advance30_documentary70", total="40121.80", with_title=with_title,
    )
    original_amounts = list(
        order.echeances_paiement.order_by("pk").values_list("pk", "montant_prevu")
    )
    title_amount = order.montant_titre_importation
    response = ctx.api.post(
        reverse("logistique:logistique-purchase", args=[order.pk]),
        {
            "action": "demander_modification",
            "etape": "proforma",
            "remarque": "Le fournisseur a corrigé le total de la proforma.",
            "modifications": json.dumps({
                "action": "proforma",
                "condition_achat": order.condition_achat,
                "montant_proforma_fournisseur": "38888.89",
                "incoterm": "CFR",
            }),
            "proforma_fournisseur_file": pdf("proforma-revisee.pdf"),
        },
        format="multipart",
    )
    assert response.status_code == 200, response.data
    assert response.data["workflow"]["proforma_total_editable"] is True
    assert response.data["montant_proforma_fournisseur"] == "40121.80"
    changes = {change["field"]: change for change in response.data["change_requests"][0]["changes"]}
    assert changes["montant_proforma_fournisseur"]["after"] == "38888.89"
    assert "11666.67 EUR" in changes["echeancier_paiement"]["after"]
    assert "27222.22 EUR" in changes["echeancier_paiement"]["after"]
    assert list(order.echeances_paiement.order_by("pk").values_list("pk", "montant_prevu")) == original_amounts

    approved = purchase_post(
        ctx, order, "approuver_modification", client=authenticated(ctx.responsible),
        demande_id=order.change_requests.get().pk,
    )
    assert approved.status_code == 200, approved.data
    assert approved.data["montant_proforma_fournisseur"] == "38888.89"
    assert approved.data["workflow"]["etape_courante"] == "titre"
    assert [item["id"] for item in approved.data["echeancier_paiement"]] == [
        pk for pk, _ in original_amounts
    ]
    assert [item["montant_prevu"] for item in approved.data["echeancier_paiement"]] == [
        "11666.67", "27222.22",
    ]
    order.refresh_from_db()
    assert order.montant_titre_importation == title_amount
    assert order.proforma_fournisseur_file.name.endswith("/proforma-revisee.pdf")


@pytest.mark.parametrize("schedule_change", ["payment_requested", "percentage"])
def test_proforma_total_approval_rechecks_installments_during_review(
    purchase_context, schedule_change,
):
    ctx = purchase_context
    order = validated_dossier(ctx, condition="advance30_documentary70", total="40121.80")
    proposed = purchase_post(
        ctx, order, "demander_modification", etape="proforma",
        remarque="Corriger le total fournisseur.",
        modifications={
            "action": "proforma", "condition_achat": order.condition_achat,
            "montant_proforma_fournisseur": "38888.89",
        },
    )
    assert proposed.status_code == 200, proposed.data
    advance = order.echeances_paiement.get(declencheur="advance")
    before = advance.montant_prevu
    if schedule_change == "payment_requested":
        advance.demandee_le = timezone.now()
        advance.save(update_fields=["demandee_le"])
        expected_error = "montant_proforma_fournisseur"
    else:
        advance.pourcentage = 20
        advance.save(update_fields=["pourcentage"])
        order.echeances_paiement.filter(declencheur="documentary").update(pourcentage=80)
        expected_error = "modifications"
    approved = purchase_post(
        ctx, order, "approuver_modification", client=authenticated(ctx.responsible),
        demande_id=order.change_requests.get().pk,
    )
    assert approved.status_code == 400
    assert expected_error in approved.data["details"]
    order.refresh_from_db()
    advance.refresh_from_db()
    assert str(order.montant_proforma_fournisseur) == "40121.80"
    assert advance.montant_prevu == before
    assert order.change_requests.get().statut == "pending"


@pytest.mark.parametrize("activity_after_proposal", [None, "payment", "receipt"])
def test_revised_proforma_updates_the_selected_existing_line(
    purchase_context, activity_after_proposal,
):
    ctx = purchase_context
    order = validated_dossier(ctx, condition="advance30_documentary70", total="40121.80")
    original = order.lignes.get()
    duplicate = order.lignes.create(
        article=original.article,
        quantity=Decimal("104.800"),
        prix_achat=Decimal("0.00"),
        devise_prix_achat="EUR",
        expected_emplacement=original.expected_emplacement,
    )
    old_values = list(order.lignes.order_by("pk").values_list("pk", "quantity", "prix_achat"))
    lines = [
        {
            "id": row.pk, "article": row.article_id,
            "quantity": str(row.quantity) if row.pk == original.pk else "102.500",
            "prix_achat": str(row.prix_achat) if row.pk == original.pk else "2.50",
            "expected_emplacement": row.expected_emplacement_id,
        }
        for row in (duplicate, original)
    ]

    proposed = ctx.api.post(
        reverse("logistique:logistique-purchase", args=[order.pk]),
        {
            "action": "demander_modification",
            "etape": "proforma",
            "remarque": "Le fournisseur a ajusté le deuxième article.",
            "modifications": json.dumps({
                "action": "proforma", "condition_achat": order.condition_achat,
                "montant_proforma_fournisseur": "38888.89", "lignes": lines,
            }),
            "proforma_fournisseur_file": pdf("proforma-revisee.pdf"),
        },
        format="multipart",
    )
    assert proposed.status_code == 200, proposed.data
    assert proposed.data["workflow"]["proforma_lines_editable"] is True
    assert proposed.data["change_requests"][0]["totaux_proposes"] == {
        "articles": format(original.total_achat + Decimal("256.25"), ".2f"),
        "proforma": "38888.89", "devise": "EUR",
    }
    changes = proposed.data["change_requests"][0]["changes"]
    line_change = next(change for change in changes if change["field"] == "lignes")
    assert "104.800" in line_change["before"] and "102.500" in line_change["after"]
    assert list(order.lignes.order_by("pk").values_list("pk", "quantity", "prix_achat")) == old_values

    if activity_after_proposal == "payment":
        order.echeances_paiement.filter(declencheur="advance").update(demandee_le=timezone.now())
    if activity_after_proposal == "receipt":
        StockReceipt.objects.create(company=ctx.company, logistics_order=order, created_by=ctx.creator)
    approved = purchase_post(
        ctx, order, "approuver_modification", client=authenticated(ctx.responsible),
        demande_id=order.change_requests.get().pk,
    )

    if activity_after_proposal:
        assert approved.status_code == 400
        assert "lignes" in approved.data["details"]
        assert list(order.lignes.order_by("pk").values_list("pk", "quantity", "prix_achat")) == old_values
        assert order.change_requests.get().statut == "pending"
    else:
        assert approved.status_code == 200, approved.data
        assert approved.data["change_requests"][0]["statut"] == "applied"
        assert approved.data["montant_proforma_fournisseur"] == "38888.89"
        assert approved.data["workflow"]["etape_courante"] == "titre"
        assert approved.data["proforma_fournisseur_file"].endswith("/proforma-revisee.pdf")
        duplicate.refresh_from_db()
        assert str(duplicate.quantity) == "102.500"
        assert duplicate.prix_achat == Decimal("2.50")
        assert next(row for row in approved.data["lignes"] if row["id"] == duplicate.pk)["prix_achat"] == "2.50"
        assert str(duplicate.total_achat) == "256.25"
        assert list(order.lignes.order_by("pk").values_list("pk", flat=True)) == [original.pk, duplicate.pk]


def test_proforma_line_cost_overflow_returns_validation_error(purchase_context):
    ctx = purchase_context
    order = validated_dossier(ctx)
    line = order.lignes.get()
    response = purchase_post(
        ctx, order, "demander_modification", etape="proforma",
        remarque="Corriger le prix d’achat.",
        modifications={
            "action": "proforma", "condition_achat": order.condition_achat,
            "lignes": [{
                "id": line.pk, "article": line.article_id,
                "quantity": "10000.000", "prix_achat": "1000000.00",
            }],
        },
    )
    assert response.status_code == 400
    assert "montant maximal" in str(response.data["details"]["lignes"])
    assert not order.change_requests.exists()


@pytest.mark.parametrize("during_review", ["accept", "reject", "payment", "receipt", "line_added", "catalog_location"])
def test_propose_article_addition_and_removal(purchase_context, during_review):
    ctx = purchase_context
    order = validated_dossier(ctx)
    old = order.lignes.get()
    replacement = Article.objects.create(
        company=ctx.company, reference="BIDET-BC", designation="Mitigeur cuivre",
        emplacement=ctx.location, marque=ctx.brand, prix_achat=209, prix_vente=300,
    )
    data = {
        "action": "proforma", "condition_achat": order.condition_achat,
        "lignes_retirees": [old.pk],
        "lignes": [{"article": replacement.pk, "quantity": "2", "prix_achat": "209.00"}],
    }
    proposed = purchase_post(ctx, order, "demander_modification", etape="proforma",
                            remarque="Remplacer la référence erronée.", modifications=data)
    assert proposed.status_code == 200, proposed.data
    proposal = order.change_requests.get()
    assert order.lignes.get().pk == old.pk
    change = next(row for row in proposal.changes if row["field"] == "lignes")
    assert old.article_reference in change["before"] and replacement.reference in change["after"]
    assert proposed.data["change_requests"][0]["totaux_proposes"]["articles"] == "418.00"
    if during_review == "payment":
        order.echeances_paiement.update(demandee_le=timezone.now())
    elif during_review == "receipt":
        StockReceipt.objects.create(company=ctx.company, logistics_order=order, created_by=ctx.creator)
    elif during_review == "line_added":
        order.lignes.create(article=ctx.article, quantity=1, prix_achat=10)
    elif during_review == "catalog_location":
        replacement.emplacement = None
        replacement.save(update_fields=["emplacement"])
    decision = "refuser_modification" if during_review == "reject" else "approuver_modification"
    result = purchase_post(ctx, order, decision, client=authenticated(ctx.responsible), demande_id=proposal.pk)
    if during_review == "accept":
        assert result.status_code == 200, result.data
        new = order.lignes.get()
        assert new.article_id == replacement.pk and new.pk != old.pk
        assert new.expected_emplacement_id == ctx.location.pk
        assert new.article_reference == replacement.reference and new.designation == replacement.designation
        assert new.total_achat == Decimal("418.00") and result.data["cout_achat"] == "418.00"
    else:
        assert result.status_code == (200 if during_review == "reject" else 400), result.data
        assert order.lignes.filter(pk=old.pk).exists() and not order.lignes.filter(article=replacement).exists()


def test_add_article_retains_existing_row_and_rejects_implicit_deletion(purchase_context):
    ctx = purchase_context
    order = validated_dossier(ctx)
    old = order.lignes.get()
    new = {"article": ctx.article.pk, "quantity": "2", "prix_achat": "209"}
    retained = {"id": old.pk, "article": old.article_id, "quantity": str(old.quantity), "prix_achat": str(old.prix_achat)}
    def propose(lines, removed):
        return purchase_post(ctx, order, "demander_modification", etape="proforma", remarque="Ajouter un article.",
            modifications={"action": "proforma", "condition_achat": order.condition_achat,
                           "lignes": lines, "lignes_retirees": removed})
    for lines, removals in [([new], []), ([retained, new], [old.pk]), ([retained, retained], []),
                            ([new], [old.pk + 9999]), ([new], [old.pk, old.pk]), ([], [old.pk])]:
        assert propose(lines, removals).status_code == 400
        assert not order.change_requests.exists()
    result = propose([retained, new], [])
    assert result.status_code == 200, result.data
    result = purchase_post(ctx, order, "approuver_modification", client=authenticated(ctx.responsible),
                           demande_id=order.change_requests.get().pk)
    assert result.status_code == 200, result.data
    assert order.lignes.count() == 2 and order.lignes.filter(pk=old.pk).exists()


@pytest.mark.parametrize(("condition", "expected"), [
    ("advance100", [(100, "Virement", "advance", "6135.21")]),
    ("documentary100", [(100, "Remise documentaire", "documentary", "6135.21")]),
    ("shipment100", [(100, "Virement", "shipment", "6135.21")]),
    ("receipt100", [(100, "Virement", "receipt", "6135.21")]),
    ("advance30_lc70", [(30, "Virement", "advance", "1840.56"), (70, "LC", "scheduled", "4294.65")]),
    ("advance30_documentary70", [(30, "Virement", "advance", "1840.56"), (70, "Remise documentaire", "documentary", "4294.65")]),
    ("advance30_transfer70", [(30, "Virement", "advance", "1840.56"), (70, "Virement", "scheduled", "4294.65")]),
])
def test_correct_purchase_condition_through_approval(purchase_context, condition, expected):
    ctx = purchase_context
    original = "advance30_transfer70" if condition != "advance30_transfer70" else "advance100"
    order = validated_dossier(ctx, condition=original, total="6135.21")
    before = list(order.echeances_paiement.order_by("pk").values_list("pk", "declencheur"))
    result = purchase_post(ctx, order, "demander_modification", etape="proforma", remarque="Nouvelles conditions.",
                           modifications={"action": "proforma", "condition_achat": condition})
    assert result.status_code == 200, result.data
    assert result.data["condition_achat"] == original
    assert result.data["workflow"]["proforma_condition_editable"] is True
    assert list(order.echeances_paiement.order_by("pk").values_list("pk", "declencheur")) == before
    item = order.change_requests.get()
    assert {row["field"] for row in item.changes} >= {"condition_achat", "echeancier_paiement"}
    result = purchase_post(ctx, order, "approuver_modification", client=authenticated(ctx.responsible), demande_id=item.pk)
    assert result.status_code == 200, result.data
    order.refresh_from_db()
    assert order.condition_achat == condition
    assert [(x.pourcentage, x.methode_paiement, x.declencheur, str(x.montant_prevu))
            for x in order.echeances_paiement.order_by("pk")] == expected
    if original.startswith("advance30") and condition.startswith("advance30"):
        assert order.echeances_paiement.get(declencheur="advance").pk == before[0][0]


@pytest.mark.parametrize("intervention", ["none", "payment", "due_date", "reject"])
def test_recheck_purchase_condition_and_total_at_decision(purchase_context, intervention):
    ctx = purchase_context
    order = validated_dossier(ctx, condition="advance100", total="100.00")
    old = order.echeances_paiement.get()
    data = {"action": "proforma", "condition_achat": "advance30_lc70", "montant_proforma_fournisseur": "100.05"}
    result = purchase_post(ctx, order, "demander_modification", etape="proforma", remarque="Nouvel accord.", modifications=data)
    assert result.status_code == 200, result.data
    if intervention == "payment":
        order.echeances_paiement.update(demandee_le=timezone.now())
    if intervention == "due_date":
        order.echeances_paiement.update(date_echeance=timezone.localdate())
    action = "refuser_modification" if intervention == "reject" else "approuver_modification"
    result = purchase_post(ctx, order, action, client=authenticated(ctx.responsible), demande_id=order.change_requests.get().pk)
    order.refresh_from_db()
    if intervention == "none":
        assert result.status_code == 200, result.data
        assert [row.montant_prevu for row in order.echeances_paiement.order_by("pk")] == [Decimal("30.02"), Decimal("70.03")]
        assert order.methode_paiement == "LC" and order.avance_pourcentage == 30
    else:
        assert result.status_code == (200 if intervention == "reject" else 400), result.data
        assert order.condition_achat == "advance100" and order.montant_proforma_fournisseur == 100
        assert order.echeances_paiement.get().pk == old.pk


def test_new_terms_and_amount_invalidate_open_payment_forms(purchase_context):
    ctx = purchase_context
    order = validated_dossier(ctx, condition="advance30_documentary70", total="100.00")
    old_ids = set(order.echeances_paiement.values_list("pk", flat=True))
    result = purchase_post(ctx, order, "demander_modification", etape="proforma", remarque="Montant et échéancier révisés.",
                           modifications={"action": "proforma", "condition_achat": "advance30_lc70",
                                          "montant_proforma_fournisseur": "200.00"})
    assert result.status_code == 200, result.data
    result = purchase_post(ctx, order, "approuver_modification", client=authenticated(ctx.responsible),
                           demande_id=order.change_requests.get().pk)
    assert result.status_code == 200, result.data
    assert not order.echeances_paiement.filter(pk__in=old_ids).exists()
    assert order.echeances_paiement.get(declencheur="advance").montant_prevu == 60


def test_legacy_rounded_schedule_can_move_to_a_single_installment(purchase_context):
    ctx = purchase_context
    order = validated_dossier(ctx, condition="advance30_documentary70", total="0.01")
    assert order.echeances_paiement.get().pourcentage == 70
    result = purchase_post(ctx, order, "demander_modification", etape="proforma", remarque="Paiement à la réception.",
                           modifications={"action": "proforma", "condition_achat": "receipt100"})
    assert result.status_code == 200, result.data
    assert result.data["workflow"]["proforma_condition_editable"] is True
    result = purchase_post(ctx, order, "approuver_modification", client=authenticated(ctx.responsible),
                           demande_id=order.change_requests.get().pk)
    assert result.status_code == 200, result.data
    installment = order.echeances_paiement.get()
    assert (installment.pourcentage, installment.montant_prevu) == (100, Decimal("0.01"))
