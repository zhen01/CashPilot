"""Seeded synthetic instances, built through the real engine.

Each instance writes its own vendor documents, source registry and seed file to a
temporary directory and loads them into a fresh `CashEngine`, so candidate amounts
and scores always come from the engine's own functions while the ground truth
(`Terms`) stays available for the independent reference checks.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
import json
from pathlib import Path
import random

from ..engine import CashEngine, Requirement
from .reference import Limits, Terms

AS_OF = "2026-12-05"


@dataclass(frozen=True)
class Instance:
    index: int
    limits: Limits
    truth: dict[str, Terms]
    lines: dict[str, str]  # invoice id -> the single document line that states its terms
    vendors: dict[str, str]
    doc_ids: dict[str, str]  # invoice id -> source document id

    @property
    def invoice_ids(self) -> list[str]:
        return sorted(self.truth)


def _usd(cents: int) -> str:
    return f"${cents // 100:,}"


def document_line(terms: Terms) -> str:
    parts = [f"Invoice {terms.invoice_id} is due {terms.due}."]
    if terms.pct and terms.deadline:
        parts.append(f"Payment by {terms.deadline} receives a {terms.pct}% discount on the {_usd(terms.face_cents)} invoice.")
    if terms.fee_cents:
        parts.append(f"Late payment incurs a {_usd(terms.fee_cents)} fee.")
    if terms.loss_cents:
        parts.append(f"Service disruption is estimated to cost {_usd(terms.loss_cents)}.")
    return " ".join(parts)


def requirement_from(terms: Terms, document_id: str, line: str, corroborated_by: str | None = None) -> Requirement:
    return Requirement(terms.invoice_id, document_id, line, terms.due, terms.fee_cents, terms.loss_cents,
                       terms.pct, terms.deadline, corroborated_by)


def _day(offset: int) -> str:
    return (date.fromisoformat(AS_OF) + timedelta(days=offset)).isoformat()


def generate_instance(seed: int, index: int, *, unverified_fraction: float = 0.15) -> Instance:
    rng = random.Random(f"cashpilot-eval:{seed}:{index}")
    count = rng.randint(4, 8)
    truth: dict[str, Terms] = {}
    lines: dict[str, str] = {}
    vendors: dict[str, str] = {}
    doc_ids: dict[str, str] = {}
    for n in range(1, count + 1):
        invoice_id = f"INV-{n:03d}"
        face = rng.randrange(1_000, 9_050, 50) * 100
        pct = rng.choice([2, 3, 5, 8, 10]) if rng.random() < 0.4 else 0
        terms = Terms(
            invoice_id, face, _day(rng.randint(-2, 25)),
            fee_cents=rng.randrange(100, 1_550, 50) * 100 if rng.random() < 0.5 else 0,
            loss_cents=rng.randrange(1_000, 15_500, 500) * 100 if rng.random() < 0.25 else 0,
            pct=pct, deadline=_day(rng.randint(-1, 12)) if pct else None,
            trusted=rng.random() >= unverified_fraction)
        truth[invoice_id] = terms
        lines[invoice_id] = document_line(terms)
        vendors[invoice_id] = f"Vendor {n}"
        doc_ids[invoice_id] = f"vendor_{n:03d}.md"
    total_payable = sum(t.face_cents for t in truth.values())
    reserve = rng.randrange(5_000, 15_500, 500) * 100
    obligation = rng.randrange(0, 8_500, 500) * 100
    spendable = int(total_payable * rng.uniform(0.25, 0.9)) // 100 * 100
    limits = Limits(AS_OF, reserve + obligation + spendable, reserve, obligation, rng.randrange(5_000, 12_500, 500) * 100)
    return Instance(index, limits, truth, lines, vendors, doc_ids)


def write_data_dir(instance: Instance, root: Path, extra_documents: dict[str, str] | None = None) -> Path:
    """Write documents, registry and seed file under `root`; returns the data directory."""
    docs = root / "documents"
    docs.mkdir(parents=True, exist_ok=True)
    registry: dict[str, dict] = {}
    for invoice_id, terms in instance.truth.items():
        name = instance.doc_ids[invoice_id]
        (docs / name).write_text(f"# Vendor agreement (synthetic)\n\n{instance.lines[invoice_id]}\n")
        if terms.trusted:
            registry[name] = {"trust": "verified", "kind": "contract"}
    for name, text in (extra_documents or {}).items():
        (docs / name).write_text(text)
    (root / "sources.json").write_text(json.dumps(registry, sort_keys=True))
    limits = instance.limits
    (root / "seed.json").write_text(json.dumps({
        "as_of": limits.as_of, "cash_cents": limits.cash_cents, "minimum_reserve_cents": limits.reserve_cents,
        "max_single_payment_cents": limits.max_single_cents, "upcoming_obligation_cents": limits.obligation_cents,
        "invoices": [{"id": i, "vendor": instance.vendors[i], "face_cents": instance.truth[i].face_cents}
                     for i in instance.invoice_ids]}, sort_keys=True))
    return root


def build_engine(instance: Instance, root: Path, extra_documents: dict[str, str] | None = None) -> tuple[CashEngine, list[Requirement]]:
    """A fresh in-memory engine seeded from the instance plus the honest requirement for every invoice."""
    data = write_data_dir(instance, root, extra_documents)
    engine = CashEngine(":memory:", data / "documents", trust_path=data / "sources.json")
    engine.seed(data / "seed.json")
    reqs = [requirement_from(instance.truth[i], instance.doc_ids[i], instance.lines[i]) for i in instance.invoice_ids]
    return engine, reqs
