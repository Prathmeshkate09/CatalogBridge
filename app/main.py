import json
import logging
from datetime import datetime, timedelta
from secrets import compare_digest
from typing import Annotated, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException, Query, Request, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.security import APIKeyHeader
from sqlalchemy import func, select, text
from sqlalchemy.exc import SQLAlchemyError
from starlette.concurrency import run_in_threadpool

from app.config import settings
from app.db import Attempt, Event, Gap, Item, Merchant, Run, Session, now
from app.ingestion import Metadata, ingest, replay

app = FastAPI(
    title="CatalogBridge",
    version="1.0",
    description="Submit merchant feeds, read published catalogs and investigate failed syncs.",
)
log = logging.getLogger("catalogbridge")
log.setLevel(settings.log_level)
log.addHandler(logging.StreamHandler())
key_header = APIKeyHeader(name="X-API-Key", auto_error=False)
MAX_BYTES = settings.max_feed_size_mb * 1024 * 1024


def authorize(role):
    def check(key: Annotated[str | None, Depends(key_header)]):
        for identity, secret in settings.keys.items():
            if key and compare_digest(key.encode(), secret.encode()):
                if role == ("merchant" if identity not in ("ops", "delivery") else identity):
                    return identity
                raise HTTPException(403, "Wrong API role")
        raise HTTPException(401, "API key required")

    return check


@app.middleware("http")
async def requests(request: Request, call_next):
    request.state.correlation = str(uuid4())
    if request.method == "POST":
        size = request.headers.get("content-length")
        if size and int(size) > MAX_BYTES + 65536:
            return JSONResponse({"detail": "Feed too large"}, 413)
        received = 0
        receive = request.receive

        async def bounded_receive():
            nonlocal received
            message = await receive()
            received += len(message.get("body", b""))
            if received > MAX_BYTES + 65536:
                raise HTTPException(413, "Feed too large")
            return message

        request._receive = bounded_receive
    response = await call_next(request)
    response.headers["X-Request-ID"] = request.state.correlation
    log.info(
        json.dumps(
            dict(
                request_id=request.state.correlation,
                method=request.method,
                status=response.status_code,
                run_id=getattr(request.state, "run_id", None),
            )
        )
    )
    return response


@app.exception_handler(RequestValidationError)
async def validation_error(request, exc):
    return JSONResponse(
        {"detail": [dict(field=list(e["loc"]), message=e["msg"]) for e in exc.errors()]}, 422
    )


@app.exception_handler(SQLAlchemyError)
async def database_error(request, exc):
    log.error(
        json.dumps(
            dict(
                event="database_error",
                request_id=request.state.correlation,
                error=type(exc).__name__,
            )
        )
    )
    return JSONResponse(
        {"detail": "Database operation failed", "request_id": request.state.correlation}, 503
    )


@app.get("/health/live", tags=["Health"])
def live():
    return {"status": "live"}


@app.get("/health/ready", tags=["Health"])
def ready():
    with Session() as db:
        if db.scalar(text("SELECT version_num FROM alembic_version")) != "e3aaf48105d6":
            raise HTTPException(503, "Database migration required")
    return {"status": "ready"}


def metadata(
    idempotency_key: Annotated[str, Header(min_length=1, max_length=150)],
    x_source_version: Annotated[int, Header(gt=0, le=9223372036854775807)],
    x_sync_mode: Annotated[Literal["full", "delta"], Header()],
    x_snapshot_complete: Annotated[bool, Header()] = False,
    x_expected_count: Annotated[int | None, Header(ge=0)] = None,
):
    return Metadata(
        request_id=idempotency_key,
        version=x_source_version,
        mode=x_sync_mode,
        complete=x_snapshot_complete,
        expected=x_expected_count,
    )


MerchantCode = Annotated[str, Depends(authorize("merchant"))]
Meta = Annotated[Metadata, Depends(metadata)]
merchant_api = APIRouter(prefix="/api/v1/ingest", tags=["Merchant"])
catalog = APIRouter(
    prefix="/api/v1/catalog", tags=["Delivery"], dependencies=[Depends(authorize("delivery"))]
)
ops = APIRouter(prefix="/api/v1/ops", tags=["Operations"], dependencies=[Depends(authorize("ops"))])


async def submit(request, code, meta, partner, file=None):
    content = await file.read(MAX_BYTES + 1) if file else await request.body()
    if len(content) > MAX_BYTES:
        raise HTTPException(413, "Feed too large")
    status, data = await run_in_threadpool(ingest, code, partner, meta, content, file is not None)
    request.state.run_id = data["sync_run_id"]
    return JSONResponse(data, status)


def example(payload):
    return {
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": {"type": "object"}, "example": payload}},
        }
    }


@merchant_api.post(
    "/restaurant_pos",
    openapi_extra=example(
        {
            "restaurant_id": "REST001",
            "categories": [
                {
                    "category_name": "Pizza",
                    "items": [{"item_id": "P001", "item_name": "Pizza", "selling_price": 250}],
                }
            ],
        }
    ),
)
async def restaurant(request: Request, code: MerchantCode, meta: Meta):
    """For a complete snapshot set X-Snapshot-Complete and X-Expected-Count."""
    return await submit(request, code, meta, "restaurant_pos")


@merchant_api.post(
    "/retail_grocery",
    openapi_extra=example(
        {
            "items": [
                {"sku": "MILK001", "product_name": "Milk", "price": 65, "stock": 12, "unit": "1L"}
            ]
        }
    ),
)
async def retail(request: Request, code: MerchantCode, meta: Meta):
    return await submit(request, code, meta, "retail_grocery")


@merchant_api.post("/retail_grocery/csv")
async def inventory(request: Request, code: MerchantCode, meta: Meta, file: UploadFile):
    return await submit(request, code, meta, "retail_grocery", file)


def run_details(run_id, code=None):
    with Session() as db:
        query = select(Run).join(Merchant).filter(Run.id == run_id)
        if code:
            query = query.where(Merchant.external_id == code)
        run = db.scalar(query)
        if not run:
            raise HTTPException(404, "Unknown run")
        return run.response or {"sync_run_id": run.id, "status": run.status, "summary": run.summary}


@merchant_api.get("/runs/{run_id}")
def merchant_run(run_id: UUID, code: MerchantCode):
    return run_details(run_id, code)


def freshness(m):
    if not m.last_successful_sync_at:
        return "never_synced"
    return (
        "stale"
        if now() - m.last_successful_sync_at > timedelta(minutes=m.freshness_threshold_minutes)
        else "healthy"
    )


def public_item(item):
    return {
        **{
            name: getattr(item, name)
            for name in (
                "external_id",
                "name",
                "category",
                "description",
                "price_minor",
                "currency",
                "is_available",
                "stock_quantity",
            )
        },
        **item.attributes,
    }


def published(db, code):
    m = db.scalar(select(Merchant).filter_by(external_id=code, is_active=True))
    if not m:
        raise HTTPException(404, "Unknown merchant")
    return m, select(Item).filter_by(
        merchant_id=m.id, is_active=True, publication_status="published"
    )


class Page:
    def __init__(
        self,
        limit: Annotated[int, Query(ge=1, le=200)] = 50,
        offset: Annotated[int, Query(ge=0)] = 0,
    ):
        self.limit = limit
        self.offset = offset

    def apply(self, query):
        return query.offset(self.offset).limit(self.limit)


Paging = Annotated[Page, Depends()]


@catalog.get("/{merchant_id}")
@catalog.get("/{merchant_id}/items")
def products(
    merchant_id: str, page: Paging, category: str | None = None, available: bool | None = None
):
    with Session() as db:
        m, q = published(db, merchant_id)
        if category is not None:
            q = q.filter_by(category=category)
        if available is not None:
            q = q.filter_by(is_available=available)
        items = db.scalars(page.apply(q.order_by(Item.external_id)))
        return dict(
            merchant_id=m.external_id,
            merchant_name=m.name,
            currency=m.currency,
            is_stale=freshness(m) != "healthy",
            limit=page.limit,
            offset=page.offset,
            items=[public_item(i) for i in items],
        )


@catalog.get("/{merchant_id}/items/{external_id}")
def product(merchant_id: str, external_id: str):
    with Session() as db:
        _, q = published(db, merchant_id)
        item = db.scalar(q.filter_by(external_id=external_id))
        if not item:
            raise HTTPException(404, "Unknown product")
        return public_item(item)


@ops.get("/sync-runs/{run_id}")
def run_detail(run_id: UUID):
    return run_details(run_id)


class Filters:
    def __init__(
        self,
        merchant_id: str | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
    ):
        self.clauses = []
        if merchant_id:
            self.clauses.append(Merchant.external_id == merchant_id)
        if since:
            self.clauses.append(Run.started_at >= since)
        if until:
            self.clauses.append(Run.started_at < until)


Filter = Annotated[Filters, Depends()]


def rows(query):
    with Session() as db:
        return [dict(row) for row in db.execute(query).mappings()]


@ops.get("/sync-runs")
def runs(page: Paging, filters: Filter, status: str | None = None):
    query = (
        select(
            Run.id,
            Merchant.external_id.label("merchant_id"),
            Run.started_at,
            Run.completed_at,
            Run.status,
            Run.source_version,
            Run.summary,
            Run.duration_ms,
        )
        .join(Merchant)
        .where(*filters.clauses)
    )
    if status:
        query = query.where(Run.status == status)
    return rows(page.apply(query.order_by(Run.started_at.desc(), Run.id)))


@ops.get("/dlq")
def dlq(page: Paging, filters: Filter, status: str | None = None):
    query = (
        select(
            Event.id,
            Event.external_id,
            Event.error_code,
            Event.errors,
            Event.status,
            Event.retry_count,
            Event.created_at,
            Event.sync_run_id,
            Merchant.external_id.label("merchant_id"),
        )
        .select_from(Event)
        .join(Run)
        .join(Merchant)
        .where(*filters.clauses)
    )
    if status:
        query = query.where(Event.status == status)
    return rows(page.apply(query.order_by(Event.created_at.desc(), Event.id)))


@ops.get("/dlq/{event_id}")
def event_detail(event_id: UUID):
    with Session() as db:
        event = db.get(Event, event_id)
        if not event:
            raise HTTPException(404, "Unknown event")
        run = db.get(Run, event.sync_run_id)
        m = db.get(Merchant, run.merchant_id)
        return dict(
            event=event,
            merchant_id=m.external_id,
            partner_type=m.partner_type,
            source_version=run.source_version,
            attempts=list(
                db.scalars(
                    select(Attempt).filter_by(event_id=event_id).order_by(Attempt.attempted_at)
                )
            ),
        )


@ops.post("/dlq/{event_id}/replay")
def retry(event_id: UUID):
    try:
        with Session.begin() as db:
            data = replay(db, event_id)
    except SQLAlchemyError:
        log.error(json.dumps({"event": "replay_rollback", "event_id": str(event_id)}))
        with Session.begin() as audit:
            failed = audit.get(Event, event_id, with_for_update=True)
            if failed:
                failed.retry_count += 1
                audit.add(Attempt(event_id=event_id, status="failed", reason="DATABASE_FAILURE"))
        raise
    return JSONResponse(data, 409 if data["reason"] else 200)


@ops.get("/schema-gaps")
def gaps(page: Paging, filters: Filter):
    keys = (Merchant.partner_type, Gap.field_path, Gap.observed_type, Gap.severity)
    total = func.sum(Gap.occurrence_count)
    q = (
        select(
            *keys,
            total.label("occurrences"),
            func.count(func.distinct(Merchant.id)).label("merchants"),
        )
        .select_from(Gap)
        .join(Run)
        .join(Merchant)
        .where(*filters.clauses)
        .group_by(*keys)
    )
    return rows(page.apply(q.order_by(total.desc(), *keys)))


def merchant_status(page, stale_only=False):
    with Session() as db:
        q = select(Merchant).where(Merchant.is_active).order_by(Merchant.external_id)
        if stale_only:
            q = q.where(
                (Merchant.last_successful_sync_at.is_(None))
                | (
                    Merchant.last_successful_sync_at
                    + Merchant.freshness_threshold_minutes * text("interval '1 minute'")
                    < func.now()
                )
            )
        return [
            dict(
                merchant_id=m.external_id,
                name=m.name,
                vertical=m.vertical,
                status=freshness(m),
                last_attempted_at=m.last_attempted_at,
                last_successful_sync_at=m.last_successful_sync_at,
                last_complete_sync_at=m.last_complete_sync_at,
                last_source_version=m.last_source_version,
            )
            for m in db.scalars(page.apply(q))
        ]


@ops.get("/merchants")
def merchants(page: Paging):
    return merchant_status(page)


@ops.get("/stale-merchants")
def stale(page: Paging):
    return merchant_status(page, True)


@ops.get("/health")
def health():
    cutoff = now() - timedelta(hours=24)
    with Session() as db:
        states = [freshness(m) for m in db.scalars(select(Merchant).where(Merchant.is_active))]
        counts = dict(
            db.execute(
                select(Run.status, func.count())
                .where(Run.completed_at >= cutoff)
                .group_by(Run.status)
            ).all()
        )
        pending = db.scalar(
            select(func.count()).select_from(Event).where(Event.status == "pending")
        )
        critical = (
            db.scalar(
                select(func.sum(Gap.occurrence_count))
                .join(Run)
                .where(Gap.severity == "critical", Run.completed_at >= cutoff)
            )
            or 0
        )
        total = sum(counts.values())
        ok = counts.get("success", 0)
        healthy = states.count("healthy")
        return dict(
            status="degraded" if pending or healthy < len(states) or total != ok else "healthy",
            window_hours=24,
            merchants=dict(
                total=len(states),
                healthy=healthy,
                stale=states.count("stale"),
                never_synced=states.count("never_synced"),
            ),
            sync_runs=dict(
                total=total,
                successful=ok,
                partial=counts.get("partial_success", 0),
                failed=counts.get("failed", 0),
                success_rate=round(ok * 100 / total, 2) if total else None,
            ),
            pending_dlq_events=pending,
            critical_schema_gaps=critical,
        )


for router in (merchant_api, catalog, ops):
    app.include_router(router)
