# CatalogBridge

CatalogBridge accepts restaurant menus and retail inventory, reconciles them in PostgreSQL and serves a consistent catalog to a delivery platform. The demo uses fictional merchants and push-based integrations.

```text
Restaurant POS JSON ─┐
                     ├─> Merchant API → Adapters → Validation → Reconciliation
Retail CSV / JSON ───┘                    │             │            │
                                      Schema gaps      DLQ       PostgreSQL
                                          └───── Ops API ────┘       │
                                                        Delivery catalog API
```

## Start locally

Use Docker Desktop with Linux containers, Python 3.13 and uv. Run from the repository root in PowerShell.

```powershell
uv sync --locked
python scripts/init_env.py
docker compose up -d --wait db test-db
docker compose up -d --build --wait api
Invoke-RestMethod http://127.0.0.1:8107/health/ready
uv run python -m scripts.run_demo
```

Generate .env once on a fresh checkout. The script refuses to overwrite existing settings. Reuse the file across restarts because the PostgreSQL volume retains its initial password. The API applies Alembic migrations and seeds three merchants at startup. Check startup with `docker compose logs api`. Stop the stack with `docker compose --profile test down` to retain the application volume.

[Swagger UI](http://127.0.0.1:8107/docs) · [OpenAPI](http://127.0.0.1:8107/openapi.json) · [Readiness](http://127.0.0.1:8107/health/ready)

Open .env privately and paste the corresponding value into Swagger **Authorize** as X-API-Key. Use **Logout** before switching roles.

| Setting | Role | Starting point |
|---|---|---|
| REST001_KEY | Pizza Palace | POST /api/v1/ingest/restaurant_pos |
| GROC001_KEY | Fresh Mart | POST /api/v1/ingest/retail_grocery/csv |
| PHAR001_KEY | City Pharmacy | POST /api/v1/ingest/retail_grocery |
| DELIVERY_KEY | Delivery platform | GET /api/v1/catalog/REST001/items/P001 |
| OPS_KEY | Integration operations | GET /api/v1/ops/merchants |

The demo advances revisions for the three seeded merchants and replaces their sample catalogs. Use it only against the local demo environment. It deliberately creates invalid records, so the operations summary reports degraded health. Application readiness is independent.

## Submit a feed

Use the next version shown by the operations merchant listing. For a fresh database, submit this example as revision 1. Replace the version and key on subsequent edits. The command reads the local key into memory.

```powershell
$settings = Get-Content .env -Raw | ConvertFrom-StringData
$base = 'http://127.0.0.1:8107/api/v1'
$merchants = Invoke-RestMethod "$base/ops/merchants" -Headers @{'X-API-Key'=$settings.OPS_KEY}
$store = $merchants | Where-Object merchant_id -eq GROC001
$headers = @{
  'X-API-Key' = $settings.GROC001_KEY
  'Idempotency-Key' = [guid]::NewGuid().ToString()
  'X-Source-Version' = [string]($store.last_source_version + 1)
  'X-Sync-Mode' = 'full'
  'X-Snapshot-Complete' = 'true'
  'X-Expected-Count' = '2'
}
$body = '{"items":[{"sku":"MILK001","product_name":"Milk","price":"65.50","stock":10,"unit":"1L"},{"sku":"RICE001","product_name":"Rice","price":350,"stock":30,"unit":"5kg"}]}'
Invoke-RestMethod "$base/ingest/retail_grocery" -Method Post -Headers $headers -Body $body -ContentType application/json
Invoke-RestMethod "$base/catalog/GROC001/items/MILK001" -Headers @{'X-API-Key'=$settings.DELIVERY_KEY}
```

For CSV send multipart field `file`. Merchant identity comes from the key. Prices are INR in source feeds and integer paise in published responses. Keep SKUs and barcodes as strings. Retail units support ml, L, g, kg and pc. See [sample inputs](sample_feeds/).

## Contract

- Maximum file size is 10 MiB and the record limit is 10,000. Required headers include X-API-Key, Idempotency-Key, X-Source-Version and X-Sync-Mode.
- For full snapshots send X-Snapshot-Complete=true and X-Expected-Count equal to the flattened row count. Missing completeness information suppresses inferred removals.
- Deltas require a previous successful full sync and the next sequential version. Send complete item upserts or explicit delete records such as `{"sku":"MILK001","operation":"delete"}`. Restaurant operations stay inside categories.
- Retry identical input with the same key and byte content. Change the key when changing the input or request metadata. Consult last_source_version before correcting an invalid record. Parsed revisions with record-level errors consume their version.
- Completed and partial runs return HTTP 200. Inspect status, summary, warning and removals_suppressed. Malformed input returns 400, auth failures 401/403, missing resources 404, request conflicts 409, size violations 413, rejected feeds 422 and database errors 503.
- Delivery lists support category, available, limit (1–200, default 50) and offset, ordered by external ID. GET /api/v1/catalog/{merchant_id} includes the first page. Merchant callers can access their own /api/v1/ingest/runs/{run_id}.
- Operations expose health, merchants, stale-merchants, sync-runs, dlq and schema-gaps. History endpoints support merchant_id, since and until based on sync start time. Use ISO UTC timestamps. DLQ and sync history also accept status.

## Development and verification

For a host-run API, start just db and test-db, then run the following commands with port 8107 free.

```powershell
uv run alembic upgrade head
uv run alembic check
uv run python -m scripts.seed_merchants
uv run uvicorn app.main:app --host 127.0.0.1 --port 8107
```

The test service runs catalogbridge_test on port 55432. Tests migrate and clear only that dedicated disposable database. The application database uses port 5432.

```powershell
uv run ruff check .
uv run ruff format --check .
uv run pytest
uv run pytest -o addopts="" -k "recovery or test_ops" -v
```

The final focused command exercises a corrected adapter and controlled historical timestamps. The replay fixture temporarily selects an older price mapping to reproduce a partner contract change.

### Observed demo results

Local verification on Python 3.13 and PostgreSQL 17 passed 40 tests with 96.62% application line coverage. Ruff checks, formatting and Alembic schema comparison passed.

On the first local PostgreSQL run the restaurant added 100 products, then returned 100 unchanged. The third snapshot added 2, updated 5, preserved 92 and deactivated 3. The published catalog contained 99 items. Repeated demos reactivate the two specials and count them as updates. Each run sends four invalid grocery records and one restricted pharmacy record into quarantine.

### Deployment boundaries

This local MVP uses static demo identities, synchronous requests, a single currency and a database-backed DLQ. Production work includes partner onboarding, managed credentials, retention, alerts, load testing and verified delivery integrations. CI is defined in [.github/workflows/ci.yml](.github/workflows/ci.yml).

[Architecture](docs/architecture.md) · [Model gap proposal](docs/schema-gap-proposal.md) · [On-call runbook](docs/on-call-runbook.md)
