# Retained Q02 valuation owner replay

`provider_valuation_q02_20261204.json.gz` contains the exact parsed valuation views
and public security identities for CORZ, TSLA, WULF, MU and SNDK from the retained
2026-12-04 US completed-session backfill. Each view carries its original canonical
SHA-256. No operating paths, credentials, account information or model outputs
are included. The fixture is compressed only to avoid repeating the large
filing-denominator inventories as patch text.

Tests compare legacy parse/serialization and immutable provider snapshots,
then explicitly attach a new downstream qualification to a detached copy.
They do not mutate a saved run, create a new analysis acceptance, or call a
financial provider or model. The CORZ price/direct-BVPS quotient is a diagnostic;
it is not a corrected provider PBR. TSLA/WULF PBR and MU PER test independent
official filing ownership. SNDK tests that a quotient difference by itself does
not select the correct ratio or invoke a hardcoded discrepancy threshold.
