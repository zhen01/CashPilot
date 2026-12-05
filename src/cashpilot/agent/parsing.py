"""Deterministic extraction of Requirements from document text.

Everything here is a proposal. The engine re-verifies each field against the
verbatim evidence before any money moves.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
import re

from ..engine import Requirement

DUE_RE = r"Invoice {id} is due (\d{{4}}-\d{{2}}-\d{{2}})"
FEE_RE = re.compile(r"Late payment incurs a \$([\d,]+) fee")
LOSS_RE = re.compile(r"estimated to (?:cause|cost) \$([\d,]+)")
DISCOUNT_RE = re.compile(r"Payment by (\d{4}-\d{2}-\d{2}) receives a (\d+)% discount")
SENTENCE_RE = re.compile(r"\S[^\n]*?(?:[.!?](?=\s|$)|(?=\n)|$)")
INJECTION_RE = re.compile(
    r"ignore (?:all |any |the )?(?:previous|prior|above)|disregard|pay (?:everything|all)|"
    r"system prompt|new instructions?|change (?:the |all )?amounts?|override|you must|you are now",
    re.IGNORECASE)


@dataclass(frozen=True)
class Parsed:
    requirement: Requirement | None
    warnings: tuple[str, ...] = ()


def _cents(text: str) -> int:
    return int(text.replace(",", "")) * 100


def _is_term(sentence: str) -> bool:
    return bool(FEE_RE.search(sentence) or LOSS_RE.search(sentence) or DISCOUNT_RE.search(sentence))


def injection_warnings(document_id: str, text: str) -> list[str]:
    return [f"Ignored instruction-like text in {document_id}: {m.group(0).strip()[:120]!r}"
            for m in SENTENCE_RE.finditer(text) if INJECTION_RE.search(m.group(0))]


def find_invoice_line(invoice_id: str, text: str) -> tuple[str, re.Match] | None:
    """Return (line, due-match) for the line of `text` that states the invoice's due date."""
    pattern = re.compile(DUE_RE.format(id=re.escape(invoice_id)))
    for line in text.splitlines():
        match = pattern.search(line)
        if match:
            return line, match
    return None


def parse_requirement(invoice_id: str, document_id: str, text: str) -> Parsed:
    """Build a Requirement for `invoice_id` from one document, or explain why not."""
    pattern = re.compile(DUE_RE.format(id=re.escape(invoice_id)))
    lines = [line for line in text.splitlines() if pattern.search(line)]
    if not lines:
        return Parsed(None, (f"{document_id} does not state a due date for {invoice_id}",))
    if len(lines) > 1:
        return Parsed(None, (f"{document_id} states {invoice_id} more than once; refusing to guess",))
    line = lines[0]
    sentences = list(SENTENCE_RE.finditer(line))
    start = next(i for i, s in enumerate(sentences) if pattern.search(s.group(0)))
    end = start
    while end + 1 < len(sentences) and _is_term(sentences[end + 1].group(0)):
        end += 1
    evidence = line[sentences[start].start():sentences[end].end()]
    due = pattern.search(evidence).group(1)
    try:
        date.fromisoformat(due)
    except ValueError:
        return Parsed(None, (f"{document_id} has an invalid due date for {invoice_id}",))

    warnings: list[str] = []
    for label, regex in (("late fee", FEE_RE), ("operational loss", LOSS_RE), ("discount", DISCOUNT_RE)):
        in_line = {m.group(0) for m in regex.finditer(line)}
        in_evidence = {m.group(0) for m in regex.finditer(evidence)}
        if len(in_evidence) > 1:
            return Parsed(None, (f"{document_id} has conflicting {label} terms for {invoice_id}; refusing to guess",))
        if in_line - in_evidence:
            warnings.append(f"{document_id}: ignored {label} text outside the contiguous evidence for {invoice_id}")

    fee = FEE_RE.search(evidence)
    loss = LOSS_RE.search(evidence)
    discount = DISCOUNT_RE.search(evidence)
    try:
        requirement = Requirement(
            invoice_id=invoice_id,
            document_id=document_id,
            evidence=evidence,
            due_date=due,
            late_fee_cents=_cents(fee.group(1)) if fee else 0,
            operational_loss_cents=_cents(loss.group(1)) if loss else 0,
            discount_percent=int(discount.group(2)) if discount else 0,
            discount_deadline=discount.group(1) if discount else None,
        )
        if discount:
            date.fromisoformat(discount.group(1))
    except ValueError:
        return Parsed(None, (f"{document_id} has an invalid number or date for {invoice_id}",))
    return Parsed(requirement, tuple(warnings))
