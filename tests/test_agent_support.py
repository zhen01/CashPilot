"""Test-only helpers for the agent tests: tool adapters over CashEngine, and a fake LLM client."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import shutil
from types import SimpleNamespace

from cashpilot import CashEngine, ValidationError
from cashpilot.contracts import ReadOnlyTools

REPO = Path(__file__).resolve().parents[1]
DEMO_DOCS = REPO / "data" / "documents"
FIXTURE_DOCS = Path(__file__).resolve().parent / "fixtures" / "documents"


# sources.json-style registry: the five reviewed contracts are verified; anything else is unverified.
VERIFIED_DOCS = frozenset({"cloud_contract.md", "equipment_contract.md", "logistics_contract.md",
                           "marketing_contract.md", "software_contract.md"})


class EngineTools:
    """Minimal ReadOnlyTools over CashEngine and a documents directory (stand-in for CashPilotService)."""

    def __init__(self, engine: CashEngine, documents_dir: Path, verified: frozenset[str] = VERIFIED_DOCS,
                 hashes: bool = False):
        self.engine = engine
        self.documents_dir = documents_dir
        self.verified = verified
        self.hashes = hashes  # emit sha256/version like the Engine's phase-6 list_documents
        self.calls: list[str] = []

    def get_cash_position(self):
        self.calls.append("get_cash_position")
        s = self.engine.state()
        spendable = max(0, s["cash_cents"] - s["reserve_cents"] - s["upcoming_obligation_cents"])
        return {"as_of": s["as_of"], "cash_cents": s["cash_cents"], "reserve_cents": s["reserve_cents"],
                "upcoming_obligation_cents": s["upcoming_obligation_cents"], "spendable_cents": spendable}

    def list_outstanding_invoices(self):
        self.calls.append("list_outstanding_invoices")
        return [{"id": i["id"], "vendor": i["vendor"], "face_cents": i["face_cents"]} for i in self.engine.outstanding()]

    def get_payment_policy(self):
        self.calls.append("get_payment_policy")
        return {"max_single_payment_cents": self.engine.state()["max_single_payment_cents"],
                "sandbox_only": True, "whole_invoices_only": True, "rules": ["Never breach the reserve."]}

    def list_documents(self):
        self.calls.append("list_documents")
        out = []
        for path in sorted(self.documents_dir.glob("*.md")):
            out.append({"document_id": path.name, "title": path.read_text().splitlines()[0].lstrip("# "),
                        "trust": "verified" if path.name in self.verified else "unverified"})
            if self.hashes:
                out[-1].update(sha256=hashlib.sha256(path.read_bytes()).hexdigest(), version=1)
        return out

    def read_document(self, document_id: str):
        self.calls.append("read_document")
        if Path(document_id).name != document_id or not (self.documents_dir / document_id).is_file():
            raise ValidationError(f"unknown document {document_id!r}")
        return {"document_id": document_id, "text": (self.documents_dir / document_id).read_text()}

    def search_documents(self, query: str):
        self.calls.append("search_documents")
        hits = []
        for path in sorted(self.documents_dir.glob("*.md")):
            for sentence in re.findall(r"[^.\n]+\.?", path.read_text()):
                if query.lower() in sentence.lower():
                    hits.append({"document_id": path.name, "excerpt": sentence.strip()})
        return hits

    def get_ledger(self):
        self.calls.append("get_ledger")
        return self.engine.ledger()


def make_env(tmp_path: Path, overrides: dict[str, str] | None = None, remove: tuple[str, ...] = (),
             verified: frozenset[str] = VERIFIED_DOCS, hashes: bool = False):
    """Copy demo documents to tmp, apply fixture overrides {demo_name: fixture_name}, return (engine, tools)."""
    docs = tmp_path / "documents"
    shutil.copytree(DEMO_DOCS, docs)
    for name in remove:
        (docs / name).unlink()
    for target, fixture in (overrides or {}).items():
        shutil.copy(FIXTURE_DOCS / fixture, docs / target)
    engine = CashEngine(tmp_path / "cashpilot.db", documents_dir=docs)
    engine.seed()
    return engine, EngineTools(engine, docs, verified, hashes)


def tool_call(call_id: str, name: str, arguments: dict | str):
    args = arguments if isinstance(arguments, str) else json.dumps(arguments)
    return SimpleNamespace(id=call_id, type="function", function=SimpleNamespace(name=name, arguments=args))


def reply(content: str | None = None, tool_calls: list | None = None):
    message = SimpleNamespace(content=content, tool_calls=tool_calls or None)
    return SimpleNamespace(choices=[SimpleNamespace(message=message)])


class FakeClient:
    """Scripted stand-in for the openai client. Records every request; never touches the network."""

    def __init__(self, script):
        self.script = list(script)  # responses, or exceptions to raise, or callables(kwargs)
        self.requests: list[dict] = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def _create(self, **kwargs):
        self.requests.append(kwargs)
        item = self.script.pop(0) if self.script else reply("{}")
        if isinstance(item, Exception):
            raise item
        return item(kwargs) if callable(item) else item


def test_engine_tools_satisfy_protocol(tmp_path):
    engine, tools = make_env(tmp_path)
    assert isinstance(tools, ReadOnlyTools)
    docs = tools.list_documents()
    assert len(docs) == 6 and {d["document_id"] for d in docs if d["trust"] == "verified"} == set(VERIFIED_DOCS)
    assert next(d for d in docs if d["document_id"] == "vendor_notice.md")["trust"] == "unverified"
    engine.close()
