"""Durable request receipts, serialized merchant changes and bounded replay."""

import csv
import json
import logging
import math
from decimal import Decimal
from hashlib import sha256
from typing import Literal

from fastapi import HTTPException
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session as DBSession

from app.adapters import Invalid, csv_feed, normalize
from app.config import settings
from app.db import Attempt, Event, Gap, Item, Merchant, Run, Session, now

log = logging.getLogger("catalogbridge")


class Metadata(BaseModel):
    request_id: str
    version: int
    mode: Literal["full", "delta"]
    complete: bool = False
    expected: int | None = None


class SyncSummary(BaseModel):
    received: int
    added: int = 0
    updated: int = 0
    unchanged: int = 0
    deactivated: int = 0
    failed: int = 0


def digest(data):
    return sha256(
        json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    ).hexdigest()


def lock_merchant(db, code):
    merchant = db.scalar(
        select(Merchant).where(Merchant.external_id == code, Merchant.is_active).with_for_update()
    )
    if not merchant:
        raise HTTPException(403, "Inactive or unknown merchant")
    return merchant


def reserve(code, partner, meta, fingerprint):
    with Session.begin() as db:
        merchant = lock_merchant(db, code)
        if merchant.partner_type != partner:
            raise HTTPException(403, "Partner type mismatch")
        run = db.scalar(select(Run).filter_by(merchant_id=merchant.id, request_id=meta.request_id))
        if run:
            if run.request_hash != fingerprint:
                raise HTTPException(409, "Idempotency key already used for different input")
        else:
            run = Run(
                merchant_id=merchant.id,
                request_id=meta.request_id,
                request_hash=fingerprint,
                source_version=meta.version,
                sync_mode=meta.mode,
            )
            db.add(run)
            merchant.last_attempted_at = now()
            db.flush()
        return run.id


def reconcile(db: DBSession, merchant, result, allow_removals):
    catalog = result.catalog
    incoming = {p.external_id for p in catalog.items}
    query = select(Item).where(Item.merchant_id == merchant.id)
    if not allow_removals:
        query = query.where(Item.external_id.in_(incoming | result.deletes | result.withheld))
    existing = {p.external_id: p for p in db.scalars(query)}
    active = {key for key, p in existing.items() if p.is_active}
    remove = active & result.deletes
    review = False
    if allow_removals:
        missing = active - incoming
        review = len(missing) > len(active) * settings.max_removal_fraction
        if not review:
            remove = missing
    summary = SyncSummary(
        received=len(incoming) + len(result.deletes) + len(result.failures),
        failed=len(result.failures),
    )
    for key in remove:
        existing[key].is_active = False
        existing[key].source_version = catalog.source_version
        summary.deactivated += 1
    for key in result.withheld & existing.keys():
        existing[key].publication_status = "withheld"
        existing[key].source_version = catalog.source_version
    for product in catalog.items:
        data = product.model_dump(mode="json")
        attributes = {name: data.pop(name) for name in ("restaurant", "retail")}
        data["attributes"] = {k: v for k, v in attributes.items() if v is not None}
        fingerprint = digest(data)
        item = existing.get(product.external_id)
        if item is None:
            db.add(
                Item(
                    merchant_id=merchant.id,
                    **data,
                    content_hash=fingerprint,
                    source_version=catalog.source_version,
                )
            )
            summary.added += 1
        elif (
            item.content_hash == fingerprint
            and item.is_active
            and item.publication_status == "published"
        ):
            summary.unchanged += 1
        else:
            for name, value in data.items():
                setattr(item, name, value)
            item.content_hash = fingerprint
            item.source_version = catalog.source_version
            item.is_active = True
            item.publication_status = "published"
            summary.updated += 1
    summary.unchanged += len(result.deletes - remove)
    return summary, review


def finish(run, merchant, status, http, **fields):
    run.status = status
    run.completed_at = now()
    run.duration_ms = int((run.completed_at - run.started_at).total_seconds() * 1000)
    run.http_status = http
    run.response = dict(
        sync_run_id=str(run.id),
        merchant_id=merchant.external_id,
        status=status,
        source_version=run.source_version,
        sync_mode=run.sync_mode,
        summary=run.summary,
        duration_ms=run.duration_ms,
        **fields,
    )
    return http, run.response


def rejected(db, merchant, run, reason, http=422, raw=None, path="feed"):
    if raw is not None:
        db.add(
            Event(
                sync_run_id=run.id,
                error_code=reason,
                field_path=path,
                errors=[{"field_path": path, "message": reason}],
                raw_payload=raw,
            )
        )
    return finish(run, merchant, "failed", http, error=reason)


def parse(content, is_csv):
    text = content.decode("utf-8-sig")
    if "\x00" in text or "\\u0000" in text:
        raise ValueError("NUL character")
    if is_csv:
        return csv_feed(text)

    def invalid_constant(value):
        raise ValueError("Invalid numeric constant")

    def decimal_number(token):
        # Keep JSON numbers distinct from string identifiers. Refuse silent rounding.
        value = float(token)
        if not math.isfinite(value) or Decimal(str(value)) != Decimal(token):
            raise ValueError("Use a decimal string for high-precision amounts")
        return value

    def unique_object(pairs):
        mapping = dict(pairs)
        if len(mapping) != len(pairs):
            raise ValueError("Ambiguous duplicate JSON key")
        return mapping

    feed = json.loads(
        text,
        parse_float=decimal_number,
        parse_constant=invalid_constant,
        object_pairs_hook=unique_object,
    )
    json.dumps(feed, ensure_ascii=False).encode("utf8")
    if not isinstance(feed, dict):
        raise Invalid("UNSUPPORTED_SCHEMA", "feed", "Expected an object")
    return feed


def process(db, merchant, run, meta, content, is_csv):
    if meta.version <= merchant.last_source_version:
        return rejected(db, merchant, run, "STALE_SOURCE_VERSION", 409)
    consecutive = meta.version == merchant.last_source_version + 1
    if meta.mode == "delta" and (not consecutive or not merchant.last_complete_sync_at):
        return rejected(db, merchant, run, "FULL_SYNC_REQUIRED", 409)
    try:
        feed = parse(content, is_csv)
        if any(
            feed.get(k, merchant.external_id) != merchant.external_id
            for k in ("merchant_id", "restaurant_id")
        ):
            return rejected(db, merchant, run, "MERCHANT_MISMATCH", 403)
        if feed.get("currency", merchant.currency) != merchant.currency:
            return rejected(
                db, merchant, run, "CURRENCY_MISMATCH", raw={"feed": feed}, path="currency"
            )
    except Invalid as exc:
        return rejected(
            db,
            merchant,
            run,
            exc.code,
            413 if exc.code == "FEED_TOO_LARGE" else 422,
            {"text": content.decode("utf8", errors="replace").replace(chr(0), "�")},
            exc.path,
        )
    except (ValueError, csv.Error, RecursionError):
        return rejected(
            db,
            merchant,
            run,
            "MALFORMED_FEED",
            400,
            {"text": content.decode("utf8", errors="replace").replace(chr(0), "�")},
        )

    try:
        result = normalize(merchant, feed, meta.mode, meta.version, settings.max_items_per_feed)
    except Invalid as exc:
        return rejected(
            db,
            merchant,
            run,
            exc.code,
            413 if exc.code == "FEED_TOO_LARGE" else 422,
            {"feed": feed},
            exc.path,
        )
    total = len(result.catalog.items) + len(result.deletes) + len(result.failures)
    full = meta.mode == "full"
    incomplete = full and (not meta.complete or meta.expected != total)
    if not consecutive and (incomplete or result.failures):
        return rejected(db, merchant, run, "FULL_SYNC_REQUIRED", 409, {"feed": feed})
    db.add_all(Event(sync_run_id=run.id, **failure) for failure in result.failures)
    db.add_all(
        Gap(
            sync_run_id=run.id,
            field_path=path,
            observed_type=kind,
            severity=severity,
            occurrence_count=count,
        )
        for (path, kind, severity), count in result.gaps.items()
    )
    allow = full and not incomplete and not result.failures
    summary, review = reconcile(db, merchant, result, allow)
    run.summary = summary.model_dump()
    reason = "INCOMPLETE_SNAPSHOT" if incomplete else "REMOVAL_REVIEW_REQUIRED" if review else None
    if reason:
        db.add(
            Event(
                sync_run_id=run.id,
                error_code=reason,
                field_path="feed",
                errors=[{"message": reason}],
                raw_payload={"feed": feed},
            )
        )
    failed = (total > 0 and total == summary.failed) or (not total and (not full or incomplete))
    partial = bool(reason or result.failures)
    status = "failed" if failed else "partial_success" if partial else "success"
    # Even an all-invalid, parsed revision can carry a safety hold. Fence stale retries.
    merchant.last_source_version = meta.version
    if status == "success":
        merchant.last_successful_sync_at = now()
        if full:
            merchant.last_complete_sync_at = merchant.last_successful_sync_at
    return finish(
        run,
        merchant,
        status,
        422 if failed else 200,
        schema_gap_count=sum(result.gaps.values()),
        removals_suppressed=full and (not allow or review),
        warning=reason,
    )


def ingest(code, partner, meta, content, is_csv=False):
    fingerprint = digest([partner, meta.model_dump(), is_csv, sha256(content).hexdigest()])
    run_id = reserve(code, partner, meta, fingerprint)
    try:
        with Session.begin() as db:
            merchant = lock_merchant(db, code)
            run = db.get(Run, run_id)
            if run.response is not None:
                return run.http_status, run.response
            run.status = "processing"
            run.summary = {}
            run.completed_at = None
            response = process(db, merchant, run, meta, content, is_csv)
    except Exception:
        log.error(json.dumps({"event": "sync_rollback", "run_id": str(run_id), "merchant": code}))
        with Session.begin() as audit:
            lock_merchant(audit, code)
            receipt = audit.get(Run, run_id)
            if receipt.response is None:
                receipt.status = "failed"
                receipt.completed_at = now()
                receipt.summary = {"error": "PROCESSING_FAILED"}
        raise
    log.info(
        json.dumps(
            {
                "event": "sync_completed",
                "run_id": str(run_id),
                "merchant": code,
                "status": response[1]["status"],
                "summary": response[1]["summary"],
            }
        )
    )
    return response


def replay(db, event_id):
    event = db.get(Event, event_id, with_for_update=True)
    if not event:
        raise HTTPException(404, "Unknown event")
    run = db.get(Run, event.sync_run_id)
    merchant = db.get(Merchant, run.merchant_id, with_for_update=True)
    reason = None
    raw = event.raw_payload
    if event.status != "pending":
        reason = "EVENT_CLOSED"
    elif not merchant.is_active or run.source_version != merchant.last_source_version:
        event.status = "superseded"
        reason = "STALE_SOURCE_VERSION"
    elif "record" not in raw or event.error_code == "DUPLICATE_SKU":
        reason = "RESUBMIT_FEED"
    else:
        feed = {"items": [raw["record"]]}
        if "category" in raw:
            feed = {"categories": [{"category_name": raw["category"], **feed}]}
        result = normalize(merchant, feed, run.sync_mode, run.source_version, 1)
        if result.failures:
            reason = result.failures[0]["error_code"]
        else:
            reconcile(db, merchant, result, False)
            event.status = "resolved"
    event.retry_count += 1
    db.add(Attempt(event_id=event.id, status="failed" if reason else "resolved", reason=reason))
    return {
        "event_id": str(event.id),
        "status": event.status,
        "retry_count": event.retry_count,
        "reason": reason,
    }
