import csv
from decimal import Decimal
from io import BytesIO, StringIO

import openpyxl
import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from rest_framework.test import APIClient

from account.models import CustomUser, Membership, Role
from account.tasks import send_csv_example_email
from article.import_fields import ARTICLE_IMPORT_FIELDS, PACKAGE_EXAMPLE
from article.models import Article
from company.models import Company
from parameter.models import Marque

pytestmark = pytest.mark.django_db


@pytest.fixture
def importer():
    user = CustomUser.objects.create_user(email="import@example.invalid", password="test")
    company = Company.objects.create(
        raison_sociale="Imports", ICE="IMP-012", stock_management_enabled=True
    )
    Membership.objects.create(
        user=user, company=company, role=Role.objects.get_or_create(name="Caissier")[0]
    )
    client = APIClient()
    client.force_authenticate(user=user)

    def upload(content, filename="import.csv"):
        if isinstance(content, str):
            content = content.encode("utf-8")
        return client.post(
            reverse("article:article-import"),
            {"file": SimpleUploadedFile(filename, content), "company_id": company.pk},
            format="multipart",
        )

    return user, upload


@pytest.mark.parametrize("suffix", ["csv", "xlsx"])
def test_generated_attachments_import_through_the_real_endpoint(importer, mailoutbox, suffix):
    user, upload = importer
    send_csv_example_email.run(user.pk, user.email)
    message, = mailoutbox
    assert message.body.count("<!DOCTYPE") == 1
    assert PACKAGE_EXAMPLE in message.body and "Colis=5,12" in message.body
    assert "120 TTC donne 100 HT" in message.body
    files = {attachment.filename: attachment.content for attachment in message.attachments}
    assert set(files) == {"modele_articles.csv", "modele_articles.xlsx"}
    headers = files["modele_articles.csv"].strip().split(";")
    assert headers == list(ARTICLE_IMPORT_FIELDS)
    assert {field.name for field in Article._meta.fields} - set(headers) == {
        "id", "company", "photo", "date_created", "date_updated", "archived"
    }
    for header in headers:
        assert message.body.count(f'class="field-name">{header}<') == 1
    book = openpyxl.load_workbook(BytesIO(files["modele_articles.xlsx"]))
    sheet = book.active
    assert sheet.max_row == 1
    assert [cell.value for cell in sheet[1]] == headers
    assert PACKAGE_EXAMPLE in sheet[1][-1].comment.text
    assert sheet.data_validations.dataValidation[0].formula1 == '"HT,TTC"'
    data = dict(
        reference="T-001", designation="Dalle", marque="Essai", unite="m²",
        type_article="Produit", emplacement="Dépôt", conditionnements="Colis=5,12 | Lot=12.345",
        stock_minimum="2,125", prix_vente_base="ttc", prix_vente="120,00", tva=20,
        remarque="Avec découpe, finition mate",
    )
    if suffix == "csv":
        file = StringIO(files["modele_articles.csv"])
        file.seek(0, 2)
        csv.DictWriter(file, fieldnames=headers, delimiter=";").writerow(data)
        payload = file.getvalue()
    else:
        data.update(prix_vente=120, stock_minimum=2.125)
        sheet.append([data.get(key) for key in headers])
        buf = BytesIO()
        book.save(buf)
        payload = buf.getvalue()
    book.close()
    response = upload(payload, "articles." + suffix)
    assert response.status_code == 200, response.data
    item = Article.objects.get(reference="T-001")
    assert item.prix_vente == 100 and item.prix_vente_base == "TTC"
    assert item.stock_minimum == Decimal("2.125")
    assert item.stock_balances.get().physical_quantity == 0
    assert item.remarque == data["remarque"]
    assert item.conditionnements == [
        {"nom": "Colis", "quantite": "5.120"},
        {"nom": "Lot", "quantite": "12.345"},
    ]


@pytest.mark.parametrize(("stored", "format_code", "rate", "net"), [
    (0.2, "0%", "20", "100.00"),
    (0.2, "0.0%", "20", "100.00"),
    (0.2, "0.00", "0.2", "119.76"),
    (20, '0.0"%"', "20", "100.00"),
    (20, r"0.0\%", "20", "100.00"),
    ("20 %", "General", "20", "100.00"),
])
def test_excel_vat_as_displayed(importer, stored, format_code, rate, net):
    _, upload = importer
    book = openpyxl.Workbook()
    sheet = book.active
    sheet.append(["designation", "marque", "prix_vente", "prix_vente_base", "TVA"])
    sheet.append(["Test TVA", "Essai", 120, "TTC", stored])
    sheet["E2"].number_format = format_code
    buf = BytesIO()
    book.save(buf)
    book.close()
    response = upload(buf.getvalue(), "taux.xlsx")
    assert response.status_code == 200, response.data
    item = Article.objects.get()
    assert (item.tva, item.prix_vente) == (Decimal(rate), Decimal(net))


def test_legacy_headers_and_ht_ttc_rounding(importer):
    _, upload = importer
    result = upload("designation,marque,prix_vente\nSimple,Marque,120.00\n")
    assert result.status_code == 200
    item = Article.objects.get(designation="Simple")
    assert item.conditionnements == [] and item.stock_minimum == 0
    assert item.prix_vente_base == "HT" and item.prix_vente == 120
    result = upload(
        "designation,marque,prix_vente,prix_vente_base,tva,unite,conditionnements\n"
        'TTC,Marque,1.23,TTC,20,m²,"Colis=5,12"\n'
        "Net,Marque,120,HT,20,,\n"
        "Sans TVA,Marque,120,TTC,0,,\n"
    )
    assert result.status_code == 200, result.data
    assert Article.objects.get(designation="TTC").prix_vente == Decimal("1.03")
    assert Article.objects.get(designation="Net").prix_vente == 120
    assert Article.objects.get(designation="Sans TVA").prix_vente == 120


@pytest.mark.parametrize("column,value", [
    ("conditionnements", "Carton"),
    ("conditionnements", "Carton=0"),
    ("conditionnements", "Carton=1,1234"),
    ("conditionnements", "Carton=1 | carton=2"),
    ("conditionnements", "Carton=2|"),
    ("conditionnements", "Carton=1;Bac=2"),
    ("stock_minimum", "-1"),
    ("stock_minimum", "2,1234"),
    ("stock_minimum", "9999999999"),
    ("prix_vente_base", "TVA"),
    ("prix_vente", "NaN"),
    ("prix_vente", "-120"),
    ("prix_achat", "100000000"),
    ("tva", "-100"),
])
def test_invalid_import_reports_row_without_creating_records(importer, column, value):
    _, upload = importer
    result = upload(f"designation;marque;unite;emplacement;{column}\nTest;Essai;m²;Dépôt;{value}\n")
    assert result.status_code == 400 and result.data["created"] == 0
    assert result.data["details"]["errors"][0]["row"] == 2
    assert not Article.objects.exists() and not Marque.objects.exists()


def test_invalid_products_do_not_prevent_other_rows_from_importing(importer):
    _, upload = importer
    response = upload(
        "designation;type_article;marque;unite;conditionnements;stock_minimum\n"
        "Pose;Service;A;Pièce;Colis=5;0\n"
        "Dalle;Produit;B;;Colis=5;0\n"
        "Test;Produit;C;Pièce;;1\n"
        "Service;Service;D;;;0\n"
    )
    assert response.status_code == 207 and response.data["created"] == 1
    assert [error["row"] for error in response.data["errors"]] == [2, 3, 4]
    assert Article.objects.get().marque.nom == "D"
