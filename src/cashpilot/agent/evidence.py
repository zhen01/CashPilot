"""Run context parsing and the (document_id, sha256) evidence cache."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import re
from typing import Any

EVENT_TYPE_RE = re.compile(r"^[\w:.-]{1,60}$")


@dataclass(frozen=True)
class RunContext:
    """Validated view of the optional `context` dict. Unknown keys are ignored."""

    focus: frozenset[str] | None = None  # None (or an empty list) = no narrowing
    reuse: bool = False
    event_type: str | None = None
    provided: bool = False  # a context dict was passed at all


def parse_context(context: Any) -> RunContext:
    if not isinstance(context, dict):
        return RunContext()
    raw = context.get("focus_invoice_ids")
    focus = frozenset(i for i in raw if isinstance(i, str)) if isinstance(raw, (list, tuple, set, frozenset)) else None
    event = context.get("event")
    event_type = event.get("type") if isinstance(event, dict) else None
    if not (isinstance(event_type, str) and EVENT_TYPE_RE.match(event_type)):
        event_type = None
    return RunContext(focus or None, context.get("reuse") is True, event_type, True)


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def listed_hashes(documents: Any) -> dict[str, str]:
    """document_id -> sha256 advertised by list_documents (absent rows are simply missing)."""
    out: dict[str, str] = {}
    for item in documents if isinstance(documents, list) else []:
        if isinstance(item, dict) and isinstance(item.get("document_id"), str):
            sha = item.get("sha256")
            if isinstance(sha, str) and sha:
                out[item["document_id"]] = sha
    return out


class EvidenceCache:
    """Document text keyed by (document_id, sha256). A changed hash is a different key: never reused."""

    def __init__(self, max_entries: int = 256):
        self._texts: dict[tuple[str, str], str] = {}
        self._latest: dict[str, str] = {}  # document_id -> last sha256 actually read
        self._max = max_entries

    def lookup(self, document_id: str, listed_sha: str | None) -> str | None:
        if not listed_sha:
            return None  # no advertised hash: cannot prove the text is unchanged
        return self._texts.get((document_id, listed_sha))

    def store(self, document_id: str, text: str, listed_sha: str | None) -> tuple[str, str | None]:
        """Record a freshly read text. Returns (actual sha256, previous sha256 if it changed)."""
        actual = sha256_text(text)
        previous = self._latest.get(document_id)
        self._latest[document_id] = actual
        if listed_sha == actual:  # only cache when the listing vouches for exactly this text
            for key in [k for k in self._texts if k[0] == document_id and k[1] != actual]:
                del self._texts[key]
            self._texts[(document_id, actual)] = text
            while len(self._texts) > self._max:
                del self._texts[next(iter(self._texts))]
        return actual, (previous if previous and previous != actual else None)

    def note_reused(self, document_id: str, sha: str) -> None:
        self._latest[document_id] = sha
