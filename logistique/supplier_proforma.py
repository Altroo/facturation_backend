"""Read explicit supplier pro forma fields for review before saving."""

import re
from datetime import datetime

from .import_title import (
    _CURRENCY_RE,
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
        r"|pro[ -]?forma(?: invoice)?(?=\s*#))(?:(?:\s*[:=#]\s*|\s+)(.*))?"
    ),
    DATE: re.compile(
        r"(?:date(?: de (?:la )?pro[ -]?forma| of issue)?|issue date)"
        r"(?:\s*[:=]\s*(.*))?"
    ),
    AMOUNT: re.compile(
        r"(?:montant total(?: ttc)?|total (?:amount|ttc)|grand total"
        r"|totale fattura\s*/\s*total amount)(?:\s*[:=]\s*(.*))?"
    ),
    CURRENCY: re.compile(r"(?:devise|currency|moneta\s*/\s*currency)(?:\s*[:=]\s*(.*))?"),
    INCOTERM: re.compile(r"(?:incoterms?|delivery terms)(?:\s*[:=]\s*(.*))?"),
}
_COLUMN_GAP = re.compile(r" {2,}|\t+")
_DOTTED_DATE = re.compile(r"\d{1,2}\.\d{1,2}\.\d{4}")
_GROSS_TOTAL = re.compile(r"total(?:\s*:\s*|\s{2,})(.+)", re.I)


def _labelled_values(row, following):
    columns = _COLUMN_GAP.split(row)
    for index, column in enumerate(columns):
        column = column.strip()
        folded = _fold(column)
        for field, pattern in _LABELLED_LINES.items():
            match = pattern.fullmatch(folded)
            if not match:
                continue
            inline = column[match.start(1):].strip() if match.group(1) else ""
            if field == AMOUNT:
                # Keep the whole amount so split-off currency survives and multiple
                # numeric columns are rejected by the amount validator.
                value = "  ".join([inline, *columns[index + 1:]]).strip()
            elif inline:
                value = inline
            elif index + 1 < len(columns) and (
                field == CURRENCY or column.endswith((":", "=", "#"))
            ):
                value = columns[index + 1].strip()
            else:
                value = following if field == CURRENCY else ""
            if field == CURRENCY and not inline and not column.endswith((":", "=")):
                if not _CURRENCY_RE.fullmatch(_fold(value)):
                    break
            if value:
                yield field, value
            break


def _parse_issue_date(value):
    if _DOTTED_DATE.fullmatch(value):
        try:
            return datetime.strptime(value, "%d.%m.%Y").date().isoformat()
        except ValueError:
            return None
    return _parse_date(value)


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
        for field, value in _labelled_values(lines[index], following):
            if field == NUMBER:
                record(field, value if re.fullmatch(r"[\w./-]{1,120}", value) else None)
            elif field == DATE:
                record(field, _parse_issue_date(value))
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

        # The amount column labels the gross total. A separate "Total to be paid"
        # may already subtract a deposit, so it cannot fill the pro forma amount.
        heading_currency = line.removeprefix("amount in ")
        if heading_currency != line and _CURRENCY_RE.fullmatch(heading_currency):
            currencies = _currency_values(heading_currency)
            total = _GROSS_TOTAL.fullmatch(following)
            if len(currencies) == 1 and total:
                row_currencies = _currency_values(total[1])
                if row_currencies and row_currencies != currencies:
                    invalid.update((AMOUNT, CURRENCY))
                else:
                    record(AMOUNT, _parse_amount(total[1]))
                    candidates[CURRENCY].update(currencies)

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
