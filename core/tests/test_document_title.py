from datetime import date

import pytest
from reportlab.platypus import Paragraph, Table

from article.models import Article
from bon_de_livraison.views import BonDeLivraisonPDFGenerator
from client.models import Client
from company.models import Company
from devi.views import DeviPDFGenerator
from facture_avoir.views import FactureAvoirPDFGenerator
from facture_client.views import FactureClientPDFGenerator
from facture_proforma.views import FactureProFormaPDFGenerator


@pytest.mark.django_db
@pytest.mark.parametrize(
    "app, number_field, date_field, generator_type",
    [
        ("devi", "numero_devis", "date_devis", DeviPDFGenerator),
        (
            "facture_proforma",
            "numero_facture",
            "date_facture",
            FactureProFormaPDFGenerator,
        ),
        ("facture_client", "numero_facture", "date_facture", FactureClientPDFGenerator),
        ("facture_avoir", "numero_avoir", "date_avoir", FactureAvoirPDFGenerator),
        (
            "bon_de_livraison",
            "numero_bon_livraison",
            "date_bon_livraison",
            BonDeLivraisonPDFGenerator,
        ),
    ],
)
@pytest.mark.parametrize("company_name", ["Société de test", "IMMOBILIERE NECTAR"])
def test_title_is_optional_translatable_and_precedes_line_items(
    app, number_field, date_field, generator_type, company_name, settings, tmp_path
):
    from django.apps import apps
    from django.urls import resolve, reverse
    from ai_assistant.pdf_translation import own_sources

    settings.AI_PDF_TRANSLATION_ENABLED = False
    company = Company.objects.create(raison_sociale=company_name, ICE="TITLE-QA")
    client = Client.objects.create(
        company=company,
        code_client="TITLE-QA",
        client_type="PM",
        raison_sociale="Client de test",
    )
    # Look up the document from the same app as its PDF generator.
    model_name = generator_type.__name__.removesuffix("PDFGenerator")
    doc = apps.get_model(app, model_name).objects.create(
        company=company,
        client=client,
        **{number_field: "0001/26", date_field: date(2026, 12, 30)},
    )
    article = Article.objects.create(
        company=company,
        reference="TEST-001",
        designation="Article de démonstration",
    )
    relation = doc._meta.get_field("lignes")
    relation.related_model.objects.create(
        **{
            relation.field.name: doc,
            "article": article,
            "quantity": 2,
            "prix_achat": 50,
            "prix_vente": 100,
        }
    )
    doc.refresh_from_db()
    assert doc.titre == ""
    assert generator_type(doc, company)._document_title_elements() == []

    url = reverse(f"{app}:{app.replace('_', '-')}-list-create")
    view = resolve(url).func.cls
    assert not view.create_serializer_class().fields["titre"].required
    update = view.detail_serializer_class(
        doc,
        data={"titre": "Travaux <phase A> & installation", "client": client.pk},
        partial=True,
    )
    assert update.is_valid(), update.errors
    update.save()
    doc.refresh_from_db()
    assert view.list_serializer_class(doc).data["titre"] == doc.titre
    assert (
        view.detail_serializer_class(doc).data["titre"]
        == "Travaux <phase A> & installation"
    )
    assert any(item.text == doc.titre for item in own_sources(doc, company))

    pdf = generator_type(doc, company)
    elements = pdf._build_content()
    title_index = next(
        index
        for index, element in enumerate(elements)
        if isinstance(element, Paragraph)
        and element.getPlainText().startswith("Titre : ")
    )
    assert elements[title_index].getPlainText() == "Titre : " + doc.titre
    assert isinstance(elements[title_index + 1], Table)
    response = pdf.generate_pdf()
    assert response.content.startswith(b"%PDF-")
    (tmp_path / f"{app}.pdf").write_bytes(response.content)

    pdf_nl = generator_type(doc, company, language="nl")
    pdf_nl._text_translations[doc.titre] = "Werkfase & installatie"
    title = pdf_nl._document_title_elements()[0]
    assert title.getPlainText() == "Titel: Werkfase & installatie"


@pytest.mark.django_db
def test_quote_title_is_carried_through_conversions():
    from devi.models import Devi, DeviLine

    company = Company.objects.create(raison_sociale="Conversion QA", ICE="TITLE-CONV")
    client = Client.objects.create(
        company=company,
        code_client="TITLE-CONV",
        client_type="PM",
        raison_sociale="Client QA",
    )
    article = Article.objects.create(
        company=company, reference="CONV-001", designation="Article de démonstration"
    )
    quote = Devi.objects.create(
        company=company,
        client=client,
        numero_devis="0001/26",
        date_devis=date(2026, 12, 30),
        statut="Accepté",
        titre="Fourniture et pose",
    )
    DeviLine.objects.create(
        devis=quote, article=article, quantity=1, prix_achat=50, prix_vente=100
    )
    proforma = quote.convert_to_facture_proforma("0001/26", None)
    proforma.statut = "Accepté"
    proforma.save(update_fields=["statut"])
    invoice = proforma.convert_to_facture_client("0001/26", None)
    invoice.statut = "Envoyé"
    invoice.save(update_fields=["statut"])
    delivery = invoice.convert_to_bon_de_livraison("0001/26", None)
    assert proforma.titre == invoice.titre == delivery.titre == quote.titre
