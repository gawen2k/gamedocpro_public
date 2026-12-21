"""Verified logical proof scope; physical I/O and authorization never move back."""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class VerifiedProofIdentity:
    project_id: str
    logical_repo: str
    logical_state: str
    physical_repo: str
    physical_state: str
    restore_id: str
    stopped: bool
    noop_receipts: tuple[dict[str, object], ...] = ()
    legacy_job_ids: frozenset[str] = field(default_factory=frozenset)
