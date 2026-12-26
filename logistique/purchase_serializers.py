from decimal import Decimal

from django.utils import timezone
from rest_framework import serializers

from account.models import Membership
from article.models import Article
from article.serializers import ConditionnementSerializer
from parameter.models import Emplacement, Marque
from stock.services import is_product

from .models import LogisticsSupplier
from .purchase import CONDITIONS, validate_condition
from .serializers import (
    LogisticsSupplierProformaReviewSerializer,
    validate_logistics_document,
)


class PurchaseDossierSerializer(serializers.Serializer):
    fournisseur_record = serializers.IntegerField(
        min_value=1, required=False, allow_null=True
    )
    fournisseur = serializers.CharField(
        max_length=255, required=False, allow_blank=False
    )
    fournisseur_email = serializers.EmailField(required=False, allow_blank=True)
    marque = serializers.IntegerField(min_value=1, required=False, allow_null=True)
    responsable = serializers.IntegerField(min_value=1, required=False, allow_null=True)
    date_prevue = serializers.DateField(required=False, allow_null=True)
    date_commande_client = serializers.DateField(required=False, allow_null=True)

    def validate(self, attrs):
        company = self.context["company_id"]
        order = self.context.get("order")
        supplier = getattr(order, "fournisseur_record", None)
        supplier_id = attrs.get("fournisseur_record")
        if not supplier_id and attrs.get("fournisseur"):
            supplier = LogisticsSupplier.objects.filter(
                company_id=company, nom__iexact=attrs["fournisseur"]
            ).first()
            if supplier:
                attrs["fournisseur_record"] = supplier
        if supplier_id:
            supplier = LogisticsSupplier.objects.filter(
                company_id=company, pk=supplier_id
            ).first()
            if not supplier:
                raise serializers.ValidationError(
                    {
                        "fournisseur_record": "Ce fournisseur n’appartient pas à cette société."
                    }
                )
            attrs["fournisseur_record"] = supplier
            attrs.setdefault("fournisseur", supplier.nom)
            attrs.setdefault("fournisseur_email", supplier.email)
            if attrs["fournisseur"].casefold() != supplier.nom.casefold():
                raise serializers.ValidationError(
                    {
                        "fournisseur_record": "Choisissez le fournisseur correspondant au nom saisi."
                    }
                )
        if self.context.get("create") and not attrs.get("fournisseur"):
            raise serializers.ValidationError(
                {"fournisseur": "Renseignez le fournisseur."}
            )
        if (
            attrs.get("responsable")
            and not Membership.objects.filter(
                company_id=company, user_id=attrs["responsable"], user__is_active=True
            ).exists()
        ):
            raise serializers.ValidationError(
                {"responsable": "Ce responsable n’appartient pas à cette société."}
            )
        if (
            attrs.get("responsable")
            and not Membership.objects.filter(
                company_id=company,
                user_id=attrs["responsable"],
                role__name__in=["Caissier", "Commercial", "Logistique"],
            ).exists()
        ):
            raise serializers.ValidationError(
                {
                    "responsable": "Choisissez un responsable autorisé à modifier les dossiers logistiques."
                }
            )
        if (
            attrs.get("marque")
            and not Marque.objects.filter(
                company_id=company, pk=attrs["marque"]
            ).exists()
        ):
            raise serializers.ValidationError(
                {"marque": "Cette marque n’appartient pas à cette société."}
            )
        brand_id = attrs.get("marque", getattr(order, "marque_id", None))
        if supplier and brand_id and not supplier.marques.filter(pk=brand_id).exists():
            raise serializers.ValidationError(
                {"marque": "Cette marque n’appartient pas au fournisseur sélectionné."}
            )
        return attrs


class PurchaseLineSerializer(serializers.Serializer):
    conditionnement = ConditionnementSerializer(required=False)
    colis = serializers.IntegerField(min_value=1, required=False, write_only=True)
    id = serializers.IntegerField(min_value=1, required=False)
    article = serializers.IntegerField(min_value=1)
    quantity = serializers.DecimalField(
        max_digits=10, decimal_places=3, min_value=Decimal("0.001")
    )
    prix_achat = serializers.DecimalField(
        max_digits=12, decimal_places=4, min_value=Decimal("0")
    )
    expected_emplacement = serializers.IntegerField(
        min_value=1, required=False, allow_null=True
    )

    def validate(self, attrs):
        # Automated supplier imports can provide both area and box count.
        boxes = attrs.pop("colis", None)
        if boxes is not None:
            per_box = attrs["quantity"] / boxes
            if per_box != per_box.quantize(Decimal("0.001")):
                raise serializers.ValidationError({"colis": "Quantité par colis non représentable à trois décimales."})
            selected = attrs.get("conditionnement")
            if selected and Decimal(selected["quantite"]) != per_box:
                raise serializers.ValidationError({"colis": "Le nombre de colis ne correspond pas au conditionnement."})
            attrs["quantite_par_colis"] = format(per_box, ".3f")
        return attrs


class PurchaseProformaSerializer(LogisticsSupplierProformaReviewSerializer):
    condition_achat = serializers.ChoiceField(choices=list(CONDITIONS), required=True)
    lignes = serializers.JSONField(required=False)
    lignes_retirees = serializers.JSONField(required=False, write_only=True)
    origine_marchandise = serializers.CharField(
        required=False, allow_blank=True, max_length=255
    )
    nature_marchandise = serializers.CharField(
        required=False, allow_blank=True, max_length=255
    )
    poids_net = serializers.DecimalField(
        required=False, max_digits=10, decimal_places=2, min_value=0
    )
    poids_brut = serializers.DecimalField(
        required=False, max_digits=10, decimal_places=2, min_value=0
    )
    volume = serializers.DecimalField(
        required=False, max_digits=10, decimal_places=3, min_value=0
    )

    def validate_lignes_retirees(self, value):
        return serializers.ListField(child=serializers.IntegerField(min_value=1)).run_validation(value)

    def validate(self, attrs):
        order = self.context["order"]
        attrs["conditions_paiement"] = CONDITIONS[attrs["condition_achat"]][0]
        attrs = super().validate(attrs)
        if not any(
            attrs.get(field, getattr(order, field))
            for field in (
                "ecart_prix_proforma",
                "ecart_quantite_proforma",
                "ecart_autre_proforma",
            )
        ):
            attrs["notes_ecarts_proforma"] = ""
        validate_condition(
            attrs["condition_achat"],
            attrs.get(
                "montant_proforma_fournisseur", order.montant_proforma_fournisseur
            ),
        )
        raw_lines = attrs.get("lignes")
        if raw_lines is not None:
            lines = PurchaseLineSerializer(data=raw_lines, many=True, allow_empty=False)
            lines.is_valid(raise_exception=True)
            article_ids = {line["article"] for line in lines.validated_data}
            if Article.objects.filter(
                pk__in=article_ids, company_id=order.company_id
            ).count() != len(article_ids):
                raise serializers.ValidationError(
                    {
                        "lignes": "Un article est introuvable ou appartient à une autre société."
                    }
                )
            location_ids = {
                line["expected_emplacement"]
                for line in lines.validated_data
                if line.get("expected_emplacement")
            }
            if Emplacement.objects.filter(
                pk__in=location_ids, company_id=order.company_id
            ).count() != len(location_ids):
                raise serializers.ValidationError(
                    {"lignes": "Un emplacement appartient à une autre société."}
                )
            articles = Article.objects.filter(pk__in=article_ids).select_related(
                "emplacement"
            )
            if any(
                article.emplacement_id
                and article.emplacement.company_id != order.company_id
                for article in articles
            ):
                raise serializers.ValidationError(
                    {
                        "lignes": "L’emplacement par défaut d’un article appartient à une autre société."
                    }
                )
            attrs["lignes"] = lines.validated_data
        elif not order.lignes.exists():
            raise serializers.ValidationError(
                {
                    "lignes": "Ajoutez les articles, quantités et prix de la proforma fournisseur."
                }
            )
        return attrs


class PurchaseProgressSerializer(serializers.Serializer):
    cout_achat_mad = serializers.DecimalField(
        required=False, allow_null=True, max_digits=12, decimal_places=2, min_value=0
    )
    autres_frais_virement_actif = serializers.BooleanField(required=False)
    autres_frais_virement = serializers.DecimalField(
        required=False, max_digits=12, decimal_places=2, min_value=0
    )
    description_frais_virement = serializers.CharField(
        required=False, allow_blank=True, max_length=1000
    )
    autres_frais_cash_actif = serializers.BooleanField(required=False)
    autres_frais_cash = serializers.DecimalField(
        required=False, max_digits=12, decimal_places=2, min_value=0
    )
    description_frais_cash = serializers.CharField(
        required=False, allow_blank=True, max_length=1000
    )
    bon_reception_file = serializers.FileField(
        required=False, validators=[validate_logistics_document]
    )
    date_debut_production = serializers.DateField(required=False, allow_null=True)
    date_expedition_prevue = serializers.DateField(required=False, allow_null=True)
    confirmer_production = serializers.BooleanField(required=False)
    date_expedition_reelle = serializers.DateField(required=False, allow_null=True)
    date_arrivee_maroc = serializers.DateField(required=False, allow_null=True)
    documents_remis_banque_le = serializers.DateField(required=False, allow_null=True)
    date_reelle = serializers.DateField(required=False, allow_null=True)
    remarque = serializers.CharField(required=False, allow_blank=True)
    statut = serializers.ChoiceField(
        required=False,
        choices=[
            "Production",
            "Expédition",
            "Transit",
            "Dédouanement",
            "Réception locale",
            "Livraison client",
            "Clôture",
        ],
    )
    transport = serializers.CharField(required=False, allow_blank=True, max_length=100)
    documents_originaux_requis = serializers.BooleanField(required=False)
    statut_documents_originaux = serializers.ChoiceField(
        required=False,
        choices=["", "Demandé", "Réceptionné", "Retourné pour correction", "Refusé"],
    )
    documents_originaux_file = serializers.FileField(
        required=False, validators=[validate_logistics_document]
    )
    justificatifs_file = serializers.FileField(
        required=False, validators=[validate_logistics_document]
    )
    cout_transport = serializers.DecimalField(
        required=False, max_digits=12, decimal_places=2, min_value=0
    )
    frais_transit = serializers.DecimalField(
        required=False, max_digits=12, decimal_places=2, min_value=0
    )
    frais_douane = serializers.DecimalField(
        required=False, max_digits=12, decimal_places=2, min_value=0
    )
    tva = serializers.DecimalField(
        required=False, max_digits=12, decimal_places=2, min_value=0
    )
    livraison_locale = serializers.DecimalField(
        required=False, max_digits=12, decimal_places=2, min_value=0
    )
    autres_frais = serializers.DecimalField(
        required=False, max_digits=12, decimal_places=2, min_value=0
    )

    def validate(self, attrs):
        order = self.context["order"]
        for kind in ("virement", "cash"):
            enabled = attrs.get(
                f"autres_frais_{kind}_actif",
                getattr(order, f"autres_frais_{kind}_actif"),
            )
            supplied = {
                f"autres_frais_{kind}_actif",
                f"autres_frais_{kind}",
                f"description_frais_{kind}",
            } & attrs.keys()
            if supplied and not enabled:
                attrs[f"autres_frais_{kind}"] = Decimal("0.00")
                attrs[f"description_frais_{kind}"] = ""
        today = timezone.localdate()
        for field in (
            "date_expedition_reelle",
            "date_arrivee_maroc",
            "documents_remis_banque_le",
            "date_reelle",
        ):
            if attrs.get(field) and attrs[field] > today:
                raise serializers.ValidationError(
                    {field: "Une date réelle ne peut pas être dans le futur."}
                )
            if (
                field in attrs
                and getattr(order, field)
                and attrs[field] != getattr(order, field)
                and not self.context.get("approved_correction")
            ):
                raise serializers.ValidationError(
                    {field: "Cette date réelle est déjà enregistrée dans l’historique."}
                )
        planned = attrs.get("date_expedition_prevue", order.date_expedition_prevue)
        shipped = attrs.get("date_expedition_reelle", order.date_expedition_reelle)
        start = attrs.get("date_debut_production", order.date_debut_production)
        # Older dossiers have a confirmation timestamp but no known supplier start.
        # Require the business date when confirming or correcting preparation only.
        editing_preparation = (
            "date_expedition_prevue" in attrs or "date_debut_production" in attrs
        )
        if not start and (
            attrs.get("confirmer_production")
            or (order.production_confirmee_le and editing_preparation)
        ):
            raise serializers.ValidationError(
                {"date_debut_production": "Renseignez la date de début de production."}
            )
        if start and start > today:
            raise serializers.ValidationError(
                {
                    "date_debut_production": "Le début de production ne peut pas être dans le futur."
                }
            )
        if start and planned and planned < start:
            raise serializers.ValidationError(
                {
                    "date_expedition_prevue": "La date d’expédition prévue ne peut pas précéder le début de production."
                }
            )
        if start and shipped and shipped < start:
            if editing_preparation:
                raise serializers.ValidationError(
                    {
                        "date_debut_production": "Le début de production ne peut pas être postérieur à l’expédition réelle."
                    }
                )
            raise serializers.ValidationError(
                {
                    "date_expedition_reelle": "La date réelle d’expédition ne peut pas précéder le début de production."
                }
            )
        old_plan_overdue = bool(
            order.date_expedition_prevue
            and order.date_expedition_prevue < today
            and not order.date_expedition_reelle
        )
        delay = bool(
            planned
            and ((shipped and shipped > planned) or (not shipped and planned < today))
        )
        existing_explanation = order.process_notes.filter(
            remarque__startswith=f"Retard d’expédition ({order.date_expedition_prevue}) :"
        ).exists()
        changed_plan = (
            "date_expedition_prevue" in attrs
            and planned != order.date_expedition_prevue
        )
        newly_shipped_late = (
            "date_expedition_reelle" in attrs
            and not order.date_expedition_reelle
            and delay
        )
        if (
            (old_plan_overdue and changed_plan)
            or (delay and (not existing_explanation or newly_shipped_late))
        ) and not attrs.get("remarque", "").strip():
            raise serializers.ValidationError(
                {"remarque": "Expliquez le retard d’expédition dans une remarque."}
            )
        received = attrs.get("date_reelle", order.date_reelle)
        if received and (not shipped or received < shipped):
            raise serializers.ValidationError(
                {"date_reelle": "La réception doit suivre l’expédition."}
            )
        arrival = attrs.get("date_arrivee_maroc", order.date_arrivee_maroc)
        if arrival and (not shipped or arrival < shipped):
            raise serializers.ValidationError(
                {"date_arrivee_maroc": "L’arrivée au Maroc doit suivre l’expédition."}
            )
        if (
            "date_reelle" in attrs
            and order.company.stock_management_enabled
            and any(is_product(line.article) for line in order.lignes.all())
        ):
            raise serializers.ValidationError(
                {
                    "date_reelle": "La réception réelle est enregistrée lors de la validation des quantités reçues."
                }
            )
        return attrs


class PurchasePaymentRequestSerializer(serializers.Serializer):
    echeance_id = serializers.IntegerField(min_value=1)
    date_echeance = serializers.DateField()
