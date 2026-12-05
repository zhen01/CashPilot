"""Append-only, hash-chained audit store.

The store is **tamper-evident, not tamper-proof**. Every record carries the
SHA-256 of the previous record, so editing a payload or hash, deleting,
inserting, or reordering records is detected by :meth:`AuditStore.verify`.
Someone with write access to the SQLite file can still rewrite the *entire*
chain consistently or truncate its tail; keep ``head_hash`` somewhere else
(for example in an export) if that matters. A single process is expected to
write a given store at a time.

All values pass through one sanitization choke point (:func:`sanitize`) before
they are hashed and stored, so secrets never reach the file or an export.
"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import threading
from typing import Any
import uuid

GENESIS_HASH = "0" * 64
MAX_STRING = 1000
REDACTED = "[REDACTED]"

_SECRET_KEY = re.compile(r"api[_-]?key|authorization|password|secret|token|bearer", re.IGNORECASE)
_SECRET_VALUE = re.compile(r"sk-[A-Za-z0-9_-]{8,}")

FIELDS = (
    "seq", "event_id", "run_id", "parent_event_id", "ts", "event_type", "actor", "component", "epoch",
    "call_id", "tool", "inputs", "outputs", "source_document_id", "source_document_version",
    "source_document_sha256", "evidence_refs", "plan_id", "transaction_id", "policy_version",
    "validation", "approval", "status", "error_code", "prev_hash", "record_hash",
)


def canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def sha256_hex(data: str | bytes) -> str:
    return hashlib.sha256(data.encode() if isinstance(data, str) else data).hexdigest()


def sanitize(value: Any, key: str | None = None) -> Any:
    """Redact secrets, truncate long strings, and coerce to JSON-safe values."""
    if key is not None and _SECRET_KEY.search(key):
        return REDACTED
    if isinstance(value, str):
        text = _SECRET_VALUE.sub(REDACTED, value)
        if len(text) > MAX_STRING:
            text = f"{text[:MAX_STRING]}...[truncated {len(text) - MAX_STRING} chars]"
        return text
    if isinstance(value, bool) or value is None or isinstance(value, int):
        return value
    if isinstance(value, float):
        return value if value == value and value not in (float("inf"), float("-inf")) else str(value)
    if isinstance(value, dict):
        return {sanitize(str(k)): sanitize(v, str(k)) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [sanitize(v) for v in value]
    return sanitize(str(value))


def _record_hash(record: dict) -> str:
    return sha256_hex(canonical({k: v for k, v in record.items() if k != "record_hash"}))


class AuditStore:
    """Append-only SQLite audit log with a SHA-256 hash chain (tamper-evident).

    There are deliberately no update or delete methods. Thread-safe.
    """

    def __init__(self, path: str | Path = ":memory:"):
        self.path = str(path)
        self._lock = threading.RLock()
        self._db = sqlite3.connect(self.path, isolation_level=None, check_same_thread=False)
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS audit (seq INTEGER PRIMARY KEY, record_hash TEXT NOT NULL, "
            "prev_hash TEXT NOT NULL, payload TEXT NOT NULL)")
        row = self._db.execute("SELECT payload FROM audit ORDER BY seq DESC LIMIT 1").fetchone()
        self._epoch = 1
        if row:
            try:
                self._epoch = int(json.loads(row[0]).get("epoch", 1))
            except (ValueError, TypeError, AttributeError):
                self._epoch = 1

    # ----- epochs -----

    @property
    def epoch(self) -> int:
        return self._epoch

    def new_epoch(self) -> int:
        """Start a new epoch (used when the financial database is recreated)."""
        with self._lock:
            self._epoch += 1
            return self._epoch

    def has_event(self, event_id: str) -> bool:
        if not isinstance(event_id, str) or not re.fullmatch(r"[0-9a-f]{32}", event_id):
            return False
        with self._lock:
            return self._db.execute("SELECT 1 FROM audit WHERE payload LIKE ? LIMIT 1",
                                    (f'%"event_id":"{event_id}"%',)).fetchone() is not None

    def count(self) -> int:
        with self._lock:
            return self._db.execute("SELECT COUNT(*) FROM audit").fetchone()[0]

    # ----- append -----

    def append(self, event_type: str, *, run_id: str | None = None, parent_event_id: str | None = None,
               actor: str = "system", component: str = "service", call_id: str | None = None,
               tool: str | None = None, inputs: Any = None, outputs: Any = None,
               source_document_id: str | None = None, source_document_version: str | None = None,
               source_document_sha256: str | None = None, evidence_refs: Any = None,
               plan_id: str | None = None, transaction_id: int | None = None,
               policy_version: str | None = None, validation: Any = None, approval: Any = None,
               status: str = "ok", error_code: str | None = None) -> dict:
        """Sanitize, chain, and persist one record; returns the stored record."""
        body = {
            "event_id": uuid.uuid4().hex, "run_id": run_id, "parent_event_id": parent_event_id,
            "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "event_type": event_type, "actor": actor, "component": component, "epoch": None,
            "call_id": call_id, "tool": tool, "inputs": inputs if inputs is not None else {},
            "outputs": outputs if outputs is not None else {},
            "source_document_id": source_document_id, "source_document_version": source_document_version,
            "source_document_sha256": source_document_sha256,
            "evidence_refs": evidence_refs if evidence_refs is not None else [],
            "plan_id": plan_id, "transaction_id": transaction_id, "policy_version": policy_version,
            "validation": validation, "approval": approval, "status": status, "error_code": error_code,
        }
        with self._lock:
            body["epoch"] = self._epoch
            clean = sanitize(body)
            self._db.execute("BEGIN IMMEDIATE")
            try:
                last = self._db.execute("SELECT seq, record_hash FROM audit ORDER BY seq DESC LIMIT 1").fetchone()
                record = {"seq": (last[0] + 1) if last else 1, **clean,
                          "prev_hash": last[1] if last else GENESIS_HASH}
                record = {name: record[name] for name in FIELDS if name != "record_hash"}
                record["record_hash"] = _record_hash(record)
                self._db.execute("INSERT INTO audit(seq, record_hash, prev_hash, payload) VALUES (?,?,?,?)",
                                 (record["seq"], record["record_hash"], record["prev_hash"], canonical(record)))
                self._db.execute("COMMIT")
            except Exception:
                self._db.execute("ROLLBACK")
                raise
            return record

    # ----- read -----

    def events(self, run_id: str | None = None) -> list[dict]:
        with self._lock:
            rows = self._db.execute("SELECT payload FROM audit ORDER BY seq").fetchall()
        records = [json.loads(row[0]) for row in rows]
        return [r for r in records if run_id is None or r.get("run_id") == run_id]

    def verify(self) -> dict:
        """Check the whole chain. Returns {ok, checked, head_hash, first_bad_seq, reason}.

        Detects edited payloads or hashes, deleted middle records, reordered or
        inserted records, and broken prev links. It cannot detect truncation of
        the tail or a consistently rewritten chain (tamper-evident, not tamper-proof).
        """
        with self._lock:
            rows = self._db.execute("SELECT seq, record_hash, prev_hash, payload FROM audit ORDER BY seq").fetchall()
        prev, checked, expected = GENESIS_HASH, 0, 1

        def bad(seq: int | None, reason: str) -> dict:
            return {"ok": False, "checked": checked, "head_hash": prev, "first_bad_seq": seq, "reason": reason}

        for seq, record_hash, prev_hash, payload in rows:
            if seq != expected:
                return bad(expected, f"record {expected} is missing or out of order (found {seq})")
            try:
                record = json.loads(payload)
            except ValueError:
                return bad(seq, "payload is not valid JSON")
            if not isinstance(record, dict) or record.get("seq") != seq:
                return bad(seq, "payload sequence number does not match its position")
            if record.get("prev_hash") != prev or prev_hash != prev:
                return bad(seq, "prev_hash does not link to the previous record")
            if record.get("record_hash") != record_hash or _record_hash(record) != record_hash:
                return bad(seq, "record hash does not match its content")
            if canonical(record) != payload:
                return bad(seq, "payload is not in canonical form")
            prev, checked, expected = record_hash, checked + 1, expected + 1
        return {"ok": True, "checked": checked, "head_hash": prev, "first_bad_seq": None, "reason": None}

    def export(self) -> str:
        """JSON text of every record plus the verification result (already sanitized)."""
        verification = self.verify()
        return json.dumps({
            "notice": "Tamper-evident hash chain, not tamper-proof: a party with write access could rewrite or truncate it.",
            "records": self.events(),
            "verification": verification,
        }, sort_keys=True)

    def close(self) -> None:
        with self._lock:
            self._db.close()
