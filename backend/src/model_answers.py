"""Remember model answers by the facts they were given, so the same facts are sent once."""

import hashlib
import json
from typing import Any

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from src.models import ModelAnswer


def key(*facts: Any) -> str:
    return hashlib.sha256(json.dumps(facts, sort_keys=True, default=str).encode()).hexdigest()


def saved(db: Session, signature: str) -> dict[str, Any] | None:
    row = db.get(ModelAnswer, signature)
    return None if row is None else row.answers


def save(db: Session, signature: str, answers: dict[str, Any]) -> None:
    """Commits; another replica may have saved the same answer first."""
    db.add(ModelAnswer(signature=signature, answers=answers))
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
