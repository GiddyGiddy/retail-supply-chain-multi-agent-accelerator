"""Delivery risk from approved reports: extra days and lower reliability for the vendors they name.

Evidence is a report a person approved and tagged with vendor numbers. Code keeps only findings
that quote it and name a tagged vendor, and maps the level to fixed figures.
"""

from datetime import date
from typing import Any

from sqlalchemy.orm import Session

from agents.allocation_sourcing.risk import Finding, assess
from agents.document_reading import plain
from agents.llm import feature_on
from src import model_answers

BUFFER_DAYS = {"low": 2, "medium": 5, "high": 10}
PENALTY = {"low": 0.1, "medium": 0.2, "high": 0.3}


def enabled() -> bool:
    return feature_on("SUPPLIER_RISK_ENABLED")


def evidence_for(context: dict[str, Any], vendors: set[str], today: date) -> list[dict[str, Any]]:
    """Current reports tagged with one of the vendors, reduced to their own quoted words."""
    found = []
    for report in context.get("reports", []):
        named = sorted(vendors & set(report.get("vendor_numbers") or []))
        quotes = [row.get("evidence_quote") for row in report.get("candidates", []) if row.get("evidence_quote")]
        if not named or not quotes or report.get("status") == "stale":
            continue
        if str(report.get("expires_at", ""))[:10] < today.isoformat():
            continue
        found.append({
            "id": f"report:{report['id']}", "vendors": named, "shipping_mode": report.get("shipping_mode"),
            "text": f"{report.get('source')}: " + " | ".join(quotes),
        })
    return found


def validate(findings: list[Finding], evidence: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Findings that quote a report filed for that vendor, the strongest first."""
    known = {item["id"]: item for item in evidence}
    kept = []
    for finding in findings:
        item = known.get(finding.evidence_id)
        if item is None or finding.vendor_id not in item["vendors"] or plain(finding.quote) not in plain(item["text"]):
            continue
        kept.append({
            "vendor_id": finding.vendor_id, "level": finding.level, "days": BUFFER_DAYS[finding.level],
            "penalty": PENALTY[finding.level], "shipping_mode": item["shipping_mode"], "quote": finding.quote,
            "evidence_id": finding.evidence_id, "rationale": finding.rationale,
        })
    return sorted(kept, key=lambda row: -row["days"])


def findings_for(
    db: Session, sku: str, vendors: set[str], context: dict[str, Any], today: date,
) -> list[dict[str, Any]]:
    """Checked findings for an item's vendors; the model is asked once per set of evidence."""
    evidence = evidence_for(context, vendors, today)
    if not evidence:
        return []
    key = model_answers.key("supplier-risk", sorted(vendors), evidence)
    saved = model_answers.saved(db, key)
    if saved is None:
        findings = assess({"item": sku, "vendors": sorted(vendors), "evidence": evidence})
        if findings is None:
            return []
        saved = {"findings": [finding.model_dump() for finding in findings]}
        model_answers.save(db, key, saved)
    return validate([Finding.model_validate(row) for row in saved["findings"]], evidence)
