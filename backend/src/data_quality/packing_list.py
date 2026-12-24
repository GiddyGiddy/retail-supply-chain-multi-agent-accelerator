"""Turn a packing list into a draft manifest CSV for a person to check and submit.

Nothing is stored here. The PO line number and unit come from the saved Business Central
snapshot when exactly one open line matches; quantities only ever come from the document.
"""

import base64
import binascii
import csv
import io

from pypdf import PdfReader

from agents.data_quality.packing_list import PackingList, Row, compact, container_number_ok
from src.integrations.business_central_reader import OpenPurchaseOrders, PurchaseOrderLineView
from src.procurement_vendor.vendor_confirmation import PIECE_UNITS

MAX_PDF_BYTES = 5_000_000
MAX_PDF_PAGES = 20
MAX_TEXT_CHARS = 40_000
CSV_COLUMNS = (
    "allocation_id", "po_number", "po_line_no", "item_sku", "allocated_qty", "uom", "transport_mode",
    "carrier_scac", "master_bol_or_tracking", "container_or_sscc", "tracker_provider", "etd_utc",
)


def pdf_text(encoded: str) -> str:
    try:
        data = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError) as error:
        raise ValueError("The file could not be decoded") from error
    if len(data) > MAX_PDF_BYTES or not data.startswith(b"%PDF-"):
        raise ValueError("Upload a PDF of at most 5 MB")
    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted:
            raise ValueError("The PDF is password protected")
        if len(reader.pages) > MAX_PDF_PAGES:
            raise ValueError(f"The PDF has more than {MAX_PDF_PAGES} pages")
        text = "\n".join(page.extract_text(extraction_mode="layout") or "" for page in reader.pages)
    except ValueError:
        raise
    except Exception as error:
        # A damaged or hostile file can raise many different errors in the parser.
        raise ValueError("The PDF could not be read") from error
    if not text.strip():
        raise ValueError("The PDF has no text, so it is probably a scan. Paste the text instead.")
    if len(text) > MAX_TEXT_CHARS:
        raise ValueError("The document is too long; split it")
    return text


def _unit(value: str) -> str:
    return compact(value)


def _order_line(
    snapshot: OpenPurchaseOrders, po_number: str, item: str, stated_line: int | None,
) -> tuple[str, PurchaseOrderLineView] | None:
    matches = [
        (order.number, line)
        for order in snapshot.orders if compact(order.number) == compact(po_number)
        for line in order.lines
        if compact(line.item_number) == compact(item) and line.quantity > line.received_quantity
    ]
    if len(matches) > 1:
        matches = [pair for pair in matches if pair[1].sequence == stated_line]
    return matches[0] if len(matches) == 1 else None


def draft_manifest(document: PackingList, snapshot: OpenPurchaseOrders | None) -> tuple[str, list[str]]:
    warnings = list(document.warnings)
    if snapshot is None:
        warnings.append("No Business Central snapshot, so PO lines were not matched. Load open PO lines first.")
    output = io.StringIO()
    writer = csv.writer(output, lineterminator="\n")
    writer.writerow(CSV_COLUMNS)
    dhl = "DHL" in (document.carrier_name or "").upper()
    for number, row in enumerate(document.rows, start=1):
        values = _values(document, row, snapshot, dhl, number, warnings)
        missing = [
            column for column in CSV_COLUMNS
            if values[column] == "" and column not in ("etd_utc", "container_or_sscc")
        ]
        if values["transport_mode"] == "ocean" and not values["container_or_sscc"]:
            missing.append("container_or_sscc")
        if missing:
            warnings.append(f"Row {number}: fill in {', '.join(missing)}.")
        writer.writerow([values[column] for column in CSV_COLUMNS])

    quantities = [row.quantity for row in document.rows]
    if document.total_quantity is not None and all(quantity is not None for quantity in quantities):
        if sum(quantities) != document.total_quantity:
            warnings.append(
                f"The rows add up to {sum(quantities):f} but the document's total is "
                f"{document.total_quantity:f}. A row may be missing or wrong."
            )
    warnings.append("Compare every row with the document before submitting; rows can be missed or misread.")
    return output.getvalue(), warnings


def _values(
    document: PackingList, row: Row, snapshot: OpenPurchaseOrders | None, dhl: bool, number: int,
    warnings: list[str],
) -> dict[str, str]:
    po_number = row.po_number or document.po_number or ""
    item = row.item_number or ""
    line_number, unit = row.po_line_no, row.unit or ""
    if snapshot is not None and po_number and item:
        match = _order_line(snapshot, po_number, item, row.po_line_no)
        if match is None:
            warnings.append(f"Row {number}: no single open line for item {item} on order {po_number}.")
            known = {
                line.sequence for order in snapshot.orders
                if compact(order.number) == compact(po_number) for line in order.lines
            }
            # A number that is no line of this order is most likely the document's own position.
            if known and line_number not in known:
                line_number = None
        else:
            po_number, line = match
            line_number, item = line.sequence, line.item_number
            ordered = line.unit_of_measure or ""
            same_pieces = _unit(unit) in PIECE_UNITS and _unit(ordered) in PIECE_UNITS
            if not unit:
                unit = ordered
                warnings.append(f"Row {number}: no unit stated; {ordered} was taken from the order.")
            elif _unit(unit) == _unit(ordered) or same_pieces:
                if unit != ordered:
                    warnings.append(f"Row {number}: written as {unit}; the order's unit {ordered} is used.")
                unit = ordered

    container = compact(row.container_number) if row.container_number else ""
    if container and not container_number_ok(container):
        warnings.append(f"Row {number}: container number {container} fails its check digit.")
    ocean = bool(container)
    tracking = compact(document.tracking_number) if document.tracking_number else ""
    return {
        "allocation_id": f"A-{number}",
        "po_number": po_number,
        "po_line_no": "" if line_number is None else str(line_number),
        "item_sku": item,
        "allocated_qty": "" if row.quantity is None else f"{row.quantity:f}",
        "uom": unit,
        "transport_mode": "ocean" if ocean else "parcel",
        "carrier_scac": document.carrier_scac or ("DHL" if dhl and not ocean else ""),
        "master_bol_or_tracking": (compact(document.master_bol) if document.master_bol else "") if ocean else tracking,
        "container_or_sscc": container if ocean else (row.sscc or ""),
        "tracker_provider": "terminal49" if ocean else "dhl" if dhl else "aftership",
        "etd_utc": f"{document.ship_date.isoformat()}T00:00:00Z" if document.ship_date else "",
    }
