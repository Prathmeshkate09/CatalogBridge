# CatalogBridge engineering rules

- Inspect related code, migrations and actual schema before editing. Never assume database structure.
- Diagnose the root cause of bugs and add a regression test. Prefer small, production-grade changes that follow existing patterns.
- Keep partner field mapping in adapters. Route ingestion and replay through the same validation and reconciliation logic.
- Scope identifiers and writes to the authenticated merchant. Never infer removal from deltas, partial snapshots or invalid rows. Keep restricted products out of delivery responses.
- Preserve version ordering, idempotency, merchant locking and transaction boundaries. Keep catalog writes, diagnostics and completion state atomic.
- Propagate audit, persistence, security and migration errors. Keep raw records and credentials out of logs and delivery responses.
- Use uv, PostgreSQL 17 and Alembic. Review generated migration code and test against a fresh isolated database. Never run tests against the application database.
- Run uv run ruff check ., uv run ruff format --check . and uv run pytest before handoff. Verify the demo when API behavior changes. Report what ran, what failed and any unverified behavior.
- Read README.md and docs/ for setup, contract details and recovery procedures.
