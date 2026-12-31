"""Data models for the independent Cleanup Manager."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import List, Optional


class CleanupMode(str, Enum):
    SUCCESSFUL = "successful"
    FAILED = "failed"
    ABANDONED = "abandoned"
    SELECTIVE = "selective"


class CleanupScope(str, Enum):
    SOURCE = "source"
    TARGET = "target"
    LOCAL = "local"


@dataclass
class CleanupCandidate:
    """A single resource evaluated for cleanup."""

    job_id: str
    scope: CleanupScope
    resource_type: str  # "vmware_snapshot", "proxmox_vm", "proxmox_disk", "local_file"
    identifier: str
    size_bytes: int
    ownership_verified: bool
    eligible: bool
    reason: str


@dataclass
class CleanupActionResult:
    """Outcome of executing (or skipping) a single cleanup candidate."""

    candidate: CleanupCandidate
    action: str  # "deleted", "skipped", "error"
    message: str


@dataclass
class CleanupPlan:
    """Dry-run / pre-execution summary of eligible and skipped resources."""

    job_ids: List[str]
    mode: CleanupMode
    candidates: List[CleanupCandidate] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)

    @property
    def eligible_candidates(self) -> List[CleanupCandidate]:
        return [c for c in self.candidates if c.eligible and c.ownership_verified]

    @property
    def skipped_candidates(self) -> List[CleanupCandidate]:
        return [c for c in self.candidates if not (c.eligible and c.ownership_verified)]

    @property
    def total_reclaimable_bytes(self) -> int:
        return sum(c.size_bytes for c in self.eligible_candidates)


@dataclass
class CleanupReport:
    """Execution report with audit trail."""

    dry_run: bool
    plan: CleanupPlan
    results: List[CleanupActionResult] = field(default_factory=list)
    remaining_snapshots: List[str] = field(default_factory=list)
    consolidation_errors: List[str] = field(default_factory=list)
    log_path: Optional[str] = None
