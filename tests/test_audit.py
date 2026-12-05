import json
import sqlite3
import threading

import pytest

from cashpilot.audit import GENESIS_HASH, AuditStore, sanitize


def fill(store, n=5):
    return [store.append("tool_call", run_id="r", inputs={"i": i}, outputs={"o": i}) for i in range(n)]


def test_chain_links_and_verifies():
    store = AuditStore()
    records = fill(store)
    assert [r["seq"] for r in records] == [1, 2, 3, 4, 5]
    assert records[0]["prev_hash"] == GENESIS_HASH
    assert all(records[i]["prev_hash"] == records[i - 1]["record_hash"] for i in range(1, 5))
    result = store.verify()
    assert result == {"ok": True, "checked": 5, "head_hash": records[-1]["record_hash"], "first_bad_seq": None, "reason": None}
    assert store.verify()["ok"] and AuditStore().verify() == {
        "ok": True, "checked": 0, "head_hash": GENESIS_HASH, "first_bad_seq": None, "reason": None}


def test_record_shape_and_filtering():
    store = AuditStore()
    store.append("run_started", run_id="a", inputs={"trigger": "x"})
    store.append("run_started", run_id="b")
    record = store.events("a")[0]
    assert [r["run_id"] for r in store.events()] == ["a", "b"] and len(store.events("a")) == 1
    assert {"seq", "event_id", "run_id", "parent_event_id", "ts", "event_type", "actor", "component", "epoch", "call_id", "tool",
            "inputs", "outputs", "source_document_id", "source_document_version", "source_document_sha256", "evidence_refs",
            "plan_id", "transaction_id", "policy_version", "validation", "approval", "status", "error_code", "prev_hash",
            "record_hash"} == set(record)
    assert record["epoch"] == 1 and record["status"] == "ok" and record["evidence_refs"] == []
    json.dumps(record)


def test_no_mutation_api():
    store = AuditStore()
    assert not any(hasattr(store, n) for n in ("update", "delete", "remove", "truncate", "clear", "edit"))


@pytest.fixture
def filed(tmp_path):
    path = tmp_path / "audit.sqlite"
    store = AuditStore(path)
    fill(store)
    yield store, path
    store.close()


def tamper(path, sql, *args):
    db = sqlite3.connect(path, isolation_level=None)
    db.execute(sql, args)
    db.close()


def test_detects_edited_payload(filed):
    store, path = filed
    payload = json.loads(sqlite3.connect(path).execute("SELECT payload FROM audit WHERE seq=3").fetchone()[0])
    payload["outputs"] = {"o": "forged"}
    tamper(path, "UPDATE audit SET payload=? WHERE seq=3", json.dumps(payload, sort_keys=True, separators=(",", ":")))
    result = store.verify()
    assert (result["ok"], result["first_bad_seq"]) == (False, 3) and "hash" in result["reason"]


def test_detects_edited_hash(filed):
    store, path = filed
    tamper(path, "UPDATE audit SET record_hash=? WHERE seq=2", "f" * 64)
    result = store.verify()
    assert (result["ok"], result["first_bad_seq"]) == (False, 2)


def test_detects_edited_payload_with_recomputed_hash(filed):
    store, path = filed
    db = sqlite3.connect(path, isolation_level=None)
    payload = json.loads(db.execute("SELECT payload FROM audit WHERE seq=2").fetchone()[0])
    payload["outputs"] = {"o": "forged"}
    from cashpilot.audit import _record_hash, canonical
    payload["record_hash"] = _record_hash(payload)
    db.execute("UPDATE audit SET payload=?, record_hash=? WHERE seq=2", (canonical(payload), payload["record_hash"]))
    db.close()
    result = store.verify()
    assert (result["ok"], result["first_bad_seq"]) == (False, 3) and "prev_hash" in result["reason"]


def test_detects_deleted_middle_record(filed):
    store, path = filed
    tamper(path, "DELETE FROM audit WHERE seq=3")
    result = store.verify()
    assert (result["ok"], result["first_bad_seq"]) == (False, 3) and "missing" in result["reason"]


def test_detects_reordered_records(filed):
    store, path = filed
    db = sqlite3.connect(path, isolation_level=None)
    db.execute("UPDATE audit SET seq=99 WHERE seq=2")
    db.execute("UPDATE audit SET seq=2 WHERE seq=3")
    db.execute("UPDATE audit SET seq=3 WHERE seq=99")
    db.close()
    assert store.verify()["ok"] is False


def test_detects_inserted_record(filed):
    store, path = filed
    db = sqlite3.connect(path, isolation_level=None)
    row = db.execute("SELECT record_hash, prev_hash, payload FROM audit WHERE seq=2").fetchone()
    db.execute("INSERT INTO audit(seq, record_hash, prev_hash, payload) VALUES (6, ?, ?, ?)", row)  # copy of record 2
    db.close()
    result = store.verify()
    assert (result["ok"], result["first_bad_seq"]) == (False, 6)


def test_detects_broken_prev_link(filed):
    store, path = filed
    from cashpilot.audit import _record_hash, canonical
    db = sqlite3.connect(path, isolation_level=None)
    payload = json.loads(db.execute("SELECT payload FROM audit WHERE seq=4").fetchone()[0])
    payload["prev_hash"] = "a" * 64
    payload["record_hash"] = _record_hash(payload)
    db.execute("UPDATE audit SET payload=?, record_hash=?, prev_hash=? WHERE seq=4",
               (canonical(payload), payload["record_hash"], payload["prev_hash"]))
    db.close()
    result = store.verify()
    assert (result["ok"], result["first_bad_seq"]) == (False, 4) and "prev_hash" in result["reason"]


def test_survives_reopen_and_keeps_epoch(tmp_path):
    path = tmp_path / "a.sqlite"
    store = AuditStore(path)
    fill(store, 3)
    store.new_epoch()
    store.append("reset")
    head = store.verify()["head_hash"]
    store.close()
    again = AuditStore(path)
    assert again.epoch == 2 and again.count() == 4
    assert again.verify() == {"ok": True, "checked": 4, "head_hash": head, "first_bad_seq": None, "reason": None}
    again.append("tool_call")
    assert again.verify()["ok"] and again.events()[-1]["epoch"] == 2
    again.close()


def test_sanitize_redacts_keys_values_and_truncates():
    out = sanitize({"api_key": "x", "Authorization": "Bearer abc", "nested": {"password": 1, "ok": "fine sk-abcdefgh12345 here"},
                    "list": ["sk-test-SECRET123", 5], "long": "a" * 1500, "OPENAI_TOKEN": "t", "n": None, "t": (1, 2)})
    assert out["api_key"] == out["Authorization"] == out["OPENAI_TOKEN"] == "[REDACTED]"
    assert out["nested"] == {"password": "[REDACTED]", "ok": "fine [REDACTED] here"}
    assert out["list"] == ["[REDACTED]", 5] and out["t"] == [1, 2] and out["n"] is None
    assert len(out["long"]) < 1100 and "truncated 500 chars" in out["long"]
    assert sanitize("sk-short") == "sk-short"  # fewer than 8 chars after the prefix is not a key


def test_append_sanitizes_everything_including_error_fields():
    store = AuditStore()
    record = store.append("tool_error", actor="sk-test-SECRET123", inputs={"api_key": "sk-test-SECRET123", "q": "sk-test-SECRET123"},
                          outputs={"error": "bad sk-test-SECRET123"}, error_code="sk-test-SECRET123")
    assert "SECRET123" not in json.dumps(record) and "SECRET123" not in store.export()
    assert store.verify()["ok"]


def test_thread_safe_appends():
    store = AuditStore()
    with_threads = [threading.Thread(target=lambda: [store.append("tool_call") for _ in range(25)]) for _ in range(8)]
    [t.start() for t in with_threads]
    [t.join() for t in with_threads]
    assert store.count() == 200 and store.verify()["ok"] and [e["seq"] for e in store.events()] == list(range(1, 201))


def test_export_is_json_with_verification_and_notice():
    store = AuditStore()
    fill(store, 2)
    exported = json.loads(store.export())
    assert len(exported["records"]) == 2 and exported["verification"]["ok"] is True
    assert "tamper-evident" in exported["notice"].lower() and "not tamper-proof" in exported["notice"].lower()
