from decimal import Decimal, ROUND_HALF_UP
from typing import Iterable

from django.db import models, transaction
from django.db.models.query import QuerySet
from django.utils.translation import gettext_lazy as _

from account.models import CustomUser
from client.models import Client
from core.constants import CURRENCY_CHOICES, REMISE_TYPE_CHOICES
from parameter.models import ModePaiement


class BaseDeviFactureDocument(models.Model):
    """Abstract base for Devis, FactureProForma, and FactureClient."""

    STATUT_CHOICES = [
        ("Brouillon", _("Brouillon")),
        ("Envoyé", _("Envoyé")),
        ("Accepté", _("Accepté")),
        ("Refusé", _("Refusé")),
        ("Annulé", _("Annulé")),
        ("Expiré", _("Expiré")),
    ]

    client = models.ForeignKey(
        Client,
        on_delete=models.PROTECT,
        verbose_name=_("Client"),
        help_text=_("Client associé au document"),
    )

    mode_paiement = models.ForeignKey(
        ModePaiement,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        verbose_name=_("Mode de paiement"),
        help_text=_("Mode de paiement préféré pour le document"),
    )

    titre = models.CharField(
        max_length=255, blank=True, default="", verbose_name=_("Titre")
    )

    remarque = models.TextField(
        verbose_name=_("Remarque"),
        help_text=_("Remarque ou note supplémentaire pour le document"),
        blank=True,
        null=True,
    )

    fournisseur = models.CharField(
        max_length=255,
        verbose_name=_("Fournisseur"),
        blank=True,
        default="",
        help_text=_("Fournisseur interne repris lors des conversions"),
    )

    fournisseur_email = models.EmailField(
        verbose_name=_("E-mail fournisseur"),
        blank=True,
        default="",
        help_text=_("Adresse interne reprise lors des conversions"),
    )

    statut = models.CharField(
        max_length=10,
        choices=STATUT_CHOICES,
        default="Brouillon",
        verbose_name=_("Statut"),
        help_text=_("Statut du document (ex: Brouillon, Envoyé)"),
        db_index=True,
    )

    total_ht = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=0,
        verbose_name=_("Total HT"),
        help_text=_("Somme des totaux des lignes avant TVA"),
        editable=False,
    )

    total_tva = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=0,
        verbose_name=_("Total TVA"),
        help_text=_("Montant total de la TVA (calculé sur le HT après remise globale)"),
        editable=False,
    )

    total_ttc = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=0,
        verbose_name=_("Total TTC"),
        help_text=_("Total TTC final (HT après remise + TVA sur HT après remise)"),
        editable=False,
    )

    remise_type = models.CharField(
        null=True,
        blank=True,
        max_length=12,
        choices=REMISE_TYPE_CHOICES,
        default="",
        verbose_name=_("Type de remise"),
        help_text=_("Type de remise appliquée : 'Pourcentage' ou 'Fixe'"),
    )

    remise = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=0,
        verbose_name=_("Valeur remise"),
        help_text=_("Valeur de la remise appliquée"),
    )

    total_ttc_apres_remise = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=0,
        verbose_name=_("Total TTC après remise"),
        help_text=_("Total TTC après application de la remise (identique à total_ttc)"),
        editable=False,
    )

    devise = models.CharField(
        max_length=3,
        choices=CURRENCY_CHOICES,
        default="MAD",
        verbose_name=_("Devise"),
        help_text=_(
            "Devise utilisée pour ce document (héritée du premier article ajouté)"
        ),
        db_index=True,
    )

    date_created = models.DateTimeField(
        auto_now_add=True,
        verbose_name=_("Date de création"),
        help_text=_("Horodatage de la création du document"),
    )

    date_updated = models.DateTimeField(
        auto_now=True,
        verbose_name=_("Date de mise à jour"),
        help_text=_("Horodatage de la dernière modification du document"),
    )

    created_by_user = models.ForeignKey(
        CustomUser,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        verbose_name=_("Créé par l'utilisateur"),
        help_text=_("Utilisateur ayant créé le document"),
    )

    def get_lines(self) -> QuerySet:
        """Default: return related `lignes` queryset or an empty queryset when missing.

        Always uses ``select_related('article')`` so that callers
        (e.g. ``recalc_totals``, conversions) never trigger N+1 queries
        when they access ``line.article``.
        """
        related: models.Manager | None = getattr(self, "lignes", None)
        if related is not None:
            return related.all().select_related("article")
        return type(self).objects.none()

    def recalc_totals(self):
        """
        Compute totals based on related lines and remise.
        - Line remise applies on HT before TVA.
        - Document remise applies on aggregated HT.
        - TVA is recalculated on the HT après remise.
        """
        lines_data = []
        raw_total_ht = Decimal("0")

        for line in self.get_lines():
            prix_vente = Decimal(str(getattr(line, "prix_vente", 0) or 0))
            qty = Decimal(str(getattr(line, "quantity", 0) or 0))
            line_gross = prix_vente * qty

            remise = Decimal(str(getattr(line, "remise", 0) or 0))
            line_remise_type = getattr(line, "remise_type", "") or ""

            if remise > 0 and line_remise_type == "Pourcentage":
                line_discount = (line_gross * remise) / Decimal("100")
            elif remise > 0 and line_remise_type == "Fixe":
                line_discount = remise
            else:
                line_discount = Decimal("0")

            line_net_ht = max(Decimal("0"), line_gross - line_discount)
            raw_total_ht += line_net_ht

            tva_pct = Decimal(
                str(getattr(getattr(line, "article", None), "tva", 0) or 0)
            )
            lines_data.append((line_net_ht, tva_pct))

        # Document-level remise (applied on HT)
        doc_remise = Decimal(str(getattr(self, "remise", 0) or 0))
        doc_remise_type = getattr(self, "remise_type", "") or ""

        if doc_remise > 0 and doc_remise_type == "Pourcentage":
            final_total_ht = raw_total_ht * (Decimal("1") - doc_remise / Decimal("100"))
        elif doc_remise > 0 and doc_remise_type == "Fixe":
            final_total_ht = max(Decimal("0"), raw_total_ht - doc_remise)
        else:
            final_total_ht = raw_total_ht

        # Recalculate TVA on HT après remise (per-line for mixed TVA rates)
        ratio = final_total_ht / raw_total_ht if raw_total_ht > 0 else Decimal("0")
        final_total_tva = Decimal("0")
        for line_net_ht, tva_pct in lines_data:
            adjusted_line_ht = line_net_ht * ratio
            final_total_tva += (adjusted_line_ht * tva_pct) / Decimal("100")

        final_total_ttc = final_total_ht + final_total_tva

        # Quantize to 2 decimal places and store
        self.total_ht = raw_total_ht.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        self.total_tva = final_total_tva.quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
        self.total_ttc = final_total_ttc.quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
        self.total_ttc_apres_remise = final_total_ttc.quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )

    def save(self, *args, **kwargs):
        """Save with automatic total recalculation.

        Skips recalc if update_fields is provided and doesn't touch financial fields.
        """
        update_fields: Iterable[str] | None = kwargs.get("update_fields")
        # Fields that affect total calculations
        financial_fields = {"remise", "remise_type"}

        # Determine if recalc is needed
        needs_recalc = True
        if update_fields is not None:
            # If update_fields is specified and doesn't include financial fields, skip recalc
            needs_recalc = bool(financial_fields.intersection(update_fields))

        if self.pk is None:
            # First save to get PK (needed for lines relationship)
            super().save(*args, **kwargs)
            # Now recalc and persist totals
            self.recalc_totals()
            super().save(
                update_fields=[
                    "total_ht",  # type: ignore[attr-defined]
                    "total_tva",  # type: ignore[attr-defined]
                    "total_ttc",  # type: ignore[attr-defined]
                    "total_ttc_apres_remise",  # type: ignore[attr-defined]
                ]
            )
        else:
            # For updates, recalc only if needed then save
            if needs_recalc:
                self.recalc_totals()
            super().save(*args, **kwargs)

    class Meta:
        abstract = True
        ordering = ("-date_created",)


class BaseDeviFactureLine(models.Model):
    """Abstract base for invoice line items."""

    # Note: article ForeignKey must be defined in concrete classes
    # to avoid app loading order issues

    prix_achat = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        verbose_name=_("Prix d'achat"),
        help_text=_("Prix d'achat unitaire (ex: en MAD)"),
    )

    devise_prix_achat = models.CharField(
        max_length=3,
        choices=CURRENCY_CHOICES,
        default="MAD",
        verbose_name=_("Devise prix d'achat"),
        help_text=_("Devise utilisée pour le prix d'achat"),
    )

    prix_vente = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        verbose_name=_("Prix de vente"),
        help_text=_("Prix de vente unitaire (ex: en MAD)"),
    )

    devise_prix_vente = models.CharField(
        max_length=3,
        choices=CURRENCY_CHOICES,
        default="MAD",
        verbose_name=_("Devise prix de vente"),
        help_text=_("Devise utilisée pour le prix de vente"),
    )

    quantity = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=1,
        verbose_name=_("Quantité"),
        help_text=_("Quantité (ex: 15,35)"),
    )

    remise_type = models.CharField(
        null=True,
        blank=True,
        max_length=12,
        choices=REMISE_TYPE_CHOICES,
        default="",
        verbose_name=_("Type de remise"),
        help_text=_("Type de remise appliquée : 'Pourcentage' ou 'Fixe'"),
    )

    remise = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=0,
        verbose_name=_("Valeur remise"),
        help_text=_("Valeur de la remise appliquée"),
    )

    class Meta:
        abstract = True


def create_line_signal_receiver(parent_field_name):
    """
    Factory returning a safe signal handler for line models.

    The handler will:
    - safely get the parent object via getattr(..., default=None)
    - return early if parent is missing or has no PK
    - skip recalculation when ``parent._skip_line_recalc`` is True
      (set by the bulk-update serializer to avoid O(N²) queries)
    - run totals recalculation inside a transaction and save update_fields
    """

    def handler(sender, instance, **kwargs):
        del sender, kwargs
        parent: BaseDeviFactureDocument | None = getattr(
            instance, parent_field_name, None
        )
        if parent is None or not getattr(parent, "pk", None):
            return
        # Allow callers to suppress per-line recalc during bulk operations
        if getattr(parent, "_skip_line_recalc", False):
            return
        with transaction.atomic():
            parent.recalc_totals()
            parent.save(
                update_fields=[
                    "total_ht",
                    "total_tva",
                    "total_ttc",
                    "total_ttc_apres_remise",
                ]
            )

    return handler
