"""Secrets never reach the workflow store or audit records; thread safety; JSON hygiene."""

import json
import threading

import pytest

from cashpilot.agent import ReplayAgent
from cashpilot.contracts import AgentResult
from cashpilot.engine import ValidationError
from cashpilot.workflow import WorkflowEngine
from test_workflow import go
from workflow_support import SENTINEL, FakeLLMAgent, RecordingAgent, make_service, paid_invoice_ids


class LeakyAgent(ReplayAgent):
    """Warns with the key in the text and, on demand, fails with it in the exception message."""

    def __init__(self, explode: bool = False):
        super().__init__()
        self.explode = explode

    def run(self, tools, on_event=None, context=None):
        if self.explode:
            raise RuntimeError(f"401 from provider for key {SENTINEL}")
        result = super().run(tools, on_event, context)
        return AgentResult(result.requirements, result.trace, "replay",
                           (f"LLM unavailable (invalid_key): rejected key {SENTINEL}", *result.warnings))

    mode = "llm"


def store_dump(engine) -> str:
    return "\n".join(engine._db.iterdump())


def everything(engine, service) -> str:
    return "\n".join([store_dump(engine), service.export_audit(), json.dumps(engine.list_events()),
                      json.dumps(engine.list_workflows()), json.dumps(service.audit_events())])


def test_sentinel_never_reaches_the_store_or_audit(tmp_path):
    service = make_service(tmp_path)
    engine = WorkflowEngine(service, LeakyAgent(), store_path=tmp_path / "wf.sqlite")
    payload = {"invoice_id": "NEW-001", "vendor": f"Vendor {SENTINEL}", "face_cents": 10_000,
               "document": {"document_id": "new_contract.md", "trust": "verified",
                            "text": f"Invoice NEW-001 is due 2026-12-10. Late payment incurs a $50 fee. note {SENTINEL}"}}
    done = go(engine, "invoice_received", payload, idempotency_key=f"key-{SENTINEL}", source=f"user {SENTINEL}")
    assert done["status"] == "processed"
    view = done["workflow"]
    assert view["fallback_reason"].startswith("LLM unavailable") and "[REDACTED]" in view["fallback_reason"]
    go(engine, "customer_payment_received", {"amount_cents": 5, "reference": f"ref {SENTINEL}", "api_key": SENTINEL})
    go(engine, "obligation_detected", {"amount_cents": 5, "label": f"{SENTINEL}"})
    last = engine.list_workflows()[-1]
    engine.approve(last["workflow_id"], f"alice {SENTINEL}")
    engine.submit_event("customer_payment_received", {"amount_cents": -1, "reference": SENTINEL})  # invalid payload
    engine.submit_event(f"bogus-{SENTINEL}", {"token": SENTINEL})
    engine.submit_event("customer_payment_received", {"amount_cents": 5, "reference": f"ref {SENTINEL}"})  # duplicate-ish
    assert SENTINEL not in everything(engine, service)
    assert SENTINEL.split("-", 1)[1] not in everything(engine, service)
    engine.close()
    assert SENTINEL.encode() not in (tmp_path / "wf.sqlite").read_bytes()


def test_agent_exception_message_with_a_key_is_redacted(tmp_path):
    service = make_service(tmp_path)
    engine = WorkflowEngine(service, LeakyAgent(explode=True))
    view = go(engine, "customer_payment_received", {"amount_cents": 5, "reference": "a"})["workflow"]
    assert view["state"] == "failed" and "[REDACTED]" in view["error"]["message"]
    assert SENTINEL not in everything(engine, service)


def test_execution_error_with_a_key_is_redacted(tmp_path, monkeypatch):
    service = make_service(tmp_path)
    engine = WorkflowEngine(service, RecordingAgent())
    view = go(engine, "customer_payment_received", {"amount_cents": 5, "reference": "a"})["workflow"]
    engine.approve(view["workflow_id"], "alice")
    monkeypatch.setattr(service, "execute", lambda *a: (_ for _ in ()).throw(ValidationError(f"bank said no ({SENTINEL})")))
    with pytest.raises(ValidationError) as caught:
        engine.execute(view["workflow_id"])
    assert SENTINEL not in str(caught.value) and SENTINEL not in everything(engine, service)


def test_threads_can_submit_and_process_concurrently(tmp_path):
    service = make_service(tmp_path)
    engine = WorkflowEngine(service, RecordingAgent())
    errors: list[BaseException] = []
    receipts: list[dict] = []

    def submit(i):
        try:
            receipts.append(engine.submit_event("customer_payment_received", {"amount_cents": 100 + i, "reference": f"r{i}"}))
            receipts.append(engine.submit_event("customer_payment_received", {"amount_cents": 100 + i, "reference": f"r{i}"}))  # dup
        except BaseException as exc:  # pragma: no cover - failure path
            errors.append(exc)

    def drain():
        try:
            for _ in range(3):
                engine.process_pending()
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    start = service.get_cash_position()["cash_cents"]
    threads = [threading.Thread(target=submit, args=(i,)) for i in range(6)] + [threading.Thread(target=drain) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=120)
    engine.process_pending()
    assert not errors and not any(t.is_alive() for t in threads)
    events = engine.list_events()
    assert len(events) == 6 and {e["status"] for e in events} == {"processed"}
    assert sum(1 for r in receipts if r["duplicate"]) == 6
    assert service.get_cash_position()["cash_cents"] == start + sum(100 + i for i in range(6))  # each applied exactly once
    states = [w["state"] for w in engine.list_workflows()]
    assert len(states) == 6 and states.count("awaiting_authorization") == 1 and states.count("superseded") == 5
    assert paid_invoice_ids(service) == [] and service.verify_audit()["ok"]


def test_threads_cannot_double_execute(tmp_path):
    service = make_service(tmp_path)
    engine = WorkflowEngine(service, RecordingAgent())
    view = go(engine, "customer_payment_received", {"amount_cents": 5, "reference": "a"})["workflow"]
    engine.approve(view["workflow_id"], "alice")
    results, errors = [], []

    def run():
        try:
            results.append(engine.execute(view["workflow_id"]))
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=run) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=120)
    assert not errors and len(results) == 4 and len(service.get_ledger()) == 3
    assert sorted(r["replayed"] for r in results) == [False, True, True, True]
    assert len({json.dumps(r["payments"]) for r in results}) == 1


def test_views_are_json_safe_and_do_not_alias_internal_state(tmp_path):
    service = make_service(tmp_path)
    engine = WorkflowEngine(service, FakeLLMAgent(fallback="slow"))
    view = go(engine, "customer_payment_received", {"amount_cents": 5, "reference": "a"})["workflow"]
    view["history"].clear()
    view["state"] = "completed"
    again = engine.get_workflow(view["workflow_id"])
    assert again["state"] == "awaiting_authorization" and again["history"]
    json.dumps(engine.list_workflows())
    json.dumps(engine.list_events())
