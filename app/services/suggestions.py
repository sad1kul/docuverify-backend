"""Deterministic, read-only suggestions for an extraction record."""

import re
from datetime import date
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

from app.services.structured_extraction import AMOUNT_TOLERANCE, ISO_CURRENCIES

TWO_DECIMAL_CURRENCIES = frozenset(
    "AUD CAD CHF CNY EUR GBP HKD INR JPY NZD SGD USD ZAR".split()
) - {"JPY"}
CENT = Decimal("0.01")
ISO_CODE = re.compile(r"(?<![A-Z])([A-Z]{3})(?![A-Z])")


def _suggestion(rule_id, field_key, current, proposed, reason, kind="suggestion"):
    return {
        "rule_id": rule_id,
        "field_key": field_key,
        "current_value": current,
        "proposed_value": proposed,
        "reason": reason,
        "kind": kind,
    }


def _string_values(fields: dict, additional_fields: dict) -> list[str]:
    values = [value for value in fields.values() if isinstance(value, str)]
    for entry in additional_fields.values():
        for item in entry.get("values", []):
            value = item.get("value")
            if isinstance(value, str):
                values.append(value)
    return values


def _currency_codes(fields: dict, additional_fields: dict) -> set[str]:
    return {
        code
        for value in _string_values(fields, additional_fields)
        for code in ISO_CODE.findall(value.upper())
        if code in ISO_CURRENCIES
    }


def _parse_date(value: Any) -> date | None:
    if not isinstance(value, str):
        return None
    source = value.strip()
    try:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", source):
            return date.fromisoformat(source)
    except ValueError:
        return None
    numeric = re.fullmatch(r"(\d{1,2})([-/.])(\d{1,2})\2(\d{4})", source)
    if numeric:
        first, _, second, year = numeric.groups()
        first, second, year = int(first), int(second), int(year)
        if first > 12:
            try:
                return date(year, second, first)
            except ValueError:
                return None
        return None
    month_names = {
        name.lower(): index
        for index, names in enumerate(
            (
                ("jan", "january"),
                ("feb", "february"),
                ("mar", "march"),
                ("apr", "april"),
                ("may",),
                ("jun", "june"),
                ("jul", "july"),
                ("aug", "august"),
                ("sep", "sept", "september"),
                ("oct", "october"),
                ("nov", "november"),
                ("dec", "december"),
            ),
            1,
        )
        for name in names
    }
    spelled = re.fullmatch(
        r"(?:([A-Za-z]+)\s+(\d{1,2})(?:,)?\s+(\d{4})|"
        r"(\d{1,2})\s+([A-Za-z]+)(?:,)?\s+(\d{4}))",
        source,
    )
    if not spelled:
        return None
    if spelled.group(1):
        month_name, day_number, year = spelled.group(1), spelled.group(2), spelled.group(3)
    else:
        day_number, month_name, year = spelled.group(4), spelled.group(5), spelled.group(6)
    month = month_names.get(month_name.lower())
    if month is None:
        return None
    try:
        return date(int(year), month, int(day_number))
    except ValueError:
        return None


def _date_value(fields: dict, key: str) -> tuple[Any, Any]:
    value = fields.get(key)
    if isinstance(value, dict):
        return value.get("original"), value.get("iso")
    return value, value


def _additional_date(additional_fields: dict, key: str) -> Any:
    entry = additional_fields.get(key)
    if not isinstance(entry, dict):
        return None
    values = entry.get("values", [])
    if len(values) != 1 or not isinstance(values[0], dict):
        return None
    return values[0].get("value")


def _decimal(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return parsed if parsed.is_finite() else None


def _money(value: Decimal) -> Decimal:
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def build_suggestions(
    *,
    status: str,
    source: str,
    fields: dict[str, Any] | None,
    additional_fields: dict[str, Any] | None,
    document_outcome: str | None = None,
) -> list[dict[str, Any]]:
    """Return stable suggestions without mutating the extraction payload."""
    fields = fields or {}
    additional_fields = additional_fields or {}
    if status != "completed" or document_outcome == "no_invoice_detected":
        return []

    result = []
    codes = _currency_codes(fields, additional_fields)
    current_currency = fields.get("currency")
    if (not isinstance(current_currency, str) or current_currency not in ISO_CURRENCIES) and len(
        codes
    ) == 1:
        code = next(iter(codes))
        result.append(
            _suggestion(
                "currency.iso_code",
                "currency",
                current_currency,
                code,
                "One ISO currency code appears in this extraction.",
                "computed_comparison" if source == "manual" else "suggestion",
            )
        )

    raw_invoice, normalized_invoice = _date_value(fields, "invoice_date")
    parsed_invoice = _parse_date(raw_invoice)
    if parsed_invoice is not None and str(normalized_invoice) != parsed_invoice.isoformat():
        result.append(
            _suggestion(
                "date.normalize",
                "invoice_date",
                normalized_invoice,
                parsed_invoice.isoformat(),
                "The invoice date has one unambiguous calendar interpretation.",
                "computed_comparison" if source == "manual" else "suggestion",
            )
        )
    due_value = fields.get("due_date")
    if due_value is None:
        due_value = _additional_date(additional_fields, "due_date")
    raw_due, normalized_due = _date_value({"due_date": due_value}, "due_date")
    parsed_due = _parse_date(raw_due)
    if parsed_invoice is not None and parsed_due is not None and parsed_due < parsed_invoice:
        result.append(
            _suggestion(
                "date.due_before_invoice",
                "due_date",
                normalized_due,
                None,
                "The due date is earlier than the invoice date; review both dates.",
                "warning",
            )
        )

    currency = current_currency if isinstance(current_currency, str) else None
    has_discount = any("discount" in str(key).lower() for key in fields) or any(
        "discount" in str(key).lower() or "discount" in str(entry.get("label", "")).lower()
        for key, entry in additional_fields.items()
    )
    lines = fields.get("line_items")
    line_inputs_complete = not isinstance(lines, list) or all(
        isinstance(line, dict)
        and all(_decimal(line.get(key)) is not None for key in ("quantity", "unit_price", "amount"))
        for line in lines
    )
    line_inputs_nonnegative = not isinstance(lines, list) or all(
        isinstance(line, dict)
        and all(
            (amount := _decimal(line.get(key))) is not None and amount >= 0
            for key in ("quantity", "unit_price", "amount")
        )
        for line in lines
    )
    if (
        currency in TWO_DECIMAL_CURRENCIES
        and not has_discount
        and line_inputs_complete
        and line_inputs_nonnegative
    ):
        if isinstance(lines, list) and lines:
            line_amounts = []
            complete = True
            for line in lines:
                if not isinstance(line, dict):
                    complete = False
                    break
                quantity = _decimal(line.get("quantity"))
                unit_price = _decimal(line.get("unit_price"))
                amount = _decimal(line.get("amount"))
                if quantity is None or unit_price is None:
                    complete = False
                    break
                if amount is None:
                    complete = False
                    break
                line_amounts.append(amount)
            if complete and all(
                _decimal(line.get("amount")) is not None for line in lines if isinstance(line, dict)
            ):
                subtotal = _decimal(fields.get("subtotal"))
                line_sum = _money(sum(line_amounts, Decimal(0)))
                if subtotal is None:
                    result.append(
                        _suggestion(
                            "arithmetic.line_sum",
                            "subtotal",
                            fields.get("subtotal"),
                            format(line_sum, ".2f"),
                            "Line item amounts sum to this subtotal.",
                            "computed_comparison" if source == "manual" else "suggestion",
                        )
                    )
                elif abs(line_sum - _money(subtotal)) > AMOUNT_TOLERANCE:
                    result.append(
                        _suggestion(
                            "arithmetic.line_sum",
                            "subtotal",
                            fields.get("subtotal"),
                            None,
                            f"Computed line sum is {format(line_sum, '.2f')}.",
                            "computed_comparison",
                        )
                    )

        subtotal = _decimal(fields.get("subtotal"))
        tax = _decimal(fields.get("tax"))
        total = _decimal(fields.get("total"))
        if all(value is None or value >= 0 for value in (subtotal, tax, total)):
            if subtotal is not None and tax is not None:
                computed_total = _money(subtotal + tax)
                if total is None:
                    result.append(
                        _suggestion(
                            "arithmetic.total",
                            "total",
                            fields.get("total"),
                            format(computed_total, ".2f"),
                            "Subtotal plus tax equals this total.",
                            "computed_comparison" if source == "manual" else "suggestion",
                        )
                    )
                elif abs(computed_total - _money(total)) > AMOUNT_TOLERANCE:
                    result.append(
                        _suggestion(
                            "arithmetic.total",
                            "total",
                            fields.get("total"),
                            None,
                            f"Computed subtotal plus tax is {format(computed_total, '.2f')}.",
                            "computed_comparison",
                        )
                    )
            elif total is not None and subtotal is not None and tax is None:
                computed_tax = _money(total - subtotal)
                if computed_tax >= 0:
                    result.append(
                        _suggestion(
                            "arithmetic.tax",
                            "tax",
                            fields.get("tax"),
                            format(computed_tax, ".2f"),
                            "Total minus subtotal equals this tax.",
                            "computed_comparison" if source == "manual" else "suggestion",
                        )
                    )

    unique = {(item["rule_id"], item["field_key"]): item for item in result}
    return [unique[key] for key in sorted(unique)]
