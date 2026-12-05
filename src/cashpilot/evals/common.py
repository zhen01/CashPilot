"""Shared helpers: statistics, provenance, an isolated service sandbox, and independent state readers.

The readers open the sandbox's SQLite files with their own read-only connections so
scenario observations come from the stored ledger, state and audit records, not from
what the service's methods claim.
"""

from __future__ import annotations

import importlib
import json
from pathlib import Path
import platform
import shutil
import sqlite3
import statistics
import subprocess
import tempfile
from typing import Any

import numpy as np

from ..engine import DATA_DIR
from ..service import CashPilotService

REPO_ROOT = Path(__file__).resolve().parents[3]
LATENCY_LABEL = ("Wall-clock time measured on this machine (python time.perf_counter, single process, no warm-up, "
                 "other load not controlled). Indicative only, not a benchmark.")

# Keys whose values legitimately vary between identical runs.
VOLATILE_KEYS = {"generated_at", "latency_ms", "duration_ms", "latency", "python", "platform"}


def rnd(value: float | None, digits: int = 6) -> float | None:
    return None if value is None else round(float(value), digits)


def summary(values: list[float | int]) -> dict:
    """mean / median / min / max / n; nulls (with reason) when there is nothing to measure."""
    if not values:
        return {"n": 0, "mean": None, "median": None, "min": None, "max": None, "reason": "no observations"}
    return {"n": len(values), "mean": rnd(statistics.fmean(values)), "median": rnd(statistics.median(values)),
            "min": rnd(min(values)), "max": rnd(max(values))}


def latency(values_ms: list[float]) -> dict:
    if not values_ms:
        return {"n": 0, "p50": None, "p95": None, "mean": None, "unit": "ms", "reason": "no observations", "note": LATENCY_LABEL}
    arr = np.array(values_ms, dtype=float)
    return {"n": len(values_ms), "p50": rnd(np.percentile(arr, 50), 3), "p95": rnd(np.percentile(arr, 95), 3),
            "mean": rnd(arr.mean(), 3), "unit": "ms", "note": LATENCY_LABEL}


def rate(numerator: int, denominator: int, reason: str = "no observations") -> dict:
    if denominator == 0:
        return {"value": None, "numerator": numerator, "denominator": 0, "reason": reason}
    return {"value": rnd(numerator / denominator), "numerator": numerator, "denominator": denominator}


def strip_volatile(value: Any) -> Any:
    """Copy of a result with timestamps, latencies and machine info removed (for determinism checks)."""
    if isinstance(value, dict):
        return {k: strip_volatile(v) for k, v in value.items() if k not in VOLATILE_KEYS and not k.endswith("_ms")}
    if isinstance(value, list):
        return [strip_volatile(v) for v in value]
    return value


def git_info() -> dict:
    def run(*args: str) -> str | None:
        try:
            out = subprocess.run(["git", *args], cwd=REPO_ROOT, capture_output=True, text=True, timeout=10)
            return out.stdout.strip() if out.returncode == 0 else None
        except (OSError, subprocess.SubprocessError):
            return None

    commit = run("rev-parse", "HEAD")
    dirty = run("status", "--porcelain", "--", "src", "data", "tests")
    return {"git_commit": commit, "git_dirty_sources": bool(dirty) if dirty is not None else None}


def python_info() -> str:
    return f"{platform.python_implementation()} {platform.python_version()}"


class UsageMeter:
    """Accumulates LLM token usage reported by `agent.last_usage` (live mode only)."""

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.runs = self.runs_with_usage = self.prompt_tokens = self.completion_tokens = self.calls = 0

    def record(self, agent: object) -> None:
        self.runs += 1
        usage = getattr(agent, "last_usage", None)
        if isinstance(usage, dict) and all(isinstance(usage.get(k), int) for k in ("prompt_tokens", "completion_tokens", "calls")):
            self.runs_with_usage += 1
            self.prompt_tokens += usage["prompt_tokens"]
            self.completion_tokens += usage["completion_tokens"]
            self.calls += usage["calls"]


USAGE = UsageMeter()


# ----- capability detection -----

def has_methods(obj: Any, *names: str) -> list[str]:
    """Names from `names` that `obj` lacks (empty list means every capability is present)."""
    return [name for name in names if not callable(getattr(obj, name, None))]


def workflow_class():
    """`cashpilot.workflow.WorkflowEngine` if the Workflow stream has merged, else None."""
    try:
        return importlib.import_module("cashpilot.workflow").WorkflowEngine
    except (ImportError, AttributeError):
        return None


# ----- independent readers -----

def query_db(path: Path | str, sql: str, params: tuple = ()) -> list[dict]:
    """Run a read-only query on a SQLite file through a fresh connection."""
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()


def read_ledger(db_path: Path | str) -> list[dict]:
    return query_db(db_path, "SELECT * FROM payments ORDER BY id")


def read_state(db_path: Path | str) -> dict:
    return query_db(db_path, "SELECT * FROM state WHERE id=1")[0]


def read_audit(audit_path: Path | str) -> list[dict]:
    return [json.loads(r["payload"]) for r in query_db(audit_path, "SELECT payload FROM audit ORDER BY seq")]


# ----- sandbox -----

class Sandbox:
    """A throwaway file-backed `CashPilotService` over a private copy of the data directory."""

    def __init__(self, *, require_approval: bool = False, extra_documents: dict[str, str] | None = None,
                 verified: tuple[str, ...] = (), remove_documents: tuple[str, ...] = ()):
        self._tmp = tempfile.TemporaryDirectory(prefix="cashpilot-eval-")
        root = Path(self._tmp.name)
        self.data = root / "data"
        self.data.mkdir()
        shutil.copytree(DATA_DIR / "documents", self.data / "documents")
        for name in ("seed.json", "sources.json"):
            shutil.copy(DATA_DIR / name, self.data / name)
        for name in remove_documents:
            (self.data / "documents" / name).unlink()
        for name, text in (extra_documents or {}).items():
            (self.data / "documents" / name).write_text(text)
        if verified:
            registry = json.loads((self.data / "sources.json").read_text())
            registry.update({name: {"trust": "verified", "kind": "contract"} for name in verified})
            (self.data / "sources.json").write_text(json.dumps(registry, sort_keys=True))
        self.db_path = root / "cash.db"
        self.audit_path = Path(f"{self.db_path}.audit.sqlite")
        self.service = CashPilotService(self.db_path, data_dir=self.data, require_approval=require_approval)

    # independent readers (own read-only connections)
    def ledger_rows(self) -> list[dict]:
        return read_ledger(self.db_path)

    def state_row(self) -> dict:
        return read_state(self.db_path)

    def invoice_rows(self) -> list[dict]:
        return query_db(self.db_path, "SELECT * FROM invoices ORDER BY id")

    def scenario_rows(self) -> list[dict]:
        return query_db(self.db_path, "SELECT * FROM scenario_audit ORDER BY id")

    def audit_records(self) -> list[dict]:
        return read_audit(self.audit_path)

    def audit_count(self, event_type: str, **match: Any) -> int:
        return sum(1 for r in self.audit_records() if r["event_type"] == event_type
                   and all(r.get(k) == v for k, v in match.items()))

    def audit_error_codes(self, event_type: str) -> list[str | None]:
        return [r["error_code"] for r in self.audit_records() if r["event_type"] == event_type]

    def document_texts(self) -> dict[str, str]:
        return {p.name: p.read_text() for p in sorted((self.data / "documents").glob("*.md"))}

    def verified_documents(self) -> set[str]:
        registry = json.loads((self.data / "sources.json").read_text())
        return {name for name, entry in registry.items() if entry.get("trust") == "verified"}

    def close(self) -> None:
        try:
            self.service.close()
        finally:
            self._tmp.cleanup()

    def __enter__(self) -> "Sandbox":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()
