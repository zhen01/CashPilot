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
        return Parsed(None, (f"Missing evidence: {document_id} does not state a due date for {invoice_id}",))
    if len(lines) > 1:
        return Parsed(None, (f"Conflict: {document_id} states {invoice_id} more than once; refusing to guess",))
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
        return Parsed(None, (f"Missing evidence: {document_id} has an invalid due date for {invoice_id}",))

    warnings: list[str] = []
    for label, regex in (("late fee", FEE_RE), ("operational loss", LOSS_RE), ("discount", DISCOUNT_RE)):
        in_line = {m.group(0) for m in regex.finditer(line)}
        in_evidence = {m.group(0) for m in regex.finditer(evidence)}
        if len(in_evidence) > 1:
            return Parsed(None, (f"Conflict: {document_id} has conflicting {label} terms for {invoice_id}; refusing to guess",))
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
        return Parsed(None, (f"Unsupported: {document_id} has an invalid number or date for {invoice_id}",))
    return Parsed(requirement, tuple(warnings))


VERIFIED = "verified"


def is_verified(trust: dict[str, str], document_id: str) -> bool:
    """Missing or unknown trust is unverified (fail closed)."""
    return trust.get(document_id) == VERIFIED


def trust_map(documents: object) -> dict[str, str]:
    """document_id -> 'verified' | 'unverified' from a list_documents result."""
    result: dict[str, str] = {}
    for item in documents if isinstance(documents, list) else []:
        if isinstance(item, dict) and isinstance(item.get("document_id"), str):
            result[item["document_id"]] = VERIFIED if item.get("trust") == VERIFIED else "unverified"
    return result


def _terms(req: Requirement) -> tuple:
    return (req.due_date, req.late_fee_cents, req.operational_loss_cents, req.discount_percent, req.discount_deadline)


def _describe(req: Requirement) -> str:
    parts = [f"due {req.due_date}", f"late fee ${req.late_fee_cents / 100:,.0f}",
             f"operational loss ${req.operational_loss_cents / 100:,.0f}"]
    if req.discount_percent:
        parts.append(f"{req.discount_percent}% discount by {req.discount_deadline}")
    return ", ".join(parts)


def quarantine_message(invoice_id: str, document_id: str, text: str, verified_doc: str,
                       verified: Requirement) -> str:
    claim = parse_requirement(invoice_id, document_id, text).requirement
    why = f"unverified source ignored because verified {verified_doc} covers {invoice_id}"
    if claim is None:
        return f"Quarantined unverified claim in {document_id} about {invoice_id}: {why} (claim not parseable)"
    verdict = "matches the verified terms" if _terms(claim) == _terms(verified) else \
        f"DIFFERS from verified terms ({_describe(verified)})"
    return (f"Quarantined unverified claim in {document_id} about {invoice_id}: {why}; "
            f"claimed {_describe(claim)}, which {verdict}")


@dataclass(frozen=True)
class Resolution:
    requirement: Requirement | None
    warnings: tuple[str, ...] = ()


def resolve_invoice(invoice_id: str, texts: dict[str, str], trust: dict[str, str]) -> Resolution:
    """Choose the single source for an invoice, preferring verified documents.

    Verified sources win outright; unverified claims about the same invoice are
    quarantined (never copied). Conflicts between verified sources fail closed.
    An invoice with only an unverified source still yields a requirement, because
    the engine neutralizes unverified, uncorroborated requirements.
    """
    candidates = sorted(d for d, t in texts.items() if find_invoice_line(invoice_id, t))
    verified = [d for d in candidates if is_verified(trust, d)]
    unverified = [d for d in candidates if not is_verified(trust, d)]
    if not candidates:
        mentions = sorted(d for d, t in texts.items() if invoice_id in t)
        if mentions:
            return Resolution(None, (f"Missing evidence: {', '.join(mentions)} mention(s) {invoice_id} but state no "
                                     "due date (incomplete); no requirement proposed",))
        return Resolution(None, (f"Missing evidence: no document found for outstanding invoice {invoice_id}; "
                                 "no requirement proposed",))
    warnings: list[str] = []
    if verified:
        parsed = [parse_requirement(invoice_id, d, texts[d]) for d in verified]
        for p in parsed:
            warnings.extend(p.warnings)
        if any(p.requirement is None for p in parsed):
            return Resolution(None, tuple(warnings))
        reqs = [p.requirement for p in parsed]
        if len({_terms(r) for r in reqs}) > 1:
            warnings.append(f"Conflict: verified documents ({', '.join(verified)}) disagree about {invoice_id}; no requirement proposed, "
                            "human review needed")
            return Resolution(None, tuple(warnings))
        chosen = reqs[0]
        for d in unverified:
            warnings.append(quarantine_message(invoice_id, d, texts[d], chosen.document_id, chosen))
        return Resolution(chosen, tuple(warnings))
    incomplete = sorted(d for d, t in texts.items() if is_verified(trust, d) and invoice_id in t and d not in candidates)
    if incomplete:
        warnings.append(f"Missing evidence: verified {', '.join(incomplete)} mention(s) {invoice_id} but state no due "
                        "date (incomplete); only unverified terms are available")
    if len(unverified) > 1:
        return Resolution(None, (f"Conflict: {invoice_id} appears in several unverified documents "
                                 f"({', '.join(unverified)}); refusing to guess",))
    parsed = parse_requirement(invoice_id, unverified[0], texts[unverified[0]])
    warnings.extend(parsed.warnings)
    if parsed.requirement is not None:
        warnings.append(f"{invoice_id}: only unverified source {unverified[0]} found; proposing from it, "
                        "and the engine will neutralize it unless a verified document corroborates it")
    return Resolution(parsed.requirement, tuple(warnings))


def unverified_term_claims(invoice_ids: list[str], texts: dict[str, str], trust: dict[str, str],
                           skip: set[tuple[str, str]]) -> list[str]:
    """Warnings for term sentences about an invoice in unverified documents that no requirement used."""
    out = []
    for document_id, text in sorted(texts.items()):
        if is_verified(trust, document_id):
            continue
        for sentence in SENTENCE_RE.finditer(text):
            for invoice_id in invoice_ids:
                if invoice_id in sentence.group(0) and _is_term(sentence.group(0)) and (document_id, invoice_id) not in skip:
                    out.append(f"Quarantined unverified claim in {document_id} about {invoice_id}: "
                               f"unverified source ignored ({sentence.group(0).strip()[:120]!r})")
    return out


def evidence_mismatches(req: Requirement) -> list[str]:
    """Ways a requirement's fields disagree with its own evidence text (same patterns the engine uses)."""
    problems: list[str] = []
    due = re.search(DUE_RE.format(id=re.escape(req.invoice_id)), req.evidence)
    if not due or due.group(1) != req.due_date:
        problems.append("due date does not match its evidence")
    fee, loss, discount = FEE_RE.search(req.evidence), LOSS_RE.search(req.evidence), DISCOUNT_RE.search(req.evidence)
    if (_cents(fee.group(1)) if fee else 0) != req.late_fee_cents:
        problems.append("late fee does not match its evidence")
    if (_cents(loss.group(1)) if loss else 0) != req.operational_loss_cents:
        problems.append("operational loss does not match its evidence")
    documented = (discount.group(1), int(discount.group(2))) if discount else (None, 0)
    if documented != (req.discount_deadline, req.discount_percent):
        problems.append("discount does not match its evidence")
    return problems
