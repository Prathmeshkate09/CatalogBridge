"""Normalize partner records independently and preserve failed input for replay."""

import csv
import io
import re
from collections import Counter
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    BeforeValidator,
    Field,
    StringConstraints,
    ValidationError,
    model_validator,
)

Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]


def money(value):
    try:
        amount = Decimal(str(value))
        if (
            amount.is_finite()
            and 0 <= amount <= Decimal("92233720368547758.07")
            and amount == amount.quantize(Decimal(".01"))
        ):
            return int(amount * 100)
    except InvalidOperation as e:
        raise ValueError("Expected an INR amount") from e
    raise ValueError("Expected non-negative INR with at most two decimal places")


class ModifierOption(BaseModel):
    name: Name
    price_minor: Annotated[int, BeforeValidator(money)] = Field(validation_alias="price")


class ModifierGroup(BaseModel):
    name: Name = Field(validation_alias="group_name")
    min_select: int = Field(default=0, ge=0, strict=True)
    max_select: int = Field(default=1, ge=1, strict=True)
    options: list[ModifierOption]

    @model_validator(mode="after")
    def choices(self):
        if self.min_select > self.max_select or self.min_select > len(self.options):
            raise ValueError("Required selections exceed available choices")
        return self


class RestaurantAttributes(BaseModel):
    prep_time_minutes: int | None = Field(
        default=None, ge=0, strict=True, validation_alias="preparation_time"
    )
    dietary_tags: list[Name] = Field(default_factory=list)
    modifier_groups: list[ModifierGroup] = Field(default_factory=list)


class RetailAttributes(BaseModel):
    sku: Name
    barcode: Name | None
    unit_quantity: Decimal
    unit_type: Literal["ml", "L", "g", "kg", "pc"]


class CatalogItem(BaseModel):
    external_id: Name
    name: Name
    description: str | None = None
    category: Name | None = None
    price_minor: int = Field(ge=0)
    currency: str
    stock_quantity: int | None = None
    is_available: bool
    restaurant: RestaurantAttributes | None = None
    retail: RetailAttributes | None = None


class CanonicalCatalog(BaseModel):
    merchant_id: str
    vertical: str
    currency: str
    sync_mode: Literal["full", "delta"]
    source_version: int
    items: list[CatalogItem] = Field(default_factory=list)


class Invalid(ValueError):
    def __init__(self, code, path, message):
        self.code, self.path = code, path
        super().__init__(message)


@dataclass
class AdapterResult:
    catalog: CanonicalCatalog
    failures: list = field(default_factory=list)
    gaps: Counter = field(default_factory=Counter)
    deletes: set = field(default_factory=set)
    withheld: set = field(default_factory=set)

    def inspect(self, obj, known, path=""):
        if isinstance(obj, dict):
            for key in obj.keys() - known:
                self.gap(
                    path + key, obj[key], "warning" if key == "packaging_fee" else "informational"
                )

    def gap(self, path, value, severity):
        if len(path) > 500:
            raise Invalid(
                "UNSUPPORTED_SCHEMA", "field", "Partner field path exceeds 500 characters"
            )
        kind = {
            str: "string",
            int: "number",
            float: "number",
            dict: "object",
            list: "array",
            bool: "boolean",
            type(None): "null",
        }[type(value)]
        self.gaps[(path, kind, severity)] += 1

    def fail(self, raw, key, path, error):
        if isinstance(error, ValidationError):
            errors = [
                {"field_path": path + "." + ".".join(map(str, e["loc"])), "message": e["msg"]}
                for e in error.errors()
            ]
            code = (
                "INVALID_MODIFIER"
                if "modifier_groups" in errors[0]["field_path"]
                else "INVALID_FIELD"
            )
        else:
            errors = [
                {
                    "field_path": path + ("." + error.path if error.path else ""),
                    "message": str(error),
                }
            ]
            code = error.code
        self.failures.append(
            dict(
                external_id=key,
                error_code=code,
                field_path=errors[0]["field_path"],
                errors=errors,
                raw_payload=raw,
            )
        )


def array(value, path):
    if not isinstance(value, list):
        raise Invalid("UNSUPPORTED_SCHEMA", path, "Expected array")
    return value


def flag(value, path):
    if type(value) is bool:
        return value
    if isinstance(value, str) and value.lower() in ("true", "false"):
        return value.lower() == "true"
    raise Invalid("INVALID_FIELD", path, "Expected true or false")


def csv_feed(content):
    rows = csv.reader(io.StringIO(content, newline=""), strict=True)
    header = next(rows, [])
    if not header or any(not h.strip() for h in header) or len(header) != len(set(header)):
        raise Invalid("UNSUPPORTED_SCHEMA", "header", "Missing or duplicate CSV columns")
    items = []
    for index, row in enumerate(rows, 2):
        if len(row) != len(header):
            raise Invalid("UNSUPPORTED_SCHEMA", f"row[{index}]", "CSV column count mismatch")
        items.append(dict(zip(header, row)))
    return {"items": items}


class RestaurantPOSAdapter:
    id_field = "item_id"
    name_field = "item_name"
    price_field = "selling_price"
    prefix = "categories[].items[]."
    known = {
        "item_id",
        "item_name",
        "description",
        "selling_price",
        "available",
        "preparation_time",
        "dietary_tags",
        "modifier_groups",
        "operation",
        "currency",
    }

    @staticmethod
    def rows(feed, result):
        result.inspect(feed, {"restaurant_id", "merchant_id", "currency", "categories"})
        for i, group in enumerate(array(feed.get("categories"), "categories")):
            path = f"categories[{i}]"
            if not isinstance(group, dict):
                raise Invalid("UNSUPPORTED_SCHEMA", path, "Expected category object")
            result.inspect(group, {"category_name", "items"}, "categories[].")
            for j, row in enumerate(array(group.get("items"), path + ".items")):
                yield {"record": row, "category": group.get("category_name")}, f"{path}.items[{j}]"

    @classmethod
    def inspect_nested(cls, row, result):
        prefix = cls.prefix + "modifier_groups[]."
        if not isinstance(row.get("modifier_groups"), list):
            return
        for group in row["modifier_groups"]:
            result.inspect(group, {"group_name", "min_select", "max_select", "options"}, prefix)
            if isinstance(group, dict) and isinstance(group.get("options"), list):
                for option in group["options"]:
                    result.inspect(option, {"name", "price"}, prefix + "options[].")

    @staticmethod
    def product(row, raw, result, key):
        attrs = RestaurantAttributes.model_validate(row)
        return dict(
            category=raw["category"],
            is_available=flag(row.get("available", True), "available"),
            restaurant=attrs,
        )


class RetailGroceryAdapter:
    id_field = "sku"
    name_field = "product_name"
    price_field = "price"
    prefix = "items[]."
    known = {
        "sku",
        "product_name",
        "description",
        "category",
        "price",
        "available",
        "stock",
        "unit",
        "barcode",
        "operation",
        "currency",
        "rx_required",
    }

    @staticmethod
    def rows(feed, result):
        result.inspect(feed, {"merchant_id", "currency", "items"})
        for i, row in enumerate(array(feed.get("items"), "items")):
            yield {"record": row}, f"items[{i}]"

    @staticmethod
    def product(row, raw, result, key):
        stock = str(row.get("stock"))
        if not re.fullmatch(r"[0-9]{1,10}", stock) or int(stock) > 2147483647:
            raise Invalid("INVALID_STOCK", "stock", "Expected a non-negative integer")
        unit = re.fullmatch(
            r"([0-9]{1,12}(?:\.[0-9]{1,6})?)\s*(ml|l|kg|g|pc)", str(row.get("unit")).strip().lower()
        )
        if not unit or Decimal(unit[1]) <= 0:
            raise Invalid("INVALID_UNIT", "unit", "Expected positive ml, L, g, kg or pc")
        available = flag(row.get("available", True), "available")
        return dict(
            category=row.get("category"),
            stock_quantity=int(stock),
            is_available=available and int(stock) > 0,
            retail=RetailAttributes(
                sku=key,
                barcode=None if row.get("barcode") == "" else row.get("barcode"),
                unit_quantity=Decimal(unit[1]).normalize(),
                unit_type="L" if unit[2] == "l" else unit[2],
            ),
        )


ADAPTERS = {"restaurant_pos": RestaurantPOSAdapter, "retail_grocery": RetailGroceryAdapter}


def normalize(merchant, feed, mode, version, limit):
    adapter = ADAPTERS[merchant.partner_type]
    result = AdapterResult(
        CanonicalCatalog(
            merchant_id=merchant.external_id,
            vertical=merchant.vertical,
            currency=merchant.currency,
            sync_mode=mode,
            source_version=version,
        )
    )
    records = []
    counts = Counter()
    for raw, path in adapter.rows(feed, result):
        if len(records) >= limit:
            raise Invalid("FEED_TOO_LARGE", "items", "Item limit exceeded")
        row = raw["record"]
        value = row.get(adapter.id_field) if isinstance(row, dict) else None
        key = value.strip() if isinstance(value, str) else None
        records.append((raw, path, key))
        counts[key] += 1

    for raw, path, key in records:
        try:
            row = raw["record"]
            if not isinstance(row, dict):
                raise Invalid("UNSUPPORTED_SCHEMA", "", "Expected object")
            result.inspect(row, adapter.known, adapter.prefix)
            if adapter is RestaurantPOSAdapter:
                adapter.inspect_nested(row, result)
            delete = row.get("operation", "upsert") == "delete"
            restricted = False
            if "rx_required" in row or (merchant.vertical == "pharmacy" and not delete):
                rx = row.get("rx_required")
                restricted = not (rx is False or isinstance(rx, str) and rx.lower() == "false")
                if restricted:
                    result.gap(adapter.prefix + "rx_required", rx, "critical")
                    if key:
                        result.withheld.add(key)
            if not key or len(key) > 150 or any(c in key for c in "/?#") or key in (".", ".."):
                raise Invalid("MISSING_PRODUCT_ID", adapter.id_field, "Expected a valid string ID")
            if counts[key] > 1:
                raise Invalid("DUPLICATE_SKU", adapter.id_field, "Repeated product ID")
            if restricted:
                raise Invalid(
                    "RESTRICTED_PRODUCT",
                    "rx_required",
                    "Publication requires explicit unrestricted status",
                )
            if delete and mode == "delta":
                result.deletes.add(key)
                continue
            if row.get("operation", "upsert") != "upsert":
                raise Invalid("INVALID_OPERATION", "operation", "Only deltas support delete")
            if row.get("currency", merchant.currency) != merchant.currency:
                raise Invalid("CURRENCY_MISMATCH", "currency", "Merchant currency mismatch")
            name = row.get(adapter.name_field)
            if not isinstance(name, str) or not name.strip():
                raise Invalid("MISSING_NAME", adapter.name_field, "Expected product name")
            try:
                price = money(row.get(adapter.price_field))
            except ValueError as exc:
                raise Invalid("INVALID_PRICE", adapter.price_field, str(exc)) from exc
            data = adapter.product(row, raw, result, key)
            result.catalog.items.append(
                CatalogItem(
                    external_id=key,
                    name=name,
                    currency=merchant.currency,
                    price_minor=price,
                    description=row.get("description"),
                    **data,
                )
            )
        except (ValidationError, Invalid) as exc:
            result.fail(raw, key, path, exc)
    return result
