"""Exercise a local demo deployment using its public HTTP interfaces."""

import json
from pathlib import Path
from uuid import uuid4

import httpx

from app.config import settings

feeds = Path(__file__).resolve().parents[1] / "sample_feeds"
api = "http://127.0.0.1:8107/api/v1/"


def auth(role):
    return {"X-API-Key": settings.keys[role]}


def demo(client):
    def get(path, role="ops"):
        r = client.get(path, headers=auth(role))
        r.raise_for_status()
        return r.json()

    merchants = get("ops/merchants")
    versions = {m["merchant_id"]: m["last_source_version"] for m in merchants}
    print("Freshness before demo:", [(m["merchant_id"], m["status"]) for m in merchants])
    first = versions["REST001"] == 0

    def push(code, payload, count, csv=False):
        versions[code] += 1
        headers = {
            **auth(code),
            "X-Source-Version": str(versions[code]),
            "Idempotency-Key": str(uuid4()),
            "X-Snapshot-Complete": "true",
            "X-Sync-Mode": "full",
            "X-Expected-Count": str(count),
        }
        path = "ingest/" + ("restaurant_pos" if code == "REST001" else "retail_grocery")
        if csv:
            result = client.post(
                path + "/csv", headers=headers, files={"file": ("feed.csv", payload, "text/csv")}
            )
        else:
            result = client.post(path, headers=headers, json=payload)
            retry = client.post(path, headers=headers, json=payload)
            assert retry.json() == result.json()
        result.raise_for_status()
        response = result.json()
        print(code, versions[code], response["status"], response["summary"])
        return response["summary"]

    menu = json.loads((feeds / "restaurant/initial_menu.json").read_text())
    products = menu["categories"][0]["items"]
    products.extend(
        {"item_id": f"P{i:03}", "item_name": f"Lunch {i}", "selling_price": 100 + i}
        for i in range(4, 101)
    )
    initial = push("REST001", menu, 100)
    if first:
        assert initial["added"] == 100
    repeated = push("REST001", menu, 100)
    assert repeated["unchanged"] == 100
    for item in products[:5]:
        item["selling_price"] += 30
    products[-3:] = [
        {"item_id": f"P{i}", "item_name": f"Special {i}", "selling_price": 320} for i in (101, 102)
    ]
    products[0]["packaging_fee"] = 10
    summary = push("REST001", menu, 99)
    # Previously deactivated specials return as updates on repeat runs.
    assert summary["added"] == 2 if first else 0 <= summary["added"] <= 2
    assert summary["updated"] + summary["added"] == 7
    assert summary["unchanged"] == 92 and summary["deactivated"] == 3
    assert summary["received"] == 99 and summary["failed"] == 0
    published = get("catalog/REST001/items?limit=150", "delivery")["items"]
    assert len(published) == 99 and published[0]["price_minor"] == 28000
    assert {p["external_id"] for p in published} == {p["item_id"] for p in products}
    for file, count in [("inventory", 2), ("updated_inventory", 2), ("invalid_inventory", 5)]:
        push("GROC001", (feeds / "grocery" / (file + ".csv")).read_bytes(), count, True)
    assert not get("catalog/GROC001/items/MILK001", "delivery")["is_available"]
    push("PHAR001", json.loads((feeds / "pharmacy/products.json").read_text()), 2)
    assert [p["external_id"] for p in get("catalog/PHAR001", "delivery")["items"]] == ["SOAP001"]
    failures = get("ops/dlq?merchant_id=GROC001&status=pending")
    bad = next(e for e in failures if e["error_code"] == "INVALID_PRICE")
    replay = client.post("ops/dlq/" + bad["id"] + "/replay", headers=auth("ops"))
    assert replay.status_code == 409 and replay.json()["reason"] == "INVALID_PRICE"
    print("Invalid price remains quarantined. Schema gaps:", get("ops/schema-gaps"))
    print("Health:", get("ops/health"))
    print("Delivery catalog verified. See http://127.0.0.1:8107/docs")


if __name__ == "__main__":
    with httpx.Client(base_url=api, timeout=30, trust_env=False) as client:
        demo(client)
