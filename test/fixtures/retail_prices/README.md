# Recorded Azure Retail Prices API responses

Real responses from `https://prices.azure.com/api/retail/prices`
(api-version 2023-01-01-preview, USD, region eastus), recorded on
2026-12-09. Each file holds the OData `filter` that was sent and the
`Items` returned, trimmed to the fields the pricing code reads.

They exist so the list-price estimates are tested against the row
shapes Azure really returns (per-day DTU units, "P1 v3" with a space,
separate Windows/Linux rows, volume tiers), not hand-written mocks.
Prices change over time; re-record with the filter in each file if
the API's shape changes.
