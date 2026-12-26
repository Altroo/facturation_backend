from collections.abc import Iterable, Sized
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any, cast

from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from rest_framework import serializers

from account.models import Membership
from core.constants import CURRENCY_CHOICES
from parameter.models import Marque

from .compatibility import can_adopt_supplier_workflow
from .history import event_value_dates
from .models import (
    LogisticsOrder,
    LogisticsOrderEvent,
    LogisticsOrderLine,
    LogisticsDocumentaryCredit,
    LogisticsPaymentInstallment,
    LogisticsProcessNote,
    LogisticsSupplier,
    purchase_price_text,
)
from .purchase import validate_purchase_transition, workflow_summary

ALLOWED_DOCUMENT_EXTENSIONS = {
    ".pdf",
    ".doc",
    ".docx",
    ".xls",
    ".xlsx",
    ".jpg",
    ".jpeg",
    ".png",
}
ALLOWED_DOCUMENT_CONTENT_TYPES = {
    "application/pdf",
    "application/msword",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "application/vnd.ms-excel",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "image/jpeg",
    "image/png",
}
MAX_DOCUMENT_FILE_SIZE = 10 * 1024 * 1024

LOGISTICS_IMPORT_TITLE_FIELDS = frozenset(
    {
        "numero_domiciliation",
        "banque",
        "montant_titre_importation",
        "devise_titre_importation",
        "date_titre_importation",
        "date_validation_titre_importation",
        "date_validite_titre_du",
        "date_validite_titre_au",
        "statut_titre_importation",
        "titre_importation_file",
        "methode_paiement",
        "avance_pourcentage",
    }
)


def validate_logistics_document(file_obj):
    if file_obj.size > MAX_DOCUMENT_FILE_SIZE:
        raise serializers.ValidationError(_("Le fichier ne doit pas dépasser 10 Mo."))
    extension = Path(file_obj.name).suffix.lower()
    if extension not in ALLOWED_DOCUMENT_EXTENSIONS:
        raise serializers.ValidationError(_("Format de fichier non autorisé."))
    content_type = getattr(file_obj, "content_type", "")
    if content_type and content_type not in ALLOWED_DOCUMENT_CONTENT_TYPES:
        raise serializers.ValidationError(_("Type de fichier non autorisé."))
    return file_obj


def _user_display_name(user):
    if not user:
        return None
    return f"{user.first_name} {user.last_name}".strip() or user.email


class LogisticsOrderLineSerializer(serializers.ModelSerializer):
    conditionnements = serializers.ReadOnlyField(source="article.conditionnements")
    prix_achat = serializers.SerializerMethodField()

    def get_prix_achat(self, obj):
        return purchase_price_text(obj.prix_achat)

    photo = serializers.ImageField(source="article.photo", read_only=True, allow_null=True)
    categorie_name = serializers.CharField(source="article.categorie.nom", read_only=True, allow_null=True)
    unite_name = serializers.CharField(source="article.unite.nom", read_only=True, allow_null=True)
    type_article = serializers.CharField(source="article.type_article", read_only=True)
    proforma_numero = serializers.CharField(
        source="proforma.numero_facture", read_only=True
    )
    client_name = serializers.SerializerMethodField()

    class Meta:
        model = LogisticsOrderLine
        fields = [
            "id",
            "type_article",
            "proforma",
            "source_line",
            "proforma_numero",
            "client",
            "client_name",
            "article",
            "article_reference",
            "conditionnements",
            "conditionnement",
            "designation",
            "marque_name",
            "photo",
            "categorie_name",
            "unite_name",
            "project_reference",
            "quantity",
            "received_quantity",
            "remaining_quantity",
            "expected_emplacement",
            "expected_emplacement_name",
            "incoming_active",
            "prix_achat",
            "devise_prix_achat",
            "prix_vente",
            "devise_prix_vente",
            "total_achat",
        ]
        read_only_fields = fields

    remaining_quantity = serializers.SerializerMethodField()
    expected_emplacement_name = serializers.CharField(
        source="expected_emplacement.nom", read_only=True
    )
    incoming_active = serializers.SerializerMethodField()

    @staticmethod
    def get_remaining_quantity(obj):
        return max(Decimal("0"), obj.quantity - obj.received_quantity)

    @staticmethod
    def get_incoming_active(obj):
        return (
            obj.commande.statut_commande_lancement == "Terminée"
            and (
                not obj.commande.is_supplier_purchase
                or obj.commande.is_proforma_step_complete
            )
            and obj.commande.statut_global != "Annulé"
            and obj.commande.statut
            not in LogisticsOrder.STOCK_INCOMING_EXCLUDED_STATUSES
            and obj.received_quantity < obj.quantity
        )

    @staticmethod
    def get_client_name(obj):
        return str(obj.client) if obj.client else None


class LogisticsOrderEventSerializer(serializers.ModelSerializer):
    user_name = serializers.SerializerMethodField()
    old_value_since = serializers.SerializerMethodField()
    new_value_since = serializers.SerializerMethodField()

    def _value_since(self, obj, side):
        if not hasattr(self, "_value_dates"):
            self._value_dates = {}
        if obj.commande_id not in self._value_dates:
            self._value_dates[obj.commande_id] = event_value_dates(obj.commande)
        value = self._value_dates[obj.commande_id].get(obj.pk, {}).get(side)
        return serializers.DateTimeField().to_representation(value) if value else None

    def get_old_value_since(self, obj):
        return self._value_since(obj, "before")

    def get_new_value_since(self, obj):
        return self._value_since(obj, "after")

    class Meta:
        model = LogisticsOrderEvent
        fields = [
            "id",
            "action",
            "old_value",
            "new_value",
            "old_value_since",
            "new_value_since",
            "note",
            "user",
            "user_name",
            "date_created",
        ]
        read_only_fields = fields

    @staticmethod
    def get_user_name(obj):
        return _user_display_name(obj.user)


class DocumentaryCreditSerializer(serializers.ModelSerializer):
    comptable_name = serializers.SerializerMethodField()

    class Meta:
        model = LogisticsDocumentaryCredit
        fields = [
            "demande_le",
            "demande_par",
            "comptable",
            "comptable_name",
            "ouvert_le",
            "ouvert_par",
            "accuse_ouverture_file",
            "transmis_fournisseur_le",
            "transmis_par",
        ]
        read_only_fields = fields

    @staticmethod
    def get_comptable_name(credit):
        return _user_display_name(credit.comptable)


class CreditOpeningSerializer(serializers.Serializer):
    accuse_ouverture_file = serializers.FileField(
        validators=[validate_logistics_document],
        error_messages={
            "required": "Joignez l’accusé d’ouverture du crédit documentaire."
        },
    )


class LogisticsPaymentInstallmentSerializer(serializers.ModelSerializer):
    execution_enregistree_par_name = serializers.SerializerMethodField()
    paiement_valide_par_name = serializers.SerializerMethodField()
    reception_confirmee_par_name = serializers.SerializerMethodField()

    class Meta:
        model = LogisticsPaymentInstallment
        fields = [
            "id",
            "date_echeance",
            "declencheur",
            "demandee_le",
            "notification_createur_envoyee_le",
            "notification_createur_erreur",
            "montant_prevu",
            "pourcentage",
            "devise",
            "statut_traitement",
            "date_paiement",
            "montant_paye",
            "banque",
            "reference_bancaire",
            "methode_paiement",
            "commentaire",
            "justificatif_file",
            "justificatif_facultatif",
            "execution_enregistree_le",
            "execution_enregistree_par",
            "execution_enregistree_par_name",
            "paiement_valide_le",
            "paiement_valide_par",
            "paiement_valide_par_name",
            "preuve_email_statut",
            "preuve_email_destinataire",
            "preuve_email_erreur",
            "preuve_email_tentatives",
            "preuve_email_relance_disponible",
            "preuve_email_demandee_par",
            "preuve_envoyee_fournisseur_le",
            "reception_confirmee_le",
            "reception_confirmee_par",
            "reception_confirmee_par_name",
        ]
        read_only_fields = fields

    @staticmethod
    def get_execution_enregistree_par_name(obj):
        return _user_display_name(obj.execution_enregistree_par)

    @staticmethod
    def get_paiement_valide_par_name(obj):
        return _user_display_name(obj.paiement_valide_par)

    @staticmethod
    def get_reception_confirmee_par_name(obj):
        return _user_display_name(obj.reception_confirmee_par)


class LogisticsOrderBaseSerializer(serializers.ModelSerializer):
    incoterm_record = serializers.PrimaryKeyRelatedField(read_only=True)
    origine_marchandise_record = serializers.PrimaryKeyRelatedField(read_only=True)
    nature_marchandise_record = serializers.PrimaryKeyRelatedField(read_only=True)
    workflow = serializers.SerializerMethodField()
    can_adopt_supplier_workflow = serializers.SerializerMethodField()

    @staticmethod
    def get_can_adopt_supplier_workflow(obj):
        return can_adopt_supplier_workflow(obj)

    @staticmethod
    def get_workflow(obj):
        return workflow_summary(obj)

    marque_name = serializers.CharField(source="marque.nom", read_only=True)
    marques_names = serializers.SerializerMethodField()
    responsable_name = serializers.SerializerMethodField()
    demande_paiement_envoyee_par_name = serializers.SerializerMethodField()
    proforma_demandee_par_name = serializers.SerializerMethodField()
    proforma_controlee_par_name = serializers.SerializerMethodField()
    proforma_validee_par_name = serializers.SerializerMethodField()
    paiement_valide_par_name = serializers.SerializerMethodField()
    paiement_assigne_a_name = serializers.SerializerMethodField()
    created_by_user_name = serializers.SerializerMethodField()
    proformas_count = serializers.SerializerMethodField()
    lignes_count = serializers.SerializerMethodField()
    clients_display = serializers.SerializerMethodField()
    projects_display = serializers.SerializerMethodField()
    alerts = serializers.SerializerMethodField()
    is_launch_step_complete = serializers.BooleanField(read_only=True)
    cout_total_avec_cash = serializers.DecimalField(
        max_digits=12, decimal_places=2, read_only=True
    )
    is_proforma_step_complete = serializers.BooleanField(read_only=True)
    statut_global = serializers.SerializerMethodField()
    statut_proforma_conformite = serializers.SerializerMethodField()
    solde_restant = serializers.DecimalField(
        max_digits=12, decimal_places=2, read_only=True
    )

    class Meta:
        model = LogisticsOrder
        fields = [
            "workflow_version",
            "condition_achat",
            "workflow",
            "can_adopt_supplier_workflow",
            "date_commande_client",
            "date_debut_production",
            "date_expedition_prevue",
            "production_confirmee_le",
            "date_expedition_reelle",
            "date_arrivee_maroc",
            "documents_remis_banque_le",
            "id",
            "company",
            "numero_commande",
            "fournisseur_record",
            "fournisseur",
            "fournisseur_email",
            "marque",
            "marque_name",
            "marques",
            "marques_names",
            "devise",
            "incoterm",
            "incoterm_record",
            "transport",
            "conditions_paiement",
            "description",
            "responsable",
            "responsable_name",
            "date_prevue",
            "date_reelle",
            "statut",
            "statut_global",
            "statut_commande_lancement",
            "proforma_demandee_le",
            "proforma_demandee_par",
            "proforma_demandee_par_name",
            "prochaine_relance_proforma",
            "is_launch_step_complete",
            "statut_proforma_conformite",
            "numero_proforma_fournisseur",
            "date_proforma_fournisseur",
            "montant_proforma_fournisseur",
            "devise_proforma_fournisseur",
            "delai_proforma_jours",
            "ecart_prix_proforma",
            "ecart_quantite_proforma",
            "ecart_autre_proforma",
            "notes_ecarts_proforma",
            "proforma_controlee_le",
            "proforma_controlee_par",
            "proforma_controlee_par_name",
            "proforma_validee_le",
            "proforma_validee_par",
            "proforma_validee_par_name",
            "is_proforma_step_complete",
            "poids_net",
            "poids_brut",
            "volume",
            "origine_marchandise",
            "origine_marchandise_record",
            "nature_marchandise",
            "nature_marchandise_record",
            "numero_domiciliation",
            "banque",
            "montant_titre_importation",
            "devise_titre_importation",
            "date_titre_importation",
            "date_validation_titre_importation",
            "date_validite_titre_du",
            "date_validite_titre_au",
            "statut_titre_importation",
            "methode_paiement",
            "avance_pourcentage",
            "statut_paiement",
            "statut_banque_paiement",
            "statut_traitement_paiement",
            "paiement_assigne_a",
            "paiement_assigne_a_name",
            "demande_paiement_envoyee_le",
            "demande_paiement_envoyee_par",
            "demande_paiement_envoyee_par_name",
            "demande_paiement_email_statut",
            "demande_paiement_email_destinataires",
            "demande_paiement_email_erreur",
            "demande_paiement_email_tentatives",
            "demande_paiement_email_relance_disponible",
            "paiement_valide_le",
            "paiement_valide_par",
            "paiement_valide_par_name",
            "date_paiement",
            "montant_paiement",
            "devise_paiement",
            "banque_paiement",
            "reference_paiement",
            "commentaire_paiement",
            "date_upload_swift",
            "swift_envoye_fournisseur_le",
            "paiement_confirme_reception_le",
            "paiement_confirme_reception_par",
            "solde_restant",
            "cout_achat",
            "cout_transport",
            "cout_achat_mad",
            "autres_frais_virement_actif",
            "autres_frais_virement",
            "description_frais_virement",
            "autres_frais_cash_actif",
            "autres_frais_cash",
            "description_frais_cash",
            "frais_transit",
            "frais_douane",
            "tva",
            "livraison_locale",
            "autres_frais",
            "cout_total",
            "cout_total_avec_cash",
            "titre_importation_file",
            "bon_reception_file",
            "proforma_fournisseur_file",
            "justificatifs_file",
            "swift_file",
            "documents_originaux_file",
            "documents_originaux_requis",
            "statut_documents_originaux",
            "created_by_user",
            "created_by_user_name",
            "date_created",
            "date_updated",
            "proformas_count",
            "lignes_count",
            "clients_display",
            "projects_display",
            "alerts",
        ]
        read_only_fields = [
            "id",
            "company",
            "numero_commande",
            "fournisseur_record",
            "fournisseur",
            "fournisseur_email",
            "marque_name",
            "marques_names",
            "responsable_name",
            "statut_global",
            "statut_commande_lancement",
            "proforma_demandee_le",
            "proforma_demandee_par",
            "proforma_demandee_par_name",
            "prochaine_relance_proforma",
            "is_launch_step_complete",
            "statut_proforma_conformite",
            "numero_proforma_fournisseur",
            "date_proforma_fournisseur",
            "montant_proforma_fournisseur",
            "devise_proforma_fournisseur",
            "delai_proforma_jours",
            "ecart_prix_proforma",
            "ecart_quantite_proforma",
            "ecart_autre_proforma",
            "notes_ecarts_proforma",
            "proforma_controlee_le",
            "proforma_controlee_par",
            "proforma_controlee_par_name",
            "proforma_validee_le",
            "proforma_validee_par",
            "proforma_validee_par_name",
            "is_proforma_step_complete",
            "demande_paiement_envoyee_le",
            "demande_paiement_envoyee_par",
            "demande_paiement_envoyee_par_name",
            "demande_paiement_email_statut",
            "demande_paiement_email_destinataires",
            "demande_paiement_email_erreur",
            "demande_paiement_email_tentatives",
            "demande_paiement_email_relance_disponible",
            "paiement_valide_le",
            "paiement_valide_par",
            "paiement_valide_par_name",
            "date_upload_swift",
            "swift_envoye_fournisseur_le",
            "cout_achat",
            "cout_total",
            "created_by_user",
            "created_by_user_name",
            "date_created",
            "date_updated",
            "proformas_count",
            "lignes_count",
            "clients_display",
            "projects_display",
            "alerts",
        ]

    @staticmethod
    def get_responsable_name(obj):
        return _user_display_name(obj.responsable)

    @staticmethod
    def get_marques_names(obj):
        return [marque.nom for marque in obj.marques.all()]

    @staticmethod
    def get_demande_paiement_envoyee_par_name(obj):
        return _user_display_name(obj.demande_paiement_envoyee_par)

    @staticmethod
    def get_proforma_demandee_par_name(obj):
        return _user_display_name(obj.proforma_demandee_par)

    @staticmethod
    def get_proforma_controlee_par_name(obj):
        return _user_display_name(obj.proforma_controlee_par)

    @staticmethod
    def get_proforma_validee_par_name(obj):
        return _user_display_name(obj.proforma_validee_par)

    @staticmethod
    def get_statut_proforma_conformite(obj):
        return obj.effective_proforma_status

    @staticmethod
    def get_statut_global(obj):
        return obj.calculate_global_status()

    @staticmethod
    def get_paiement_valide_par_name(obj):
        return _user_display_name(obj.paiement_valide_par)

    @staticmethod
    def get_paiement_assigne_a_name(obj):
        return _user_display_name(obj.paiement_assigne_a)

    @staticmethod
    def get_created_by_user_name(obj):
        return _user_display_name(obj.created_by_user)

    @staticmethod
    def get_proformas_count(obj):
        prefetched = getattr(obj, "_prefetched_objects_cache", {}).get("proformas")
        if isinstance(prefetched, Sized):
            return len(prefetched)
        return obj.proformas.count()

    @staticmethod
    def get_lignes_count(obj):
        prefetched = getattr(obj, "_prefetched_objects_cache", {}).get("lignes")
        if isinstance(prefetched, Sized):
            return len(prefetched)
        return obj.lignes.count()

    @staticmethod
    def get_clients_display(obj):
        lines = getattr(obj, "_prefetched_objects_cache", {}).get("lignes")
        if lines is None:
            lines = obj.lignes.select_related("client").all()
        names = []
        seen = set()
        for line in cast(Iterable[LogisticsOrderLine], lines):
            if line.client is None:
                continue
            name = str(line.client)
            if name not in seen:
                names.append(name)
                seen.add(name)
        return ", ".join(names)

    @staticmethod
    def get_projects_display(obj):
        lines = getattr(obj, "_prefetched_objects_cache", {}).get("lignes")
        if lines is None:
            lines = obj.lignes.all()
        refs = []
        seen = set()
        for line in cast(Iterable[LogisticsOrderLine], lines):
            ref = (line.project_reference or "").strip()
            if ref and ref not in seen:
                refs.append(ref)
                seen.add(ref)
        return ", ".join(refs)

    @staticmethod
    def get_alerts(obj):
        alerts = []
        for proforma in obj.proformas.all():
            if proforma.statut == "Expiré":
                alerts.append(
                    f"Proforma client {proforma.numero_facture} expirée — commande à vérifier."
                )
        if obj.statut_paiement == "En attente":
            if not obj.is_supplier_purchase or any(
                item.demandee_le
                and item.date_echeance
                and item.date_echeance < timezone.localdate()
                and not item.paiement_valide_le
                for item in obj.echeances_paiement.all()
            ):
                alerts.append("Échéance de paiement dépassée")
        if obj.has_missing_swift:
            alerts.append("SWIFT manquant")
        if (
            obj.documents_originaux_requis
            and obj.statut_documents_originaux != "Réceptionné"
        ):
            alerts.append("Documents non reçus")
        if obj.statut == "Expédition":
            alerts.append("Transit non lancé")
        if obj.is_delivery_overdue:
            alerts.append("Livraison dépassée")
        return alerts


class LogisticsOrderListSerializer(LogisticsOrderBaseSerializer):
    class Meta(LogisticsOrderBaseSerializer.Meta):
        fields = [
            "workflow_version",
            "condition_achat",
            "workflow",
            "can_adopt_supplier_workflow",
            "date_commande_client",
            "date_debut_production",
            "date_expedition_prevue",
            "production_confirmee_le",
            "date_expedition_reelle",
            "date_arrivee_maroc",
            "documents_remis_banque_le",
            "id",
            "company",
            "numero_commande",
            "fournisseur_record",
            "fournisseur",
            "marque",
            "marque_name",
            "marques",
            "marques_names",
            "devise",
            "transport",
            "date_prevue",
            "date_reelle",
            "statut",
            "statut_global",
            "statut_commande_lancement",
            "proforma_demandee_le",
            "prochaine_relance_proforma",
            "is_launch_step_complete",
            "statut_proforma_conformite",
            "is_proforma_step_complete",
            "statut_titre_importation",
            "statut_paiement",
            "statut_banque_paiement",
            "statut_traitement_paiement",
            "solde_restant",
            "methode_paiement",
            "responsable",
            "responsable_name",
            "cout_total",
            "cout_achat_mad",
            "created_by_user_name",
            "date_created",
            "date_updated",
            "proformas_count",
            "lignes_count",
            "clients_display",
            "projects_display",
            "alerts",
        ]
        read_only_fields = fields


class LogisticsOrderDetailSerializer(LogisticsOrderBaseSerializer):
    credit_documentaire = DocumentaryCreditSerializer(read_only=True, allow_null=True)
    lignes = LogisticsOrderLineSerializer(many=True, read_only=True)
    events = LogisticsOrderEventSerializer(many=True, read_only=True)
    proformas_detail = serializers.SerializerMethodField()
    echeancier_paiement = LogisticsPaymentInstallmentSerializer(
        source="echeances_paiement", many=True, read_only=True
    )
    process_notes = serializers.SerializerMethodField()
    receptions = serializers.SerializerMethodField()
    change_requests = serializers.SerializerMethodField()
    documents = serializers.SerializerMethodField()

    def get_documents(self, obj):
        from .documents import dossier_documents

        return dossier_documents(obj, self.context.get("request"))

    @staticmethod
    def _proposed_proforma_totals(order, item):
        data = item.proposed_data
        if item.statut != "pending" or not data or data.get("action") != "proforma":
            return None
        # The proposal has passed PurchaseProformaSerializer. Round each line
        # to the same precision as its persisted total before summing.
        articles = order.cout_achat
        if "lignes" in data:
            articles = sum(
                (Decimal(str(line["quantity"])) * Decimal(str(line["prix_achat"]))).quantize(
                    Decimal("0.01"), rounding=ROUND_HALF_UP
                )
                for line in data["lignes"]
            )
        amount = Decimal(str(data.get("montant_proforma_fournisseur", order.montant_proforma_fournisseur)))
        return {
            "articles": format(articles, ".2f"),
            "proforma": format(amount, ".2f"),
            "devise": data.get("devise_proforma_fournisseur", order.devise_proforma_fournisseur),
        }

    def get_change_requests(self, obj):
        result = []
        request = self.context.get("request")
        for item in obj.change_requests.all():
            documents = {document.field: document for document in item.files.all()}
            changes = []
            for change in item.changes:
                row = dict(change)
                document = documents.get(row["field"])
                if document:
                    row["file_url"] = (
                        request.build_absolute_uri(document.file.url)
                        if request
                        else document.file.url
                    )
                changes.append(row)
            result.append(
                {
                    "id": item.pk,
                    "etape": item.etape,
                    "remarque": item.remarque,
                    "statut": item.statut,
                    "demandeur": item.demandeur_id,
                    "responsable": item.responsable_id,
                    "demandeur_name": f"{item.demandeur.first_name} {item.demandeur.last_name}".strip()
                    or item.demandeur.email,
                    "date_created": item.date_created,
                    "decided_at": item.decided_at,
                    "applied_at": item.applied_at,
                    "has_proposal": bool(item.proposed_data),
                    "totaux_proposes": self._proposed_proforma_totals(obj, item),
                    "changes": changes,
                }
            )
        return result

    class Meta(LogisticsOrderBaseSerializer.Meta):
        fields = LogisticsOrderBaseSerializer.Meta.fields + [
            "lignes",
            "events",
            "proformas_detail",
            "echeancier_paiement",
            "credit_documentaire",
            "process_notes",
            "receptions",
            "change_requests",
            "documents",
        ]
        read_only_fields = LogisticsOrderBaseSerializer.Meta.read_only_fields + [
            "lignes",
            "events",
            "proformas_detail",
            "echeancier_paiement",
            "credit_documentaire",
            "process_notes",
            "receptions",
        ]

    @staticmethod
    def get_receptions(obj):
        date_time = serializers.DateTimeField()
        return [
            {
                "id": receipt.pk,
                "reference": receipt.reference,
                "note": receipt.note,
                "status": receipt.status,
                "date_created": date_time.to_representation(receipt.date_created),
                "date_validated": (
                    date_time.to_representation(receipt.date_validated)
                    if receipt.date_validated
                    else None
                ),
                "created_by_name": _user_display_name(receipt.created_by),
                "validated_by_name": _user_display_name(receipt.validated_by),
            }
            for receipt in obj.stock_receipts.filter(company_id=obj.company_id)
            .select_related("created_by", "validated_by")
            .order_by("-date_created", "-id")
        ]

    @staticmethod
    def get_proformas_detail(obj):
        return [
            {
                "id": proforma.id,
                "numero_facture": proforma.numero_facture,
                "client_name": str(proforma.client) if proforma.client else None,
                "fournisseur": proforma.fournisseur,
                "fournisseur_email": proforma.fournisseur_email,
                "project_reference": (
                    (proforma.numero_bon_commande_client or "").strip()
                    or (
                        (proforma.source_devis.numero_demande_prix_client or "").strip()
                        if proforma.source_devis
                        else ""
                    )
                    or proforma.numero_facture
                ),
                "statut": proforma.statut,
                "date_facture": proforma.date_facture,
                "total_ttc_apres_remise": proforma.total_ttc_apres_remise,
                "devise": proforma.devise,
            }
            for proforma in obj.proformas.all()
        ]

    @staticmethod
    def get_process_notes(obj):
        return LogisticsProcessNoteSerializer(obj.process_notes.all(), many=True).data


class LogisticsOrderCreateSerializer(serializers.Serializer):
    proformas = serializers.ListField(
        child=serializers.IntegerField(min_value=1),
        allow_empty=False,
    )
    date_prevue = serializers.DateField(required=True)
    date_reelle = serializers.DateField(required=False, allow_null=True)
    origine_marchandise = serializers.CharField(
        required=False, allow_blank=True, default=""
    )
    nature_marchandise = serializers.CharField(
        required=False, allow_blank=True, default=""
    )
    responsable = serializers.IntegerField(required=False, allow_null=True, min_value=1)

    def validate(self, attrs):
        responsable = attrs.get("responsable")
        company_id = self.context.get("company_id")
        if (
            responsable is not None
            and not Membership.objects.filter(
                user_id=responsable,
                company_id=company_id,
                user__is_active=True,
            ).exists()
        ):
            raise serializers.ValidationError(
                {"responsable": _("Ce responsable n'appartient pas à cette société.")}
            )

        return attrs


class LogisticsOrderUpdateSerializer(serializers.ModelSerializer):
    marques = serializers.PrimaryKeyRelatedField(
        many=True,
        required=False,
        queryset=Marque.objects.all(),
    )

    class Meta:
        model = LogisticsOrder
        fields = [
            "transport",
            "description",
            "statut",
            "responsable",
            "marques",
            "date_prevue",
            "date_reelle",
            "poids_net",
            "poids_brut",
            "volume",
            "origine_marchandise",
            "nature_marchandise",
            "numero_domiciliation",
            "banque",
            "montant_titre_importation",
            "devise_titre_importation",
            "date_titre_importation",
            "date_validation_titre_importation",
            "date_validite_titre_du",
            "date_validite_titre_au",
            "statut_titre_importation",
            "methode_paiement",
            "avance_pourcentage",
            "date_paiement",
            "montant_paiement",
            "devise_paiement",
            "banque_paiement",
            "reference_paiement",
            "commentaire_paiement",
            "cout_transport",
            "cout_achat_mad",
            "autres_frais_virement_actif",
            "autres_frais_virement",
            "description_frais_virement",
            "autres_frais_cash_actif",
            "autres_frais_cash",
            "description_frais_cash",
            "frais_transit",
            "frais_douane",
            "tva",
            "livraison_locale",
            "autres_frais",
            "titre_importation_file",
            "bon_reception_file",
            "justificatifs_file",
            "swift_file",
            "documents_originaux_file",
            "documents_originaux_requis",
            "statut_documents_originaux",
        ]

    @property
    def order(self) -> LogisticsOrder:
        return cast(LogisticsOrder, self.instance)

    def validate_responsable(self, value):
        if (
            value
            and not Membership.objects.filter(
                user=value,
                company_id=self.order.company_id,
                user__is_active=True,
            ).exists()
        ):
            raise serializers.ValidationError(
                _("Ce responsable n'appartient pas à cette société.")
            )
        return value

    def validate_marques(self, value):
        if any(marque.company_id != self.order.company_id for marque in value):
            raise serializers.ValidationError(
                _("Toutes les marques doivent appartenir à cette société.")
            )
        return value

    @staticmethod
    def validate_titre_importation_file(value):
        return validate_logistics_document(value)

    @staticmethod
    def validate_justificatifs_file(value):
        return validate_logistics_document(value)

    @staticmethod
    def validate_documents_originaux_file(value):
        return validate_logistics_document(value)

    @staticmethod
    def validate_bon_reception_file(value):
        return validate_logistics_document(value)

    def validate_statut(self, value):
        validate_purchase_transition(self.order, value)
        if value == "Annulé":
            raise serializers.ValidationError(
                _("Utilisez l'action dédiée pour annuler ce dossier.")
            )
        if (
            value in LogisticsOrder.LEGACY_PROFORMA_COMPLETE_STATUSES
            and not self.order.is_proforma_step_complete
        ):
            raise serializers.ValidationError(
                _("Validez d'abord la pro forma fournisseur.")
            )
        if (
            not self.order.is_supplier_purchase
            and value in LogisticsOrder.PAYMENT_COMPLETE_REQUIRED_STATUSES
            and not self.order.is_payment_step_complete
        ):
            raise serializers.ValidationError(
                _("Validez d'abord la totalité du paiement requis.")
            )
        return value

    def validate(self, attrs):
        valid_from = attrs.get(
            "date_validite_titre_du", self.order.date_validite_titre_du
        )
        valid_to = attrs.get(
            "date_validite_titre_au", self.order.date_validite_titre_au
        )
        if valid_from and valid_to and valid_to < valid_from:
            raise serializers.ValidationError(
                {
                    "date_validite_titre_au": "La date de fin doit suivre la date de début de validité."
                }
            )
        part_two_message = _(
            "Utilisez l'étape Proforma & conformité pour modifier ce champ."
        )
        restricted_fields = {
            "marque": _(
                "La marque article n'est pas une donnée modifiable du dossier logistique."
            ),
            "incoterm": part_two_message,
            "conditions_paiement": part_two_message,
            "proforma_fournisseur_file": part_two_message,
            "date_validation_titre_importation": _(
                "Ce champ est calculé lors de la transmission au Service Comptable."
            ),
            "statut_titre_importation": _(
                "Ce statut est géré par l'étape Banque & paiement."
            ),
        }
        payment_fields = {
            "date_paiement",
            "montant_paiement",
            "devise_paiement",
            "banque_paiement",
            "reference_paiement",
            "commentaire_paiement",
            "swift_file",
        }
        if self.order.statut_paiement != "Non demandé" and not self.context.get(
            "approved_correction"
        ):
            restricted_fields.update(
                {
                    field: _(
                        "Le titre d'importation est verrouillé après sa transmission au Service Comptable."
                    )
                    for field in LOGISTICS_IMPORT_TITLE_FIELDS
                }
            )
        restricted_fields.update(
            {
                field: _(
                    "Utilisez l'action de validation du paiement pour modifier ce champ."
                )
                for field in payment_fields
            }
        )
        errors = {
            field: message
            for field, message in restricted_fields.items()
            if field in self.initial_data
        }
        if errors:
            raise serializers.ValidationError(errors)
        if self.order.is_supplier_purchase and (
            {"methode_paiement", "avance_pourcentage"} & set(self.initial_data)
        ):
            raise serializers.ValidationError(
                {
                    "paiement": "La méthode et l’avance sont calculées depuis les conditions d’achat."
                }
            )
        payment_method = attrs.get("methode_paiement", self.order.methode_paiement)
        advance = attrs.get("avance_pourcentage", self.order.avance_pourcentage)
        if not self.order.is_supplier_purchase and payment_method != "LC":
            attrs["avance_pourcentage"] = None
        elif advance is not None and not Decimal("0") <= advance <= Decimal("100"):
            raise serializers.ValidationError(
                {
                    "avance_pourcentage": _(
                        "Le pourcentage doit être compris entre 0 et 100."
                    )
                }
            )
        if not attrs.get(
            "documents_originaux_requis", self.order.documents_originaux_requis
        ):
            attrs["statut_documents_originaux"] = ""
        return attrs

    def update(self, instance: LogisticsOrder, validated_data) -> LogisticsOrder:
        old_status = instance.statut
        old_swift = bool(instance.swift_file)
        instance = super().update(instance, validated_data)
        if old_status != instance.statut:
            request = self.context.get("request")
            instance.add_event(
                user=getattr(request, "user", None),
                action="Changement de statut",
                old_value=old_status,
                new_value=instance.statut,
            )
        if not old_swift and instance.swift_file:
            instance.date_upload_swift = (
                instance.date_upload_swift or instance.date_updated
            )
            instance.save(update_fields=["date_upload_swift", "date_updated"])
            request = self.context.get("request")
            instance.add_event(
                user=getattr(request, "user", None),
                action="Upload SWIFT",
                new_value="SWIFT joint",
            )
        return instance


class LogisticsStatusSerializer(serializers.Serializer):
    statut = serializers.ChoiceField(
        choices=[choice[0] for choice in LogisticsOrder.STATUT_CHOICES]
    )


class LogisticsGlobalStatusSerializer(serializers.Serializer):
    statut = serializers.ChoiceField(
        choices=[choice[0] for choice in LogisticsOrder.GLOBAL_STATUS_CHOICES]
    )


class LogisticsLaunchStatusSerializer(serializers.Serializer):
    statut = serializers.ChoiceField(
        choices=[choice[0] for choice in LogisticsOrder.LAUNCH_STATUS_CHOICES]
    )


class LogisticsPaymentScheduleItemSerializer(serializers.Serializer):
    date_echeance = serializers.DateField()
    pourcentage = serializers.DecimalField(
        max_digits=5,
        decimal_places=2,
        min_value=Decimal("0.01"),
        max_value=Decimal("100"),
    )


class LogisticsPaymentRequestSerializer(serializers.Serializer):
    echeancier = LogisticsPaymentScheduleItemSerializer(many=True, allow_empty=False)

    def validate_echeancier(self, value):
        order = self.context["order"]
        total = sum((item["pourcentage"] for item in value), Decimal("0"))
        if total != Decimal("100"):
            raise serializers.ValidationError(
                _("Le total des pourcentages de l'échéancier doit être égal à 100 %.")
            )
        normalized = []
        assigned = Decimal("0")
        for index, item in enumerate(value):
            if index == len(value) - 1:
                amount = order.montant_titre_importation - assigned
            else:
                amount = (
                    order.montant_titre_importation
                    * item["pourcentage"]
                    / Decimal("100")
                ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                assigned += amount
            normalized.append(
                {
                    **item,
                    "montant_prevu": amount,
                    "devise": order.devise_titre_importation,
                }
            )
        return normalized


class LogisticsPaymentInstallmentActionSerializer(serializers.Serializer):
    echeance_id = serializers.IntegerField(min_value=1)


class LogisticsPaymentProofEmailStatusSerializer(
    LogisticsPaymentInstallmentActionSerializer
):
    email_envoye = serializers.BooleanField()


class LogisticsPaymentExecutionSerializer(LogisticsPaymentInstallmentActionSerializer):
    date_paiement = serializers.DateField(required=True, allow_null=False)
    montant_paye = serializers.DecimalField(
        max_digits=12,
        decimal_places=2,
        required=True,
        min_value=Decimal("0.01"),
    )
    devise_paiement = serializers.ChoiceField(
        choices=[choice[0] for choice in CURRENCY_CHOICES]
    )
    banque_paiement = serializers.CharField(required=True, allow_blank=False)
    reference_paiement = serializers.CharField(
        required=False, allow_blank=True, default=""
    )
    methode_paiement = serializers.ChoiceField(
        choices=[choice[0] for choice in LogisticsOrder.PAYMENT_METHOD_CHOICES],
        required=True,
    )
    commentaire_paiement = serializers.CharField(
        required=False, allow_blank=True, default=""
    )


class LogisticsPaymentValidationSerializer(LogisticsPaymentInstallmentActionSerializer):
    swift_file = serializers.FileField(
        required=False, allow_null=True, validators=[validate_logistics_document]
    )


class LogisticsPaymentRejectSerializer(serializers.Serializer):
    note = serializers.CharField(required=False, allow_blank=True, default="")


class LogisticsProformaRequestSerializer(serializers.Serializer):
    prochaine_relance_proforma = serializers.DateField()

    @staticmethod
    def validate_prochaine_relance_proforma(value):
        if value < timezone.localdate():
            raise serializers.ValidationError(
                _("La prochaine relance ne peut pas être antérieure à aujourd'hui.")
            )
        return value


class LogisticsSupplierProformaReviewSerializer(serializers.Serializer):
    ALLOWED_EXTENSIONS = {
        ".pdf",
        ".doc",
        ".docx",
        ".xls",
        ".xlsx",
        ".jpg",
        ".jpeg",
        ".png",
    }
    ALLOWED_CONTENT_TYPES = {
        "application/pdf",
        "application/msword",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "application/vnd.ms-excel",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "image/jpeg",
        "image/png",
    }
    MAX_FILE_SIZE = 10 * 1024 * 1024

    action = serializers.ChoiceField(
        choices=["control", "request_correction", "validate", "reject"]
    )
    numero_proforma_fournisseur = serializers.CharField(
        required=False, allow_blank=True, max_length=120
    )
    date_proforma_fournisseur = serializers.DateField(required=False, allow_null=True)
    montant_proforma_fournisseur = serializers.DecimalField(
        max_digits=12,
        decimal_places=2,
        required=False,
        min_value=Decimal("0.01"),
    )
    devise_proforma_fournisseur = serializers.ChoiceField(
        choices=[choice[0] for choice in CURRENCY_CHOICES],
        required=False,
    )
    incoterm = serializers.CharField(required=False, allow_blank=True, max_length=50)
    conditions_paiement = serializers.CharField(required=False, allow_blank=True)
    delai_proforma_jours = serializers.IntegerField(required=False, min_value=0)
    ecart_prix_proforma = serializers.BooleanField(required=False)
    ecart_quantite_proforma = serializers.BooleanField(required=False)
    ecart_autre_proforma = serializers.BooleanField(required=False)
    notes_ecarts_proforma = serializers.CharField(required=False, allow_blank=True)
    proforma_fournisseur_file = serializers.FileField(required=False, allow_null=True)

    def validate_proforma_fournisseur_file(self, value):
        if value is None:
            return value
        extension = Path(value.name).suffix.lower()
        if extension not in self.ALLOWED_EXTENSIONS:
            raise serializers.ValidationError(
                _("Format non autorisé. Utilisez PDF, Word, Excel, JPG ou PNG.")
            )
        content_type = getattr(value, "content_type", "")
        if content_type and content_type not in self.ALLOWED_CONTENT_TYPES:
            raise serializers.ValidationError(_("Type de fichier non autorisé."))
        if value.size > self.MAX_FILE_SIZE:
            raise serializers.ValidationError(
                _("Le fichier ne doit pas dépasser 10 Mo.")
            )
        return value

    def validate(self, attrs):
        order = self.context["order"]

        def effective(field_name: str) -> Any:
            return (
                attrs[field_name] if field_name in attrs else getattr(order, field_name)
            )

        required_fields = {
            "numero_proforma_fournisseur": _(
                "Le numéro de la pro forma fournisseur est obligatoire."
            ),
            "date_proforma_fournisseur": _(
                "La date de la pro forma fournisseur est obligatoire."
            ),
            "montant_proforma_fournisseur": _(
                "Le montant de la pro forma fournisseur est obligatoire."
            ),
            "devise_proforma_fournisseur": _(
                "La devise de la pro forma fournisseur est obligatoire."
            ),
            "incoterm": _("L'Incoterm est obligatoire."),
            "conditions_paiement": _("Les conditions de paiement sont obligatoires."),
            "delai_proforma_jours": _("Le délai fournisseur est obligatoire."),
            "proforma_fournisseur_file": _(
                "Le fichier de la pro forma fournisseur est obligatoire."
            ),
        }
        errors = {}
        for field, message in required_fields.items():
            value = effective(field)
            is_missing = value is None or (isinstance(value, str) and not value.strip())
            if field == "proforma_fournisseur_file":
                is_missing = not bool(value)
            elif field == "montant_proforma_fournisseur":
                is_missing = value is None or Decimal(value) <= Decimal("0")
            if is_missing:
                errors[field] = message

        has_price_variance = bool(effective("ecart_prix_proforma"))
        has_quantity_variance = bool(effective("ecart_quantite_proforma"))
        has_other_variance = bool(effective("ecart_autre_proforma"))
        notes = (effective("notes_ecarts_proforma") or "").strip()
        action = attrs["action"]

        if action == "request_correction":
            if not (has_price_variance or has_quantity_variance or has_other_variance):
                errors["variances"] = _(
                    "Signalez au moins un écart de prix, de quantité ou autre."
                )
            if not notes:
                errors["notes_ecarts_proforma"] = _(
                    "Décrivez les écarts avant de demander une correction."
                )
        elif action == "validate" and (
            has_price_variance or has_quantity_variance or has_other_variance
        ):
            errors["variances"] = _(
                "Une pro forma fournisseur comportant des écarts ne peut pas être validée."
            )
        elif action == "reject" and not notes:
            errors["notes_ecarts_proforma"] = _(
                "Indiquez le motif du refus de la pro forma fournisseur."
            )

        if errors:
            raise serializers.ValidationError(errors)
        return attrs


class LogisticsProcessNoteSerializer(serializers.ModelSerializer):
    user_name = serializers.SerializerMethodField(read_only=True)

    class Meta:
        model = LogisticsProcessNote
        fields = [
            "id",
            "statut",
            "remarque",
            "fichier",
            "user",
            "user_name",
            "date_created",
        ]
        read_only_fields = ["id", "statut", "user", "user_name", "date_created"]

    @staticmethod
    def get_user_name(obj):
        return _user_display_name(obj.user)

    @staticmethod
    def validate_fichier(value):
        return validate_logistics_document(value)


class LogisticsSupplierSerializer(serializers.ModelSerializer):
    marques = serializers.PrimaryKeyRelatedField(
        many=True, queryset=Marque.objects.all(), required=False
    )
    marques_names = serializers.SlugRelatedField(
        source="marques", many=True, read_only=True, slug_field="nom"
    )
    total_dossiers = serializers.IntegerField(read_only=True, default=0)
    derniere_activite = serializers.DateTimeField(read_only=True)
    # Existing clients can still display the directory while the frontend deploys.
    fournisseur = serializers.CharField(source="nom", read_only=True)
    fournisseur_email = serializers.CharField(source="email", read_only=True)

    class Meta:
        model = LogisticsSupplier
        fields = [
            "id",
            "company",
            "nom",
            "email",
            "marques",
            "marques_names",
            "total_dossiers",
            "derniere_activite",
            "date_created",
            "date_updated",
            "fournisseur",
            "fournisseur_email",
        ]
        read_only_fields = ["company", "date_created", "date_updated"]
        validators = []

    def validate_marques(self, values):
        if any(brand.company_id != self.context["company_id"] for brand in values):
            raise serializers.ValidationError(
                "Toutes les marques doivent appartenir à cette société."
            )
        return values

    def validate_nom(self, value):
        existing = LogisticsSupplier.objects.filter(
            company_id=self.context["company_id"], nom__iexact=value
        )
        if self.instance:
            existing = existing.exclude(pk=self.instance.pk)
        if existing.exists():
            raise serializers.ValidationError(
                "Ce fournisseur existe déjà pour cette société."
            )
        return value
