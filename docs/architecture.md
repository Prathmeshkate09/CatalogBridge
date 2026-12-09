# Architecture and consistency

A merchant pushes a snapshot or a delta to FastAPI. Its key selects a registered merchant. The registry maps restaurant_pos to a nested menu adapter and retail_grocery to the shared grocery and pharmacy adapter.

## Data flow

1. Validate request headers and authenticate the caller. Reserve a sync_runs receipt under a PostgreSQL merchant row lock. The merchant and idempotency key are unique together. The request digest includes adapter, file type, metadata and original bytes.
2. Lock the merchant again for processing. Return an existing terminal result before checking source ordering. A receipt without a response can be retried after an interrupted process. The lock serializes concurrent writes for one merchant.
3. Flatten menus while preserving category context. Count identifiers before validating records so every copy of a duplicate is quarantined. Collect unmapped field paths by observed type. Parse prices with Decimal and validate Pydantic models.
4. Compare SHA-256 hashes of normalized business content serialized with sorted keys. Preserve meaningful list order. Load matching products for deltas and the merchant catalog for complete snapshots. SQLAlchemy flushes changed rows together. A product's source_version indicates its last write. The merchant tracks receipt order even on unchanged content.
5. Flush items, publication holds, gap counts, events and run completion in one transaction. If processing fails, roll back and mark the receipt failed in a separate transaction. The original request can then be retried. A failed audit write also propagates.
6. Delivery queries require an active merchant and active, published items. A zero-stock item remains visible with availability false. API responses expose only curated attributes.

## Removal and freshness rules

A missing product implies removal only when the full feed declares completeness, the count matches, every row validates and the proposed removal fraction stays within MAX_REMOVAL_FRACTION (default 0.5). Exceeding it raises REMOVAL_REVIEW_REQUIRED. Explicit delta deletes identify products individually. Catalog reactivation also checks publication and active flags when hashes match.

A complete valid snapshot can skip source versions. Gaps in delta order require a new full snapshot. Only successful runs advance the successful sync timestamp. Only successful full runs establish a complete baseline. A replay never removes missing items or establishes snapshot completeness.

A merchant becomes stale after 1,440 minutes for restaurants, 30 for grocery and 15 for pharmacy. Never-synced merchants appear alongside stale merchants. The 24-hour success percentage divides successful runs by all completed runs, including failed and partial results. An empty window returns null.

## Evolution

Introduce asynchronous processing only after measuring payload sizes, lock duration and request latency. Maintain per-merchant ordering, a transactional change outbox and the existing idempotency contract. Review schema changes with Alembic and update the readiness revision when adding migrations.
