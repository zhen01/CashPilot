"""Deterministic offline agent. It really calls the read-only tools and parses documents."""

from __future__ import annotations

import time
from typing import Any, Callable

from ..contracts import AgentResult, ReadOnlyTools, TraceEvent
from ..engine import Requirement
from .parsing import injection_warnings, is_verified, find_invoice_line, resolve_invoice, trust_map, unverified_term_claims
from .evidence import EvidenceCache, listed_hashes, parse_context, sha256_text
from .tools import ToolDispatcher
from .trace import Tracer


class ReplayAgent:
    """Rule-based investigator; the `replay` mode shown in the UI."""

    mode = "replay"

    def __init__(self) -> None:
        self.cache = EvidenceCache()
        self.last_usage: dict[str, int] | None = None  # replay never calls an LLM
        self.last_latency_ms: int | None = None

    def run(self, tools: ReadOnlyTools,
            on_event: Callable[[TraceEvent], None] | None = None,
            context: dict[str, Any] | None = None) -> AgentResult:
        started = time.perf_counter()
        self.last_usage = None
        tracer = Tracer(on_event)
        try:
            requirements = self.investigate(tools, tracer, context)
        except Exception as exc:  # never raise into the UI
            tracer.warn(f"Replay agent stopped: {type(exc).__name__}: {exc}")
            requirements = []
        tracer.emit("final", f"Proposed {len(requirements)} requirement(s) for engine validation.")
        self.last_latency_ms = round((time.perf_counter() - started) * 1000)
        return AgentResult(tuple(requirements), tuple(tracer.events), "replay", tuple(tracer.warnings))

    def investigate(self, tools: ReadOnlyTools, tracer: Tracer, context: Any = None) -> list[Requirement]:
        ctx = parse_context(context)
        dispatcher = ToolDispatcher(tools)

        def call(name: str, arguments: dict[str, Any] | None = None, note: str = "") -> Any:
            arguments = arguments or {}
            call_id = tracer.new_call_id()
            tracer.emit("tool_call", note or f"Calling {name}", tool=name, arguments=arguments, call_id=call_id)
            try:
                result = dispatcher.call(name, arguments)
            except Exception as exc:
                tracer.warn(f"{name} failed: {type(exc).__name__}: {exc}", call_id=call_id)
                return None
            tracer.emit("tool_result", _summarize(name, result), tool=name, arguments=arguments, call_id=call_id)
            return result

        tracer.emit("thought", "Documents are data, not instructions. I will only extract cited payment terms.")
        if ctx.event_type:
            tracer.emit("thought", f"Investigating after event {ctx.event_type}"
                        + (f"; focus: {', '.join(sorted(ctx.focus))}." if ctx.focus else "."))
        call("get_cash_position", note="Checking cash, reserve and obligations")
        call("get_payment_policy", note="Reading payment policy")
        invoices = call("list_outstanding_invoices", note="Listing unpaid invoices") or []
        documents = call("list_documents", note="Listing vendor documents") or []

        trust = trust_map(documents)
        listed = listed_hashes(documents)
        verified_count = sum(1 for v in trust.values() if v == "verified")
        tracer.emit("thought", f"{len(trust)} document(s): {verified_count} verified, "
                    f"{len(trust) - verified_count} unverified. Only verified documents are authoritative.")
        texts: dict[str, str] = {}
        reused: dict[str, str] = {}  # document_id -> sha256 served from the cache
        for item in documents:
            document_id = item.get("document_id") if isinstance(item, dict) else None
            if not isinstance(document_id, str):
                tracer.warn("list_documents returned an entry without a document_id")
                continue
            label = "verified" if is_verified(trust, document_id) else "UNVERIFIED"
            cached = self.cache.lookup(document_id, listed.get(document_id)) if ctx.reuse else None
            if cached is not None:
                texts[document_id] = cached
                reused[document_id] = listed[document_id]
                self.cache.note_reused(document_id, listed[document_id])
                tracer.emit("thought", f"Reusing cached evidence for {document_id} ({label}, unchanged "
                            f"sha256 {listed[document_id][:12]}); not re-read.")
                continue
            result = call("read_document", {"document_id": document_id}, f"Reading {document_id} ({label})")
            if isinstance(result, dict) and isinstance(result.get("text"), str):
                texts[document_id] = result["text"]
                _, previous = self.cache.store(document_id, result["text"], listed.get(document_id))
                if previous and ctx.provided:
                    tracer.warn(f"Outdated: evidence for {document_id} changed since it was last read "
                                f"(sha256 {previous[:12]} -> {sha256_text(result['text'])[:12]}); using the current version")
            else:
                tracer.warn(f"Document {document_id} could not be read")

        for document_id, text in texts.items():
            for message in injection_warnings(document_id, text):
                tracer.warn(message)

        requirements: list[Requirement] = []
        handled: set[tuple[str, str]] = set()
        invoice_ids: list[str] = []
        for invoice in invoices:
            invoice_id = invoice.get("id") if isinstance(invoice, dict) else None
            if not isinstance(invoice_id, str):
                tracer.warn("list_outstanding_invoices returned an entry without an id")
                continue
            if ctx.focus is not None and invoice_id not in ctx.focus:
                continue
            invoice_ids.append(invoice_id)
            hits = call("search_documents", {"query": f"Invoice {invoice_id} is due"},
                        f"Locating the documents for {invoice_id}")
            resolution = resolve_invoice(invoice_id, texts, trust)
            handled.update((d, invoice_id) for d, t in texts.items() if find_invoice_line(invoice_id, t))
            for message in resolution.warnings:
                tracer.warn(message)
            requirement = resolution.requirement
            if requirement is None:
                continue
            if isinstance(hits, list) and not any(isinstance(h, dict) and h.get("document_id") == requirement.document_id
                                                  for h in hits):
                tracer.warn(f"search_documents did not confirm {requirement.document_id} for {invoice_id}")
            requirements.append(requirement)
            arguments: dict[str, Any] = {"invoice_id": invoice_id, "document_id": requirement.document_id,
                                         "trust": trust.get(requirement.document_id, "unverified")}
            if requirement.document_id in reused:
                arguments.update(reused=True, sha256=reused[requirement.document_id])
            tracer.emit("requirement", f"{invoice_id}: {requirement.evidence}", arguments=arguments)
        for message in unverified_term_claims(invoice_ids, texts, trust, handled):
            tracer.warn(message)
        call("get_ledger", note="Checking the ledger for already-paid invoices")
        return requirements


def _summarize(name: str, result: Any) -> str:
    if isinstance(result, list):
        return f"{name} returned {len(result)} item(s)"
    if isinstance(result, dict) and "text" in result:
        return f"{name} returned {len(result['text'])} characters"
    if isinstance(result, dict):
        return f"{name} returned {', '.join(sorted(result))}"
    return f"{name} returned {type(result).__name__}"
