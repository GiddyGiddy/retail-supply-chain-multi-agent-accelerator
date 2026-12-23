"""Shared pieces for reading supplier documents with a model.

The model has no tools. Callers use a value only if it can be found in the document text.
"""

import re
from decimal import Decimal, InvalidOperation

from agents.llm import llm_client

_NUMBER = re.compile(r"\d+(?:[.,'\u00a0\u202f ]\d{3})*(?:[.,]\d+)?")
_PLAIN_NUMBER = re.compile(r"\d+(?:[.,']\d+)*")


def complete(messages: list[dict[str, str]], model: str) -> str:
    """Return the model's JSON answer as text."""
    response = llm_client().chat.completions.create(
        model=model, reasoning_effort="low", response_format={"type": "json_object"}, messages=messages,
    )
    return response.choices[0].message.content or ""


def plain(text: str) -> str:
    """Ignore layout and case when looking for a quote."""
    return " ".join(text.split()).casefold()


def numbers(quote: str) -> set[Decimal]:
    """Every value the digits in a quote could mean, in English or European notation."""
    found = set()
    for token in [*_NUMBER.findall(quote), *_PLAIN_NUMBER.findall(quote)]:
        compact = re.sub(r"['\u00a0\u202f ]", "", token)
        candidates = [re.sub(r"[.,]", "", compact)]
        separator = max(compact.rfind("."), compact.rfind(","))
        if separator >= 0:
            candidates.append(re.sub(r"[.,]", "", compact[:separator]) + "." + compact[separator + 1:])
        for candidate in candidates:
            try:
                found.add(Decimal(candidate))
            except InvalidOperation:
                continue
    return found
