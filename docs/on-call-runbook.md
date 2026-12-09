# CatalogBridge on-call runbook

Use the local Swagger UI with OPS_KEY. All routes below start with /api/v1/ops. Save the correlation ID, sync run ID, merchant ID and source version for investigation. Keep raw payloads inside the authorized operations view.

## Triage

1. Check /health/live and /health/ready at the server root. For a failed readiness check inspect Docker Compose service status, PostgreSQL availability and Alembic revision. Verify the database target before any migration.
2. Check GET /health for the completed-run window and pending events. GET /stale-merchants distinguishes a missed refresh from a merchant that never completed a sync.
3. Filter GET /sync-runs by merchant_id and time. Compare last_source_version, last_attempted_at and last_successful_sync_at. A processing receipt after an interruption can be resumed by resending the identical request with its original key.
4. Filter GET /dlq?status=pending by merchant. Inspect GET /dlq/{id} for the original record and field paths. Check /schema-gaps for recurring partner changes.

## Recovery

| Symptom | Action |
|---|---|
| Invalid price, stock, duplicate or missing ID | Ask the merchant for a corrected feed with a new key. Use the next version after the accepted revision. |
| Adapter contract changed | Add a failing regression case, correct the mapper and verify it. POST /dlq/{id}/replay for an eligible single record, then inspect attempts and read the delivery item. |
| Replay returns 409 | Check reason. Invalid records stay pending. Closed or superseded events cannot update the catalog. Whole feeds and duplicates require resubmission. |
| Missing revisions | Submit a complete, valid snapshot at a newer revision. |
| Incomplete feed or mass removal | Check expected counts against the merchant export. Confirm intended removals with the operator. Submit a corrected full snapshot or reviewed individual delta deletes against an established baseline. |
| Restricted product | Keep the hold and verify the source eligibility. Request current merchant data. |
| Storage failure | Restore database health, verify the receipt and retry the identical request. Confirm the catalog and audit result together. |

When investigating incorrect prices, check units, currency, modifier increments and the last accepted revision. Verify the published amount in paise with DELIVERY_KEY. Never edit live catalog rows to bypass the reconciliation process.

After recovery verify the next successful sync, inspect the delivery response and check the pending queue. Historical failed or partial results remain visible in the 24-hour window. Superseded events are marked during replay.
