# Variable invoice fields

The extraction API returns `additional_fields` as a normalized object separate from
the fixed `fields` payload. This keeps the existing standard-field shapes and
validation behavior unchanged. Additional fields are not included in search.

## Label normalization

Keys are lower-case ASCII slugs matching `[a-z][a-z0-9_]*`, up to 64 characters.
Unknown labels that cannot produce an ASCII slug use `field_` plus the first 12
hex characters of the SHA-256 of the normalized source label. Labels that produce
the same slug share a key.

| Source labels | Key | Canonical display label |
| --- | --- | --- |
| Purchase order, PO number, purchase order number | `purchase_order_number` | Purchase order number |
| Due date | `due_date` | Due date |
| Payment reference, payment reference number | `payment_reference` | Payment reference |
| Account number, account no | `account_number` | Account number |
| Tax registration number, VAT number, tax ID | `tax_registration_number` | Tax registration number |
| Company registration number | `company_registration_number` | Company registration number |
| Delivery date | `delivery_date` | Delivery date |
| Delivery reference | `delivery_reference` | Delivery reference |
| Delivery address | `delivery_address` | Delivery address |
| SWIFT, BIC, SWIFT code | `swift_code` | SWIFT code |
| IBAN | `iban` | IBAN |

The first canonical display label registered for an unknown key is retained for
later invoices. Every extraction keeps the source labels in `original_labels`.

## Stored and response shape

```json
{
  "purchase_order_number": {
    "label": "Purchase order number",
    "original_labels": ["PO Number"],
    "values": [
      {
        "value": "PO-45",
        "page": 1,
        "evidence": "PO Number: PO-45",
        "confidence": 0.94,
        "status": "found"
      }
    ]
  }
}
```

Each value has `value` (string, finite number or null), `page` (positive integer
or null), `evidence` (string or null), `confidence` (0 through 1 or null), and
`status` (`found`, `uncertain` or `conflicting`). `found` requires a value.
Uncertain values may be null or retained with a review flag. Contradictory
statements beside the same label are stored as separate `conflicting` entries;
distinct values by themselves are preserved as repeated values and are not
considered a conflict.
Exact duplicate value/page pairs are collapsed.

Omitted model fields are not stored as absent. Standard fields continue to use
their existing null values and validation issues. A failed extraction remains a
failed row with its error code and does not render field-level missing states.

Storage limits are 50 normalized keys, 10 values per key, 100 characters per
label, 500 characters per string value or evidence excerpt, and 32 KB per stored
payload. Invalid model output fails the extraction as `llm_invalid_response`.

## Corrections

PATCH accepts only changed additional-field keys as a list. A non-null value
replaces that key's values with a manually corrected `found` value; page, evidence
and confidence are null. A null value removes the key. Unlisted keys stay intact.

```json
{
  "additional_fields": [
    {"key": "purchase_order_number", "value": "PO-46"},
    {"key": "due_date", "value": null}
  ]
}
```

The route rejects duplicate normalized keys, invalid keys and unsupported values
with HTTP 422 and a field-specific message. Standard-field PATCH behavior is
unchanged.
