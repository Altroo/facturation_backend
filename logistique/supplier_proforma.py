"""Read explicit supplier pro forma fields for review before saving."""

import re
from datetime import datetime

from .import_title import (
    _currency_values,
    _fold,
    _parse_amount,
    _parse_date,
    extract_document_fields,
)

NUMBER = "numero_proforma_fournisseur"
DATE = "date_proforma_fournisseur"
AMOUNT = "montant_proforma_fournisseur"
CURRENCY = "devise_proforma_fournisseur"
INCOTERM = "incoterm"

_LABELS = {
    NUMBER: "numéro de proforma",
    DATE: "date",
    AMOUNT: "montant total",
    CURRENCY: "devise",
    INCOTERM: "Incoterm",
}
_INCOTERMS = re.compile(r"^(EXW|FCA|CPT|CIP|DAP|DPU|DDP|FAS|FOB|CFR|CIF)\b", re.I)
_LABELLED_LINES = {
    NUMBER: re.compile(
        r"(?:n(?:[°ºo]|umero)\.?\s*(?:de\s+)?pro[ -]?forma(?: facture)?"
        r"|pro[ -]?forma(?: invoice)?\s*(?:no\.?|number)"
        r"|pro[ -]?forma(?: invoice)?(?=\s*#))(?:\s*[:=#]\s*|\s+)(.+)"
    ),
    DATE: re.compile(r"(?:date(?: de (?:la )?pro[ -]?forma)?|issue date)\s*[:=]\s*(.+)"),
    AMOUNT: re.compile(
        r"(?:montant total(?: ttc)?|total (?:amount|ttc)|grand total"
        r"|totale fattura\s*/\s*total amount)\s*(?::\s*|\s{2,})(.+)"
    ),
    CURRENCY: re.compile(r"(?:devise|currency|moneta\s*/\s*currency)(?:\s*[:=]\s*(.+))?"),
    INCOTERM: re.compile(r"incoterm(?:s)?\s*[:=]\s*(.+)"),
}


def parse_supplier_proforma(text):
    candidates = {field: set() for field in _LABELS}
    invalid = set()

    def record(field, value):
        if value is None:
            invalid.add(field)
        else:
            candidates[field].add(value)

    lines = [line.strip() for line in text.splitlines() if line.strip()]
    folded = [_fold(line) for line in lines]
    # This bilingual layout labels the document date separately, then prints both
    # values together in the header on each page.
    italian_header = (
        any("tipo documento / document type" in line for line in folded)
        and "data / date" in folded
        and "pre invoice" in folded
    )

    for index, line in enumerate(folded):
        following = lines[index + 1] if index + 1 < len(lines) else ""
        for field, pattern in _LABELLED_LINES.items():
            match = pattern.fullmatch(line)
            if not match:
                continue
            value = lines[index][match.start(1):].strip() if match.group(1) else following
            if field == NUMBER:
                record(field, value if re.fullmatch(r"[\w./-]{1,120}", value) else None)
            elif field == DATE:
                record(field, _parse_date(value))
            elif field == AMOUNT:
                record(field, _parse_amount(value))
                candidates[CURRENCY].update(_currency_values(value))
            elif field == CURRENCY:
                currencies = _currency_values(value)
                if len(currencies) != 1:
                    invalid.add(field)
                candidates[field].update(currencies)
            elif field == INCOTERM:
                term = _INCOTERMS.match(value)
                record(field, term[1].upper() if term else None)

        if italian_header:
            header = re.search(r"\bN\.\s*([0-9]+)\s+(\d{2}/\d{2}/\d{4})$", lines[index])
            if header:
                record(NUMBER, header[1])
                try:
                    record(DATE, datetime.strptime(header[2], "%d/%m/%Y").date().isoformat())
                except ValueError:
                    invalid.add(DATE)
            if re.search(r"(?:^|\s{2,})porto / carriage \(incoterms \d{4}\)$", line):
                term = _INCOTERMS.match(re.split(r"\s{2,}", following)[-1])
                if term:
                    record(INCOTERM, term[1].upper())

    fields = {
        field: next(iter(values))
        for field, values in candidates.items()
        if len(values) == 1 and field not in invalid
    }
    missing = [_LABELS[field] for field in _LABELS if field not in fields]
    warnings = (
        ["Champs à vérifier ou à renseigner dans la proforma : " + ", ".join(missing) + "."]
        if missing
        else []
    )
    return {"fields": fields, "warnings": warnings}


def extract_supplier_proforma(file):
    return extract_document_fields(file, parse_text=parse_supplier_proforma, max_pages=12)
