import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from rest_framework.exceptions import ValidationError

from logistique.serializers import LogisticsSupplierProformaReviewSerializer
from logistique.tests.helpers import create_dossier

TWENTY_MEBIBYTES = 20 * 1024 * 1024


def document(size):
    header = b"%PDF-1.4\n"
    return SimpleUploadedFile(
        "document.pdf", header + b" " * (size - len(header)), "application/pdf"
    )


@pytest.mark.django_db
def test_logistics_attachment_accepts_20_mb_and_rejects_an_extra_byte(purchase_context):
    ctx = purchase_context
    order = create_dossier(ctx)
    url = reverse("logistique:logistique-process-note-create", args=[order.pk])

    accepted = ctx.api.post(
        url,
        {"remarque": "Pièce jointe de test", "fichier": document(TWENTY_MEBIBYTES)},
        format="multipart",
    )
    assert accepted.status_code == 201, accepted.data
    assert order.process_notes.get().fichier.size == TWENTY_MEBIBYTES

    rejected = ctx.api.post(
        url,
        {"remarque": "Trop volumineux", "fichier": document(TWENTY_MEBIBYTES + 1)},
        format="multipart",
    )
    assert rejected.status_code == 400, rejected.data
    assert "20 Mo" in str(rejected.data["details"]["fichier"])
    assert order.process_notes.count() == 1


def test_historical_proforma_uses_the_same_file_size_limit():
    serializer = LogisticsSupplierProformaReviewSerializer()
    upload = SimpleUploadedFile("proforma.pdf", b"%PDF-1.4", "application/pdf")
    upload.size = TWENTY_MEBIBYTES
    assert serializer.validate_proforma_fournisseur_file(upload) is upload
    upload.size += 1
    with pytest.raises(ValidationError, match="20 Mo"):
        serializer.validate_proforma_fournisseur_file(upload)
