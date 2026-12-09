# Catalog model gap proposal

The sample restaurant feed supplies packaging_fee. Its value can affect the customer total. The demo records a warning and publishes the base price. The pharmacy example supplies rx_required. The retail adapter enforces a publication hold whenever a pharmacy item lacks an explicit false value or a merchant signals a restriction.

| Source attribute | Proposed representation | Acceptance criteria |
|---|---|---|
| packaging_fee | Optional packaging_fee_minor with currency inherited from the merchant | Agree on per-item versus per-order semantics and prevent double charging before enabling downstream totals. |
| rx_required | Eligibility enum with unknown, unrestricted and restricted states | Require downstream enforcement and preserve the hold during migration. |
| storage_temperature | Structured minimum, maximum and temperature unit | Validate the range and check fulfillment capability. |
| organic_certified | Certification issuer, identifier and validity | Require verifiable evidence before displaying a claim. |

Use the schema-gaps endpoint to rank each path by affected partner type, merchant count and frequency. The last two entries are potential future fields. The first two occur in the demo.

Add nullable fields first. Update the adapter contract and hash inputs together, test old and new feeds and request a fresh complete snapshot. Compare gap reports and delivery responses before enabling customer-facing behavior. Unknown field values for successful products are excluded from aggregate reports, so a new feed may be necessary.
