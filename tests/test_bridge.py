import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import event, select
from sqlalchemy.exc import OperationalError

from app.adapters import RetailGroceryAdapter
from app.config import settings
from app.db import Event, Item, Merchant, Run, Session, now

root = "/api/v1"
feeds = Path("sample_feeds")


def auth(code):
    return {"X-API-Key": settings.keys[code]}


def headers(code, version, count, mode="full", key=None):
    return {
        **auth(code),
        "X-Source-Version": str(version),
        "Idempotency-Key": key or str(version),
        "X-Sync-Mode": mode,
        "X-Expected-Count": str(count),
        "X-Snapshot-Complete": "true",
    }


def row(key="A", **fields):
    return {
        "sku": key,
        "product_name": "Milk",
        "price": "65.05",
        "unit": "1L",
        "stock": 5,
        "barcode": "0012",
        **fields,
    }


def send(c, items, version=1, code="GROC001", mode="full", expected=None, key=None):
    h = headers(code, version, len(items) if expected is None else expected, mode, key)
    return c.post(root + "/ingest/retail_grocery", json={"items": items}, headers=h)


def get(c, path, code="ops"):
    r = c.get(root + path, headers=auth(code))
    assert r.status_code == 200, r.text
    return r.json()


def items(c, code="GROC001", query=""):
    return get(c, f"/catalog/{code}/items" + query, "delivery")["items"]


def retry(c, ident):
    return c.post(root + f"/ops/dlq/{ident}/replay", headers=auth("ops"))


def test_startup(client):
    for p in ["/health/live", "/health/ready", "/docs", "/openapi.json"]:
        assert client.get(p).status_code == 200
    assert len(get(client, "/ops/merchants")) == 3
    assert len(get(client, "/ops/stale-merchants")) == 3
    assert get(client, "/ops/health")["sync_runs"]["success_rate"] is None


def test_restaurant(client):
    for v, (file, n) in enumerate(
        [("initial_menu", 3), ("updated_menu", 3), ("invalid_menu", 2), ("delta_menu", 2)], 1
    ):
        r = client.post(
            root + "/ingest/restaurant_pos",
            headers=headers("REST001", v, n, "delta" if v == 4 else "full"),
            json=json.loads((feeds / "restaurant" / (file + ".json")).read_text()),
        )
        assert r.status_code == 200
        data = items(client, "REST001")
        if v == 1:
            assert data[0]["restaurant"]["modifier_groups"][0]["options"][1]["price_minor"] == 10000
        if v == 2:
            assert r.json()["summary"]["deactivated"] == 1
        if v == 3:
            assert data[0]["price_minor"] == 28000 and len(data) == 3
            assert get(client, "/ops/schema-gaps")[0]["field_path"].endswith("packaging_fee")
    assert not data[0]["is_available"] and len(data) == 2


def test_modifier(client):
    body = {
        "categories": [
            {
                "items": [
                    {
                        "item_id": "x",
                        "item_name": "Pizza",
                        "selling_price": 8,
                        "modifier_groups": [{"group_name": "Size", "min_select": 1, "options": []}],
                    }
                ]
            }
        ]
    }
    r = client.post(root + "/ingest/restaurant_pos", json=body, headers=headers("REST001", 1, 1))
    assert r.status_code == 422
    assert get(client, "/ops/dlq")[0]["error_code"] == "INVALID_MODIFIER"


@pytest.mark.parametrize(
    "fields,error",
    [
        ({"price": -1}, "INVALID_PRICE"),
        ({"price": "65.111"}, "INVALID_PRICE"),
        ({"price": {}}, "INVALID_PRICE"),
        ({"stock": -5}, "INVALID_STOCK"),
        ({"stock": 1.5}, "INVALID_STOCK"),
        ({"unit": "3box"}, "INVALID_UNIT"),
        ({"product_name": " "}, "MISSING_NAME"),
        ({"currency": "USD"}, "CURRENCY_MISMATCH"),
        ({"sku": ""}, "MISSING_PRODUCT_ID"),
        ({"available": "sometimes"}, "INVALID_FIELD"),
        ({"operation": "delete"}, "INVALID_OPERATION"),
        ({"barcode": 1234}, "INVALID_FIELD"),
    ],
)
def test_invalid(client, fields, error):
    assert send(client, [row(**fields)]).status_code == 422
    failure = get(client, "/ops/dlq")[0]
    assert failure["error_code"] == error and failure["errors"][0]["field_path"]
    assert items(client) == []


def test_csv(client):
    url = root + "/ingest/retail_grocery/csv"
    for v, name in enumerate(["inventory", "updated_inventory", "invalid_inventory"], 1):
        content = (feeds / "grocery" / (name + ".csv")).read_bytes()
        r = client.post(
            url,
            files={"file": ("feed.csv", content, "text/csv")},
            headers=headers("GROC001", v, 5 if v == 3 else 2),
        )
        assert r.status_code == 200, r.text
        if v == 1:
            assert items(client)[0]["retail"]["barcode"] == "08901234567890"
        if v == 2:
            assert not items(client)[0]["is_available"]
    assert r.json()["summary"]["failed"] == 4
    assert len(items(client)) == 3


def test_idempotency(client):
    a = send(client, [row()])
    b = send(client, [row()])
    assert a.json() == b.json()
    with Session() as db:
        before = db.scalar(select(Item.updated_at))
    assert send(client, [row(stock=7)]).status_code == 409
    assert send(client, [row()], 1, key="old").status_code == 409
    summary = send(client, [dict(reversed(list(row().items())))], 2).json()["summary"]
    assert summary["unchanged"] == 1
    with Session() as db:
        item = db.scalar(select(Item))
        assert item.updated_at == before and item.source_version == 1
    assert items(client)[0]["price_minor"] == 6505


def test_concurrent(client):
    with ThreadPoolExecutor(2) as pool:
        responses = list(pool.map(lambda _: send(client, [row()]), range(2)))
    assert responses[0].json() == responses[1].json()
    assert len(items(client)) == len(get(client, "/ops/sync-runs")) == 1


def test_delta(client):
    assert send(client, [row()], mode="delta").status_code == 409
    send(client, [row(), row("B")], key="baseline")
    assert send(client, [row()], 3, mode="delta").status_code == 409
    send(client, [row(stock=0)], 2, mode="delta")
    assert len(items(client)) == 2
    assert len(items(client, query="?available=true")) == 1
    send(client, [{"sku": "B", "operation": "delete"}], 3, mode="delta", key="retry")
    assert len(items(client)) == 1
    assert send(client, [row(), row("B")], 4).json()["summary"]["updated"] == 2


def test_suppression(client):
    send(client, [row(), row("B"), row("C")])
    for version, data, count in [
        (2, [row()], 1),
        (3, [row(), row("B")], 3),
        (4, [row(stock=-1), row("B", price=8)], 2),
        (5, [row(), row(), row("B")], 3),
    ]:
        assert send(client, data, version, expected=count).json()["removals_suppressed"]
        assert len(items(client)) == 3
    assert len([d for d in get(client, "/ops/dlq") if d["error_code"] == "DUPLICATE_SKU"]) == 2


@pytest.mark.parametrize("rx", [True, None, "unknown"])
def test_pharmacy(client, rx):
    send(client, [row(rx_required=False)], code="PHAR001")
    assert len(items(client, "PHAR001")) == 1
    send(client, [row(rx_required=rx)], 2, code="PHAR001")
    assert not items(client, "PHAR001")
    assert get(client, "/ops/health")["critical_schema_gaps"] == 1


def test_ops(client):
    data = send(client, [row(), row("B")]).json()
    run = data["sync_run_id"]
    assert get(client, "/ops/sync-runs/" + run) == get(client, "/ingest/runs/" + run, "GROC001")
    assert get(client, "/ops/sync-runs?merchant_id=GROC001&status=success")[0]["id"] == run
    assert get(client, "/catalog/GROC001/items/A", "delivery")["external_id"] == "A"
    assert items(client, query="?limit=1&offset=1")[0]["external_id"] == "B"
    assert len(get(client, "/ops/stale-merchants")) == 2
    with Session.begin() as db:
        db.scalar(select(Merchant).filter_by(external_id="GROC001")).last_successful_sync_at = (
            now() - timedelta(days=2)
        )
    assert len(get(client, "/ops/stale-merchants")) == 3
    send(client, [row(), row("B")], 2)
    assert get(client, "/ops/health")["merchants"]["healthy"] == 1


def test_recovery(client, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(RetailGroceryAdapter, "price_field", "old_price")
        send(client, [row()])
    ident = get(client, "/ops/dlq")[0]["id"]
    assert retry(client, ident).json()["status"] == "resolved"
    assert items(client)[0]["price_minor"] == 6505
    assert retry(client, ident).status_code == 409
    assert len(get(client, "/ops/dlq/" + ident)["attempts"]) == 2


def test_failed_replay(client):
    send(client, [row(price=-1)])
    ident = get(client, "/ops/dlq")[0]["id"]
    assert retry(client, ident).json()["status"] == "pending"
    send(client, [row()], 2)
    assert retry(client, ident).json()["status"] == "superseded"
    assert len(items(client)) == 1


@pytest.mark.parametrize("model", [Item, Event])
def test_rollback(client, model):
    def fail(*args):
        raise OperationalError("injected", {}, Exception())

    event.listen(model, "before_insert", fail)
    try:
        assert send(client, [row(), row("B", stock=-1)]).status_code == 503
    finally:
        event.remove(model, "before_insert", fail)
    assert not items(client) and not get(client, "/ops/dlq")
    with Session() as db:
        assert db.scalar(select(Run)).status == "failed"
    assert send(client, [row(), row("B", stock=-1)]).status_code == 200


def test_access(client):
    assert client.get(root + "/ops/dlq").status_code == 401
    assert client.get(root + "/ops/dlq", headers=auth("delivery")).status_code == 403
    assert send(client, [row()], code="REST001").status_code == 403
    run = send(client, [row()]).json()["sync_run_id"]
    assert client.get(root + "/ingest/runs/" + run, headers=auth("PHAR001")).status_code == 404
    assert client.post(root + "/ingest/retail_grocery", headers=auth("GROC001")).status_code == 422


@pytest.mark.parametrize(
    "content,status",
    [
        (b"{", 400),
        (b"[]", 422),
        (b'{"items":{}}', 422),
        (b'{"merchant_id":"REST001"}', 403),
        (b'{"currency":"USD"}', 422),
    ],
)
def test_envelopes(client, content, status):
    assert (
        client.post(
            root + "/ingest/retail_grocery", headers=headers("GROC001", 1, 1), content=content
        ).status_code
        == status
    )


def test_numbers_and_nested_drift(client):
    body = {
        "categories": [
            {
                "items": [
                    {
                        "item_id": "x",
                        "item_name": "Pizza",
                        "selling_price": "12.55",
                        "modifier_groups": [
                            {
                                "group_name": "Size",
                                "options": [{"name": "L", "price": 3, "tax": 0.25}],
                            }
                        ],
                    }
                ]
            }
        ]
    }
    assert (
        client.post(
            root + "/ingest/restaurant_pos", json=body, headers=headers("REST001", 1, 1)
        ).status_code
        == 200
    )
    gap = get(client, "/ops/schema-gaps")[0]
    assert gap["observed_type"] == "number" and gap["field_path"].endswith("options[].tax")
    assert send(client, [row(sku=12.5)]).status_code == 422


def test_limit(client, monkeypatch):
    monkeypatch.setattr(settings, "max_items_per_feed", 1)
    assert send(client, [row(), row("B")]).status_code == 413
    assert not items(client)


def test_missing_completeness(client):
    send(client, [row(), row("B")])
    h = headers("GROC001", 2, 1)
    del h["X-Snapshot-Complete"]
    response = client.post(root + "/ingest/retail_grocery", json={"items": [row()]}, headers=h)
    assert response.json()["warning"] == "INCOMPLETE_SNAPSHOT"
    assert len(items(client)) == 2
    assert retry(client, get(client, "/ops/dlq")[0]["id"]).json()["reason"] == "RESUBMIT_FEED"


def test_interrupted_receipt(client):
    from hashlib import sha256

    from app.ingestion import Metadata, digest, reserve

    body = b'{"items":[{"sku":"A","product_name":"Milk","price":55,"stock":5,"unit":"1L"}]}'
    meta = Metadata(request_id="first", mode="full", version=1, complete=True, expected=1)
    fingerprint = digest(["retail_grocery", meta.model_dump(), False, sha256(body).hexdigest()])
    receipt = reserve("GROC001", "retail_grocery", meta, fingerprint)
    assert get(client, f"/ops/sync-runs/{receipt}")["status"] == "processing"
    result = client.post(
        root + "/ingest/retail_grocery", headers=headers("GROC001", 1, 1, key="first"), content=body
    )
    assert result.json()["sync_run_id"] == str(receipt)
    assert len(items(client)) == 1


def test_csv_json_equivalence(client):
    send(client, [row()])
    csv = b"sku,price,product_name,stock,unit,barcode\nA,65.05,Milk,5,1 L,0012\n"
    response = client.post(
        root + "/ingest/retail_grocery/csv",
        files={"file": ("x.csv", csv)},
        headers=headers("GROC001", 2, 1),
    )
    assert response.json()["summary"]["unchanged"] == 1


def test_replay_persistence_failure(client, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(RetailGroceryAdapter, "price_field", "old_price")
        send(client, [row()])
    ident = get(client, "/ops/dlq")[0]["id"]

    def fail(*args):
        raise OperationalError("injected", {}, Exception())

    event.listen(Item, "before_insert", fail)
    try:
        assert retry(client, ident).status_code == 503
    finally:
        event.remove(Item, "before_insert", fail)
    assert not items(client)
    assert get(client, "/ops/dlq/" + ident)["attempts"][0]["reason"] == "DATABASE_FAILURE"
    assert retry(client, ident).status_code == 200
