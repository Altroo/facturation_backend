import django_filters

from core.filters import BaseDocumentFilter

from .models import FactureClient
from .stats import annotate_payment_and_avoir_totals, payment_status_expression


class FactureClientFilter(BaseDocumentFilter):
    """Filter for FactureClient model."""

    numero_field = "numero_facture"
    req_field = "numero_bon_commande_client"
    date_field = "date_facture"

    statut_paiement = django_filters.CharFilter(method="filter_payment_status")

    @staticmethod
    def filter_payment_status(queryset, _name, value):
        if "net_total" not in queryset.query.annotations:
            queryset = annotate_payment_and_avoir_totals(queryset)
        return queryset.alias(payment_status=payment_status_expression()).filter(
            payment_status=value
        )

    class Meta:
        model = FactureClient
        fields = [
            "statut",
            "client_id",
            "date_after",
            "date_before",
            "total_ttc_apres_remise",
            "total_ttc_apres_remise__gt",
            "total_ttc_apres_remise__gte",
            "total_ttc_apres_remise__lt",
            "total_ttc_apres_remise__lte",
            "total_ttc_apres_remise__ne",
            "lignes_count",
            "lignes_count__gt",
            "lignes_count__gte",
            "lignes_count__lt",
            "lignes_count__lte",
            "lignes_count__ne",
            "client_name",
            "client_name__icontains",
            "client_name__istartswith",
            "client_name__iendswith",
        ]
