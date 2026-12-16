"""Shared column order and guidance for the CSV, Excel and email templates."""

PACKAGE_EXAMPLE = "Boîte=6 | Carton=24"
ARTICLE_IMPORT_FIELDS = {
    "reference": "Référence unique dans la société. Laissez vide pour la générer automatiquement.",
    "type_article": "Produit ou Service. Par défaut, Produit.",
    "designation": "Nom ou description de l’article.",
    "prix_achat": "Prix d’achat unitaire. Par défaut, 0.",
    "devise_prix_achat": "MAD, EUR ou USD. Par défaut, MAD.",
    "prix_vente": "Prix de vente unitaire dans la base indiquée par prix_vente_base. Par défaut, 0.",
    "devise_prix_vente": "MAD, EUR ou USD. Par défaut, MAD.",
    "tva": "Taux de TVA en pourcentage. Par défaut, 20.",
    "remarque": "Précisions sur l’article.",
    "marque": "Nom de la marque.",
    "categorie": "Catégorie de l’article.",
    "emplacement": "Lieu de stockage. À renseigner pour les alertes de stock.",
    "unite": "Unité de mesure, par exemple m² ou Pièce. Obligatoire avec des conditionnements.",
    "prix_vente_base": "HT (hors taxes) par défaut ou TTC (toutes taxes comprises). Avec une TVA de 20 %, 120 TTC donne 100 HT.",
    "stock_minimum": "Seuil d’alerte dans l’unité de l’article, avec trois décimales maximum. La valeur 0 désactive l’alerte. Ce champ ne modifie pas le stock physique.",
    "conditionnements": (
        "Produits uniquement. Saisissez Nom=quantité et séparez les formats par |. "
        "Le premier est utilisé par défaut. Exemple fictif pour des pièces\n"
        + PACKAGE_EXAMPLE
    ),
}
REQUIRED_IMPORT_FIELDS = {"designation", "marque"}
