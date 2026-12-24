"""Parse supplier, forwarder or 3PL shipment manifests into normalized allocation claims.

Rows are claims by the submitter, not facts: nothing here resolves a shipment with a
tracking provider or checks BC. Malformed submissions are rejected as a whole so a
partial manifest is never stored.
"""

import csv
import hashlib
import io
import json
import re
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

from pydantic import (
    AwareDatetime, BaseModel, ConfigDict, Field, StrictInt, field_validator, model_validator,
)

MAX_LINES = 5000
MAX_CSV_CHARS = 2_000_000
_PRINTABLE = re.compile(r"[^\x00-\x1f\x7f]+")
_GTIN = re.compile(r"\d{8}|\d{12,14}")
_CSV_REQUIRED = (
    "allocation_id", "po_number", "po_line_no", "item_sku", "allocated_qty", "uom", "transport_mode",
    "carrier_scac", "master_bol_or_tracking", "container_or_sscc", "tracker_provider",
)
_CSV_OPTIONAL = ("gtin", "etd_utc")
Provider = Literal["terminal49", "aftership", "dhl"]


def _text(value: Any) -> Any:
    if isinstance(value, str) and not _PRINTABLE.fullmatch(value):
        raise ValueError("Control characters are not allowed")
    return value


class ManifestLine(BaseModel):
    """One claimed allocation: this quantity of a PO line is in this container or parcel."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, allow_inf_nan=False)

    source_allocation_id: str = Field(min_length=1, max_length=100)
    po_number: str = Field(min_length=1, max_length=20)
    po_line_no: StrictInt = Field(gt=0)
    item_sku: str = Field(min_length=1, max_length=50)
    gtin: str | None = Field(default=None, max_length=14)
    allocated_qty: Decimal = Field(gt=0, max_digits=38, decimal_places=12)
    uom: str = Field(min_length=1, max_length=10)
    transport_mode: Literal["ocean", "parcel"]
    carrier_code: str = Field(min_length=1, max_length=20)
    tracker_provider: Provider
    master_bol: str | None = Field(default=None, min_length=1, max_length=50)
    tracking_number: str | None = Field(default=None, min_length=1, max_length=50)
    container_number: str | None = Field(default=None, min_length=1, max_length=50)
    sscc: str | None = Field(default=None, min_length=1, max_length=50)
    etd: AwareDatetime | None = None

    @field_validator(
        "source_allocation_id", "po_number", "item_sku", "uom", "carrier_code", "master_bol",
        "tracking_number", "container_number", "sscc", mode="after",
    )
    @classmethod
    def printable(cls, value: Any) -> Any:
        return _text(value)

    @field_validator("transport_mode", "tracker_provider", mode="before")
    @classmethod
    def lower(cls, value: Any) -> Any:
        return value.strip().lower() if isinstance(value, str) else value

    @field_validator("gtin")
    @classmethod
    def gtin_digits(cls, value: str | None) -> str | None:
        if value is not None and not _GTIN.fullmatch(value):
            raise ValueError("GTIN must be 8 or 12-14 digits")
        return value

    @model_validator(mode="after")
    def mode_matches_provider(self) -> "ManifestLine":
        if self.transport_mode == "ocean":
            if self.tracker_provider != "terminal49":
                raise ValueError("Ocean allocations are tracked with terminal49")
            if not self.master_bol or not self.container_number or self.tracking_number or self.sscc:
                raise ValueError("Ocean allocations need a master BOL and container number only")
        else:
            if self.tracker_provider == "terminal49":
                raise ValueError("Parcel allocations are tracked with aftership or dhl")
            if not self.tracking_number or self.master_bol or self.container_number:
                raise ValueError("Parcel allocations need a tracking number (and optional SSCC) only")
        return self


class _JsonLine(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    po_number: str
    po_line_no: StrictInt
    item_sku: str
    gtin: str | None = None
    allocated_qty: Decimal
    uom: str


class _Equipment(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    container_number: str = Field(min_length=1, max_length=50)
    seal_number: str | None = Field(default=None, max_length=50)
    lines: list[_JsonLine] = Field(min_length=1, max_length=500)


class _Shipment(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    tracker_provider: Provider
    carrier_scac: str = Field(min_length=1, max_length=20)
    master_bol: str | None = None
    tracking_number: str | None = None

    @field_validator("tracker_provider", mode="before")
    @classmethod
    def lower(cls, value: Any) -> Any:
        return value.strip().lower() if isinstance(value, str) else value


class JsonManifest(BaseModel):
    """The nested ASN / DESADV-style document: one shipment, many containers or parcels."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    manifest_id: str = Field(min_length=1, max_length=100)
    supplier_code: str | None = Field(default=None, max_length=50)
    shipment: _Shipment
    equipment_allocations: list[_Equipment] = Field(min_length=1, max_length=500)


class ManifestSubmission(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    source_type: Literal["supplier_asn", "forwarder", "three_pl"]
    source_name: str = Field(min_length=1, max_length=100)
    revision: StrictInt = Field(ge=1)
    status: Literal["active", "cancelled"] = "active"
    sent_at: AwareDatetime | None = None
    manifest_id: str | None = Field(default=None, min_length=1, max_length=100)
    manifest: JsonManifest | None = None
    csv: str | None = Field(default=None, max_length=MAX_CSV_CHARS)

    @model_validator(mode="after")
    def exactly_one_content(self) -> "ManifestSubmission":
        content = [value for value in (self.manifest, self.csv) if value is not None]
        if self.status == "cancelled":
            if content or not self.manifest_id:
                raise ValueError("A cancellation needs manifest_id and no manifest content")
        elif len(content) != 1:
            raise ValueError("Provide exactly one of manifest or csv")
        elif self.manifest is not None:
            if self.manifest_id not in (None, self.manifest.manifest_id):
                raise ValueError("manifest_id does not match the manifest document")
        elif not self.manifest_id:
            raise ValueError("manifest_id is required with csv")
        return self


def _decimal(value: str) -> Decimal:
    try:
        return Decimal(value.strip())
    except InvalidOperation as error:
        raise ValueError("Quantity is not a number") from error


def parse_csv(text: str) -> list[ManifestLine]:
    try:
        return _parse_csv(text)
    except csv.Error as error:
        raise ValueError("The CSV could not be parsed") from error


def _parse_csv(text: str) -> list[ManifestLine]:
    reader = csv.DictReader(io.StringIO(text, newline=""), strict=True)
    header = [name.strip() for name in (reader.fieldnames or [])]
    unknown = set(header) - set(_CSV_REQUIRED) - set(_CSV_OPTIONAL)
    if unknown or not set(_CSV_REQUIRED) <= set(header) or len(header) != len(set(header)):
        raise ValueError("CSV header does not match the manifest columns")
    reader.fieldnames = header
    lines: list[ManifestLine] = []
    for number, row in enumerate(reader, start=2):
        if len(lines) >= MAX_LINES:
            raise ValueError(f"A manifest may contain at most {MAX_LINES} rows")
        if None in row or any(value is None for value in row.values()):
            raise ValueError(f"Row {number} has the wrong number of columns")
        values = {key: value.strip() for key, value in row.items()}
        ocean = values["transport_mode"].lower() == "ocean"
        key_field, equipment_field = (
            ("master_bol", "container_number") if ocean else ("tracking_number", "sscc")
        )
        try:
            if not values["po_line_no"].isdigit():
                raise ValueError("po_line_no is missing or not a whole number")
            lines.append(ManifestLine.model_validate({
                "source_allocation_id": values["allocation_id"], "po_number": values["po_number"],
                "po_line_no": int(values["po_line_no"]), "item_sku": values["item_sku"],
                "gtin": values.get("gtin") or None, "allocated_qty": _decimal(values["allocated_qty"]),
                "uom": values["uom"], "transport_mode": values["transport_mode"],
                "carrier_code": values["carrier_scac"], "tracker_provider": values["tracker_provider"],
                key_field: values["master_bol_or_tracking"] or None,
                equipment_field: values["container_or_sscc"] or None,
                "etd": values.get("etd_utc") or None,
            }))
        except ValueError as error:
            raise ValueError(f"Row {number} is invalid: {_first_error(error)}") from error
    if not lines:
        raise ValueError("The manifest contains no rows")
    return lines


def parse_json(document: JsonManifest) -> list[ManifestLine]:
    shipment = document.shipment
    ocean = shipment.tracker_provider == "terminal49"
    lines: list[ManifestLine] = []
    for equipment in document.equipment_allocations:
        for item in equipment.lines:
            if len(lines) >= MAX_LINES:
                raise ValueError(f"A manifest may contain at most {MAX_LINES} lines")
            identity = f"{document.manifest_id}:{equipment.container_number}:{item.po_number}:{item.po_line_no}"
            try:
                lines.append(ManifestLine.model_validate({
                    "source_allocation_id": identity, "po_number": item.po_number,
                    "po_line_no": item.po_line_no, "item_sku": item.item_sku, "gtin": item.gtin,
                    "allocated_qty": item.allocated_qty, "uom": item.uom,
                    "transport_mode": "ocean" if ocean else "parcel",
                    "carrier_code": shipment.carrier_scac, "tracker_provider": shipment.tracker_provider,
                    "master_bol": shipment.master_bol if ocean else None,
                    "tracking_number": None if ocean else shipment.tracking_number,
                    "container_number": equipment.container_number if ocean else None,
                    "sscc": None if ocean else equipment.container_number,
                }))
            except ValueError as error:
                raise ValueError(f"Line {identity} is invalid: {_first_error(error)}") from error
    return lines


def _first_error(error: ValueError) -> str:
    errors = getattr(error, "errors", None)
    if callable(errors):
        first = errors()[0]
        return f"{'.'.join(str(part) for part in first['loc'])}: {first['msg']}"
    return str(error)


def normalize(submission: ManifestSubmission) -> tuple[str, str | None, list[ManifestLine]]:
    """Return (manifest_id, supplier_code, lines); lines are empty for a cancellation."""
    if submission.status == "cancelled":
        return str(submission.manifest_id), None, []
    if submission.manifest is not None:
        lines = parse_json(submission.manifest)
        manifest_id, supplier = submission.manifest.manifest_id, submission.manifest.supplier_code
    else:
        lines = parse_csv(submission.csv or "")
        manifest_id, supplier = str(submission.manifest_id), None
    identities = [line.source_allocation_id for line in lines]
    if len(identities) != len(set(identities)):
        raise ValueError("Allocation IDs must be unique within a manifest")
    return manifest_id, supplier, lines


def content_hash(submission: ManifestSubmission, lines: list[ManifestLine]) -> str:
    """Hash of the normalized content, so formatting differences do not look like changes."""
    canonical = json.dumps(
        {"status": submission.status, "lines": sorted(
            (line.model_dump(mode="json") for line in lines), key=lambda item: item["source_allocation_id"],
        )},
        sort_keys=True, separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode()).hexdigest()
